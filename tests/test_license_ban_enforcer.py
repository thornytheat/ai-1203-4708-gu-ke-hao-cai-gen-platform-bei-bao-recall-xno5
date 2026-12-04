"""M5 器械注册证停售黑名单强拦截单元测试（覆盖 TRAP-19 与 TRAP-25）。"""

from __future__ import annotations

import json
import random
import tempfile
import unittest
from pathlib import Path

from surgical_kit_recall.license_ban_enforcer import (
    BanAction,
    LicenseBanEnforcer,
    detect_version_overlaps,
)
from surgical_kit_recall.vault_storage import SterileVault

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestLicenseBanEnforcer(unittest.TestCase):
    """验证多规则显式优先级裁决（顺序无关）、版本生效窗重叠检测与无菌效期拦截。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = SterileVault(Path(self._tmp.name) / "bans_test.sqlite3")
        self.enforcer = LicenseBanEnforcer(self.vault)
        self.sample_rules = json.loads((SAMPLE_DIR / "license_bans_2026.json").read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap19_rule_priority_invariant_under_shuffled_rule_order(self) -> None:
        # TRAP-19: 多条规则同时命中 008490，任意打乱规则加载顺序裁决结果与快照哈希完全不变
        base_snap = self.enforcer.publish_ban_snapshot(self.sample_rules)
        base_dec = self.enforcer.evaluate_item(base_snap, "008490", "000990", "2026-12-03")
        self.assertTrue(base_dec.blocked)
        self.assertEqual(base_dec.winning_rule_id, "BAN-NMPA-001")
        self.assertEqual(base_dec.winning_priority, 100)

        rng = random.Random(20261203)
        for _ in range(5):
            shuffled = list(self.sample_rules)
            rng.shuffle(shuffled)
            snap = self.enforcer.publish_ban_snapshot(shuffled)
            dec = self.enforcer.evaluate_item(snap, "008490", "000990", "2026-12-03")
            self.assertEqual(snap.snapshot_hash, base_snap.snapshot_hash)
            self.assertEqual(dec.action, BanAction.BLOCK)
            self.assertEqual(dec.winning_rule_id, "BAN-NMPA-001")
            self.assertEqual(dec.winning_priority, 100)

    def test_trap19_multi_rule_conflict_detail_records_winner_and_overridden(self) -> None:
        # TRAP-19: 冲突报告必须显式列出胜出规则与被覆盖的低优先级规则
        snap = self.enforcer.publish_ban_snapshot(self.sample_rules)
        dec = self.enforcer.evaluate_item(snap, "008490", "000990", "2026-12-03")
        self.assertIsNotNone(dec.conflict)
        assert dec.conflict is not None
        self.assertEqual(dec.conflict.winning_rule_id, "BAN-NMPA-001")
        self.assertEqual(dec.conflict.overridden_rule_ids, ("WAIVE-EMERG-002",))
        self.assertEqual(dec.conflict.matched_rule_ids, ("BAN-NMPA-001", "WAIVE-EMERG-002"))

    def test_trap25_overlapping_effective_windows_detected_and_marked(self) -> None:
        # TRAP-25: 同一注册证与规则类型的两个版本生效时间窗重叠时必须被显式检测并标记
        overlapping_rules = [
            {
                "rule_id": "BAN-V1",
                "license_no": "000990",
                "sku_code": "008490",
                "action": "BLOCK",
                "rule_kind": "NMPA_RECALL_BAN",
                "priority": 100,
                "effective_from": "2026-10-01",
                "effective_to": "2026-12-15",
                "version_tag": "v1",
                "reason": "初版停售通告",
            },
            {
                "rule_id": "BAN-V2",
                "license_no": "000990",
                "sku_code": "008490",
                "action": "BLOCK",
                "rule_kind": "NMPA_RECALL_BAN",
                "priority": 100,
                "effective_from": "2026-12-01",
                "effective_to": "2027-03-01",
                "version_tag": "v2",
                "reason": "修订版延长停售通告",
            },
        ]
        snap = self.enforcer.publish_ban_snapshot(overlapping_rules)
        self.assertEqual(len(snap.overlaps), 1)
        conflict = snap.overlaps[0]
        self.assertEqual(conflict.overlap_window, "[2026-12-01, 2026-12-15)")
        self.assertEqual({conflict.first_rule_id, conflict.second_rule_id}, {"BAN-V1", "BAN-V2"})

    def test_trap25_adjacent_half_open_windows_have_zero_overlap(self) -> None:
        # TRAP-25: 左闭右开相邻生效窗 [2026-10-01, 2026-12-01) 与 [2026-12-01, 2027-03-01) 严禁误报重叠
        adjacent_rules = [
            self.enforcer.parse_rule(
                {
                    "rule_id": "ADJ-1",
                    "license_no": "000931",
                    "sku_code": "008412",
                    "action": "ALLOW_WITH_WARN",
                    "rule_kind": "HOSPITAL_TEMP_LIMIT",
                    "priority": 50,
                    "effective_from": "2026-10-01",
                    "effective_to": "2026-12-01",
                    "version_tag": "v1",
                    "reason": "阶段一",
                }
            ),
            self.enforcer.parse_rule(
                {
                    "rule_id": "ADJ-2",
                    "license_no": "000931",
                    "sku_code": "008412",
                    "action": "ALLOW_WITH_WARN",
                    "rule_kind": "HOSPITAL_TEMP_LIMIT",
                    "priority": 50,
                    "effective_from": "2026-12-01",
                    "effective_to": "2027-03-01",
                    "version_tag": "v2",
                    "reason": "阶段二",
                }
            ),
        ]
        self.assertEqual(len(detect_version_overlaps(adjacent_rules)), 0)

    def test_trap25_strict_overlap_reject_raises_value_error(self) -> None:
        # TRAP-25: 开启严格模式时，重叠版本生效窗直接阻断发布
        overlapping = [
            {
                "rule_id": "STRICT-1",
                "license_no": "000419",
                "sku_code": "001211",
                "action": "BLOCK",
                "rule_kind": "LICENSE_EXPIRED_BAN",
                "priority": 90,
                "effective_from": "2026-11-01",
                "effective_to": "2026-12-20",
                "version_tag": "v1",
                "reason": "v1",
            },
            {
                "rule_id": "STRICT-2",
                "license_no": "000419",
                "sku_code": "001211",
                "action": "BLOCK",
                "rule_kind": "LICENSE_EXPIRED_BAN",
                "priority": 90,
                "effective_from": "2026-12-10",
                "effective_to": None,
                "version_tag": "v2",
                "reason": "v2",
            },
        ]
        with self.assertRaises(ValueError) as ctx:
            self.enforcer.publish_ban_snapshot(overlapping, reject_on_overlap=True)
        self.assertIn("VERSION_WINDOW_OVERLAP_DETECTED", str(ctx.exception))

    def test_sterile_expiry_buffer_blocks_near_expiry_item(self) -> None:
        empty_snap = self.enforcer.publish_ban_snapshot([])
        dec = self.enforcer.evaluate_item(
            empty_snap,
            sku_code="001211",
            license_no="000419",
            surgery_date="2026-12-03",
            sterile_expiry="2026-12-10",
        )
        self.assertTrue(dec.blocked)
        self.assertEqual(dec.winning_rule_id, "AUTO-EXP-001211")

    def test_allow_with_warn_does_not_block_dispatch(self) -> None:
        snap = self.enforcer.publish_ban_snapshot(self.sample_rules)
        dec = self.enforcer.evaluate_item(
            snap,
            sku_code="008412",
            license_no="000931",
            surgery_date="2026-12-03",
            sterile_expiry="2027-08-31",
        )
        self.assertFalse(dec.blocked)
        self.assertEqual(dec.action, BanAction.ALLOW_WITH_WARN)
        self.assertEqual(dec.winning_rule_id, "WARN-TEMP-004")


if __name__ == "__main__":
    unittest.main()
