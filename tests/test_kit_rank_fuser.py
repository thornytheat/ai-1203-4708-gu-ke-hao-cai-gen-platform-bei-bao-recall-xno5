"""M6 多路融合校准、停售拦截与 OOD 拒识单元测试（覆盖 TRAP-50、TRAP-44、TRAP-43）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from surgical_kit_recall.case_history_recall import (
    CaseHistoryRecallEngine,
    HistoryRecallCandidate,
    HistoryRecallResponse,
)
from surgical_kit_recall.implant_spec_recall import (
    ImplantSpecRecallEngine,
    SpecRecallCandidate,
    SpecRecallResponse,
)
from surgical_kit_recall.kit_rank_fuser import (
    KitRankFuser,
    compute_ece,
    fit_temperature_scaler,
)
from surgical_kit_recall.license_ban_enforcer import LicenseBanEnforcer
from surgical_kit_recall.surgery_order_intake import SurgeryOrderIntakeService
from surgical_kit_recall.tray_compat_graph import TrayCompatGraphService
from surgical_kit_recall.vault_storage import SterileVault

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"
CONFIG_DIR = Path(__file__).resolve().parents[1] / "configs"


class TestKitRankFuser(unittest.TestCase):
    """验证异构分数尺度不变融合、温度缩放降 ECE、OOD 拒识与停售全拦截安全态。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = SterileVault(Path(self._tmp.name) / "fuser_test.sqlite3")
        self.catalog = json.loads((SAMPLE_DIR / "implant_catalog.json").read_text(encoding="utf-8"))
        self.bans_raw = json.loads((SAMPLE_DIR / "license_bans_2026.json").read_text(encoding="utf-8"))
        self.fusion_cfg = json.loads((CONFIG_DIR / "fusion_calibration.json").read_text(encoding="utf-8"))
        self.enforcer = LicenseBanEnforcer(self.vault)
        self.snapshot = self.enforcer.publish_ban_snapshot(self.bans_raw)
        self.spec_engine = ImplantSpecRecallEngine(self.catalog)
        self.compat_engine = TrayCompatGraphService(self.catalog, self.enforcer)
        self.history_engine = CaseHistoryRecallEngine.from_jsonl(SAMPLE_DIR / "surgical_cases_history.jsonl")
        self.fuser = KitRankFuser(self.catalog, self.enforcer, self.fusion_cfg)
        intake = SurgeryOrderIntakeService()
        self.orders = intake.intake_records(
            intake.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv")
        ).accepted

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap50_scaling_single_channel_by_1000x_preserves_fused_ranking(self) -> None:
        # TRAP-50: 将规格 BM25 路或历史共现路原始分放大 1000 倍，融合排序与得分保持完全不变
        order = self.orders[0]
        spec_orig = self.spec_engine.recall(order)
        compat_orig = self.compat_engine.recall_compatible(order, self.snapshot, self.fusion_cfg)
        hist_orig = self.history_engine.recall_single(order)
        plan_orig = self.fuser.fuse_and_enforce(order, spec_orig, compat_orig, hist_orig, self.snapshot)

        scaled_spec = SpecRecallResponse(
            order_id=spec_orig.order_id,
            status=spec_orig.status,
            empty_reason=spec_orig.empty_reason,
            candidates=tuple(
                SpecRecallCandidate(
                    sku_code=c.sku_code,
                    license_no=c.license_no,
                    name=c.name,
                    anatomy=c.anatomy,
                    approach=c.approach,
                    raw_spec_score=c.raw_spec_score * 1000.0,
                    lexical_component=c.lexical_component * 1000.0,
                    dimension_component=c.dimension_component * 1000.0,
                    matched_tags=c.matched_tags,
                )
                for c in spec_orig.candidates
            ),
            scanned_count=spec_orig.scanned_count,
        )
        scaled_hist = HistoryRecallResponse(
            order_id=hist_orig.order_id,
            status=hist_orig.status,
            empty_reason=hist_orig.empty_reason,
            active_feature_count=hist_orig.active_feature_count,
            candidates=tuple(
                HistoryRecallCandidate(
                    sku_code=c.sku_code,
                    ips_cooccur_score=c.ips_cooccur_score * 500.0,
                    raw_use_count=c.raw_use_count,
                    avg_display_rank=c.avg_display_rank,
                    propensity_lift=c.propensity_lift,
                )
                for c in hist_orig.candidates
            ),
        )
        plan_scaled = self.fuser.fuse_and_enforce(order, scaled_spec, compat_orig, scaled_hist, self.snapshot)

        self.assertEqual(
            [item.sku_code for item in plan_orig.approved_items],
            [item.sku_code for item in plan_scaled.approved_items],
        )
        for orig_item, scaled_item in zip(plan_orig.approved_items, plan_scaled.approved_items):
            self.assertAlmostEqual(orig_item.fused_score, scaled_item.fused_score, places=9)

    def test_trap44_temperature_scaling_reduces_ece_and_nll(self) -> None:
        # TRAP-44: 过度自信的未校准 Logits 经温度缩放校准后，ECE 与 NLL 均显著下降
        overconfident_logits = [
            6.0, 5.5, 4.8, 4.5, 4.2, 3.8, 3.5, 3.0, 2.6, 2.2,
            -2.0, -2.5, -3.2, -4.0, -4.5, -5.0, 4.0, 3.6, -3.0, -3.5,
        ]
        labels = [
            1, 1, 1, 0, 1, 0, 1, 0, 1, 0,
            0, 1, 0, 0, 1, 0, 0, 1, 1, 0,
        ]
        report = fit_temperature_scaler(overconfident_logits, labels, num_bins=5)
        self.assertGreater(report.fitted_temperature, 1.5)
        self.assertLess(report.calibrated_nll, report.uncalibrated_nll)
        self.assertLess(report.calibrated_ece, report.uncalibrated_ece)
        self.assertGreaterEqual(compute_ece([0.5, 0.5], [1, 0], num_bins=2), 0.0)

    def test_trap44_synthetic_ood_order_triggers_explicit_rejection(self) -> None:
        # TRAP-44: 分布外罕见颅底申请单必须显式触发 ood_rejected=True，绝不盲目高置信放行
        ood_order = next(order for order in self.orders if order.order_id == "004204")
        spec_resp = self.spec_engine.recall(ood_order)
        compat_resp = self.compat_engine.recall_compatible(ood_order, self.snapshot, self.fusion_cfg)
        hist_resp = self.history_engine.recall_single(ood_order)
        plan = self.fuser.fuse_and_enforce(ood_order, spec_resp, compat_resp, hist_resp, self.snapshot)
        self.assertTrue(plan.ood_rejected)
        self.assertEqual(plan.status, "OOD_REJECTED")
        self.assertIn("OOD_UNKNOWN_ANATOMY", plan.ood_reason)
        self.assertEqual(len(plan.approved_items), 0)

    def test_trap44_low_support_high_energy_caps_confidence_and_rejects(self) -> None:
        # TRAP-44: 通道支撑不足且能量越过 OOD 门限时，显式拒识并封顶置信度
        strict_cfg = dict(self.fusion_cfg)
        strict_cfg["ood_min_channel_support"] = 0.99
        strict_fuser = KitRankFuser(self.catalog, self.enforcer, strict_cfg)
        order = self.orders[0]
        spec_resp = self.spec_engine.recall(order)
        compat_resp = self.compat_engine.recall_compatible(order, self.snapshot, strict_cfg)
        hist_resp = self.history_engine.recall_single(order)
        plan = strict_fuser.fuse_and_enforce(order, spec_resp, compat_resp, hist_resp, self.snapshot)
        self.assertTrue(plan.ood_rejected)
        self.assertEqual(plan.status, "OOD_REJECTED")
        for item in plan.approved_items:
            self.assertLessEqual(item.calibrated_confidence, 0.35)

    def test_trap43_all_candidates_blocked_by_ban_safe_status(self) -> None:
        # TRAP-43: 当某手术部位全部候选均被停售黑名单拦截时，返回 ALL_BLOCKED_BY_BAN 不崩溃
        all_ban_rules = [
            {
                "rule_id": f"BAN-ALL-{item['sku_code']}",
                "license_no": item["license_no"],
                "sku_code": item["sku_code"],
                "action": "BLOCK",
                "rule_kind": "NMPA_RECALL_BAN",
                "priority": 100,
                "effective_from": "2026-01-01",
                "effective_to": None,
                "version_tag": "all-stop",
                "reason": "测试全拦截安全态",
            }
            for item in self.catalog
            if item["anatomy"] == "lumbar_spine"
        ]
        ban_all_snap = self.enforcer.publish_ban_snapshot(all_ban_rules)
        spine_order = next(order for order in self.orders if order.order_id == "004203")
        spec_resp = self.spec_engine.recall(spine_order)
        compat_resp = self.compat_engine.recall_compatible(spine_order, ban_all_snap, self.fusion_cfg)
        hist_resp = self.history_engine.recall_single(spine_order)
        plan = self.fuser.fuse_and_enforce(spine_order, spec_resp, compat_resp, hist_resp, ban_all_snap)
        self.assertEqual(plan.status, "ALL_BLOCKED_BY_BAN")
        self.assertEqual(len(plan.approved_items), 0)
        self.assertGreaterEqual(len(plan.blocked_items), 2)

    def test_fusion_enforces_ban_and_records_blocked_evidence(self) -> None:
        order = self.orders[0]
        plan = self.fuser.fuse_and_enforce(
            order,
            self.spec_engine.recall(order),
            self.compat_engine.recall_compatible(order, self.snapshot, self.fusion_cfg),
            self.history_engine.recall_single(order),
            self.snapshot,
        )
        self.assertEqual(plan.status, "READY_FOR_PACKING")
        approved_skus = [item.sku_code for item in plan.approved_items]
        blocked_skus = [item.sku_code for item in plan.blocked_items]
        self.assertIn("008412", approved_skus)
        self.assertNotIn("008490", approved_skus)
        self.assertIn("008490", blocked_skus)

    def test_warning_rule_propagates_note_to_approved_item(self) -> None:
        order = self.orders[0]
        plan = self.fuser.fuse_and_enforce(
            order,
            self.spec_engine.recall(order),
            self.compat_engine.recall_compatible(order, self.snapshot, self.fusion_cfg),
            self.history_engine.recall_single(order),
            self.snapshot,
        )
        target = next(item for item in plan.approved_items if item.sku_code == "008412")
        self.assertIn("双人复核", target.warning_note)


if __name__ == "__main__":
    unittest.main()
