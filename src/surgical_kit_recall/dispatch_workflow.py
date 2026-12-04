"""骨科器械跟台备包全链路工作流编排器：联动接单、三路召回、停售快照与无菌配包台账。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from surgical_kit_recall.case_history_recall import CaseHistoryRecallEngine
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

        self.vault = SterileVault(vault_db)
        self.intake = SurgeryOrderIntakeService()
        self.ban_enforcer = LicenseBanEnforcer(self.vault, self.ban_policy)
        self.spec_recall = ImplantSpecRecallEngine(self.catalog_items)
        self.compat_graph = TrayCompatGraphService(self.catalog_items, self.ban_enforcer)
        self.history_recall = (
            CaseHistoryRecallEngine.from_jsonl(
                history_path,
                ips_gamma=float(self.fusion_cfg.get("history_ips_gamma", 0.85)),
            )
            if Path(history_path).is_file()
            else CaseHistoryRecallEngine([], ips_gamma=0.85)
        )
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
    ) -> dict[str, Any]:
        """对单条合法申请单执行三路召回、停售强拦截、融合校准并持久化无菌配包凭证。"""
        snapshot = self.current_ban_snapshot()
        spec_resp = self.spec_recall.recall(order)
        compat_resp = self.compat_graph.recall_compatible(order, snapshot, self.fusion_cfg)
        history_resp = self.history_recall.recall_single(order)

        plan = self.rank_fuser.fuse_and_enforce(
            order=order,
            spec_resp=spec_resp,
            compat_resp=compat_resp,
            history_resp=history_resp,
            ban_snapshot=snapshot,
        )
        dispatch_entry = (
            self.dispatch_log.record_dispatch(plan, snapshot, packer_name=packer_name)
            if persist_receipt
            else None
        )
        return {
            "order": order.to_dict(),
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
    ) -> dict[str, Any]:
        """批量接单（含前导零保形与脏单隔离）、批不变历史召回、融合拦截与配包留痕。"""
        intake_batch = self.intake.intake_records(raw_records)
        snapshot = self.current_ban_snapshot()

        history_batch = self.history_recall.recall_batch(intake_batch.accepted)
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
            entry = self.dispatch_log.record_dispatch(plan, snapshot, packer_name=packer_name)
            dispatched_plans.append(
                {
                    "order_id": order.order_id,
                    "requested_sku": order.requested_sku,
                    "status": plan.status,
                    "ood_rejected": plan.ood_rejected,
                    "approved_skus": [item.sku_code for item in plan.approved_items],
                    "blocked_skus": [item.sku_code for item in plan.blocked_items],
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
            "intake": intake_batch.to_dict(),
            "ban_snapshot": snapshot.to_summary(),
            "history_batch_meta": {
                "batch_size": history_batch.batch_size,
                "padded_feature_width": history_batch.padded_feature_width,
                "empty_order_count": history_batch.empty_order_count,
            },
            "dispatches": dispatched_plans,
            "spec_evaluation": eval_summary,
            "ledger_audit": self.dispatch_log.audit_ledger().to_dict(),
        }

    def process_orders_csv(
        self,
        csv_path: str | Path,
        packer_name: str = "center_packer",
    ) -> dict[str, Any]:
        """从 CSV 读取手术排台单并执行全流程配包处理。"""
        rows = self.intake.load_csv_rows(csv_path)
        return self.process_order_records(rows, packer_name=packer_name)

    def runtime_probe(self) -> dict[str, Any]:
        """返回服务运行状态探针，含 WAL 模式、停售快照哈希与台账统计。"""
        snap = self.current_ban_snapshot()
        audit = self.dispatch_log.audit_ledger()
        return {
            "status": "healthy",
            "sqlite_journal": self.vault.journal_mode(),
            "catalog_sku_count": len(self.catalog_items),
            "ban_snapshot_hash": snap.snapshot_hash,
            "ban_policy_version": snap.policy_version,
            "ban_rule_count": len(snap.rules),
            "fusion_config_digest": self.rank_fuser.config_digest,
            "total_dispatches": audit.total_dispatches,
            "broken_receipts": audit.broken_receipts,
        }
