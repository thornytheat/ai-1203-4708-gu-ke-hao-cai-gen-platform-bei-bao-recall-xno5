"""M7 无菌配包台账持久化与原子 JSON 导出单元测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from surgical_kit_recall.kit_rank_fuser import (
    BlockedKitCandidate,
    FusedKitPlan,
    KitRecommendationItem,
)
from surgical_kit_recall.license_ban_enforcer import LicenseBanEnforcer
from surgical_kit_recall.sterile_dispatch_log import SterileDispatchLogService
from surgical_kit_recall.vault_storage import SterileVault


def _mock_plan(ban_hash: str, order_id: str = "004201", ood: bool = False) -> FusedKitPlan:
    item = KitRecommendationItem(
        rank=1,
        sku_code="008412",
        license_no="000931",
        name="股骨远端解剖锁定接骨板 9孔 钛合金",
        tray_group="TRAY-FEMUR-LCP",
        fused_score=0.92,
        calibrated_confidence=0.81,
        source_channels=("spec", "compat", "history"),
        channel_ranks={"spec": 1, "compat": 1, "history": 1},
        warning_note="",
    )
    blocked = BlockedKitCandidate(
        sku_code="008490",
        license_no="000990",
        source_channels=("spec",),
        winning_rule_id="BAN-NMPA-001",
        winning_priority=100,
        reason="国家局停售",
        conflict_summary="最高优先级胜出",
    )
    return FusedKitPlan(
        order_id=order_id,
        hospital_code="00105",
        surgery_date="2026-12-03",
        status="OOD_REJECTED" if ood else "READY_FOR_PACKING",
        ban_snapshot_hash=ban_hash,
        ban_policy_version="ortho-ban-2026r2",
        fusion_config_digest="fuse_cfg_001",
        ood_rejected=ood,
        ood_reason="OOD_UNKNOWN_ANATOMY:cranial_orbit" if ood else "",
        ood_energy=0.0 if ood else -2.1,
        approved_items=() if ood else (item,),
        blocked_items=() if ood else (blocked,),
    )


class TestSterileDispatchLog(unittest.TestCase):
    """验证 SQLite WAL 台账持久化、停售版本强绑定、原子 JSON 落盘与篡改检测。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = SterileVault(Path(self._tmp.name) / "dispatch_log.sqlite3")
        self.export_dir = Path(self._tmp.name) / "receipts"
        self.enforcer = LicenseBanEnforcer(self.vault)
        self.snapshot = self.enforcer.publish_ban_snapshot([])
        self.log_svc = SterileDispatchLogService(self.vault, self.export_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_record_dispatch_persists_wal_and_atomic_json_receipt(self) -> None:
        self.assertEqual(self.vault.journal_mode(), "wal")
        plan = _mock_plan(self.snapshot.snapshot_hash)
        entry = self.log_svc.record_dispatch(plan, self.snapshot, packer_name="packer_zhao")
        self.assertTrue(Path(entry.receipt_path).is_file())
        self.assertEqual(len(list(self.export_dir.glob("*.tmp"))), 0)
        check = self.log_svc.verify_receipt(entry.dispatch_id)
        self.assertTrue(check.valid)
        self.assertTrue(check.sha256_matched)
        self.assertTrue(check.ban_hash_matched)

    def test_ban_snapshot_hash_mismatch_rejected(self) -> None:
        bad_plan = _mock_plan("wrong_snapshot_hash")
        with self.assertRaises(ValueError) as ctx:
            self.log_svc.record_dispatch(bad_plan, self.snapshot)
        self.assertIn("BAN_SNAPSHOT_HASH_MISMATCH", str(ctx.exception))

    def test_verify_receipt_detects_json_tampering(self) -> None:
        entry = self.log_svc.record_dispatch(_mock_plan(self.snapshot.snapshot_hash), self.snapshot)
        path = Path(entry.receipt_path)
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["payload"]["packer_name"] = "tampered_user"
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

        check = self.log_svc.verify_receipt(entry.dispatch_id)
        self.assertFalse(check.valid)
        self.assertFalse(check.sha256_matched)

    def test_verify_receipt_handles_missing_file_and_unknown_dispatch(self) -> None:
        unknown = self.log_svc.verify_receipt("DSP-UNKNOWN")
        self.assertFalse(unknown.valid)
        self.assertEqual(unknown.diagnostic, "DISPATCH_NOT_FOUND")

        entry = self.log_svc.record_dispatch(_mock_plan(self.snapshot.snapshot_hash), self.snapshot)
        Path(entry.receipt_path).unlink()
        missing = self.log_svc.verify_receipt(entry.dispatch_id)
        self.assertFalse(missing.valid)
        self.assertEqual(missing.diagnostic, "RECEIPT_FILE_MISSING")

    def test_list_dispatches_filters_by_order_and_ban_hash(self) -> None:
        self.log_svc.record_dispatch(_mock_plan(self.snapshot.snapshot_hash, order_id="004201"), self.snapshot)
        self.log_svc.record_dispatch(_mock_plan(self.snapshot.snapshot_hash, order_id="004202"), self.snapshot)
        filtered_order = self.log_svc.list_dispatches(order_id="004201")
        self.assertEqual(len(filtered_order), 1)
        self.assertEqual(filtered_order[0].order_id, "004201")
        filtered_hash = self.log_svc.list_dispatches(ban_snapshot_hash=self.snapshot.snapshot_hash)
        self.assertEqual(len(filtered_hash), 2)

    def test_audit_ledger_counts_ready_ood_blocked_and_intact_receipts(self) -> None:
        self.log_svc.record_dispatch(_mock_plan(self.snapshot.snapshot_hash, order_id="004201", ood=False), self.snapshot)
        self.log_svc.record_dispatch(_mock_plan(self.snapshot.snapshot_hash, order_id="004204", ood=True), self.snapshot)
        audit = self.log_svc.audit_ledger()
        self.assertEqual(audit.total_dispatches, 2)
        self.assertEqual(audit.ready_dispatches, 1)
        self.assertEqual(audit.ood_rejected_dispatches, 1)
        self.assertEqual(audit.total_blocked_skus, 1)
        self.assertEqual(audit.intact_receipts, 2)
        self.assertEqual(audit.broken_receipts, 0)


if __name__ == "__main__":
    unittest.main()
