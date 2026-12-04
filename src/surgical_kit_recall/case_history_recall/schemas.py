"""M4 历史骨科手术跟台共现召回的数据契约定义。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SurgicalCaseRecord:
    """历史手术真实跟台使用日志，包含历史展示位次用于 IPS 位置偏置纠偏。"""

    case_id: str
    anatomy: str
    approach: str
    requested_skus: tuple[str, ...]
    dispatched_skus: tuple[str, ...]
    display_ranks: dict[str, int]
    used_in_or: tuple[str, ...]


@dataclass(frozen=True)
class HistoryRecallCandidate:
    """经 IPS 位置纠偏后的历史共现候选器械。"""

    sku_code: str
    ips_cooccur_score: float
    raw_use_count: int
    avg_display_rank: float
    propensity_lift: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.sku_code,
            "ips_cooccur_score": round(self.ips_cooccur_score, 6),
            "raw_use_count": self.raw_use_count,
            "avg_display_rank": round(self.avg_display_rank, 4),
            "propensity_lift": round(self.propensity_lift, 6),
        }


@dataclass(frozen=True)
class HistoryRecallResponse:
    """单条申请单的历史共现召回输出。"""

    order_id: str
    status: str
    empty_reason: str
    active_feature_count: int
    candidates: tuple[HistoryRecallCandidate, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "status": self.status,
            "empty_reason": self.empty_reason,
            "active_feature_count": self.active_feature_count,
            "hit_count": len(self.candidates),
            "candidates": [item.to_dict() for item in self.candidates],
        }


@dataclass(frozen=True)
class HistoryRecallBatchResponse:
    """变长特征批召回结果，保证与单条独立调用完全零漂移。"""

    batch_size: int
    padded_feature_width: int
    empty_order_count: int
    responses: tuple[HistoryRecallResponse, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_size": self.batch_size,
            "padded_feature_width": self.padded_feature_width,
            "empty_order_count": self.empty_order_count,
            "responses": [resp.to_dict() for resp in self.responses],
        }
