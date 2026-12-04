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


if __name__ == "__main__":
    unittest.main()
