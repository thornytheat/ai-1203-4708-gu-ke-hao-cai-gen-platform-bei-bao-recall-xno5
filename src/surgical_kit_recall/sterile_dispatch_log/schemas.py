"""M7 无菌配包出库台账与凭证审计的数据契约定义。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SterileDispatchEntry:
    """绑定停售黑名单版本哈希与融合配置摘要的单次无菌配包台账记录。"""

    dispatch_id: str
    order_id: str
    hospital_code: str
    surgery_date: str
    ban_snapshot_hash: str
    ban_policy_version: str
    fusion_config_digest: str
    ood_rejected: bool
    approved_count: int
    blocked_count: int
    receipt_path: str
    receipt_sha256: str
    payload: dict[str, Any]
    dispatched_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dispatch_id": self.dispatch_id,
            "order_id": self.order_id,
            "hospital_code": self.hospital_code,
            "surgery_date": self.surgery_date,
            "ban_snapshot_hash": self.ban_snapshot_hash,
            "ban_policy_version": self.ban_policy_version,
            "fusion_config_digest": self.fusion_config_digest,
            "ood_rejected": self.ood_rejected,
            "approved_count": self.approved_count,
            "blocked_count": self.blocked_count,
            "receipt_path": self.receipt_path,
            "receipt_sha256": self.receipt_sha256,
            "dispatched_utc": self.dispatched_utc,
        }


@dataclass(frozen=True)
class DispatchReceiptVerification:
    """核验磁盘原子 JSON 凭证与数据库记录摘要一致性的诊断结果。"""

    dispatch_id: str
    receipt_path: str
    valid: bool
    file_present: bool
    json_readable: bool
    sha256_matched: bool
    ban_hash_matched: bool
    diagnostic: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dispatch_id": self.dispatch_id,
            "receipt_path": self.receipt_path,
            "valid": self.valid,
            "file_present": self.file_present,
            "json_readable": self.json_readable,
            "sha256_matched": self.sha256_matched,
            "ban_hash_matched": self.ban_hash_matched,
            "diagnostic": self.diagnostic,
        }


@dataclass(frozen=True)
class DispatchLedgerAudit:
    """配送中心无菌配包台账审计汇总。"""

    total_dispatches: int
    ready_dispatches: int
    ood_rejected_dispatches: int
    total_blocked_skus: int
    distinct_ban_snapshots: int
    intact_receipts: int
    broken_receipts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_dispatches": self.total_dispatches,
            "ready_dispatches": self.ready_dispatches,
            "ood_rejected_dispatches": self.ood_rejected_dispatches,
            "total_blocked_skus": self.total_blocked_skus,
            "distinct_ban_snapshots": self.distinct_ban_snapshots,
            "intact_receipts": self.intact_receipts,
            "broken_receipts": self.broken_receipts,
        }
