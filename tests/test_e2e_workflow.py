"""骨科耗材跟台备包召回端到端工作流、HTTP API 与 CLI 集成测试。"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from surgical_kit_recall.dispatch_workflow import SurgicalKitWorkflow
from surgical_kit_recall.kit_cli import main as cli_main
from surgical_kit_recall.kit_http_api import KitRecallHTTPServer

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


class TestE2EWorkflow(unittest.TestCase):
    """覆盖全链路 CSV 接单、多路融合、停售强拦截、OOD 拒识、HTTP 服务与 CLI 命令。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault_db = Path(self._tmp.name) / "e2e_kit.sqlite3"
        self.export_dir = Path(self._tmp.name) / "e2e_receipts"
        self.workflow = SurgicalKitWorkflow(
            vault_db=self.vault_db,
            export_dir=self.export_dir,
            catalog_path=SAMPLE_DIR / "implant_catalog.json",
            history_path=SAMPLE_DIR / "surgical_cases_history.jsonl",
            ban_policy_path=CONFIG_DIR / "ban_policy.json",
            fusion_cfg_path=CONFIG_DIR / "fusion_calibration.json",
            initial_bans_path=SAMPLE_DIR / "license_bans_2026.json",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_e2e_mixed_csv_preserves_leading_zeros_blocks_banned_rejects_ood_and_quarantines_dirty(self) -> None:
        out = self.workflow.process_orders_csv(SAMPLE_DIR / "orthopedic_orders_mixed.csv", packer_name="packer_e2e")
        self.assertEqual(out["intake"]["accepted_count"], 4)
        self.assertEqual(out["intake"]["rejected_count"], 2)

        by_order = {item["order_id"]: item for item in out["dispatches"]}
        self.assertIn("004201", by_order)
        self.assertEqual(by_order["004201"]["requested_sku"], "008412")
        self.assertNotIn("008490", by_order["004201"]["approved_skus"])
        self.assertIn("008490", by_order["004201"]["blocked_skus"])

        self.assertNotIn("001211", by_order["004202"]["approved_skus"])
        self.assertIn("001211", by_order["004202"]["blocked_skus"])

        self.assertTrue(by_order["004204"]["ood_rejected"])
        self.assertEqual(by_order["004204"]["status"], "OOD_REJECTED")
        self.assertEqual(out["ledger_audit"]["broken_receipts"], 0)
        self.assertEqual(out["ledger_audit"]["intact_receipts"], 4)

    def test_e2e_ban_snapshot_update_invalidates_compat_cache_and_updates_dispatches(self) -> None:
        order = self.workflow.intake.intake_records(
            self.workflow.intake.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv")
        ).accepted[0]
        first = self.workflow.plan_single_order(order)
        self.assertIn("008420", [item["sku_code"] for item in first["plan"]["approved_items"]])

        base_rules = json.loads((SAMPLE_DIR / "license_bans_2026.json").read_text(encoding="utf-8"))
        updated_rules = base_rules + [
            {
                "rule_id": "BAN-NEW-8420",
                "license_no": "000935",
                "sku_code": "008420",
                "action": "BLOCK",
                "rule_kind": "STERILITY_LOT_HOLD",
                "priority": 85,
                "effective_from": "2026-12-01",
                "effective_to": "2027-01-01",
                "version_tag": "rev-2026.12-hold",
                "reason": "批次复检临时停配",
            }
        ]
        snap_summary = self.workflow.load_ban_rules(updated_rules, policy_version="ortho-ban-2026r3")
        second = self.workflow.plan_single_order(order)
        self.assertFalse(second["channels"]["compat"]["from_cache"])
        self.assertEqual(second["plan"]["ban_snapshot_hash"], snap_summary["snapshot_hash"])
        self.assertNotIn("008420", [item["sku_code"] for item in second["plan"]["approved_items"]])
        self.assertIn("008420", [item["sku_code"] for item in second["plan"]["blocked_items"]])

    def test_e2e_http_api_healthz_routes_bans_dispatch_and_ledger(self) -> None:
        httpd = KitRecallHTTPServer(("127.0.0.1", 0), self.workflow)
        port = httpd.server_address[1]
        worker = threading.Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "healthy")
            self.assertEqual(health["sqlite_journal"], "wal")

            with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
            route_paths = {item["path"] for item in routes["endpoints"]}
            self.assertIn("/v1/dispatch", route_paths)
            self.assertIn("/v1/bans", route_paths)

            dispatch_payload = json.dumps(
                {
                    "packer_name": "http_packer",
                    "order": {
                        "order_id": "004777",
                        "surgery_date": "2026-12-03",
                        "hospital_code": "00105",
                        "anatomy": "distal_femur",
                        "approach": "lateral",
                        "requested_sku": "008412",
                        "requested_license": "000931",
                        "target_diameter_mm": "4.5",
                        "target_length_mm": "216.0",
                        "quantity": "1",
                        "clinical_note": "股骨远端锁定板跟台",
                    },
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{base}/v1/dispatch",
                data=dispatch_payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                dispatched = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(dispatched["plan"]["order_id"], "004777")
            self.assertEqual(dispatched["plan"]["status"], "READY_FOR_PACKING")
            self.assertNotIn("008490", [item["sku_code"] for item in dispatched["plan"]["approved_items"]])

            with urllib.request.urlopen(f"{base}/v1/ledger", timeout=3) as resp:
                ledger = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(ledger["audit"]["total_dispatches"], 1)
            self.assertEqual(ledger["audit"]["broken_receipts"], 0)
        finally:
            httpd.shutdown()
            httpd.server_close()
            worker.join(timeout=3)

    def test_e2e_cli_walkthrough_and_intake_orders_commands(self) -> None:
        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            code = cli_main(
                [
                    "--vault-db",
                    str(self.vault_db),
                    "--export-dir",
                    str(self.export_dir),
                    "--data-dir",
                    str(SAMPLE_DIR),
                    "--ban-policy",
                    str(CONFIG_DIR / "ban_policy.json"),
                    "--fusion-cfg",
                    str(CONFIG_DIR / "fusion_calibration.json"),
                    "walkthrough",
                ]
            )
        self.assertEqual(code, 0)
        payload = json.loads(out_buf.getvalue())
        self.assertEqual(payload["intake"]["accepted_count"], 4)
        self.assertEqual(payload["intake"]["rejected_count"], 2)
        self.assertEqual(payload["ledger_audit"]["intact_receipts"], 4)

    def test_e2e_fusion_override_recomputes_config_digest(self) -> None:
        before_digest = self.workflow.rank_fuser.config_digest
        res = self.workflow.apply_fusion_overrides({"rrf_k": 45.0, "calibration_temperature": 2.0})
        self.assertNotEqual(res["fusion_config_digest"], before_digest)

    def test_e2e_batch_dispatch_with_empty_positive_spec_evaluation(self) -> None:
        rows = self.workflow.intake.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv")
        res = self.workflow.process_order_records(
            rows,
            ground_truth_skus={
                "004201": ["008412", "008415"],
                "004202": ["001204"],
                "004203": ["005301"],
                "004204": [],
            },
        )
        self.assertEqual(res["spec_evaluation"]["status"], "PARTIAL_EMPTY_POSITIVES")
        self.assertEqual(res["spec_evaluation"]["empty_positive_orders"], 1)
        self.assertGreater(res["spec_evaluation"]["macro_recall_at_k"], 0.9)

    def test_e2e_m8_consumption_feedback_closed_loop_adjudication_and_next_order_recall(self) -> None:
        # 第一批排台：钉选 version 0，推荐顺位固化
        rows = self.workflow.intake.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv")
        first_batch = self.workflow.process_order_records(rows, batch_id="BATCH-M8-1")
        self.assertEqual(first_batch["history_pin"]["pinned_version_no"], 0)
        order_001 = first_batch["dispatches"][0]
        self.assertEqual(order_001["order_id"], "004201")
        displayed = list(order_001["display_ranks"].keys())
        self.assertTrue(displayed)

        # 原发包凭证已对齐：准入且计推荐命中，产生 version 1
        aligned_sku = displayed[0]
        r1 = self.workflow.report_consumption_events([
            {
                "event_id": "M8-E1",
                "order_id": "004201",
                "sku_code": aligned_sku,
                "source_type": "ORIGINAL_PACK",
                "voucher_aligned": True,
            }
        ])
        self.assertEqual(r1["results"][0]["decision"], "ADMITTED")
        self.assertTrue(r1["results"][0]["is_recommendation_hit"])
        self.assertEqual(r1["latest_version"]["version_no"], 1)

        # 加领件先签耗用、原发包凭证未对齐：展示过先准入，未展示挂起
        add_on_displayed = displayed[1]
        r2 = self.workflow.report_consumption_events([
            {
                "event_id": "M8-E2",
                "order_id": "004201",
                "sku_code": add_on_displayed,
                "source_type": "ADD_ON_REQUISITION",
                "voucher_aligned": False,
            },
            {
                "event_id": "M8-E3",
                "order_id": "004201",
                "sku_code": "009876",
                "source_type": "ADD_ON_REQUISITION",
                "voucher_aligned": False,
            },
        ])
        self.assertEqual(r2["results"][0]["decision_reason"], "ADD_ON_DISPLAYED_PROVISIONAL")
        self.assertEqual(r2["results"][1]["decision"], "HELD")

        # 确认后迟到旧上报不得覆盖
        from surgical_kit_recall.consumption_feedback import OrderConsumptionConfirmedError

        with self.assertRaises(OrderConsumptionConfirmedError):
            self.workflow.report_consumption_events([
                {
                    "event_id": "M8-E4-LATE",
                    "order_id": "004201",
                    "sku_code": aligned_sku,
                    "source_type": "ORIGINAL_PACK",
                    "voucher_aligned": True,
                }
            ])

        # 凭证补齐：挂起行转准入但永远不计推荐命中
        align_res = self.workflow.align_consumption_vouchers("004201", ["009876"])
        self.assertEqual(align_res["results"][0]["decision"], "ADMITTED")
        self.assertFalse(align_res["results"][0]["is_recommendation_hit"])
        metrics = align_res["metrics"]
        self.assertGreaterEqual(metrics["admitted_non_displayed_lines"], 1)
        self.assertEqual(
            metrics["recommendation_hits"], metrics["admitted_displayed_lines"]
        )

        # 版本链不可变，旧版本仍可重建；下一单召回使用新版本
        versions = self.workflow.feedback.list_versions()
        self.assertEqual(versions[0].version_no, 0)
        old_engine = self.workflow.feedback.build_recall_engine(0)
        self.assertEqual(len(old_engine.cases), 6)  # 仅基线 6 个案例
        next_batch = self.workflow.process_order_records(rows[:1], batch_id="BATCH-M8-2")
        self.assertGreater(
            next_batch["history_pin"]["pinned_version_no"],
            first_batch["history_pin"]["pinned_version_no"],
        )
        # 第一批钉选保持不变（批次同版历史）
        self.assertEqual(
            self.workflow.feedback.get_batch_pin("BATCH-M8-1").pinned_version_no, 0
        )

    def test_e2e_m8_batch_pin_isolates_concurrent_consumption_backfill(self) -> None:
        rows = self.workflow.intake.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv")
        intake_batch = self.workflow.intake.intake_records(rows)
        orders = intake_batch.accepted
        pin = self.workflow.feedback.pin_batch(
            "BATCH-CONC", order_ids=[item.order_id for item in orders]
        )
        self.assertEqual(pin.pinned_version_no, 0)

        # 批次执行途中，术后耗用补报把历史推进到新版本
        first_order = orders[0]
        plan_holder = self.workflow.plan_single_order(first_order, batch_id="BATCH-CONC")
        snapshot = plan_holder["recommendation_snapshot"]
        self.assertEqual(snapshot["history_version_no"], 0)
        sku = snapshot["displayed_skus"][0]
        self.workflow.report_consumption_events([
            {
                "event_id": "CONC-E1",
                "order_id": first_order.order_id,
                "sku_code": sku,
                "voucher_aligned": True,
            }
        ])
        self.assertGreater(self.workflow.feedback.latest_version().version_no, 0)

        # 批次剩余单据仍钉在 version 0
        for later_order in orders[1:]:
            single = self.workflow.plan_single_order(later_order, batch_id="BATCH-CONC")
            self.assertEqual(
                single["recommendation_snapshot"]["history_version_no"], 0
            )
        self.assertEqual(
            self.workflow.feedback.get_batch_pin("BATCH-CONC").pinned_version_no, 0
        )

    def test_e2e_m8_http_consumption_endpoints_and_conflict_status(self) -> None:
        httpd = KitRecallHTTPServer(("127.0.0.1", 0), self.workflow)
        port = httpd.server_address[1]
        worker = threading.Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        try:
            base = f"http://127.0.0.1:{port}"
            # 先排台产生推荐快照
            order_payload = {
                "packer_name": "http_packer",
                "batch_id": "BATCH-HTTP-M8",
                "order": {
                    "order_id": "004801",
                    "surgery_date": "2026-12-03",
                    "hospital_code": "00105",
                    "anatomy": "distal_femur",
                    "approach": "lateral",
                    "requested_sku": "008412",
                    "requested_license": "000931",
                    "target_diameter_mm": "4.5",
                    "target_length_mm": "216.0",
                    "quantity": "1",
                    "clinical_note": "股骨远端锁定板跟台",
                },
            }
            req = urllib.request.Request(
                f"{base}/v1/dispatch",
                data=json.dumps(order_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                dispatched = json.loads(resp.read().decode("utf-8"))
            sku = dispatched["recommendation_snapshot"]["displayed_skus"][0]

            consume_req = urllib.request.Request(
                f"{base}/v1/consumption",
                data=json.dumps({
                    "events": [
                        {
                            "event_id": "HTTP-E1",
                            "order_id": "004801",
                            "sku_code": sku,
                            "source_type": "ORIGINAL_PACK",
                            "voucher_aligned": True,
                        }
                    ]
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(consume_req, timeout=3) as resp:
                consumed = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(consumed["results"][0]["decision"], "ADMITTED")

            # 迟到旧上报 -> 409 CONFLICT
            late_req = urllib.request.Request(
                f"{base}/v1/consumption",
                data=json.dumps({
                    "events": [
                        {
                            "event_id": "HTTP-E2-LATE",
                            "order_id": "004801",
                            "sku_code": sku,
                            "source_type": "ORIGINAL_PACK",
                            "voucher_aligned": True,
                        }
                    ]
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(late_req, timeout=3)
                self.fail("late consumption report should be rejected with 409")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 409)
                body = json.loads(exc.read().decode("utf-8"))
                self.assertIn("ORDER_CONSUMPTION_CONFIRMED", body["error"])

            with urllib.request.urlopen(f"{base}/v1/history-versions", timeout=3) as resp:
                versions_doc = json.loads(resp.read().decode("utf-8"))
            self.assertGreaterEqual(versions_doc["current_version_no"], 1)

            with urllib.request.urlopen(
                f"{base}/v1/consumption?order_id=004801", timeout=3
            ) as resp:
                overview = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(overview["metrics"]["admitted_lines"], 1)
            self.assertEqual(overview["consumption_lines"][0]["sku_code"], sku)

            with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
            route_paths = {item["path"] for item in routes["endpoints"]}
            self.assertIn("/v1/consumption", route_paths)
            self.assertIn("/v1/history-versions", route_paths)
        finally:
            httpd.shutdown()
            httpd.server_close()
            worker.join(timeout=3)

    def test_e2e_m8_cli_report_consumption_and_feedback_overview(self) -> None:
        # 先排台
        plan_buf = io.StringIO()
        with redirect_stdout(plan_buf):
            code = cli_main(
                [
                    "--vault-db", str(self.vault_db),
                    "--export-dir", str(self.export_dir),
                    "--data-dir", str(SAMPLE_DIR),
                    "--ban-policy", str(CONFIG_DIR / "ban_policy.json"),
                    "--fusion-cfg", str(CONFIG_DIR / "fusion_calibration.json"),
                    "plan-kit",
                    "--csv", str(SAMPLE_DIR / "orthopedic_orders_mixed.csv"),
                ]
            )
        self.assertEqual(code, 0)

        report_buf = io.StringIO()
        with redirect_stdout(report_buf):
            code = cli_main(
                [
                    "--vault-db", str(self.vault_db),
                    "--export-dir", str(self.export_dir),
                    "--data-dir", str(SAMPLE_DIR),
                    "--ban-policy", str(CONFIG_DIR / "ban_policy.json"),
                    "--fusion-cfg", str(CONFIG_DIR / "fusion_calibration.json"),
                    "report-consumption",
                    "--jsonl", str(SAMPLE_DIR / "consumption_events_sample.jsonl"),
                ]
            )
        self.assertEqual(code, 0)
        report_doc = json.loads(report_buf.getvalue())
        decisions = {item["event_id"]: item["decision"] for item in report_doc["results"]}
        self.assertEqual(decisions["CE-2026-0001"], "ADMITTED")
        # 008420 原发包凭证未对齐 -> HELD
        self.assertEqual(decisions["CE-2026-0003"], "HELD")

        overview_buf = io.StringIO()
        with redirect_stdout(overview_buf):
            code = cli_main(
                [
                    "--vault-db", str(self.vault_db),
                    "--export-dir", str(self.export_dir),
                    "--data-dir", str(SAMPLE_DIR),
                    "--ban-policy", str(CONFIG_DIR / "ban_policy.json"),
                    "--fusion-cfg", str(CONFIG_DIR / "fusion_calibration.json"),
                    "feedback-overview",
                    "--order-id", "004201",
                ]
            )
        self.assertEqual(code, 0)
        overview = json.loads(overview_buf.getvalue())
        self.assertGreaterEqual(overview["metrics"]["admitted_lines"], 2)
        self.assertEqual(overview["metrics"]["held_lines"], 1)
        self.assertTrue(overview["versions"])


if __name__ == "__main__":
    unittest.main()
