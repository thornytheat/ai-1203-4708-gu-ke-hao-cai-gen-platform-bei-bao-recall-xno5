"""M6 多路异构召回尺度不变融合、停售拦截联动、温度缩放校准与 OOD 拒识服务。"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from surgical_kit_recall.case_history_recall import HistoryRecallResponse
from surgical_kit_recall.implant_spec_recall import SpecRecallResponse
from surgical_kit_recall.kit_rank_fuser.schemas import (
    BlockedKitCandidate,
    CalibrationReport,
    FusedKitPlan,
    KitRecommendationItem,
)
from surgical_kit_recall.license_ban_enforcer import (
    BanAction,
    LicenseBanEnforcer,
    LicenseBanSnapshot,
)
from surgical_kit_recall.surgery_order_intake import SurgicalOrder
from surgical_kit_recall.tray_compat_graph import CompatRecallResponse
from surgical_kit_recall.vault_storage import canonical_sha256


def temperature_sigmoid(logit: float, temperature: float = 1.0) -> float:
    """数值稳定的温度缩放 Sigmoid，将融合得分映射到校准置信概率区间 (0, 1)。"""
    temp = max(1e-3, float(temperature))
    scaled = float(logit) / temp
    if scaled >= 0.0:
        exp_neg = math.exp(-min(500.0, scaled))
        return 1.0 / (1.0 + exp_neg)
    exp_pos = math.exp(max(-500.0, scaled))
    return exp_pos / (1.0 + exp_pos)


def compute_ece(
    probabilities: Sequence[float],
    labels: Sequence[int],
    num_bins: int = 10,
) -> float:
    """计算二分类期望校准误差（Expected Calibration Error）。"""
    if not probabilities or len(probabilities) != len(labels):
        raise ValueError("ECE_INPUT_LENGTH_INVALID")
    bins = max(2, int(num_bins))
    total = len(probabilities)
    bucket_probs: list[list[float]] = [[] for _ in range(bins)]
    bucket_labels: list[list[int]] = [[] for _ in range(bins)]

    for prob, label in zip(probabilities, labels):
        clamped = max(0.0, min(1.0, float(prob)))
        idx = min(bins - 1, int(clamped * bins))
        bucket_probs[idx].append(clamped)
        bucket_labels[idx].append(1 if int(label) > 0 else 0)

    ece = 0.0
    for probs_in_bin, labels_in_bin in zip(bucket_probs, bucket_labels):
        count = len(probs_in_bin)
        if count == 0:
            continue
        avg_conf = sum(probs_in_bin) / float(count)
        avg_acc = sum(labels_in_bin) / float(count)
        ece += (count / float(total)) * abs(avg_conf - avg_acc)
    return ece


def _binary_nll(probabilities: Sequence[float], labels: Sequence[int]) -> float:
    eps = 1e-12
    loss = 0.0
    for prob, label in zip(probabilities, labels):
        clipped = max(eps, min(1.0 - eps, float(prob)))
        if int(label) > 0:
            loss -= math.log(clipped)
        else:
            loss -= math.log(1.0 - clipped)
    return loss / float(max(1, len(probabilities)))


def fit_temperature_scaler(
    logits: Sequence[float],
    labels: Sequence[int],
    num_bins: int = 10,
) -> CalibrationReport:
    """在验证集上搜索最优温度缩放参数 T 最小化 NLL，降低高置信过拟合带来的 ECE。"""
    if not logits or len(logits) != len(labels):
        raise ValueError("CALIBRATION_INPUT_INVALID")

    uncal_probs = [temperature_sigmoid(val, 1.0) for val in logits]
    uncal_ece = compute_ece(uncal_probs, labels, num_bins=num_bins)
    uncal_nll = _binary_nll(uncal_probs, labels)

    best_temp = 1.0
    best_nll = uncal_nll
    # 细粒度对数尺度搜索覆盖 [0.25, 12.0]
    for step in range(5, 241):
        cand_temp = step * 0.05
        cand_probs = [temperature_sigmoid(val, cand_temp) for val in logits]
        cand_nll = _binary_nll(cand_probs, labels)
        if cand_nll < best_nll:
            best_nll = cand_nll
            best_temp = cand_temp

    cal_probs = [temperature_sigmoid(val, best_temp) for val in logits]
    cal_ece = compute_ece(cal_probs, labels, num_bins=num_bins)
    return CalibrationReport(
        fitted_temperature=best_temp,
        uncalibrated_ece=uncal_ece,
        calibrated_ece=cal_ece,
        uncalibrated_nll=uncal_nll,
        calibrated_nll=best_nll,
        sample_count=len(logits),
    )


def _rank_based_channel_scores(
    ordered_skus: Sequence[str],
    rrf_k: float,
) -> dict[str, tuple[int, float]]:
    """将单路有序候选转为尺度无关的 (排名, 融合秩分)，严格免疫原始分数线性放大。"""
    count = len(ordered_skus)
    if count == 0:
        return {}
    mapped: dict[str, tuple[int, float]] = {}
    for rank_idx, sku_code in enumerate(ordered_skus, start=1):
        rrf_part = 1.0 / (rrf_k + float(rank_idx))
        percentile_part = 1.0 - (float(rank_idx - 1) / float(max(1, count)))
        # 组合 RRF 秩倒数与分位数秩，均仅依赖单路内名次而不依赖绝对分数量纲
        scale_free_score = 0.65 * (rrf_part * (rrf_k + 1.0)) + 0.35 * percentile_part
        mapped[sku_code] = (rank_idx, scale_free_score)
    return mapped


class KitRankFuser:
    """将三路异构召回结果进行尺度无关融合，强联动停售黑名单拦截并执行温度校准与 OOD 拒识。"""

    def __init__(
        self,
        catalog_items: Sequence[Mapping[str, Any]],
        ban_enforcer: LicenseBanEnforcer,
        fusion_cfg: Mapping[str, Any] | None = None,
    ) -> None:
        self._catalog_by_sku = {str(item["sku_code"]).strip(): dict(item) for item in catalog_items}
        self._known_anatomies = frozenset(
            str(item["anatomy"]).strip().lower() for item in catalog_items
        )
        self._ban_enforcer = ban_enforcer
        cfg = dict(fusion_cfg or {})
        self._raw_cfg = cfg
        self.rrf_k = max(1.0, float(cfg.get("rrf_k", 30.0)))
        weights_raw = cfg.get("channel_weights", {"spec": 0.45, "compat": 0.30, "history": 0.25})
        total_w = max(1e-9, sum(float(val) for val in weights_raw.values()))
        self.channel_weights = {
            "spec": float(weights_raw.get("spec", 0.45)) / total_w,
            "compat": float(weights_raw.get("compat", 0.30)) / total_w,
            "history": float(weights_raw.get("history", 0.25)) / total_w,
        }
        self.temperature = max(0.05, float(cfg.get("calibration_temperature", 1.6)))
        self.ood_energy_threshold = float(cfg.get("ood_energy_threshold", -0.35))
        self.ood_min_channel_support = float(cfg.get("ood_min_channel_support", 0.18))
        self.top_k = max(1, int(cfg.get("top_k", 6)))
        self.config_digest = canonical_sha256(
            {
                "rrf_k": self.rrf_k,
                "channel_weights": self.channel_weights,
                "temperature": self.temperature,
                "ood_energy_threshold": self.ood_energy_threshold,
                "ood_min_channel_support": self.ood_min_channel_support,
                "top_k": self.top_k,
            }
        )[:16]

    def fuse_and_enforce(
        self,
        order: SurgicalOrder,
        spec_resp: SpecRecallResponse,
        compat_resp: CompatRecallResponse,
        history_resp: HistoryRecallResponse,
        ban_snapshot: LicenseBanSnapshot,
    ) -> FusedKitPlan:
        """融合三路召回、逐一执行停售黑名单拦截、输出温度校准置信度与 OOD 拒识判定。"""
        spec_ranked = _rank_based_channel_scores(
            [cand.sku_code for cand in spec_resp.candidates],
            rrf_k=self.rrf_k,
        )
        compat_ranked = _rank_based_channel_scores(
            [cand.sku_code for cand in compat_resp.candidates],
            rrf_k=self.rrf_k,
        )
        history_ranked = _rank_based_channel_scores(
            [cand.sku_code for cand in history_resp.candidates],
            rrf_k=self.rrf_k,
        )

        union_skus = sorted(set(spec_ranked.keys()) | set(compat_ranked.keys()) | set(history_ranked.keys()))

        # 首先进行分布外（OOD）检测：未知解剖部位或三路均无有效召回支撑时显式拒识
        unknown_anatomy = order.anatomy not in self._known_anatomies
        if unknown_anatomy or not union_skus:
            reason = (
                f"OOD_UNKNOWN_ANATOMY:{order.anatomy}"
                if unknown_anatomy
                else "OOD_ZERO_RECALL_SUPPORT"
            )
            return FusedKitPlan(
                order_id=order.order_id,
                hospital_code=order.hospital_code,
                surgery_date=order.surgery_date,
                status="OOD_REJECTED",
                ban_snapshot_hash=ban_snapshot.snapshot_hash,
                ban_policy_version=ban_snapshot.policy_version,
                fusion_config_digest=self.config_digest,
                ood_rejected=True,
                ood_reason=reason,
                ood_energy=0.0,
                approved_items=(),
                blocked_items=(),
            )

        approved_draft: list[tuple[float, str, dict[str, Any], tuple[str, ...], dict[str, int], str]] = []
        blocked_list: list[BlockedKitCandidate] = []
        raw_logits: list[float] = []

        for sku_code in union_skus:
            item_meta = self._catalog_by_sku.get(sku_code)
            if item_meta is None:
                continue

            channels: list[str] = []
            chan_ranks: dict[str, int] = {}
            fused = 0.0

            if sku_code in spec_ranked:
                rank_val, norm_s = spec_ranked[sku_code]
                channels.append("spec")
                chan_ranks["spec"] = rank_val
                fused += self.channel_weights["spec"] * norm_s
            if sku_code in compat_ranked:
                rank_val, norm_s = compat_ranked[sku_code]
                channels.append("compat")
                chan_ranks["compat"] = rank_val
                fused += self.channel_weights["compat"] * norm_s
            if sku_code in history_ranked:
                rank_val, norm_s = history_ranked[sku_code]
                channels.append("history")
                chan_ranks["history"] = rank_val
                fused += self.channel_weights["history"] * norm_s

            license_no = str(item_meta["license_no"])
            sterile_expiry = item_meta.get("sterile_expiry")
            decision = self._ban_enforcer.evaluate_item(
                snapshot=ban_snapshot,
                sku_code=sku_code,
                license_no=license_no,
                surgery_date=order.surgery_date,
                sterile_expiry=str(sterile_expiry) if sterile_expiry else None,
            )
            if decision.blocked:
                conflict_text = (
                    decision.conflict.resolution_note if decision.conflict is not None else ""
                )
                blocked_list.append(
                    BlockedKitCandidate(
                        sku_code=sku_code,
                        license_no=license_no,
                        source_channels=tuple(channels),
                        winning_rule_id=decision.winning_rule_id,
                        winning_priority=decision.winning_priority,
                        reason=decision.reason,
                        conflict_summary=conflict_text,
                    )
                )
                continue

            warn_text = decision.reason if decision.action == BanAction.ALLOW_WITH_WARN else ""
            # 中心化线性映射为校准前 Logit，用于能量 OOD 判定与温度缩放概率
            logit_val = (fused - 0.35) * 4.5
            raw_logits.append(logit_val)
            approved_draft.append(
                (fused, sku_code, item_meta, tuple(channels), chan_ranks, warn_text)
            )

        if not approved_draft:
            return FusedKitPlan(
                order_id=order.order_id,
                hospital_code=order.hospital_code,
                surgery_date=order.surgery_date,
                status="ALL_BLOCKED_BY_BAN",
                ban_snapshot_hash=ban_snapshot.snapshot_hash,
                ban_policy_version=ban_snapshot.policy_version,
                fusion_config_digest=self.config_digest,
                ood_rejected=False,
                ood_reason="",
                ood_energy=0.0,
                approved_items=(),
                blocked_items=tuple(blocked_list),
            )

        # 计算负 LogSumExp 自由能，值越低表示越落在已知分布内部；高于门限则触发 OOD 拒识
        peak_logit = max(raw_logits)
        lse_val = peak_logit + math.log(sum(math.exp(val - peak_logit) for val in raw_logits))
        free_energy = -self.temperature * lse_val
        max_fused = max(entry[0] for entry in approved_draft)

        ood_flag = (max_fused < self.ood_min_channel_support) or (free_energy > self.ood_energy_threshold)
        ood_reason = ""
        if ood_flag:
            ood_reason = (
                f"OOD_LOW_SUPPORT_OR_HIGH_ENERGY:max_fused={max_fused:.4f},energy={free_energy:.4f}"
            )

        approved_draft.sort(key=lambda entry: (-entry[0], entry[1]))
        selected = approved_draft[: self.top_k]

        final_items: list[KitRecommendationItem] = []
        for rank_idx, (fused, sku_code, meta, channels, chan_ranks, warn_text) in enumerate(selected, start=1):
            logit_val = (fused - 0.35) * 4.5
            cal_conf = temperature_sigmoid(logit_val, temperature=self.temperature)
            if ood_flag:
                cal_conf = min(cal_conf, 0.35)
            final_items.append(
                KitRecommendationItem(
                    rank=rank_idx,
                    sku_code=sku_code,
                    license_no=str(meta["license_no"]),
                    name=str(meta["name"]),
                    tray_group=str(meta.get("tray_group") or ""),
                    fused_score=fused,
                    calibrated_confidence=cal_conf,
                    source_channels=channels,
                    channel_ranks=chan_ranks,
                    warning_note=warn_text,
                )
            )

        return FusedKitPlan(
            order_id=order.order_id,
            hospital_code=order.hospital_code,
            surgery_date=order.surgery_date,
            status="OOD_REJECTED" if ood_flag else "READY_FOR_PACKING",
            ban_snapshot_hash=ban_snapshot.snapshot_hash,
            ban_policy_version=ban_snapshot.policy_version,
            fusion_config_digest=self.config_digest,
            ood_rejected=ood_flag,
            ood_reason=ood_reason,
            ood_energy=free_energy,
            approved_items=tuple(final_items),
            blocked_items=tuple(blocked_list),
        )
