"""M4 历史手术跟台共现召回服务：IPS 曝光位置纠偏与动态 Padding 批不变推理。"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any, Mapping, Sequence

from surgical_kit_recall.case_history_recall.schemas import (
    HistoryRecallBatchResponse,
    HistoryRecallCandidate,
    HistoryRecallResponse,
    SurgicalCaseRecord,
)
from surgical_kit_recall.surgery_order_intake import SurgicalOrder

PAD_FEATURE = "<PAD_FEATURE>"


def compute_position_propensity(rank_position: int, gamma: float = 0.85) -> float:
    """计算曝光位置倾向概率 P(examine | rank) = 1 / (rank ^ gamma)，用于逆倾向纠偏。"""
    pos = max(1, int(rank_position))
    exp_gamma = max(0.0, float(gamma))
    return 1.0 / math.pow(float(pos), exp_gamma)


def _parse_case(raw: Mapping[str, Any]) -> SurgicalCaseRecord:
    ranks_raw = raw.get("display_ranks", {})
    ranks = {str(key).strip(): int(val) for key, val in ranks_raw.items()}
    return SurgicalCaseRecord(
        case_id=str(raw["case_id"]).strip(),
        anatomy=str(raw["anatomy"]).strip().lower(),
        approach=str(raw["approach"]).strip().lower(),
        requested_skus=tuple(str(sku).strip() for sku in raw.get("requested_skus", ())),
        dispatched_skus=tuple(str(sku).strip() for sku in raw.get("dispatched_skus", ())),
        display_ranks=ranks,
        used_in_or=tuple(str(sku).strip() for sku in raw.get("used_in_or", ())),
    )


class CaseHistoryRecallEngine:
    """基于历史手术术中真实消耗构建 IPS 纠偏共现表，支持严格批不变的动态 Padding 批召回。"""

    def __init__(
        self,
        cases: Sequence[Mapping[str, Any] | SurgicalCaseRecord],
        ips_gamma: float = 0.85,
        use_ips_debias: bool = True,
    ) -> None:
        self.ips_gamma = float(ips_gamma)
        self.use_ips_debias = bool(use_ips_debias)
        self.cases: tuple[SurgicalCaseRecord, ...] = tuple(
            item if isinstance(item, SurgicalCaseRecord) else _parse_case(item)
            for item in cases
        )
        self._feature_to_sku_weights: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self._sku_use_counts: dict[str, int] = defaultdict(int)
        self._sku_rank_totals: dict[str, int] = defaultdict(int)
        self._sku_ips_lifts: dict[str, list[float]] = defaultdict(list)
        self._build_cooccurrence_matrix()

    @classmethod
    def from_jsonl(
        cls,
        jsonl_path: str | Path,
        ips_gamma: float = 0.85,
        use_ips_debias: bool = True,
    ) -> "CaseHistoryRecallEngine":
        """从 JSONL 历史手术日志文件加载共现引擎。"""
        records: list[dict[str, Any]] = []
        with Path(jsonl_path).open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if stripped:
                    records.append(json.loads(stripped))
        return cls(records, ips_gamma=ips_gamma, use_ips_debias=use_ips_debias)

    def _build_cooccurrence_matrix(self) -> None:
        for record in self.cases:
            case_features = [
                f"anat:{record.anatomy}",
                f"appr:{record.anatomy}|{record.approach}",
            ]
            for req_sku in record.requested_skus:
                case_features.append(f"req:{req_sku}")

            used_set = set(record.used_in_or)
            for sku_code in used_set:
                rank_pos = max(1, int(record.display_ranks.get(sku_code, 1)))
                propensity = compute_position_propensity(rank_pos, gamma=self.ips_gamma)
                ips_weight = (1.0 / propensity) if self.use_ips_debias else 1.0
                # 截断最大逆倾向权重，避免极端长尾噪声放大失控
                clipped_weight = min(6.0, ips_weight)

                self._sku_use_counts[sku_code] += 1
                self._sku_rank_totals[sku_code] += rank_pos
                self._sku_ips_lifts[sku_code].append(clipped_weight)

                for feat in case_features:
                    base_mult = 1.6 if feat.startswith("req:") else (1.2 if feat.startswith("appr:") else 0.8)
                    self._feature_to_sku_weights[feat][sku_code] += base_mult * clipped_weight

    def _extract_order_features(self, order: SurgicalOrder) -> tuple[str, ...]:
        features = [
            f"anat:{order.anatomy}",
            f"appr:{order.anatomy}|{order.approach}",
            f"req:{order.requested_sku}",
        ]
        for token in order.note_tokens:
            features.append(f"note:{token}")
        return tuple(dict.fromkeys(features))

    def _infer_single_masked(
        self,
        order: SurgicalOrder,
        padded_features: Sequence[str],
        feature_mask: Sequence[int],
        top_k: int,
    ) -> HistoryRecallResponse:
        """在显式 feature_mask 控制下逐特征独立累加共现分，完全免疫 Padding 与批内其他样本。"""
        active_features = [
            feat for feat, flag in zip(padded_features, feature_mask) if flag == 1 and feat != PAD_FEATURE
        ]
        if not active_features or not self.cases:
            return HistoryRecallResponse(
                order_id=order.order_id,
                status="EMPTY_RECALL",
                empty_reason="NO_HISTORY_OR_FEATURES",
                active_feature_count=len(active_features),
                candidates=(),
            )

        # 仅累加当前申请单有效掩码内的特征权重，绝不引入批内均值或方差归一化
        sku_scores: dict[str, float] = defaultdict(float)
        matched_feature_count = 0
        for feat, flag in zip(padded_features, feature_mask):
            if flag != 1 or feat == PAD_FEATURE:
                continue
            postings = self._feature_to_sku_weights.get(feat)
            if not postings:
                continue
            matched_feature_count += 1
            for sku_code, weight in postings.items():
                sku_scores[sku_code] += weight

        if not sku_scores:
            return HistoryRecallResponse(
                order_id=order.order_id,
                status="EMPTY_RECALL",
                empty_reason="NO_COOCCURRING_CASES",
                active_feature_count=len(active_features),
                candidates=(),
            )

        denom = max(1.0, math.sqrt(float(matched_feature_count)))
        candidates: list[HistoryRecallCandidate] = []
        for sku_code, raw_sum in sku_scores.items():
            uses = max(1, self._sku_use_counts[sku_code])
            avg_rank = self._sku_rank_totals[sku_code] / float(uses)
            lifts = self._sku_ips_lifts[sku_code]
            avg_lift = sum(lifts) / float(len(lifts)) if lifts else 1.0
            candidates.append(
                HistoryRecallCandidate(
                    sku_code=sku_code,
                    ips_cooccur_score=raw_sum / denom,
                    raw_use_count=uses,
                    avg_display_rank=avg_rank,
                    propensity_lift=avg_lift,
                )
            )

        candidates.sort(key=lambda item: (-item.ips_cooccur_score, item.sku_code))
        return HistoryRecallResponse(
            order_id=order.order_id,
            status="OK",
            empty_reason="",
            active_feature_count=len(active_features),
            candidates=tuple(candidates[: max(1, int(top_k))]),
        )

    def recall_single(self, order: SurgicalOrder, top_k: int = 12) -> HistoryRecallResponse:
        """对单条手术申请单执行历史共现召回（batch=1）。"""
        feats = self._extract_order_features(order)
        mask = [1] * len(feats)
        return self._infer_single_masked(order, feats, mask, top_k=top_k)

    def recall_batch(
        self,
        orders: Sequence[SurgicalOrder],
        top_k: int = 12,
    ) -> HistoryRecallBatchResponse:
        """对混长短多条申请单执行动态 Padding 批召回，通过精确有效掩码保证与 batch=1 零偏差。"""
        if not orders:
            return HistoryRecallBatchResponse(
                batch_size=0,
                padded_feature_width=0,
                empty_order_count=0,
                responses=(),
            )

        feature_rows = [self._extract_order_features(order) for order in orders]
        max_width = max((len(row) for row in feature_rows), default=0)
        outputs: list[HistoryRecallResponse] = []
        empty_cnt = 0

        for order, row in zip(orders, feature_rows):
            pad_count = max_width - len(row)
            padded = list(row) + [PAD_FEATURE] * pad_count
            mask = [1] * len(row) + [0] * pad_count
            resp = self._infer_single_masked(order, padded, mask, top_k=top_k)
            if resp.status != "OK":
                empty_cnt += 1
            outputs.append(resp)

        return HistoryRecallBatchResponse(
            batch_size=len(orders),
            padded_feature_width=max_width,
            empty_order_count=empty_cnt,
            responses=tuple(outputs),
        )
