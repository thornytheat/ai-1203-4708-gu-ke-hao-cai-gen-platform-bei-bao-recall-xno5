"""M2 植入物规格参数召回的数据契约模型。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ImplantCatalogItem:
    """标准化骨科植入物与器械托盘目录条目。"""

    sku_code: str
    license_no: str
    lot_code: str
    name: str
    anatomy: str
    approach: str
    diameter_mm: float
    length_mm: float
    material: str
    tray_group: str
    compat_skus: tuple[str, ...]
    sterile_expiry: str
    tags: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.sku_code,
            "license_no": self.license_no,
            "lot_code": self.lot_code,
            "name": self.name,
            "anatomy": self.anatomy,
            "approach": self.approach,
            "diameter_mm": self.diameter_mm,
            "length_mm": self.length_mm,
            "material": self.material,
            "tray_group": self.tray_group,
            "compat_skus": list(self.compat_skus),
            "sterile_expiry": self.sterile_expiry,
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class SpecRecallCandidate:
    """规格词项与尺寸参数召回的单个候选器械。"""

    sku_code: str
    license_no: str
    name: str
    anatomy: str
    approach: str
    raw_spec_score: float
    lexical_component: float
    dimension_component: float
    matched_tags: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.sku_code,
            "license_no": self.license_no,
            "name": self.name,
            "anatomy": self.anatomy,
            "approach": self.approach,
            "raw_spec_score": round(self.raw_spec_score, 6),
            "lexical_component": round(self.lexical_component, 6),
            "dimension_component": round(self.dimension_component, 6),
            "matched_tags": list(self.matched_tags),
        }


@dataclass(frozen=True)
class SpecRecallResponse:
    """单条手术申请单的规格召回结果，显式区分正常命中与空召回状态。"""

    order_id: str
    status: str
    empty_reason: str
    candidates: tuple[SpecRecallCandidate, ...]
    scanned_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "status": self.status,
            "empty_reason": self.empty_reason,
            "hit_count": len(self.candidates),
            "scanned_count": self.scanned_count,
            "candidates": [cand.to_dict() for cand in self.candidates],
        }


@dataclass(frozen=True)
class RecallEvaluationSummary:
    """规格召回批评估报告，显式记录空正样本数与无命中数避免除零崩溃。"""

    status: str
    cutoff_k: int
    total_orders: int
    evaluated_orders: int
    empty_positive_orders: int
    empty_hit_orders: int
    macro_recall_at_k: float
    macro_pr_auc: float
    micro_f1: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "cutoff_k": self.cutoff_k,
            "total_orders": self.total_orders,
            "evaluated_orders": self.evaluated_orders,
            "empty_positive_orders": self.empty_positive_orders,
            "empty_hit_orders": self.empty_hit_orders,
            "macro_recall_at_k": round(self.macro_recall_at_k, 6),
            "macro_pr_auc": round(self.macro_pr_auc, 6),
            "micro_f1": round(self.micro_f1, 6),
        }
