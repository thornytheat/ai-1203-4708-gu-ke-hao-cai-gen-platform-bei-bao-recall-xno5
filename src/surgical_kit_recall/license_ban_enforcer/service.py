"""M5 器械注册证停售黑名单强拦截服务：显式优先级裁决、生效窗重叠检测与快照持久化。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any, Iterable, Sequence

from surgical_kit_recall.license_ban_enforcer.schemas import (
    BanAction,
    BanDecision,
    LicenseBanRule,
    LicenseBanSnapshot,
    RuleConflictDetail,
    VersionOverlapConflict,
)
from surgical_kit_recall.vault_storage import SterileVault, canonical_sha256, utc_iso_now

OPEN_END_SENTINEL = date(9999, 12, 31)
ACTION_SEVERITY_ORDER: dict[BanAction, int] = {
    BanAction.BLOCK: 3,
    BanAction.ALLOW_WITH_WARN: 2,
    BanAction.ALLOW: 1,
}


def _parse_bound_date(raw: str | None, default_open: bool) -> date:
    if raw is None or not str(raw).strip():
        if default_open:
            return OPEN_END_SENTINEL
        raise ValueError("EFFECTIVE_FROM_DATE_REQUIRED")
    return date.fromisoformat(str(raw).strip())


def _format_half_open_window(start_str: str, end_str: str | None) -> str:
    right = end_str if end_str else "+inf"
    return f"[{start_str}, {right})"


def detect_version_overlaps(rules: Sequence[LicenseBanRule]) -> tuple[VersionOverlapConflict, ...]:
    """按左闭右开生效窗 [effective_from, effective_to) 检测同对象同类型规则的版本时间重叠。"""
    grouped: dict[tuple[str, str, str], list[LicenseBanRule]] = {}
    for rule in rules:
        group_key = (rule.license_no, rule.sku_code, rule.rule_kind)
        grouped.setdefault(group_key, []).append(rule)

    conflicts: list[VersionOverlapConflict] = []
    for (lic_no, sku_code, kind), bucket in sorted(grouped.items()):
        ordered = sorted(
            bucket,
            key=lambda item: (
                _parse_bound_date(item.effective_from, False),
                _parse_bound_date(item.effective_to, True),
                item.rule_id,
            ),
        )
        for left_idx in range(len(ordered)):
            first = ordered[left_idx]
            first_start = _parse_bound_date(first.effective_from, False)
            first_end = _parse_bound_date(first.effective_to, True)
            for right_idx in range(left_idx + 1, len(ordered)):
                second = ordered[right_idx]
                second_start = _parse_bound_date(second.effective_from, False)
                second_end = _parse_bound_date(second.effective_to, True)
                # 半开区间 [a, b) 与 [c, d) 仅在 max(a, c) < min(b, d) 时发生真实重叠
                overlap_start = max(first_start, second_start)
                overlap_end = min(first_end, second_end)
                if overlap_start < overlap_end:
                    end_label = "+inf" if overlap_end == OPEN_END_SENTINEL else overlap_end.isoformat()
                    conflicts.append(
                        VersionOverlapConflict(
                            license_no=lic_no,
                            sku_code=sku_code,
                            rule_kind=kind,
                            first_rule_id=first.rule_id,
                            first_version=first.version_tag,
                            first_window=_format_half_open_window(first.effective_from, first.effective_to),
                            second_rule_id=second.rule_id,
                            second_version=second.version_tag,
                            second_window=_format_half_open_window(second.effective_from, second.effective_to),
                            overlap_window=f"[{overlap_start.isoformat()}, {end_label})",
                        )
                    )
    return tuple(conflicts)


class LicenseBanEnforcer:
    """管理器械注册证停售黑名单快照持久化、顺序无关优先级裁决与无菌效期核验。"""

    def __init__(
        self,
        vault: SterileVault,
        policy_cfg: dict[str, Any] | None = None,
    ) -> None:
        self.vault = vault
        cfg = dict(policy_cfg or {})
        self.policy_version = str(cfg.get("policy_version", "ortho-ban-2026r2"))
        self.default_shelf_buffer_days = int(cfg.get("default_shelf_buffer_days", 14))
        self.priority_tiers: dict[str, int] = {
            str(k): int(v) for k, v in cfg.get("priority_tiers", {}).items()
        }
        self.strict_overlap_reject = bool(cfg.get("strict_overlap_reject", False))

    def parse_rule(self, raw: dict[str, Any]) -> LicenseBanRule:
        """解析并规范化单条停售规则，严格保留前导零注册证号与 SKU 编码。"""
        rule_id = str(raw["rule_id"]).strip()
        license_no = str(raw["license_no"]).strip()
        sku_code = str(raw.get("sku_code") or "*").strip()
        action = BanAction(str(raw["action"]).strip().upper())
        rule_kind = str(raw.get("rule_kind") or "CUSTOM_RULE").strip().upper()
        explicit_priority = raw.get("priority")
        priority = (
            int(explicit_priority)
            if explicit_priority is not None
            else int(self.priority_tiers.get(rule_kind, 40))
        )
        eff_from = _parse_bound_date(str(raw["effective_from"]), False)
        eff_to_raw = raw.get("effective_to")
        eff_to_str: str | None = None
        if eff_to_raw is not None and str(eff_to_raw).strip():
            eff_to = _parse_bound_date(str(eff_to_raw), False)
            if eff_to <= eff_from:
                raise ValueError(f"INVALID_RULE_WINDOW:{rule_id}")
            eff_to_str = eff_to.isoformat()

        return LicenseBanRule(
            rule_id=rule_id,
            license_no=license_no,
            sku_code=sku_code,
            action=action,
            rule_kind=rule_kind,
            priority=priority,
            effective_from=eff_from.isoformat(),
            effective_to=eff_to_str,
            version_tag=str(raw.get("version_tag") or "rev-default").strip(),
            reason=str(raw.get("reason") or "").strip(),
        )

    def publish_ban_snapshot(
        self,
        raw_rules: Iterable[dict[str, Any] | LicenseBanRule],
        policy_version: str | None = None,
        reject_on_overlap: bool | None = None,
    ) -> LicenseBanSnapshot:
        """持久化停售规则集并生成顺序无关快照哈希；自动检测并记录生效区间重叠冲突。"""
        parsed: list[LicenseBanRule] = [
            item if isinstance(item, LicenseBanRule) else self.parse_rule(item)
            for item in raw_rules
        ]
        # 按规范化排序使快照哈希完全不受输入规则顺序影响
        canonical_rules = tuple(
            sorted(
                parsed,
                key=lambda item: (
                    -item.priority,
                    -ACTION_SEVERITY_ORDER[item.action],
                    item.rule_id,
                    item.version_tag,
                ),
            )
        )
        overlaps = detect_version_overlaps(canonical_rules)
        enforce_reject = self.strict_overlap_reject if reject_on_overlap is None else bool(reject_on_overlap)
        if enforce_reject and overlaps:
            raise ValueError(f"VERSION_WINDOW_OVERLAP_DETECTED:{len(overlaps)}")

        version_label = policy_version or self.policy_version
        rules_dicts = [rule.to_dict() for rule in canonical_rules]
        overlaps_dicts = [conflict.to_dict() for conflict in overlaps]
        snap_hash = canonical_sha256(
            {"policy_version": version_label, "rules": rules_dicts}
        )[:20]
        created = utc_iso_now()

        existing = self.vault.fetch_one(
            "SELECT * FROM ban_rule_snapshots WHERE snapshot_hash = ?",
            (snap_hash,),
        )
        if existing is not None:
            return self._row_to_snapshot(existing)

        with self.vault.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO ban_rule_snapshots
                (snapshot_hash, policy_version, rule_count, overlap_count,
                 rules_json, overlaps_json, created_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snap_hash,
                    version_label,
                    len(canonical_rules),
                    len(overlaps),
                    json.dumps(rules_dicts, ensure_ascii=False),
                    json.dumps(overlaps_dicts, ensure_ascii=False),
                    created,
                ),
            )
            snap_id = int(cursor.lastrowid)

        return LicenseBanSnapshot(
            snapshot_id=snap_id,
            snapshot_hash=snap_hash,
            policy_version=version_label,
            rules=canonical_rules,
            overlaps=overlaps,
            created_utc=created,
        )

    def _row_to_snapshot(self, row: dict[str, Any]) -> LicenseBanSnapshot:
        raw_rules = json.loads(str(row["rules_json"]))
        raw_overlaps = json.loads(str(row["overlaps_json"]))
        rules = tuple(self.parse_rule(item) for item in raw_rules)
        overlaps = tuple(
            VersionOverlapConflict(
                license_no=str(item["license_no"]),
                sku_code=str(item["sku_code"]),
                rule_kind=str(item["rule_kind"]),
                first_rule_id=str(item["first_rule_id"]),
                first_version=str(item["first_version"]),
                first_window=str(item["first_window"]),
                second_rule_id=str(item["second_rule_id"]),
                second_version=str(item["second_version"]),
                second_window=str(item["second_window"]),
                overlap_window=str(item["overlap_window"]),
            )
            for item in raw_overlaps
        )
        return LicenseBanSnapshot(
            snapshot_id=int(row["snapshot_id"]),
            snapshot_hash=str(row["snapshot_hash"]),
            policy_version=str(row["policy_version"]),
            rules=rules,
            overlaps=overlaps,
            created_utc=str(row["created_utc"]),
        )

    def latest_snapshot(self) -> LicenseBanSnapshot | None:
        """读取最新持久化的注册证停售快照。"""
        row = self.vault.fetch_one(
            "SELECT * FROM ban_rule_snapshots ORDER BY snapshot_id DESC LIMIT 1"
        )
        return self._row_to_snapshot(row) if row is not None else None

    def evaluate_item(
        self,
        snapshot: LicenseBanSnapshot,
        sku_code: str,
        license_no: str,
        surgery_date: str,
        sterile_expiry: str | None = None,
    ) -> BanDecision:
        """在给定手术日期下对器械执行顺序无关的显式优先级裁决，并同步校验无菌效期缓冲窗。"""
        eval_date = date.fromisoformat(surgery_date)
        matched: list[LicenseBanRule] = []

        for rule in snapshot.rules:
            if rule.license_no != "*" and rule.license_no != license_no:
                continue
            if rule.sku_code != "*" and rule.sku_code != sku_code:
                continue
            start_dt = _parse_bound_date(rule.effective_from, False)
            end_dt = _parse_bound_date(rule.effective_to, True)
            if start_dt <= eval_date < end_dt:
                matched.append(rule)

        # 合成无菌包装效期硬性校验规则（若到期日早于手术日+缓冲期）
        if sterile_expiry:
            exp_dt = date.fromisoformat(sterile_expiry)
            min_safe_exp = eval_date + timedelta(days=self.default_shelf_buffer_days)
            if exp_dt <= min_safe_exp:
                matched.append(
                    LicenseBanRule(
                        rule_id=f"AUTO-EXP-{sku_code}",
                        license_no=license_no,
                        sku_code=sku_code,
                        action=BanAction.BLOCK,
                        rule_kind="STERILE_EXPIRY_GUARD",
                        priority=int(self.priority_tiers.get("LICENSE_EXPIRED_BAN", 90)),
                        effective_from=surgery_date,
                        effective_to=None,
                        version_tag="auto-expiry-guard",
                        reason=f"无菌效期 {sterile_expiry} 不满足手术日 {surgery_date} 起 {self.default_shelf_buffer_days} 天安全缓冲",
                    )
                )

        if not matched:
            return BanDecision(
                sku_code=sku_code,
                license_no=license_no,
                action=BanAction.ALLOW,
                blocked=False,
                winning_rule_id=None,
                winning_priority=0,
                reason="未命中停售或效期禁配规则，允许配发",
                conflict=None,
                ban_snapshot_hash=snapshot.snapshot_hash,
            )

        # 确定性裁决键：优先级降序 -> 动作严厉度降序（BLOCK 胜过 WARN/ALLOW）-> 规则 ID 升序
        ranked = sorted(
            matched,
            key=lambda rule: (-rule.priority, -ACTION_SEVERITY_ORDER[rule.action], rule.rule_id),
        )
        winner = ranked[0]
        conflict_detail: RuleConflictDetail | None = None
        if len(ranked) > 1:
            conflict_detail = RuleConflictDetail(
                sku_code=sku_code,
                license_no=license_no,
                winning_rule_id=winner.rule_id,
                winning_priority=winner.priority,
                matched_rule_ids=tuple(rule.rule_id for rule in ranked),
                overridden_rule_ids=tuple(rule.rule_id for rule in ranked[1:]),
                resolution_note=(
                    f"共命中 {len(ranked)} 条规则，由最高优先级 {winner.rule_id}"
                    f"(priority={winner.priority}, action={winner.action.value}) 裁决生效"
                ),
            )

        return BanDecision(
            sku_code=sku_code,
            license_no=license_no,
            action=winner.action,
            blocked=winner.action == BanAction.BLOCK,
            winning_rule_id=winner.rule_id,
            winning_priority=winner.priority,
            reason=winner.reason,
            conflict=conflict_detail,
            ban_snapshot_hash=snapshot.snapshot_hash,
        )

    def blocked_sku_set(
        self,
        snapshot: LicenseBanSnapshot,
        catalog_items: Sequence[dict[str, Any]],
        surgery_date: str,
    ) -> frozenset[str]:
        """在指定手术日快速计算当前停售快照下被禁止配发的全部 SKU 集合。"""
        blocked: set[str] = set()
        for item in catalog_items:
            decision = self.evaluate_item(
                snapshot=snapshot,
                sku_code=str(item["sku_code"]),
                license_no=str(item["license_no"]),
                surgery_date=surgery_date,
                sterile_expiry=item.get("sterile_expiry"),
            )
            if decision.blocked:
                blocked.add(str(item["sku_code"]))
        return frozenset(blocked)
