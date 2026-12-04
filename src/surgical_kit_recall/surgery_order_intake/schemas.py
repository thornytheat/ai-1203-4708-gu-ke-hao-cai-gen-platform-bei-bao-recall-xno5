"""M1 手术排台跟台申请单数据模型（不可变 dataclass）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SurgicalOrder:
    """通过前导零编码保形与规则校验的标准跟台申请单。"""

    order_id: str
    surgery_date: str
    hospital_code: str
    anatomy: str
    approach: str
    requested_sku: str
    requested_license: str
    target_diameter_mm: float
    target_length_mm: float
    quantity: int
    clinical_note: str
    note_tokens: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "surgery_date": self.surgery_date,
            "hospital_code": self.hospital_code,
            "anatomy": self.anatomy,
            "approach": self.approach,
            "requested_sku": self.requested_sku,
            "requested_license": self.requested_license,
            "target_diameter_mm": self.target_diameter_mm,
            "target_length_mm": self.target_length_mm,
            "quantity": self.quantity,
            "clinical_note": self.clinical_note,
            "note_tokens": list(self.note_tokens),
        }


@dataclass(frozen=True)
class RejectedOrderRow:
    """入单阶段被隔离的异常申请单及结构化诊断码。"""

    row_index: int
    raw_order_id: str
    error_code: str
    detail: str
    raw_payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_index": self.row_index,
            "raw_order_id": self.raw_order_id,
            "error_code": self.error_code,
            "detail": self.detail,
            "raw_payload": self.raw_payload,
        }


@dataclass(frozen=True)
class OrderIntakeBatch:
    """整批手术跟台申请单的接单与脏单隔离汇总。"""

    accepted: tuple[SurgicalOrder, ...]
    rejected: tuple[RejectedOrderRow, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted_count": len(self.accepted),
            "rejected_count": len(self.rejected),
            "accepted": [order.to_dict() for order in self.accepted],
            "rejected": [bad.to_dict() for bad in self.rejected],
        }
