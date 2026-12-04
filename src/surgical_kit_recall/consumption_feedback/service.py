"""M8 耗用回传闭环服务：推荐顺位固化、凭证裁决、不可变历史版本与批次版本钉选。"""

from __future__ import annotations

import json
import uuid
from typing import Any, Mapping, Sequence

from surgical_kit_recall.case_history_recall import CaseHistoryRecallEngine
from surgical_kit_recall.consumption_feedback.schemas import (
    EVENT_CORRECTION,
    EVENT_REPORT,
    EVENT_VOUCHER_ALIGNMENT,
    FeedbackMetrics,
    HistoryVersionInfo,
    NON_DISPLAYED_SYNTHETIC_RANK,
    OrderConsumptionConfirmedError,
    RecommendationSnapshot,
    RecommendationSnapshotMissingError,
    RecallBatchPin,
    SOURCE_ADD_ON_REQUISITION,
    SOURCE_ORIGINAL_PACK,
    STATUS_ADMITTED,
    STATUS_HELD,
    STATUS_VOIDED,
    StaleRevisionConflict,
    UnknownConsumptionLineError,
    ConsumptionEvent,
    ConsumptionEventResult,
    ConsumptionLine,
)
from surgical_kit_recall.kit_rank_fuser import FusedKitPlan
from surgical_kit_recall.surgery_order_intake import SurgicalOrder
from surgical_kit_recall.vault_storage import (
    SterileVault,
    canonical_sha256,
    utc_iso_now,
)

_VALID_EVENT_TYPES = {EVENT_REPORT, EVENT_CORRECTION, EVENT_VOUCHER_ALIGNMENT}
_VALID_SOURCE_TYPES = {SOURCE_ORIGINAL_PACK, SOURCE_ADD_ON_REQUISITION}


def _normalize_baseline_case(raw: Mapping[str, Any]) -> dict[str, Any]:
    """将基线 JSONL / SurgicalCaseRecord 统一为 M4 引擎可消费的案例字典。"""
    ranks_raw = raw.get("display_ranks", {}) or {}
    return {
        "case_id": str(raw["case_id"]).strip(),
        "anatomy": str(raw["anatomy"]).strip().lower(),
        "approach": str(raw["approach"]).strip().lower(),
        "requested_skus": [str(sku).strip() for sku in raw.get("requested_skus", ())],
        "dispatched_skus": [str(sku).strip() for sku in raw.get("dispatched_skus", ())],
        "display_ranks": {str(k).strip(): int(v) for k, v in ranks_raw.items()},
        "used_in_or": [str(sku).strip() for sku in raw.get("used_in_or", ())],
    }


def adjudicate_recall_eligibility(
    source_type: str,
    voucher_aligned: bool,
    was_displayed: bool,
) -> tuple[str, str]:
    """裁定已签耗用能否进入历史召回。

    规则（配包中心凭证对齐口径）：

    - 凭证已对齐：直接准入；展示过的计推荐命中，未展示的准入但不计命中。
    - 凭证未对齐 + 加领件 + 当次推荐展示过：先进入召回（临时准入），计推荐命中。
    - 凭证未对齐 + 加领件 + 从未展示：挂起，等凭证补齐。
    - 凭证未对齐 + 原发包：挂起，等原发包凭证对齐。
    """
    if voucher_aligned:
        if was_displayed:
            return STATUS_ADMITTED, "VOUCHER_ALIGNED_DISPLAYED_HIT"
        return STATUS_ADMITTED, "VOUCHER_ALIGNED_NEVER_DISPLAYED"
    if source_type == SOURCE_ADD_ON_REQUISITION:
        if was_displayed:
            return STATUS_ADMITTED, "ADD_ON_DISPLAYED_PROVISIONAL"
        return STATUS_HELD, "ADD_ON_VOUCHER_PENDING_NEVER_DISPLAYED"
    return STATUS_HELD, "ORIGINAL_PACK_VOUCHER_PENDING"


