"""M1 手术排台跟台申请单解析与前导零保形单元测试（覆盖 TRAP-08）。"""

from __future__ import annotations

import unittest
from pathlib import Path

from surgical_kit_recall.surgery_order_intake import (
    SurgeryOrderIntakeService,
    preserve_leading_zero_code,
    validate_iso_date,
)

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestSurgeryOrderIntake(unittest.TestCase):
    """验证带前导零的器械/注册证/院内编码全程保形与脏单隔离。"""

    def test_trap08_csv_preserves_leading_zeros_in_codes(self) -> None:
        # TRAP-08: 004201 / 00105 / 008412 / 000931 等带前导零编码不得因数值化丢失前导零
        svc = SurgeryOrderIntakeService()
        rows = svc.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv")
        batch = svc.intake_records(rows)
        self.assertEqual(len(batch.accepted), 4)
        first = batch.accepted[0]
        self.assertEqual(first.order_id, "004201")
        self.assertEqual(first.hospital_code, "00105")
        self.assertEqual(first.requested_sku, "008412")
        self.assertEqual(first.requested_license, "000931")
        self.assertTrue(first.requested_sku.startswith("00"))
        self.assertTrue(first.requested_license.startswith("000"))

    def test_trap08_numeric_int_rejected_to_prevent_zero_loss(self) -> None:
        # TRAP-08: 传入整型编号（前导零已在调用方丢失）时显式拒绝，防止错账静默入库
        ok, _, reason = preserve_leading_zero_code(8412, "REQUESTED_SKU")
        self.assertFalse(ok)
        self.assertIn("NUMERIC_TYPE_RISKS_ZERO_LOSS", reason)

        ok_str, val_str, err_str = preserve_leading_zero_code("008412", "REQUESTED_SKU")
        self.assertTrue(ok_str)
        self.assertEqual(val_str, "008412")
        self.assertEqual(err_str, "")

    def test_mixed_csv_quarantines_bad_date_and_missing_anatomy(self) -> None:
        svc = SurgeryOrderIntakeService()
        batch = svc.intake_records(svc.load_csv_rows(SAMPLE_DIR / "orthopedic_orders_mixed.csv"))
        self.assertEqual(len(batch.rejected), 2)
        by_id = {item.raw_order_id: item.error_code for item in batch.rejected}
        self.assertEqual(by_id["004205"], "INVALID_SURGERY_DATE")
        self.assertEqual(by_id["004206"], "MISSING_ANATOMY_OR_APPROACH")

    def test_dimension_and_quantity_bounds_validation(self) -> None:
        svc = SurgeryOrderIntakeService()
        batch = svc.intake_records(
            [
                {
                    "order_id": "004901",
                    "surgery_date": "2026-12-03",
                    "hospital_code": "00105",
                    "anatomy": "distal_femur",
                    "approach": "lateral",
                    "requested_sku": "008412",
                    "requested_license": "000931",
                    "target_diameter_mm": "-4.5",
                    "target_length_mm": "216.0",
                    "quantity": "1",
                },
                {
                    "order_id": "004902",
                    "surgery_date": "2026-12-03",
                    "hospital_code": "00105",
                    "anatomy": "distal_femur",
                    "approach": "lateral",
                    "requested_sku": "008412",
                    "requested_license": "000931",
                    "target_diameter_mm": "4.5",
                    "target_length_mm": "216.0",
                    "quantity": "0",
                },
            ]
        )
        self.assertEqual(len(batch.accepted), 0)
        codes = {item.raw_order_id: item.error_code for item in batch.rejected}
        self.assertEqual(codes["004901"], "INVALID_DIMENSION")
        self.assertEqual(codes["004902"], "INVALID_QUANTITY")

    def test_clinical_note_tokenization_extracts_zh_and_ascii(self) -> None:
        svc = SurgeryOrderIntakeService()
        batch = svc.intake_records(
            [
                {
                    "order_id": "004903",
                    "surgery_date": "2026-12-03",
                    "hospital_code": "00105",
                    "anatomy": "distal_femur",
                    "approach": "lateral",
                    "requested_sku": "008412",
                    "requested_license": "000931",
                    "target_diameter_mm": "4.5",
                    "target_length_mm": "216.0",
                    "quantity": "2",
                    "clinical_note": "Ti6Al4V 股骨远端锁定板",
                }
            ]
        )
        self.assertEqual(len(batch.accepted), 1)
        tokens = batch.accepted[0].note_tokens
        self.assertIn("ti6al4v", tokens)
        self.assertIn("股骨", tokens)
        self.assertIn("锁定", tokens)

    def test_invalid_code_characters_and_dates_rejected(self) -> None:
        ok_code, _, _ = preserve_leading_zero_code("00 84!2", "REQUESTED_SKU")
        self.assertFalse(ok_code)
        ok_date, _, err_dt = validate_iso_date("2026-02-30")
        self.assertFalse(ok_date)
        self.assertIn("INVALID_SURGERY_DATE", err_dt)


if __name__ == "__main__":
    unittest.main()
