"""M3 器械托盘兼容图谱召回与缓存失效单元测试（覆盖 TRAP-54）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from surgical_kit_recall.license_ban_enforcer import LicenseBanEnforcer
from surgical_kit_recall.surgery_order_intake import SurgeryOrderIntakeService
from surgical_kit_recall.tray_compat_graph import TrayCompatGraphService, validate_stage_dag
from surgical_kit_recall.vault_storage import SterileVault

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestTrayCompatGraph(unittest.TestCase):
    """验证托盘兼容图谱扩散、DAG 环检测以及停售/超参变更后的自动缓存失效。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = SterileVault(Path(self._tmp.name) / "compat_test.sqlite3")
        self.catalog = json.loads((SAMPLE_DIR / "implant_catalog.json").read_text(encoding="utf-8"))
        self.bans_raw = json.loads((SAMPLE_DIR / "license_bans_2026.json").read_text(encoding="utf-8"))
        self.enforcer = LicenseBanEnforcer(self.vault)
        self.snapshot = self.enforcer.publish_ban_snapshot(self.bans_raw)
        self.graph = TrayCompatGraphService(self.catalog, self.enforcer)
        intake = SurgeryOrderIntakeService()
        self.orders = intake.intake_records(
            intake.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv")
        ).accepted
        self.cfg = {"compat_max_hops": 2, "compat_hop_decay": 0.72}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap54_dag_cycle_detection_rejects_circular_stages(self) -> None:
        # TRAP-54: 阶段依赖图出现环时 Kahn 拓扑校验必须立即抛出异常
        cyclic_stages = {
            "load_catalog": ("materialize",),
            "ban_prune": ("load_catalog",),
            "materialize": ("ban_prune",),
        }
        with self.assertRaises(ValueError) as ctx:
            validate_stage_dag(cyclic_stages)
        self.assertIn("STAGE_DAG_CYCLE_DETECTED", str(ctx.exception))

        topo = validate_stage_dag(self.graph.PIPELINE_STAGES)
        self.assertEqual(topo[0], "load_catalog_nodes")
        self.assertEqual(topo[-1], "materialize_graph_view")

    def test_trap54_ban_snapshot_change_invalidates_stale_graph_cache(self) -> None:
        # TRAP-54: 上游注册证停售快照新增禁配规则后，自动拒绝陈旧图谱缓存并重算
        femur_order = self.orders[0]
        first = self.graph.recall_compatible(femur_order, self.snapshot, self.cfg)
        self.assertFalse(first.from_cache)
        self.assertEqual(self.graph.build_count, 1)
        self.assertIn("008420", [cand.sku_code for cand in first.candidates])

        extra_rules = list(self.bans_raw) + [
            {
                "rule_id": "BAN-TEMP-8420",
                "license_no": "000935",
                "sku_code": "008420",
                "action": "BLOCK",
                "rule_kind": "STERILITY_LOT_HOLD",
                "priority": 80,
                "effective_from": "2026-12-01",
                "effective_to": "2027-01-01",
                "version_tag": "rev-2026.12",
                "reason": "导向架套筒批次灭菌复检暂停发放",
            }
        ]
        new_snapshot = self.enforcer.publish_ban_snapshot(extra_rules)
        second = self.graph.recall_compatible(femur_order, new_snapshot, self.cfg)
        self.assertFalse(second.from_cache)
        self.assertNotEqual(second.cache_key, first.cache_key)
        self.assertEqual(self.graph.build_count, 2)
        self.assertNotIn("008420", [cand.sku_code for cand in second.candidates])

    def test_trap54_graph_hyperparam_change_invalidates_stale_cache(self) -> None:
        # TRAP-54: 改动图谱衰减或跳数超参后自动淘汰旧缓存并重新物化
        femur_order = self.orders[0]
        first = self.graph.recall_compatible(femur_order, self.snapshot, self.cfg)
        changed_cfg = {"compat_max_hops": 1, "compat_hop_decay": 0.55}
        second = self.graph.recall_compatible(femur_order, self.snapshot, changed_cfg)
        self.assertFalse(second.from_cache)
        self.assertNotEqual(first.cache_key, second.cache_key)
        self.assertEqual(self.graph.build_count, 2)

    def test_same_snapshot_and_config_reuses_cached_graph_view(self) -> None:
        femur_order = self.orders[0]
        first = self.graph.recall_compatible(femur_order, self.snapshot, self.cfg)
        second = self.graph.recall_compatible(femur_order, self.snapshot, self.cfg)
        self.assertFalse(first.from_cache)
        self.assertTrue(second.from_cache)
        self.assertEqual(self.graph.build_count, 1)

    def test_banned_neighbor_sku_pruned_from_compat_recall(self) -> None:
        femur_order = self.orders[0]
        resp = self.graph.recall_compatible(femur_order, self.snapshot, self.cfg)
        recalled_skus = {cand.sku_code for cand in resp.candidates}
        self.assertIn("008415", recalled_skus)
        self.assertNotIn("008490", recalled_skus)
        self.assertIn("008490", resp.pruned_banned_skus)

    def test_banned_seed_sku_returns_empty_recall_safely(self) -> None:
        intake = SurgeryOrderIntakeService()
        banned_order = intake.intake_records(
            [
                {
                    "order_id": "004999",
                    "surgery_date": "2026-12-03",
                    "hospital_code": "00105",
                    "anatomy": "distal_femur",
                    "approach": "lateral",
                    "requested_sku": "008490",
                    "requested_license": "000990",
                    "target_diameter_mm": "4.5",
                    "target_length_mm": "216.0",
                    "quantity": "1",
                }
            ]
        ).accepted[0]
        resp = self.graph.recall_compatible(banned_order, self.snapshot, self.cfg)
        self.assertEqual(resp.status, "EMPTY_RECALL")
        self.assertIn("SEED_SKU_BLOCKED", resp.empty_reason)


if __name__ == "__main__":
    unittest.main()