class ConsumptionFeedbackService:
    """术后耗用回传与闭环历史召回的领域服务。

    历史以 append-only 全量快照版本存储：每一条准入/更正都生成新版本，
    旧版本内容永不就地修改；排台批次通过版本钉选保证批次内同版历史。
    """

    def __init__(
        self,
        vault: SterileVault,
        baseline_cases: Sequence[Mapping[str, Any]] | None = None,
        ips_gamma: float = 0.85,
    ) -> None:
        self.vault = vault
        self.ips_gamma = float(ips_gamma)
        self._baseline_cases: tuple[dict[str, Any], ...] = tuple(
            _normalize_baseline_case(item) for item in (baseline_cases or [])
        )
        self._engine_cache: dict[int, CaseHistoryRecallEngine] = {}
        with self.vault.transaction() as conn:
            self._ensure_seed_version(conn)

    # ------------------------------------------------------------------ 版本管理

    def _ensure_seed_version(self, conn: Any) -> None:
        row = conn.execute("SELECT MIN(version_no) AS v FROM history_versions").fetchone()
        if row is not None and row["v"] is not None:
            return
        cases = list(self._baseline_cases)
        now = utc_iso_now()
        conn.execute(
            """
            INSERT INTO history_versions
            (version_no, parent_version_no, trigger_event_id, cases_json,
             case_count, version_hash, created_utc)
            VALUES (0, -1, NULL, ?, ?, ?, ?)
            """,
            (
                json.dumps(cases, ensure_ascii=False),
                len(cases),
                canonical_sha256(cases),
                now,
            ),
        )

    def _row_to_version(self, row: dict[str, Any], include_cases: bool) -> HistoryVersionInfo:
        cases = tuple(json.loads(str(row["cases_json"]))) if include_cases else ()
        return HistoryVersionInfo(
            version_no=int(row["version_no"]),
            parent_version_no=int(row["parent_version_no"]),
            trigger_event_id=row["trigger_event_id"],
            case_count=int(row["case_count"]),
            version_hash=str(row["version_hash"]),
            cases=cases,
            created_utc=str(row["created_utc"]),
        )

    def latest_version(self) -> HistoryVersionInfo:
        """返回当前最新历史版本元数据（不含案例负载）。"""
        row = self.vault.fetch_one(
            "SELECT * FROM history_versions ORDER BY version_no DESC LIMIT 1"
        )
        if row is None:  # 兜底：正常构造路径下 version 0 必然存在
            with self.vault.transaction() as conn:
                self._ensure_seed_version(conn)
            row = self.vault.fetch_one(
                "SELECT * FROM history_versions ORDER BY version_no DESC LIMIT 1"
            )
        return self._row_to_version(row, include_cases=False)

    def get_version(self, version_no: int) -> HistoryVersionInfo:
        """读取指定不可变历史版本的完整案例快照。"""
        row = self.vault.fetch_one(
            "SELECT * FROM history_versions WHERE version_no = ?",
            (int(version_no),),
        )
        if row is None:
            raise ValueError(f"HISTORY_VERSION_NOT_FOUND:{version_no}")
        return self._row_to_version(row, include_cases=True)

    def list_versions(self) -> list[HistoryVersionInfo]:
        rows = self.vault.fetch_all(
            "SELECT * FROM history_versions ORDER BY version_no ASC"
        )
        return [self._row_to_version(row, include_cases=False) for row in rows]

    def build_recall_engine(self, version_no: int | None = None) -> CaseHistoryRecallEngine:
        """按指定版本（缺省为最新版）重建 M4 历史共现召回引擎。"""
        target = self.latest_version().version_no if version_no is None else int(version_no)
        cached = self._engine_cache.get(target)
        if cached is not None:
            return cached
        version = self.get_version(target)
        engine = CaseHistoryRecallEngine(version.cases, ips_gamma=self.ips_gamma)
        self._engine_cache[target] = engine
        return engine

    def _bump_history_version(self, conn: Any, trigger_event_id: str | None) -> int:
        """依据基线案例 + 全部已准入耗用行的最新修订，全量重建并落一个不可变新版本。"""
        current_row = conn.execute(
            "SELECT MAX(version_no) AS v FROM history_versions"
        ).fetchone()
        current_no = int(current_row["v"])

        line_rows = conn.execute(
            """
            SELECT cl.* FROM consumption_lines cl
            JOIN (
                SELECT order_id, sku_code, MAX(revision) AS max_rev
                FROM consumption_lines GROUP BY order_id, sku_code
            ) latest
              ON latest.order_id = cl.order_id
             AND latest.sku_code = cl.sku_code
             AND latest.max_rev = cl.revision
            WHERE cl.recall_status = ? AND cl.used = 1
            ORDER BY cl.order_id, cl.sku_code
            """,
            (STATUS_ADMITTED,),
        ).fetchall()

        feedback_cases: dict[str, dict[str, Any]] = {}
        for line in line_rows:
            order_id = str(line["order_id"])
            snap_row = conn.execute(
                "SELECT * FROM recommendation_snapshots WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if snap_row is None:
                # 防御性分支：准入路径已强制要求快照存在
                continue
            case = feedback_cases.setdefault(
                order_id,
                {
                    "case_id": f"FB-{order_id}",
                    "anatomy": str(snap_row["anatomy"]).lower(),
                    "approach": str(snap_row["approach"]).lower(),
                    "requested_skus": [str(snap_row["requested_sku"])],
                    "dispatched_skus": json.loads(str(snap_row["displayed_skus_json"])),
                    "display_ranks": dict(json.loads(str(snap_row["display_ranks_json"]))),
                    "used_in_or": [],
                },
            )
            sku = str(line["sku_code"])
            case["used_in_or"].append(sku)
            if not int(line["was_displayed"]):
                # 未展示耗材不产生推荐命中；合成位次仅用于引擎位置倾向计算
                case["display_ranks"].setdefault(sku, NON_DISPLAYED_SYNTHETIC_RANK)
                if sku not in case["dispatched_skus"]:
                    case["dispatched_skus"].append(sku)

        cases = list(self._baseline_cases) + list(feedback_cases.values())
        new_no = current_no + 1
        conn.execute(
            """
            INSERT INTO history_versions
            (version_no, parent_version_no, trigger_event_id, cases_json,
             case_count, version_hash, created_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_no,
                current_no,
                trigger_event_id,
                json.dumps(cases, ensure_ascii=False),
                len(cases),
                canonical_sha256(cases),
                utc_iso_now(),
            ),
        )
        self._engine_cache.pop(new_no, None)
        return new_no

    # ------------------------------------------------------------------ 批次钉选

    def pin_batch(
        self,
        batch_id: str,
        order_ids: Sequence[str] | None = None,
    ) -> RecallBatchPin:
        """钉选批次使用的历史版本；已钉选批次保持原版本，保证批次内同版历史。"""
        normalized = [str(item).strip() for item in (order_ids or []) if str(item).strip()]
        with self.vault.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM recall_batch_pins WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if existing is not None:
                return self._row_to_pin(existing)
            version = self.latest_version()
            now = utc_iso_now()
            conn.execute(
                """
                INSERT INTO recall_batch_pins
                (batch_id, pinned_version_no, pinned_version_hash, order_ids_json, created_utc)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    version.version_no,
                    version.version_hash,
                    json.dumps(normalized, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM recall_batch_pins WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            return self._row_to_pin(row)

    def get_batch_pin(self, batch_id: str) -> RecallBatchPin | None:
        row = self.vault.fetch_one(
            "SELECT * FROM recall_batch_pins WHERE batch_id = ?",
            (batch_id,),
        )
        return self._row_to_pin(row) if row is not None else None

    @staticmethod
    def _row_to_pin(row: dict[str, Any]) -> RecallBatchPin:
        return RecallBatchPin(
            batch_id=str(row["batch_id"]),
            pinned_version_no=int(row["pinned_version_no"]),
            pinned_version_hash=str(row["pinned_version_hash"]),
            order_ids=tuple(json.loads(str(row["order_ids_json"]))),
            created_utc=str(row["created_utc"]),
        )

    # ------------------------------------------------------------------ 推荐快照

    def record_recommendation_snapshot(
        self,
        order: SurgicalOrder,
        plan: FusedKitPlan,
        batch_id: str,
        pinned_version_no: int | None = None,
    ) -> RecommendationSnapshot:
        """在排台备包入口固化当次推荐顺位；同一申请单重复进入只回放原快照。"""
        with self.vault.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM recommendation_snapshots WHERE order_id = ?",
                (order.order_id,),
            ).fetchone()
            if existing is not None:
                return self._row_to_snapshot(existing)

            if pinned_version_no is None:
                pin_row = conn.execute(
                    "SELECT * FROM recall_batch_pins WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()
                if pin_row is None:
                    version_no = self.latest_version().version_no
                else:
                    version_no = int(pin_row["pinned_version_no"])
            else:
                version_no = int(pinned_version_no)

            displayed = [str(item.sku_code) for item in plan.approved_items]
            ranks = {str(item.sku_code): int(item.rank) for item in plan.approved_items}
            now = utc_iso_now()
            conn.execute(
                """
                INSERT INTO recommendation_snapshots
                (batch_id, order_id, hospital_code, surgery_date, anatomy, approach,
                 requested_sku, history_version_no, ban_snapshot_hash, fusion_config_digest,
                 displayed_skus_json, display_ranks_json, created_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    order.order_id,
                    order.hospital_code,
                    order.surgery_date,
                    order.anatomy,
                    order.approach,
                    order.requested_sku,
                    version_no,
                    plan.ban_snapshot_hash,
                    plan.fusion_config_digest,
                    json.dumps(displayed, ensure_ascii=False),
                    json.dumps(ranks, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM recommendation_snapshots WHERE order_id = ?",
                (order.order_id,),
            ).fetchone()
            return self._row_to_snapshot(row)

    def get_recommendation_snapshot(self, order_id: str) -> RecommendationSnapshot | None:
        row = self.vault.fetch_one(
            "SELECT * FROM recommendation_snapshots WHERE order_id = ?",
            (str(order_id).strip(),),
        )
        return self._row_to_snapshot(row) if row is not None else None

    @staticmethod
    def _row_to_snapshot(row: dict[str, Any]) -> RecommendationSnapshot:
        return RecommendationSnapshot(
            order_id=str(row["order_id"]),
            batch_id=str(row["batch_id"]),
            hospital_code=str(row["hospital_code"]),
            surgery_date=str(row["surgery_date"]),
            anatomy=str(row["anatomy"]),
            approach=str(row["approach"]),
            requested_sku=str(row["requested_sku"]),
            history_version_no=int(row["history_version_no"]),
            ban_snapshot_hash=str(row["ban_snapshot_hash"]),
            fusion_config_digest=str(row["fusion_config_digest"]),
            displayed_skus=tuple(json.loads(str(row["displayed_skus_json"]))),
            display_ranks={k: int(v) for k, v in json.loads(str(row["display_ranks_json"])).items()},
        )

    # ------------------------------------------------------------------ 耗用回传

    def report_consumption(
        self,
        event: ConsumptionEvent,
        confirm_order: bool = True,
    ) -> ConsumptionEventResult:
        """回传单条术后耗用（含更正与凭证对齐），返回裁决结果并驱动历史版本演进。"""
        self._validate_event(event)
        with self.vault.transaction() as conn:
            replay = conn.execute(
                "SELECT * FROM consumption_event_journal WHERE event_id = ?",
                (event.event_id,),
            ).fetchone()
            if replay is not None:
                return self._row_to_result(replay, idempotent_replay=True)

            snap_row = conn.execute(
                "SELECT * FROM recommendation_snapshots WHERE order_id = ?",
                (event.order_id,),
            ).fetchone()
            if snap_row is None:
                raise RecommendationSnapshotMissingError(
                    f"RECOMMENDATION_SNAPSHOT_MISSING:{event.order_id}"
                )

            current = conn.execute(
                """
                SELECT * FROM consumption_lines
                WHERE order_id = ? AND sku_code = ?
                ORDER BY revision DESC LIMIT 1
                """,
                (event.order_id, event.sku_code),
            ).fetchone()
            current_revision = int(current["revision"]) if current is not None else 0
            confirmed_row = conn.execute(
                "SELECT * FROM order_consumption_confirmations WHERE order_id = ?",
                (event.order_id,),
            ).fetchone()
            is_confirmed = confirmed_row is not None and int(confirmed_row["confirmed"]) == 1

            if (
                event.event_type == EVENT_REPORT
                and is_confirmed
                and current is not None
            ):
                # 已确认单据上，迟到的旧耗用上报不得覆盖既有行；
                # 但全新耗材行（如术后加领件补报）仍允许补录。
                raise OrderConsumptionConfirmedError(
                    f"ORDER_CONSUMPTION_CONFIRMED:{event.order_id}/{event.sku_code}"
                )
            if event.event_type in (EVENT_CORRECTION, EVENT_VOUCHER_ALIGNMENT) and current is None:
                raise UnknownConsumptionLineError(
                    f"CONSUMPTION_LINE_NOT_FOUND:{event.order_id}/{event.sku_code}"
                )
            if (
                event.event_type == EVENT_VOUCHER_ALIGNMENT
                and current is not None
                and int(current["voucher_aligned"]) == 1
            ):
                # 凭证已对齐的行重复对齐为无操作：回放当前态，不新增修订、不推进版本
                return self._result_from_current_line(conn, current, event.event_id)
            if event.expected_revision is not None and int(event.expected_revision) != current_revision:
                raise StaleRevisionConflict(
                    f"STALE_REVISION:expected={event.expected_revision},actual={current_revision}"
                )
            if event.event_type == EVENT_CORRECTION and event.expected_revision is None:
                raise StaleRevisionConflict(
                    "CORRECTION_REQUIRES_EXPECTED_REVISION"
                )

            display_ranks = {
                str(k): int(v)
                for k, v in json.loads(str(snap_row["display_ranks_json"])).items()
            }
            was_displayed = event.sku_code in display_ranks
            display_rank = display_ranks.get(event.sku_code)

            new_revision = current_revision + 1
            now = utc_iso_now()

            if event.event_type == EVENT_VOUCHER_ALIGNMENT:
                used_flag = bool(int(current["used"]))
                source_type = str(current["source_type"])
                quantity = int(current["quantity"])
                voucher_aligned = True
                if not used_flag:
                    # 已作废（确认未使用）的行不得因凭证补齐重新进入召回
                    status, reason = STATUS_VOIDED, "REPORTED_UNUSED_VOIDED"
                else:
                    status, reason = adjudicate_recall_eligibility(
                        source_type, True, was_displayed
                    )
            else:
                source_type = event.source_type
                quantity = max(1, int(event.quantity))
                used_flag = bool(event.used)
                voucher_aligned = bool(event.voucher_aligned)
                if not used_flag:
                    status, reason = STATUS_VOIDED, "REPORTED_UNUSED_VOIDED"
                else:
                    status, reason = adjudicate_recall_eligibility(
                        source_type, voucher_aligned, was_displayed
                    )

            is_hit = bool(was_displayed and status == STATUS_ADMITTED)
            admitted_version = None
            if status == STATUS_ADMITTED:
                admitted_version = (
                    int(current["admitted_version"])
                    if current is not None
                    and str(current["recall_status"]) == STATUS_ADMITTED
                    and current["admitted_version"] is not None
                    else None
                )

            conn.execute(
                """
                INSERT INTO consumption_lines
                (order_id, sku_code, revision, source_type, quantity, used,
                 voucher_aligned, display_rank, was_displayed, recall_status,
                 is_recommendation_hit, hold_reason, admitted_version,
                 last_event_id, updated_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.order_id,
                    event.sku_code,
                    new_revision,
                    source_type,
                    quantity,
                    1 if used_flag else 0,
                    1 if voucher_aligned else 0,
                    display_rank,
                    1 if was_displayed else 0,
                    status,
                    1 if is_hit else 0,
                    reason if status != STATUS_ADMITTED else "",
                    admitted_version,
                    event.event_id,
                    now,
                ),
            )

            version_after = self.latest_version().version_no
            should_bump = self._should_bump_version(current, status, used_flag, event.event_type)
            if should_bump:
                version_after = self._bump_history_version(conn, event.event_id)
                conn.execute(
                    """
                    UPDATE consumption_lines SET admitted_version = ?
                    WHERE order_id = ? AND sku_code = ? AND revision = ?
                    """,
                    (version_after, event.order_id, event.sku_code, new_revision),
                )

            if confirm_order and event.event_type in (EVENT_REPORT, EVENT_CORRECTION):
                conn.execute(
                    """
                    INSERT INTO order_consumption_confirmations
                    (order_id, confirmed, via_event_id, confirmed_utc)
                    VALUES (?, 1, ?, ?)
                    ON CONFLICT(order_id) DO UPDATE SET
                        confirmed = 1,
                        via_event_id = excluded.via_event_id,
                        confirmed_utc = excluded.confirmed_utc
                    """,
                    (event.order_id, event.event_id, now),
                )

            conn.execute(
                """
                INSERT INTO consumption_event_journal
                (event_id, order_id, sku_code, event_type, source_type, quantity, used,
                 voucher_aligned, expected_revision, new_revision, decision, decision_reason,
                 was_displayed, is_recommendation_hit, history_version_after, payload_json, recorded_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.order_id,
                    event.sku_code,
                    event.event_type,
                    source_type,
                    quantity,
                    1 if used_flag else 0,
                    1 if voucher_aligned else 0,
                    event.expected_revision,
                    new_revision,
                    status,
                    reason,
                    1 if was_displayed else 0,
                    1 if is_hit else 0,
                    version_after,
                    json.dumps(event.to_dict(), ensure_ascii=False),
                    now,
                )
            )

            row = conn.execute(
                "SELECT * FROM consumption_event_journal WHERE event_id = ?",
                (event.event_id,),
            ).fetchone()
            return self._row_to_result(row, idempotent_replay=False)

    def _result_from_current_line(
        self,
        conn: Any,
        current: Mapping[str, Any],
        event_id: str,
    ) -> ConsumptionEventResult:
        """无操作路径（如重复凭证对齐）：按当前行与最新版本合成回放结果，不落任何写入。"""
        version_no = int(
            conn.execute("SELECT MAX(version_no) AS v FROM history_versions").fetchone()["v"]
        )
        return ConsumptionEventResult(
            event_id=str(event_id),
            order_id=str(current["order_id"]),
            sku_code=str(current["sku_code"]),
            event_type=EVENT_VOUCHER_ALIGNMENT,
            decision=str(current["recall_status"]),
            decision_reason=str(current["hold_reason"]) or "ALREADY_VOUCHER_ALIGNED",
            new_revision=int(current["revision"]),
            is_recommendation_hit=bool(int(current["is_recommendation_hit"])),
            was_displayed=bool(int(current["was_displayed"])),
            history_version_after=version_no,
            idempotent_replay=True,
        )

    @staticmethod
    def _should_bump_version(
        current: Mapping[str, Any] | None,
        new_status: str,
        used_flag: bool,
        event_type: str,
    ) -> bool:
        """仅当准入集合实际变化（新准入、挂起转准入、更正移除/改量）时才落新版本。"""
        if not used_flag:
            # 更正为未使用：若旧态曾准入，需要从历史中移除
            return current is not None and str(current["recall_status"]) == STATUS_ADMITTED
        if new_status == STATUS_ADMITTED:
            if current is None or str(current["recall_status"]) != STATUS_ADMITTED:
                return True
            # 已准入行的数量/来源更正同样需要新版本反映
            return event_type == EVENT_CORRECTION
        return False

    @staticmethod
    def _validate_event(event: ConsumptionEvent) -> None:
        if not event.event_id or not str(event.event_id).strip():
            raise ValueError("EVENT_ID_REQUIRED")
        if event.event_type not in _VALID_EVENT_TYPES:
            raise ValueError(f"UNKNOWN_EVENT_TYPE:{event.event_type}")
        if event.source_type not in _VALID_SOURCE_TYPES:
            raise ValueError(f"UNKNOWN_SOURCE_TYPE:{event.source_type}")
        if not str(event.order_id).strip() or not str(event.sku_code).strip():
            raise ValueError("ORDER_ID_AND_SKU_REQUIRED")

    @staticmethod
    def _row_to_result(row: Mapping[str, Any], idempotent_replay: bool) -> ConsumptionEventResult:
        return ConsumptionEventResult(
            event_id=str(row["event_id"]),
            order_id=str(row["order_id"]),
            sku_code=str(row["sku_code"]),
            event_type=str(row["event_type"]),
            decision=str(row["decision"]),
            decision_reason=str(row["decision_reason"]),
            new_revision=int(row["new_revision"]),
            is_recommendation_hit=bool(int(row["is_recommendation_hit"])),
            was_displayed=bool(int(row["was_displayed"])),
            history_version_after=int(row["history_version_after"]),
            idempotent_replay=idempotent_replay,
        )

    def align_vouchers(
        self,
        order_id: str,
        sku_codes: Sequence[str],
        event_ids: Mapping[str, str] | None = None,
    ) -> list[ConsumptionEventResult]:
        """原发包/加领件凭证补齐：对挂起行重新裁决，满足条件即准入并产生新版本。"""
        results: list[ConsumptionEventResult] = []
        for sku in sku_codes:
            event_id = (
                str(event_ids[sku])
                if event_ids is not None and sku in event_ids
                else f"ALIGN-{order_id}-{sku}-{uuid.uuid4().hex[:8]}"
            )
            event = ConsumptionEvent(
                event_id=event_id,
                order_id=str(order_id).strip(),
                sku_code=str(sku).strip(),
                event_type=EVENT_VOUCHER_ALIGNMENT,
            )
            results.append(self.report_consumption(event, confirm_order=False))
        return results

    # ------------------------------------------------------------------ 查询与指标

    @staticmethod
    def _row_to_line(row: Mapping[str, Any]) -> ConsumptionLine:
        return ConsumptionLine(
            order_id=str(row["order_id"]),
            sku_code=str(row["sku_code"]),
            revision=int(row["revision"]),
            source_type=str(row["source_type"]),
            quantity=int(row["quantity"]),
            used=bool(int(row["used"])),
            voucher_aligned=bool(int(row["voucher_aligned"])),
            display_rank=None if row["display_rank"] is None else int(row["display_rank"]),
            was_displayed=bool(int(row["was_displayed"])),
            recall_status=str(row["recall_status"]),
            is_recommendation_hit=bool(int(row["is_recommendation_hit"])),
            hold_reason=str(row["hold_reason"]),
            admitted_version=None
            if row["admitted_version"] is None
            else int(row["admitted_version"]),
            last_event_id=str(row["last_event_id"]),
            updated_utc=str(row["updated_utc"]),
        )

    def list_consumption_lines(
        self,
        order_id: str | None = None,
        latest_only: bool = True,
    ) -> list[ConsumptionLine]:
        """列出耗用行；默认仅返回每个 (order_id, sku_code) 的最新修订。"""
        if latest_only:
            sql = """
                SELECT cl.* FROM consumption_lines cl
                JOIN (
                    SELECT order_id, sku_code, MAX(revision) AS max_rev
                    FROM consumption_lines {predicate}
                    GROUP BY order_id, sku_code
                ) latest
                  ON latest.order_id = cl.order_id
                 AND latest.sku_code = cl.sku_code
                 AND latest.max_rev = cl.revision
                ORDER BY cl.order_id, cl.sku_code
            """
            if order_id:
                sql = sql.format(predicate="WHERE order_id = ?")
                rows = self.vault.fetch_all(sql, (str(order_id).strip(),))
            else:
                sql = sql.format(predicate="")
                rows = self.vault.fetch_all(sql)
            return [self._row_to_line(row) for row in rows]

        sql = "SELECT * FROM consumption_lines"
        params: tuple[Any, ...] = ()
        if order_id:
            sql += " WHERE order_id = ?"
            params = (str(order_id).strip(),)
        sql += " ORDER BY order_id, sku_code, revision"
        rows = self.vault.fetch_all(sql, params)
        return [self._row_to_line(row) for row in rows]

    def list_event_journal(self, order_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM consumption_event_journal"
        params: tuple[Any, ...] = ()
        if order_id:
            sql += " WHERE order_id = ?"
            params = (str(order_id).strip(),)
        sql += " ORDER BY rowid ASC"
        rows = self.vault.fetch_all(sql, params)
        return [
            {
                "event_id": str(row["event_id"]),
                "order_id": str(row["order_id"]),
                "sku_code": str(row["sku_code"]),
                "event_type": str(row["event_type"]),
                "decision": str(row["decision"]),
                "decision_reason": str(row["decision_reason"]),
                "new_revision": int(row["new_revision"]),
                "was_displayed": bool(int(row["was_displayed"])),
                "is_recommendation_hit": bool(int(row["is_recommendation_hit"])),
                "history_version_after": int(row["history_version_after"]),
                "recorded_utc": str(row["recorded_utc"]),
            }
            for row in rows
        ]

    def feedback_metrics(self) -> FeedbackMetrics:
        """汇总裁决状态、推荐命中（未展示耗材一律不计命中）与确认单据量。"""
        latest_lines = self.list_consumption_lines(latest_only=True)
        journal_cnt = self.vault.fetch_one(
            "SELECT COUNT(*) AS c FROM consumption_event_journal"
        )
        confirmed_cnt = self.vault.fetch_one(
            "SELECT COUNT(*) AS c FROM order_consumption_confirmations WHERE confirmed = 1"
        )
        admitted = [line for line in latest_lines if line.recall_status == STATUS_ADMITTED]
        return FeedbackMetrics(
            total_events=int(journal_cnt["c"]) if journal_cnt else 0,
            admitted_lines=len(admitted),
            held_lines=sum(1 for line in latest_lines if line.recall_status == STATUS_HELD),
            voided_lines=sum(1 for line in latest_lines if line.recall_status == STATUS_VOIDED),
            recommendation_hits=sum(1 for line in admitted if line.is_recommendation_hit),
            admitted_displayed_lines=sum(1 for line in admitted if line.was_displayed),
            admitted_non_displayed_lines=sum(
                1 for line in admitted if not line.was_displayed
            ),
            confirmed_orders=int(confirmed_cnt["c"]) if confirmed_cnt else 0,
            current_version_no=self.latest_version().version_no,
        )
