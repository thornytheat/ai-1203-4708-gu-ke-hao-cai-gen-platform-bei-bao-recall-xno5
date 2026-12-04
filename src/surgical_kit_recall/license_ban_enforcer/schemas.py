"""M5 器械注册证停售规则、优先级裁决与版本重叠检测的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class BanAction(str, Enum):
    """注册证与批次合规校验动作枚举。"""

    BLOCK = "BLOCK"
    ALLOW_WITH_WARN = "ALLOW_WITH_WARN"
    ALLOW = "ALLOW"


@dataclass(frozen=True)
class LicenseBanRule:
    """单条器械注册证/SKU 禁配或放行规则，生效区间采用左闭右开 [effective_from, effective_to)。"""

    rule_id: str
    license_no: str
    sku_code: str
    action: BanAction
    rule_kind: str
    priority: int
    effective_from: str
    effective_to: str | None
    version_tag: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "license_no": self.license_no,
            "sku_code": self.sku_code,
            "action": self.action.value,
            "rule_kind": self.rule_kind,
            "priority": self.priority,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "version_tag": self.version_tag,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class VersionOverlapConflict:
    """同一注册证与规则类型下，两版本生效时间窗存在重叠时的冲突标记。"""

    license_no: str
    sku_code: str
    rule_kind: str
    first_rule_id: str
    first_version: str
    first_window: str
    second_rule_id: str
    second_version: str
    second_window: str
    overlap_window: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "license_no": self.license_no,
            "sku_code": self.sku_code,
            "rule_kind": self.rule_kind,
            "first_rule_id": self.first_rule_id,
            "first_version": self.first_version,
            "first_window": self.first_window,
            "second_rule_id": self.second_rule_id,
            "second_version": self.second_version,
            "second_window": self.second_window,
            "overlap_window": self.overlap_window,
        }


@dataclass(frozen=True)
class RuleConflictDetail:
    """多条规则同时命中同一器械时的冲突裁决明细。"""

    sku_code: str
    license_no: str
    winning_rule_id: str
    winning_priority: int
    matched_rule_ids: tuple[str, ...]
    overridden_rule_ids: tuple[str, ...]
    resolution_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.sku_code,
            "license_no": self.license_no,
            "winning_rule_id": self.winning_rule_id,
            "winning_priority": self.winning_priority,
            "matched_rule_ids": list(self.matched_rule_ids),
            "overridden_rule_ids": list(self.overridden_rule_ids),
            "resolution_note": self.resolution_note,
        }


@dataclass(frozen=True)
class BanDecision:
    """对单个器械 SKU 在指定手术日期下的停售拦截裁决结论。"""

    sku_code: str
    license_no: str
    action: BanAction
    blocked: bool
    winning_rule_id: str | None
    winning_priority: int
    reason: str
    conflict: RuleConflictDetail | None
    ban_snapshot_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.sku_code,
            "license_no": self.license_no,
            "action": self.action.value,
            "blocked": self.blocked,
            "winning_rule_id": self.winning_rule_id,
            "winning_priority": self.winning_priority,
            "reason": self.reason,
            "conflict": self.conflict.to_dict() if self.conflict is not None else None,
            "ban_snapshot_hash": self.ban_snapshot_hash,
        }


@dataclass(frozen=True)
class LicenseBanSnapshot:
    """持久化在 SQLite 中的不可变停售规则快照，用于下游图谱与配包日志版本绑定。"""

    snapshot_id: int
    snapshot_hash: str
    policy_version: str
    rules: tuple[LicenseBanRule, ...]
    overlaps: tuple[VersionOverlapConflict, ...]
    created_utc: str

    def to_summary(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "snapshot_hash": self.snapshot_hash,
            "policy_version": self.policy_version,
            "rule_count": len(self.rules),
            "overlap_count": len(self.overlaps),
            "overlaps": [item.to_dict() for item in self.overlaps],
            "created_utc": self.created_utc,
        }
