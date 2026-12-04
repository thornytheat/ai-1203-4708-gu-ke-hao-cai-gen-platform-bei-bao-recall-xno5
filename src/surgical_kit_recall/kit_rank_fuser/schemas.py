"""M6 多路融合排序、置信度校准与 OOD 拒识的数据契约定义。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BlockedKitCandidate:
    """在融合阶段被注册证停售/效期禁配黑名单拦截的候选器械及裁决证据。"""

    sku_code: str
    license_no: str
    source_channels: tuple[str, ...]
    winning_rule_id: str | None
    winning_priority: int
    reason: str
    conflict_summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.sku_code,
            "license_no": self.license_no,
            "source_channels": list(self.source_channels),
            "winning_rule_id": self.winning_rule_id,
            "winning_priority": self.winning_priority,
            "reason": self.reason,
            "conflict_summary": self.conflict_summary,
        }


@dataclass(frozen=True)
class KitRecommendationItem:
    """通过停售核验并完成 RRF+分位数融合与温度校准的可配发备包明细。"""

    rank: int
    sku_code: str
    license_no: str
    name: str
    tray_group: str
    fused_score: float
    calibrated_confidence: float
    source_channels: tuple[str, ...]
    channel_ranks: dict[str, int]
    warning_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "sku_code": self.sku_code,
            "license_no": self.license_no,
            "name": self.name,
            "tray_group": self.tray_group,
            "fused_score": round(self.fused_score, 6),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "source_channels": list(self.source_channels),
            "channel_ranks": dict(self.channel_ranks),
            "warning_note": self.warning_note,
        }


@dataclass(frozen=True)
class FusedKitPlan:
    """单条手术跟台申请单的最终备包方案，包含停售拦截记录、快照哈希与 OOD 拒识结论。"""

    order_id: str
    hospital_code: str
    surgery_date: str
    status: str
    ban_snapshot_hash: str
    ban_policy_version: str
    fusion_config_digest: str
    ood_rejected: bool
    ood_reason: str
    ood_energy: float
    approved_items: tuple[KitRecommendationItem, ...]
    blocked_items: tuple[BlockedKitCandidate, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "hospital_code": self.hospital_code,
            "surgery_date": self.surgery_date,
            "status": self.status,
            "ban_snapshot_hash": self.ban_snapshot_hash,
            "ban_policy_version": self.ban_policy_version,
            "fusion_config_digest": self.fusion_config_digest,
            "ood_rejected": self.ood_rejected,
            "ood_reason": self.ood_reason,
            "ood_energy": round(self.ood_energy, 6),
            "approved_count": len(self.approved_items),
            "blocked_count": len(self.blocked_items),
            "approved_items": [item.to_dict() for item in self.approved_items],
            "blocked_items": [item.to_dict() for item in self.blocked_items],
        }


@dataclass(frozen=True)
class CalibrationReport:
    """温度缩放前后期望校准误差（ECE）与负对数似然（NLL）对比报告。"""

    fitted_temperature: float
    uncalibrated_ece: float
    calibrated_ece: float
    uncalibrated_nll: float
    calibrated_nll: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "fitted_temperature": round(self.fitted_temperature, 4),
            "uncalibrated_ece": round(self.uncalibrated_ece, 6),
            "calibrated_ece": round(self.calibrated_ece, 6),
            "uncalibrated_nll": round(self.uncalibrated_nll, 6),
            "calibrated_nll": round(self.calibrated_nll, 6),
            "sample_count": self.sample_count,
        }
