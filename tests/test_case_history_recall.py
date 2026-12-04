"""M4 历史手术跟台共现召回单元测试（覆盖 TRAP-53 与 TRAP-50 IPS 位置纠偏）。"""

from __future__ import annotations

import unittest
from pathlib import Path

from surgical_kit_recall.case_history_recall import (
    CaseHistoryRecallEngine,
    compute_position_propensity,
)
from surgical_kit_recall.surgery_order_intake import SurgeryOrderIntakeService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestCaseHistoryRecall(unittest.TestCase):
    """验证动态 Padding 批不变推理与 IPS 逆倾向位置纠偏效果。"""

    def setUp(self) -> None:
        self.engine = CaseHistoryRecallEngine.from_jsonl(
            SAMPLE_DIR / "surgical_cases_history.jsonl",
            ips_gamma=0.85,
            use_ips_debias=True,
        )
        self.intake = SurgeryOrderIntakeService()

    def test_trap53_batch_invariance_single_vs_mixed_length_batch_eight(self) -> None:
        # TRAP-53: batch=1 逐条调用与 batch=8 混长短临床备注拼批召回结果误差 <1e-6
        raw_orders = [
            {
                "order_id": "005001",
                "surgery_date": "2026-12-03",
                "hospital_code": "00105",
                "anatomy": "distal_femur",
                "approach": "lateral",
                "requested_sku": "008412",
                "requested_license": "000931",
                "target_diameter_mm": "4.5",
                "target_length_mm": "216.0",
                "quantity": "1",
                "clinical_note": "简短备注",
            },
            {
                "order_id": "005002",
                "surgery_date": "2026-12-03",
                "hospital_code": "00105",
                "anatomy": "distal_femur",
                "approach": "lateral",
                "requested_sku": "008412",
                "requested_license": "000931",
                "target_diameter_mm": "4.5",
                "target_length_mm": "216.0",
                "quantity": "1",
                "clinical_note": "股骨远端微创解剖锁定接骨板 9孔 钛合金 Ti6Al4V 备齐皮质骨螺钉 瞄准导向架 复位钳 套筒 工具盘",
            },
            {
                "order_id": "005003",
                "surgery_date": "2026-12-03",
                "hospital_code": "00105",
                "anatomy": "proximal_tibia",
                "approach": "anterolateral",
                "requested_sku": "001204",
                "requested_license": "000410",
                "target_diameter_mm": "3.5",
                "target_length_mm": "148.0",
                "quantity": "1",
                "clinical_note": "胫骨平台",
            },
            {
                "order_id": "005004",
                "surgery_date": "2026-12-03",
                "hospital_code": "00208",
                "anatomy": "lumbar_spine",
                "approach": "posterior",
                "requested_sku": "005301",
                "requested_license": "000701",
                "target_diameter_mm": "6.0",
                "target_length_mm": "45.0",
                "quantity": "4",
                "clinical_note": "腰椎后路椎弓根螺钉与预弯钛棒提拉复位",
            },
            {
                "order_id": "005005",
                "surgery_date": "2026-12-03",
                "hospital_code": "00208",
                "anatomy": "cranial_orbit",
                "approach": "transnasal",
                "requested_sku": "009999",
                "requested_license": "000999",
                "target_diameter_mm": "1.2",
                "target_length_mm": "12.0",
                "quantity": "1",
                "clinical_note": "未知部位",
            },
            {
                "order_id": "005006",
                "surgery_date": "2026-12-03",
                "hospital_code": "00105",
                "anatomy": "distal_femur",
                "approach": "lateral",
                "requested_sku": "008415",
                "requested_license": "000932",
                "target_diameter_mm": "5.0",
                "target_length_mm": "42.0",
                "quantity": "4",
                "clinical_note": "",
            },
            {
                "order_id": "005007",
                "surgery_date": "2026-12-03",
                "hospital_code": "00105",
                "anatomy": "proximal_tibia",
                "approach": "anterolateral",
                "requested_sku": "001204",
                "requested_license": "000410",
                "target_diameter_mm": "3.5",
                "target_length_mm": "148.0",
                "quantity": "1",
                "clinical_note": "外侧双排锁定板 排筏螺钉 软骨下支撑",
            },
            {
                "order_id": "005008",
                "surgery_date": "2026-12-03",
                "hospital_code": "00208",
                "anatomy": "lumbar_spine",
                "approach": "posterior",
                "requested_sku": "005301",
                "requested_license": "000701",
                "target_diameter_mm": "6.0",
                "target_length_mm": "45.0",
                "quantity": "2",
                "clinical_note": "L4-L5",
            },
        ]
        orders = self.intake.intake_records(raw_orders).accepted
        self.assertEqual(len(orders), 8)

        singles = [self.engine.recall_single(order) for order in orders]
        batched = self.engine.recall_batch(orders)
        self.assertEqual(batched.batch_size, 8)
        self.assertGreater(batched.padded_feature_width, 10)

        for single_resp, batch_resp in zip(singles, batched.responses):
            self.assertEqual(single_resp.status, batch_resp.status)
            self.assertEqual(len(single_resp.candidates), len(batch_resp.candidates))
            for c_single, c_batch in zip(single_resp.candidates, batch_resp.candidates):
                self.assertEqual(c_single.sku_code, c_batch.sku_code)
                self.assertLess(abs(c_single.ips_cooccur_score - c_batch.ips_cooccur_score), 1e-6)

    def test_trap50_ips_debias_lifts_tail_ranked_or_used_item(self) -> None:
        # TRAP-50: IPS 逆倾向纠偏显著提升历史上排在末尾但术中真实使用的配套件得分占比
        biased_engine = CaseHistoryRecallEngine.from_jsonl(
            SAMPLE_DIR / "surgical_cases_history.jsonl",
            ips_gamma=0.85,
            use_ips_debias=False,
        )
        order = self.intake.intake_records(
            self.intake.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv")
        ).accepted[0]
        no_ips = {c.sku_code: c.ips_cooccur_score for c in biased_engine.recall_single(order).candidates}
        with_ips = {c.sku_code: c.ips_cooccur_score for c in self.engine.recall_single(order).candidates}

        # 008420 历史展示位次在 5-6 位，008412 在第 1 位；IPS 纠偏后 008420 相对 008412 的得分比显著提高
        ratio_no_ips = no_ips["008420"] / no_ips["008412"]
        ratio_with_ips = with_ips["008420"] / with_ips["008412"]
        self.assertGreater(ratio_with_ips, ratio_no_ips * 2.0)

    def test_empty_history_or_unknown_anatomy_returns_empty_recall(self) -> None:
        empty_engine = CaseHistoryRecallEngine([])
        orders = self.intake.intake_records(
            self.intake.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv")
        ).accepted
        self.assertEqual(empty_engine.recall_single(orders[0]).status, "EMPTY_RECALL")
        ood_order = next(order for order in orders if order.order_id == "004204")
        self.assertEqual(self.engine.recall_single(ood_order).status, "EMPTY_RECALL")

    def test_empty_batch_returns_zero_size_response(self) -> None:
        batch_resp = self.engine.recall_batch([])
        self.assertEqual(batch_resp.batch_size, 0)
        self.assertEqual(batch_resp.padded_feature_width, 0)

    def test_from_jsonl_loads_sample_case_history(self) -> None:
        self.assertEqual(len(self.engine.cases), 6)

    def test_propensity_monotonically_decreases_with_rank(self) -> None:
        p1 = compute_position_propensity(1, gamma=0.85)
        p3 = compute_position_propensity(3, gamma=0.85)
        p6 = compute_position_propensity(6, gamma=0.85)
        self.assertAlmostEqual(p1, 1.0, places=6)
        self.assertGreater(p1, p3)
        self.assertGreater(p3, p6)


if __name__ == "__main__":
    unittest.main()
