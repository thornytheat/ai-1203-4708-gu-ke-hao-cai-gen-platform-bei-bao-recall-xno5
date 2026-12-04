"""M2 骨科植入物规格参数倒排召回单元测试（覆盖 TRAP-43）。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from surgical_kit_recall.implant_spec_recall import (
    ImplantSpecRecallEngine,
    SpecRecallResponse,
    evaluate_spec_recall_batch,
)
from surgical_kit_recall.surgery_order_intake import SurgeryOrderIntakeService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestImplantSpecRecall(unittest.TestCase):
    """验证规格词项与毫米参数召回、空召回与空正样本批评估安全性。"""

    def setUp(self) -> None:
        self.catalog = json.loads((SAMPLE_DIR / "implant_catalog.json").read_text(encoding="utf-8"))
        self.engine = ImplantSpecRecallEngine(self.catalog)
        intake = SurgeryOrderIntakeService()
        self.orders = intake.intake_records(
            intake.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv")
        ).accepted

    def test_trap43_unknown_anatomy_and_empty_catalog_safe_return(self) -> None:
        # TRAP-43: 未知解剖部位或空目录不抛除零异常，显式返回 EMPTY_RECALL 状态与原因码
        ood_order = next(order for order in self.orders if order.order_id == "004204")
        resp = self.engine.recall(ood_order)
        self.assertEqual(resp.status, "EMPTY_RECALL")
        self.assertIn("UNKNOWN_ANATOMY", resp.empty_reason)
        self.assertEqual(len(resp.candidates), 0)

        empty_engine = ImplantSpecRecallEngine([])
        empty_resp = empty_engine.recall(self.orders[0])
        self.assertEqual(empty_resp.status, "EMPTY_RECALL")
        self.assertEqual(empty_resp.empty_reason, "CATALOG_EMPTY")

    def test_trap43_empty_positive_batch_eval_no_zero_division(self) -> None:
        # TRAP-43: 混合有效正样本与空正样本订单时不除零崩溃并精确统计空集数量
        responses = [self.engine.recall(order) for order in self.orders[:3]]
        truth = {
            "004201": ["008412", "008415"],
            "004202": [],
            "004203": ["005301"],
        }
        summary = evaluate_spec_recall_batch(responses, truth, cutoff_k=5)
        self.assertEqual(summary.status, "PARTIAL_EMPTY_POSITIVES")
        self.assertEqual(summary.evaluated_orders, 2)
        self.assertEqual(summary.empty_positive_orders, 1)
        self.assertGreater(summary.macro_recall_at_k, 0.9)
        self.assertGreater(summary.macro_pr_auc, 0.8)

    def test_trap43_all_empty_positives_no_fake_high_score(self) -> None:
        # TRAP-43: 全负样本桶下返回 ALL_EMPTY_POSITIVES 且所有指标为 0.0
        empty_resps = [
            SpecRecallResponse("O-1", "EMPTY_RECALL", "UNKNOWN_ANATOMY:x", (), 0),
            SpecRecallResponse("O-2", "EMPTY_RECALL", "UNKNOWN_ANATOMY:y", (), 0),
        ]
        summary = evaluate_spec_recall_batch(empty_resps, {"O-1": [], "O-2": []}, cutoff_k=5)
        self.assertEqual(summary.status, "ALL_EMPTY_POSITIVES")
        self.assertEqual(summary.empty_positive_orders, 2)
        self.assertEqual(summary.empty_hit_orders, 2)
        self.assertEqual(summary.macro_recall_at_k, 0.0)
        self.assertEqual(summary.micro_f1, 0.0)

    def test_distal_femur_order_ranks_requested_sku_first(self) -> None:
        femur_order = next(order for order in self.orders if order.order_id == "004201")
        resp = self.engine.recall(femur_order)
        self.assertEqual(resp.status, "OK")
        self.assertEqual(resp.candidates[0].sku_code, "008412")
        self.assertGreaterEqual(len(resp.candidates), 3)

    def test_dimension_similarity_prefers_matching_diameter_and_length(self) -> None:
        intake = SurgeryOrderIntakeService()
        screw_order = intake.intake_records(
            [
                {
                    "order_id": "004888",
                    "surgery_date": "2026-12-03",
                    "hospital_code": "00105",
                    "anatomy": "distal_femur",
                    "approach": "lateral",
                    "requested_sku": "008415",
                    "requested_license": "000932",
                    "target_diameter_mm": "5.0",
                    "target_length_mm": "42.0",
                    "quantity": "6",
                    "clinical_note": "自攻皮质骨锁定螺钉",
                }
            ]
        ).accepted[0]
        resp = self.engine.recall(screw_order)
        self.assertEqual(resp.candidates[0].sku_code, "008415")

    def test_known_anatomies_exposes_catalog_coverage(self) -> None:
        anatomies = self.engine.known_anatomies()
        self.assertEqual(anatomies, frozenset({"distal_femur", "proximal_tibia", "lumbar_spine"}))


if __name__ == "__main__":
    unittest.main()
