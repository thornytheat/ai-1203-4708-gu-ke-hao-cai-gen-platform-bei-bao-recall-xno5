"""M8 术后耗用回传与闭环历史召回的数据契约定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 未展示过的耗材进入召回时使用的合成展示位次（不产生推荐命中，仅参与共现学习）
NON_DISPLAYED_SYNTHETIC_RANK = 12

SOURCE_ORIGINAL_PACK = "ORIGINAL_PACK"
SOURCE_ADD_ON_REQUISITION = "ADD_ON_REQUISITION"

EVENT_REPORT = "REPORT"
EVENT_CORRECTION = "CORRECTION"
EVENT_VOUCHER_ALIGNMENT = "VOUCHER_ALIGNMENT"

STATUS_ADMITTED = "ADMITTED"
STATUS_HELD = "HELD"
STATUS_VOIDED = "VOIDED"


@dataclass(frozen=True)
class ConsumptionEvent:
    """一次术后耗用回传/更正/凭证对齐事件。

    - ``event_id``：客户端提供的幂等键，重复投递只回放首次裁决结果。
    - ``expected_revision``：乐观并发号，传入时必须与服务端当前修订一致。
    - ``voucher_aligned``：原发包/加领件凭证是否已与发包凭证对齐。
    """

    order_id: str
    sku_code: str
    event_type: str = EVENT_REPORT
    source_type: str = SOURCE_ORIGINAL_PACK
    quantity: int = 1
    used: bool = True
    voucher_aligned: bool = False
    expected_revision: int | None = None
    event_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "order_id": self.order_id,
            "sku_code": self.sku_code,
            "event_type": self.event_type,
            "source_type": self.source_type,
            "quantity": self.quantity,
            "used": self.used,
            "voucher_aligned": self.voucher_aligned,
            "expected_revision": self.expected_revision,
        }


@dataclass(frozen=True)
class ConsumptionEventResult:
    """耗用事件的服务端裁决结果。"""

    event_id: str
    order_id: str
    sku_code: str
    event_type: str
    decision: str
    decision_reason: str
    new_revision: int
    is_recommendation_hit: bool
    was_displayed: bool
    history_version_after: int
    idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "order_id": self.order_id,
            "sku_code": self.sku_code,
            "event_type": self.event_type,
            "decision": self.decision,
            "decision_reason": self.decision_reason,
            "new_revision": self.new_revision,
            "is_recommendation_hit": self.is_recommendation_hit,
            "was_displayed": self.was_displayed,
            "history_version_after": self.history_version_after,
            "idempotent_replay": self.idempotent_replay,
        }


@dataclass(frozen=True)
class RecommendationSnapshot:
    """排台备包入口固化的当次推荐顺位（融合后实际展示给配包中心的清单）。"""

    order_id: str
    batch_id: str
    hospital_code: str
    surgery_date: str
    anatomy: str
    approach: str
    requested_sku: str
    history_version_no: int
    ban_snapshot_hash: str
    fusion_config_digest: str
    displayed_skus: tuple[str, ...]
    display_ranks: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "batch_id": self.batch_id,
            "hospital_code": self.hospital_code,
            "surgery_date": self.surgery_date,
            "anatomy": self.anatomy,
            "approach": self.approach,
            "requested_sku": self.requested_sku,
            "history_version_no": self.history_version_no,
            "ban_snapshot_hash": self.ban_snapshot_hash,
            "fusion_config_digest": self.fusion_config_digest,
            "displayed_skus": list(self.displayed_skus),
            "display_ranks": dict(self.display_ranks),
        }


@dataclass(frozen=True)
class ConsumptionLine:
    """某申请单某耗材的最新耗用态。"""

    order_id: str
    sku_code: str
    revision: int
    source_type: str
    quantity: int
    used: bool
    voucher_aligned: bool
    display_rank: int | None
    was_displayed: bool
    recall_status: str
    is_recommendation_hit: bool
    hold_reason: str
    admitted_version: int | None
    last_event_id: str
    updated_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "sku_code": self.sku_code,
            "revision": self.revision,
            "source_type": self.source_type,
            "quantity": self.quantity,
            "used": self.used,
            "voucher_aligned": self.voucher_aligned,
            "display_rank": self.display_rank,
            "was_displayed": self.was_displayed,
            "recall_status": self.recall_status,
            "is_recommendation_hit": self.is_recommendation_hit,
            "hold_reason": self.hold_reason,
            "admitted_version": self.admitted_version,
            "last_event_id": self.last_event_id,
            "updated_utc": self.updated_utc,
        }


@dataclass(frozen=True)
class HistoryVersionInfo:
    """不可变历史版本元数据与全量案例快照。"""

    version_no: int
    parent_version_no: int
    trigger_event_id: str | None
    case_count: int
    version_hash: str
    cases: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    created_utc: str = ""

    def to_dict(self, include_cases: bool = False) -> dict[str, Any]:
        body: dict[str, Any] = {
            "version_no": self.version_no,
            "parent_version_no": self.parent_version_no,
            "trigger_event_id": self.trigger_event_id,
            "case_count": self.case_count,
            "version_hash": self.version_hash,
            "created_utc": self.created_utc,
        }
        if include_cases:
            body["cases"] = [dict(item) for item in self.cases]
        return body


@dataclass(frozen=True)
class RecallBatchPin:
    """排台批次对历史版本的钉选记录。"""

    batch_id: str
    pinned_version_no: int
    pinned_version_hash: str
    order_ids: tuple[str, ...]
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "pinned_version_no": self.pinned_version_no,
            "pinned_version_hash": self.pinned_version_hash,
            "order_ids": list(self.order_ids),
            "created_utc": self.created_utc,
        }


@dataclass(frozen=True)
class FeedbackMetrics:
    """闭环反馈的命中与裁决汇总指标。"""

    total_events: int
    admitted_lines: int
    held_lines: int
    voided_lines: int
    recommendation_hits: int
    admitted_displayed_lines: int
    admitted_non_displayed_lines: int
    confirmed_orders: int
    current_version_no: int

    def to_dict(self) -> dict[str, Any]:
        hit_rate = (
            self.recommendation_hits / self.admitted_displayed_lines
            if self.admitted_displayed_lines > 0
            else 0.0
        )
        return {
            "total_events": self.total_events,
            "admitted_lines": self.admitted_lines,
            "held_lines": self.held_lines,
            "voided_lines": self.voided_lines,
            "recommendation_hits": self.recommendation_hits,
            "admitted_displayed_lines": self.admitted_displayed_lines,
            "admitted_non_displayed_lines": self.admitted_non_displayed_lines,
            "recommendation_hit_rate": round(hit_rate, 6),
            "confirmed_orders": self.confirmed_orders,
            "current_version_no": self.current_version_no,
        }


class FeedbackError(ValueError):
    """M8 领域错误基类，错误码以 ``ERROR_CODE:detail`` 形式呈现。"""


class DuplicateReplay(FeedbackError):
    """幂等重放（携带首次裁决结果，非异常路径使用）。"""


class OrderConsumptionConfirmedError(FeedbackError):
    """单据耗用已确认，迟到的旧耗用上报不得覆盖。"""


class StaleRevisionConflict(FeedbackError):
    """乐观并发号与服务端当前修订不一致。"""


class RecommendationSnapshotMissingError(FeedbackError):
    """回传的申请单缺少排台备包入口固化的推荐快照。"""


class UnknownConsumptionLineError(FeedbackError):
    """更正/对齐事件引用了尚不存在的耗用行。"""
