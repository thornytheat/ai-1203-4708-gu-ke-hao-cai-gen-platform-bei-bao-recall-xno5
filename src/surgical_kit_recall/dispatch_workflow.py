"""骨科器械跟台备包全链路工作流编排器：联动接单、三路召回、停售快照与无菌配包台账。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from surgical_kit_recall.consumption_feedback import ConsumptionFeedbackService
from surgical_kit_recall.implant_spec_recall import (
    ImplantSpecRecallEngine,
    evaluate_spec_recall_batch,
)
from surgical_kit_recall.kit_rank_fuser import KitRankFuser
from surgical_kit_recall.license_ban_enforcer import LicenseBanEnforcer, LicenseBanSnapshot
from surgical_kit_recall.sterile_dispatch_log import SterileDispatchLogService
from surgical_kit_recall.surgery_order_intake import SurgeryOrderIntakeService, SurgicalOrder
from surgical_kit_recall.tray_compat_graph import TrayCompatGraphService
from surgical_kit_recall.vault_storage import SterileVault


def _read_json_file(file_path: str | Path, default_value: Any) -> Any:
    target = Path(file_path)
    if target.is_file():
        return json.loads(target.read_text(encoding="utf-8"))
    return default_value


def _read_jsonl_cases(file_path: str | Path) -> list[dict[str, Any]]:
    target = Path(file_path)
    if not target.is_file():
        return []
    records: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped:
                records.append(json.loads(stripped))
    return records


class SurgicalKitWorkflow:
    """协调 M1–M7 子包完成停售快照入库、多路召回融合、强停售拦截与无菌配包留痕。"""

    def __init__(
        self,
        vault_db: str | Path,
        export_dir: str | Path,
        catalog_path: str | Path,
        history_path: str | Path,
        ban_policy_path: str | Path | None = None,
        fusion_cfg_path: str | Path | None = None,
        initial_bans_path: str | Path | None = None,
    ) -> None:
        self.ban_policy = (
            _read_json_file(ban_policy_path, {}) if ban_policy_path else {}
        )
        self.fusion_cfg = (
            _read_json_file(fusion_cfg_path, {}) if fusion_cfg_path else {}
        )
        self.catalog_items: list[dict[str, Any]] = list(_read_json_file(catalog_path, []))
        baseline_cases = _read_jsonl_cases(history_path)
        ips_gamma = float(self.fusion_cfg.get("history_ips_gamma", 0.85))

        self.vault = SterileVault(vault_db)
        self.intake = SurgeryOrderIntakeService()
        self.ban_enforcer = LicenseBanEnforcer(self.vault, self.ban_policy)
        self.spec_recall = ImplantSpecRecallEngine(self.catalog_items)
        self.compat_graph = TrayCompatGraphService(self.catalog_items, self.ban_enforcer)
        # M8 闭环反馈服务持有版本化历史；M4 引擎始终由其按钉选版本重建，保证批次同版
        self.feedback = ConsumptionFeedbackService(
            self.vault,
            baseline_cases=baseline_cases,
            ips_gamma=ips_gamma,
        )
        self.history_recall = self.feedback.build_recall_engine()
        self.rank_fuser = KitRankFuser(
            catalog_items=self.catalog_items,
            ban_enforcer=self.ban_enforcer,
            fusion_cfg=self.fusion_cfg,
        )
        self.dispatch_log = SterileDispatchLogService(self.vault, export_dir)

        if self.ban_enforcer.latest_snapshot() is None:
            initial_rules = (
                _read_json_file(initial_bans_path, []) if initial_bans_path else []
            )
            self.ban_enforcer.publish_ban_snapshot(initial_rules)

    def load_ban_rules(
        self,
        rules: Sequence[dict[str, Any]],
        policy_version: str | None = None,
        reject_on_overlap: bool | None = None,
    ) -> dict[str, Any]:
        """写入新版本注册证停售黑名单，返回含重叠冲突标记的新快照摘要。"""
        snapshot = self.ban_enforcer.publish_ban_snapshot(
            rules,
            policy_version=policy_version,
            reject_on_overlap=reject_on_overlap,
        )
        return snapshot.to_summary()

    def current_ban_snapshot(self) -> LicenseBanSnapshot:
        """获取当前最新生效的停售黑名单快照，若尚无记录则发布空快照。"""
        snap = self.ban_enforcer.latest_snapshot()
        if snap is None:
            snap = self.ban_enforcer.publish_ban_snapshot([])
        return snap

    def apply_fusion_overrides(self, overrides: Mapping[str, Any]) -> dict[str, Any]:
        """热更新融合权重、图谱跳数或温度参数，图谱缓存将按新配置摘要自动失效。"""
        merged = dict(self.fusion_cfg)
        merged.update(overrides)
        self.fusion_cfg = merged
        self.rank_fuser = KitRankFuser(
            catalog_items=self.catalog_items,
            ban_enforcer=self.ban_enforcer,
            fusion_cfg=self.fusion_cfg,
        )
        return {
            "fusion_cfg": dict(self.fusion_cfg),
            "fusion_config_digest": self.rank_fuser.config_digest,
        }

    def plan_single_order(
        self,
        order: SurgicalOrder,
        packer_name: str = "center_packer",
        persist_receipt: bool = True,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """对单条合法申请单执行三路召回、停售强拦截、融合校准并持久化无菌配包凭证。

        单条排台同样钉选当前历史版本，并在备包入口固化当次推荐顺位（M8）。
        """
        snapshot = self.current_ban_snapshot()
        resolved_batch_id = batch_id or f"BATCH-SO-{uuid.uuid4().hex[:12].upper()}"
        pin = self.feedback.pin_batch(resolved_batch_id, order_ids=[order.order_id])
        history_engine = self.feedback.build_recall_engine(pin.pinned_version_no)

        spec_resp = self.spec_recall.recall(order)
        compat_resp = self.compat_graph.recall_compatible(order, snapshot, self.fusion_cfg)
        history_resp = history_engine.recall_single(order)

        plan = self.rank_fuser.fuse_and_enforce(
            order=order,
            spec_resp=spec_resp,
            compat_resp=compat_resp,
            history_resp=history_resp,
            ban_snapshot=snapshot,
        )
        recommendation = self.feedback.record_recommendation_snapshot(
            order=order,
            plan=plan,
            batch_id=resolved_batch_id,
            pinned_version_no=pin.pinned_version_no,
        )
        dispatch_entry = (
            self.dispatch_log.record_dispatch(plan, snapshot, packer_name=packer_name)
            if persist_receipt
            else None
        )
        return {
            "order": order.to_dict(),
            "batch_id": resolved_batch_id,
            "history_pin": pin.to_dict(),
            "recommendation_snapshot": recommendation.to_dict(),
            "channels": {
                "spec": spec_resp.to_dict(),
                "compat": compat_resp.to_dict(),
                "history": history_resp.to_dict(),
            },
            "plan": plan.to_dict(),
            "dispatch": dispatch_entry.to_dict() if dispatch_entry is not None else None,
        }

    def process_order_records(
        self,
        raw_records: Sequence[dict[str, Any]],
        packer_name: str = "center_packer",
        ground_truth_skus: Mapping[str, Sequence[str]] | None = None,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """批量接单（含前导零保形与脏单隔离）、批不变历史召回、融合拦截与配包留痕。

        批次开始即钉选当前历史版本：排台批次与耗用补报并发时，本批全部单据
        仍基于同一版历史召回，补报产生的新版本只影响后续批次（M8）。
        """
        intake_batch = self.intake.intake_records(raw_records)
        snapshot = self.current_ban_snapshot()

        resolved_batch_id = batch_id or f"BATCH-{uuid.uuid4().hex[:12].upper()}"
        order_ids = [order.order_id for order in intake_batch.accepted]
        pin = self.feedback.pin_batch(resolved_batch_id, order_ids=order_ids)
        pinned_engine = self.feedback.build_recall_engine(pin.pinned_version_no)
        self.history_recall = pinned_engine

        history_batch = pinned_engine.recall_batch(intake_batch.accepted)
        spec_responses = []
        dispatched_plans: list[dict[str, Any]] = []

        for order, hist_resp in zip(intake_batch.accepted, history_batch.responses):
            spec_resp = self.spec_recall.recall(order)
            spec_responses.append(spec_resp)
            compat_resp = self.compat_graph.recall_compatible(order, snapshot, self.fusion_cfg)
            plan = self.rank_fuser.fuse_and_enforce(
                order=order,
                spec_resp=spec_resp,
                compat_resp=compat_resp,
                history_resp=hist_resp,
                ban_snapshot=snapshot,
            )
            recommendation = self.feedback.record_recommendation_snapshot(
                order=order,
                plan=plan,
                batch_id=resolved_batch_id,
                pinned_version_no=pin.pinned_version_no,
            )
            entry = self.dispatch_log.record_dispatch(plan, snapshot, packer_name=packer_name)
            dispatched_plans.append(
                {
                    "order_id": order.order_id,
                    "requested_sku": order.requested_sku,
                    "status": plan.status,
                    "ood_rejected": plan.ood_rejected,
                    "approved_skus": [item.sku_code for item in plan.approved_items],
                    "blocked_skus": [item.sku_code for item in plan.blocked_items],
                    "display_ranks": dict(recommendation.display_ranks),
                    "history_version_no": pin.pinned_version_no,
                    "dispatch_id": entry.dispatch_id,
                    "receipt_path": entry.receipt_path,
                    "ban_snapshot_hash": plan.ban_snapshot_hash,
                }
            )

        eval_summary = (
            evaluate_spec_recall_batch(spec_responses, ground_truth_skus).to_dict()
            if ground_truth_skus is not None
            else None
        )
        return {
            "batch_id": resolved_batch_id,
            "history_pin": pin.to_dict(),
            "intake": intake_batch.to_dict(),
            "ban_snapshot": snapshot.to_summary(),
            "history_batch_meta": {
                "batch_size": history_batch.batch_size,
                "padded_feature_width": history_batch.padded_feature_width,
                "empty_order_count": history_batch.empty_order_count,
                "pinned_history_version": pin.pinned_version_no,
            },
            "dispatches": dispatched_plans,
            "spec_evaluation": eval_summary,
            "ledger_audit": self.dispatch_log.audit_ledger().to_dict(),
        }

    def process_orders_csv(
        self,
        csv_path: str | Path,
        packer_name: str = "center_packer",
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """从 CSV 读取手术排台单并执行全流程配包处理。"""
        rows = self.intake.load_csv_rows(csv_path)
        return self.process_order_records(rows, packer_name=packer_name, batch_id=batch_id)

    # ------------------------------------------------------------ M8 耗用闭环

    def report_consumption_events(
        self,
        events: Sequence[Mapping[str, Any]],
        confirm_order: bool = True,
    ) -> dict[str, Any]:
        """批量回传术后耗用事件（自动补全幂等键），逐条返回 ADMITTED/HELD/VOIDED 裁决。"""
        from surgical_kit_recall.consumption_feedback import ConsumptionEvent

        results = []
        for index, raw in enumerate(events):
            event_id = str(raw.get("event_id") or f"EVT-{uuid.uuid4().hex[:12]}-{index}")
            event = ConsumptionEvent(
                event_id=event_id,
                order_id=str(raw["order_id"]).strip(),
                sku_code=str(raw["sku_code"]).strip(),
                event_type=str(raw.get("event_type", "REPORT")),
                source_type=str(raw.get("source_type", "ORIGINAL_PACK")),
                quantity=int(raw.get("quantity", 1)),
                used=bool(raw.get("used", True)),
                voucher_aligned=bool(raw.get("voucher_aligned", False)),
                expected_revision=raw.get("expected_revision"),
            )
            result = self.feedback.report_consumption(event, confirm_order=confirm_order)
            results.append(result.to_dict())
        return {
            "results": results,
            "metrics": self.feedback.feedback_metrics().to_dict(),
            "latest_version": self.feedback.latest_version().to_dict(),
        }

    def align_consumption_vouchers(
        self,
        order_id: str,
        sku_codes: Sequence[str],
    ) -> dict[str, Any]:
        """凭证补齐后对挂起耗用行重新裁决，满足条件即准入并推进历史版本。"""
        results = self.feedback.align_vouchers(order_id, sku_codes)
        return {
            "results": [item.to_dict() for item in results],
            "metrics": self.feedback.feedback_metrics().to_dict(),
            "latest_version": self.feedback.latest_version().to_dict(),
        }

    def consumption_feedback_overview(self, order_id: str | None = None) -> dict[str, Any]:
        """查看耗用行最新态、事件流水、历史版本链与命中指标。"""
        return {
            "metrics": self.feedback.feedback_metrics().to_dict(),
            "versions": [version.to_dict() for version in self.feedback.list_versions()],
            "consumption_lines": [
                line.to_dict()
                for line in self.feedback.list_consumption_lines(order_id=order_id)
            ],
            "event_journal": self.feedback.list_event_journal(order_id=order_id),
        }

    def runtime_probe(self) -> dict[str, Any]:
        """返回服务运行状态探针，含 WAL 模式、停售快照哈希与台账统计。"""
        snap = self.current_ban_snapshot()
        audit = self.dispatch_log.audit_ledger()
        history_version = self.feedback.latest_version()
        return {
            "status": "healthy",
            "sqlite_journal": self.vault.journal_mode(),
            "catalog_sku_count": len(self.catalog_items),
            "ban_snapshot_hash": snap.snapshot_hash,
            "ban_policy_version": snap.policy_version,
            "ban_rule_count": len(snap.rules),
            "fusion_config_digest": self.rank_fuser.config_digest,
            "current_history_version": history_version.version_no,
            "current_history_case_count": history_version.case_count,
            "total_dispatches": audit.total_dispatches,
            "broken_receipts": audit.broken_receipts,
        }
