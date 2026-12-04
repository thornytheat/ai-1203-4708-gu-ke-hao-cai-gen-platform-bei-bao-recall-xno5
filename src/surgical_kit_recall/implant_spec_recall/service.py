"""M2 骨科植入物规格词项与尺寸参数倒排召回服务（含空集安全语义）。"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Any, Mapping, Sequence

from surgical_kit_recall.implant_spec_recall.schemas import (
    ImplantCatalogItem,
    RecallEvaluationSummary,
    SpecRecallCandidate,
    SpecRecallResponse,
)
from surgical_kit_recall.surgery_order_intake import SurgicalOrder


def _item_from_dict(raw: Mapping[str, Any]) -> ImplantCatalogItem:
    return ImplantCatalogItem(
        sku_code=str(raw["sku_code"]).strip(),
        license_no=str(raw["license_no"]).strip(),
        lot_code=str(raw.get("lot_code") or "").strip(),
        name=str(raw["name"]).strip(),
        anatomy=str(raw["anatomy"]).strip().lower(),
        approach=str(raw["approach"]).strip().lower(),
        diameter_mm=float(raw["diameter_mm"]),
        length_mm=float(raw["length_mm"]),
        material=str(raw.get("material") or "").strip(),
        tray_group=str(raw.get("tray_group") or "").strip(),
        compat_skus=tuple(str(code).strip() for code in raw.get("compat_skus", ())),
        sterile_expiry=str(raw.get("sterile_expiry") or "").strip(),
        tags=tuple(str(tag).strip() for tag in raw.get("tags", ())),
    )


def _extract_item_terms(item: ImplantCatalogItem) -> Counter[str]:
    counts: Counter[str] = Counter()
    counts[f"anatomy:{item.anatomy}"] += 4
    counts[f"approach:{item.approach}"] += 3
    counts[f"sku:{item.sku_code}"] += 6
    if item.material:
        counts[item.material.lower()] += 2
    for tag in item.tags:
        clean = tag.strip().lower()
        if not clean:
            continue
        counts[clean] += 3
        if len(clean) >= 2:
            for pos in range(len(clean) - 1):
                counts[clean[pos : pos + 2]] += 1
    return counts


class ImplantSpecRecallEngine:
    """基于解剖部位、手术入路、毫米尺寸容差与规格词项倒排表的第一路召回引擎。"""

    def __init__(self, catalog_entries: Sequence[Mapping[str, Any] | ImplantCatalogItem]) -> None:
        self.items: dict[str, ImplantCatalogItem] = {}
        self._postings: dict[str, list[tuple[str, int]]] = defaultdict(list)
        self._doc_freq: Counter[str] = Counter()
        self._doc_lengths: dict[str, int] = {}
        self._anatomy_index: dict[str, set[str]] = defaultdict(set)

        for entry in catalog_entries:
            item = entry if isinstance(entry, ImplantCatalogItem) else _item_from_dict(entry)
            self.items[item.sku_code] = item
            self._anatomy_index[item.anatomy].add(item.sku_code)
            terms = _extract_item_terms(item)
            self._doc_lengths[item.sku_code] = max(1, sum(terms.values()))
            for term, freq in terms.items():
                self._doc_freq[term] += 1
                self._postings[term].append((item.sku_code, freq))

        doc_count = len(self.items)
        self._avg_len = (
            sum(self._doc_lengths.values()) / float(doc_count) if doc_count > 0 else 1.0
        )

    def known_anatomies(self) -> frozenset[str]:
        """返回目录已知解剖部位集合，供下游 OOD 判定使用。"""
        return frozenset(self._anatomy_index.keys())

    def recall(self, order: SurgicalOrder, top_k: int = 12) -> SpecRecallResponse:
        """按解剖部位硬门槛、BM25 词项得分与直径/长度高斯相似度召回候选器械。"""
        if not self.items:
            return SpecRecallResponse(
                order_id=order.order_id,
                status="EMPTY_RECALL",
                empty_reason="CATALOG_EMPTY",
                candidates=(),
                scanned_count=0,
            )

        anatomy_pool = self._anatomy_index.get(order.anatomy, set())
        if not anatomy_pool:
            return SpecRecallResponse(
                order_id=order.order_id,
                status="EMPTY_RECALL",
                empty_reason=f"UNKNOWN_ANATOMY:{order.anatomy}",
                candidates=(),
                scanned_count=0,
            )

        query_terms: list[str] = [
            f"anatomy:{order.anatomy}",
            f"approach:{order.approach}",
            f"sku:{order.requested_sku}",
        ]
        query_terms.extend(order.note_tokens)
        dedup_terms = list(dict.fromkeys(query_terms))

        total_docs = len(self.items)
        tf_lookup: dict[str, dict[str, int]] = defaultdict(dict)
        for term in dedup_terms:
            for sku_code, freq in self._postings.get(term, ()):
                if sku_code in anatomy_pool:
                    tf_lookup[sku_code][term] = freq

        scored: list[SpecRecallCandidate] = []
        k1 = 1.5
        b_norm = 0.70

        for sku_code in sorted(anatomy_pool):
            item = self.items[sku_code]
            term_freqs = tf_lookup.get(sku_code, {})
            lexical = 0.0
            for term, freq in term_freqs.items():
                df_val = self._doc_freq.get(term, 0)
                idf = math.log(1.0 + (total_docs - df_val + 0.5) / (df_val + 0.5))
                doc_len = self._doc_lengths[sku_code]
                denom = freq + k1 * (1.0 - b_norm + b_norm * (doc_len / max(1.0, self._avg_len)))
                lexical += idf * (freq * (k1 + 1.0)) / denom

            # 直径与长度连续参数相似度：允许配套螺钉与主钢板长度存在差异，优先精确匹配主件
            diam_diff = abs(item.diameter_mm - order.target_diameter_mm)
            len_ratio = abs(item.length_mm - order.target_length_mm) / max(15.0, order.target_length_mm)
            diam_sim = math.exp(-0.5 * (diam_diff / 1.8) ** 2)
            len_sim = math.exp(-0.5 * (len_ratio / 0.85) ** 2)
            dim_score = 4.2 * diam_sim + 2.8 * len_sim
            if item.approach == order.approach:
                dim_score += 2.0
            if item.sku_code == order.requested_sku:
                dim_score += 5.5

            matched_tags = tuple(
                tag for tag in item.tags if tag.lower() in order.clinical_note.lower()
            )
            combined = lexical + dim_score
            scored.append(
                SpecRecallCandidate(
                    sku_code=item.sku_code,
                    license_no=item.license_no,
                    name=item.name,
                    anatomy=item.anatomy,
                    approach=item.approach,
                    raw_spec_score=combined,
                    lexical_component=lexical,
                    dimension_component=dim_score,
                    matched_tags=matched_tags,
                )
            )

        scored.sort(key=lambda cand: (-cand.raw_spec_score, cand.sku_code))
        capped = tuple(scored[: max(1, int(top_k))])
        if not capped:
            return SpecRecallResponse(
                order_id=order.order_id,
                status="EMPTY_RECALL",
                empty_reason="NO_CANDIDATE_PASSED_FILTER",
                candidates=(),
                scanned_count=len(anatomy_pool),
            )

        return SpecRecallResponse(
            order_id=order.order_id,
            status="OK",
            empty_reason="",
            candidates=capped,
            scanned_count=len(anatomy_pool),
        )


def evaluate_spec_recall_batch(
    responses: Sequence[SpecRecallResponse],
    ground_truth_skus: Mapping[str, Sequence[str]],
    cutoff_k: int = 5,
) -> RecallEvaluationSummary:
    """评估一批规格召回结果，显式处理空正样本与无命中查询以避免 0/0 崩溃或虚假高分。"""
    limit = max(1, int(cutoff_k))
    recalls: list[float] = []
    pr_aucs: list[float] = []
    empty_pos = 0
    empty_hit = 0
    total_tp = 0
    total_pred = 0
    total_pos = 0

    for resp in responses:
        positives = {code.strip() for code in ground_truth_skus.get(resp.order_id, ()) if code.strip()}
        predicted = [cand.sku_code for cand in resp.candidates[:limit]]
        if not positives:
            empty_pos += 1
            if not predicted:
                empty_hit += 1
            continue

        total_pos += len(positives)
        total_pred += len(predicted)
        if not predicted:
            empty_hit += 1
            recalls.append(0.0)
            pr_aucs.append(0.0)
            continue

        hits = 0
        prev_rec = 0.0
        area = 0.0
        for rank_idx, code in enumerate(predicted, start=1):
            if code in positives:
                hits += 1
                prec = hits / float(rank_idx)
                rec = hits / float(len(positives))
                area += prec * (rec - prev_rec)
                prev_rec = rec
        total_tp += hits
        recalls.append(hits / float(len(positives)))
        pr_aucs.append(area)

    evaluated = len(recalls)
    macro_recall = sum(recalls) / float(evaluated) if evaluated > 0 else 0.0
    macro_pr_auc = sum(pr_aucs) / float(evaluated) if evaluated > 0 else 0.0
    micro_p = total_tp / float(total_pred) if total_pred > 0 else 0.0
    micro_r = total_tp / float(total_pos) if total_pos > 0 else 0.0
    micro_f1 = (2.0 * micro_p * micro_r / (micro_p + micro_r)) if (micro_p + micro_r) > 0.0 else 0.0

    if not responses:
        status = "EMPTY_BATCH"
    elif evaluated == 0:
        status = "ALL_EMPTY_POSITIVES"
    elif empty_pos > 0:
        status = "PARTIAL_EMPTY_POSITIVES"
    else:
        status = "OK"

    return RecallEvaluationSummary(
        status=status,
        cutoff_k=limit,
        total_orders=len(responses),
        evaluated_orders=evaluated,
        empty_positive_orders=empty_pos,
        empty_hit_orders=empty_hit,
        macro_recall_at_k=macro_recall,
        macro_pr_auc=macro_pr_auc,
        micro_f1=micro_f1,
    )
