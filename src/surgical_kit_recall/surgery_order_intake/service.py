"""M1 手术跟台申请单接单服务：全列字符串前导零保形、参数核验与脏单隔离。"""

from __future__ import annotations

import csv
import math
import re
from datetime import date
from pathlib import Path
from typing import Any, Iterable

from surgical_kit_recall.surgery_order_intake.schemas import (
    OrderIntakeBatch,
    RejectedOrderRow,
    SurgicalOrder,
)

CODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
ASCII_TOKEN_PATTERN = re.compile(r"[a-z0-9]+")
CJK_RUN_PATTERN = re.compile(r"[\u4e00-\u9fff]+")


def preserve_leading_zero_code(raw_value: Any, field_name: str) -> tuple[bool, str, str]:
    """按字符串原样保形带前导零的器械/注册证/院内单号，严禁经 int() 转换截断前导零。"""
    if raw_value is None:
        return False, "", f"{field_name}_MISSING"
    if isinstance(raw_value, bool):
        return False, "", f"{field_name}_BOOL_FORBIDDEN"
    if isinstance(raw_value, int):
        return False, "", f"{field_name}_NUMERIC_TYPE_RISKS_ZERO_LOSS"
    if isinstance(raw_value, float):
        return False, "", f"{field_name}_FLOAT_TYPE_FORBIDDEN"

    text = str(raw_value).strip()
    if not text:
        return False, "", f"{field_name}_EMPTY"
    if not CODE_PATTERN.fullmatch(text):
        return False, "", f"{field_name}_ILLEGAL_FORMAT:{text}"
    return True, text, ""


def validate_iso_date(raw_value: Any) -> tuple[bool, str, str]:
    """校验手术排台日期是否为合法 YYYY-MM-DD 日历日期。"""
    text = "" if raw_value is None else str(raw_value).strip()
    if not text:
        return False, "", "SURGERY_DATE_EMPTY"
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return False, "", f"INVALID_SURGERY_DATE:{text}"
    return True, parsed.isoformat(), ""


def _parse_positive_float(raw_value: Any, min_bound: float, max_bound: float, label: str) -> tuple[bool, float, str]:
    text = "" if raw_value is None else str(raw_value).strip()
    if not text:
        return False, 0.0, f"{label}_EMPTY"
    try:
        numeric = float(text)
    except ValueError:
        return False, 0.0, f"{label}_NOT_NUMERIC:{text}"
    if not math.isfinite(numeric) or numeric < min_bound or numeric > max_bound:
        return False, 0.0, f"{label}_OUT_OF_BOUNDS:{numeric}"
    return True, numeric, ""


def _parse_quantity(raw_value: Any) -> tuple[bool, int, str]:
    text = "" if raw_value is None else str(raw_value).strip()
    if not text:
        return False, 0, "QUANTITY_EMPTY"
    if not re.fullmatch(r"[+-]?\d+", text):
        return False, 0, f"QUANTITY_NOT_INTEGER:{text}"
    qty = int(text)
    if qty <= 0 or qty > 200:
        return False, 0, f"QUANTITY_OUT_OF_RANGE:{qty}"
    return True, qty, ""


def _tokenize_clinical_note(note: str) -> tuple[str, ...]:
    tokens: list[str] = []
    lowered = note.lower()
    for match in ASCII_TOKEN_PATTERN.finditer(lowered):
        tokens.append(match.group(0))
    for match in CJK_RUN_PATTERN.finditer(note):
        segment = match.group(0)
        if len(segment) == 1:
            tokens.append(segment)
            continue
        if len(segment) <= 6:
            tokens.append(segment)
        for offset in range(len(segment) - 1):
            tokens.append(segment[offset : offset + 2])
    return tuple(dict.fromkeys(tokens))


class SurgeryOrderIntakeService:
    """解析并校验医院骨科跟台申请单 CSV 或 JSON 批次，隔离脏单并保形前导零编码。"""

    def __init__(
        self,
        diameter_bounds_mm: tuple[float, float] = (0.5, 40.0),
        length_bounds_mm: tuple[float, float] = (5.0, 600.0),
    ) -> None:
        self.diameter_bounds_mm = diameter_bounds_mm
        self.length_bounds_mm = length_bounds_mm

    def load_csv_rows(self, csv_path: str | Path) -> list[dict[str, str]]:
        """以全字符串形式读取 CSV，确保 008412/000931/004201 等编号不被自动转成整数。"""
        rows: list[dict[str, str]] = []
        with Path(csv_path).open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            for item in reader:
                if not any((val or "").strip() for val in item.values()):
                    continue
                rows.append({str(key): "" if val is None else str(val) for key, val in item.items()})
        return rows

    def intake_records(self, records: Iterable[dict[str, Any]]) -> OrderIntakeBatch:
        """批量校验申请单，保留前导零编码并将非法单据归入隔离清单。"""
        accepted: list[SurgicalOrder] = []
        rejected: list[RejectedOrderRow] = []

        for row_idx, raw in enumerate(records, start=1):
            raw_order_preview = str(raw.get("order_id", "")).strip()

            ok_oid, order_id, err_oid = preserve_leading_zero_code(raw.get("order_id"), "ORDER_ID")
            if not ok_oid:
                rejected.append(RejectedOrderRow(row_idx, raw_order_preview, "INVALID_ORDER_CODE", err_oid, dict(raw)))
                continue

            ok_hosp, hospital_code, err_hosp = preserve_leading_zero_code(raw.get("hospital_code"), "HOSPITAL_CODE")
            if not ok_hosp:
                rejected.append(RejectedOrderRow(row_idx, order_id, "INVALID_HOSPITAL_CODE", err_hosp, dict(raw)))
                continue

            ok_sku, req_sku, err_sku = preserve_leading_zero_code(raw.get("requested_sku"), "REQUESTED_SKU")
            if not ok_sku:
                rejected.append(RejectedOrderRow(row_idx, order_id, "INVALID_SKU_CODE", err_sku, dict(raw)))
                continue

            ok_lic, req_lic, err_lic = preserve_leading_zero_code(raw.get("requested_license"), "REQUESTED_LICENSE")
            if not ok_lic:
                rejected.append(RejectedOrderRow(row_idx, order_id, "INVALID_LICENSE_CODE", err_lic, dict(raw)))
                continue

            ok_dt, surgery_date, err_dt = validate_iso_date(raw.get("surgery_date"))
            if not ok_dt:
                rejected.append(RejectedOrderRow(row_idx, order_id, "INVALID_SURGERY_DATE", err_dt, dict(raw)))
                continue

            anatomy = str(raw.get("anatomy") or "").strip().lower()
            approach = str(raw.get("approach") or "").strip().lower()
            if not anatomy or not approach:
                rejected.append(
                    RejectedOrderRow(
                        row_idx,
                        order_id,
                        "MISSING_ANATOMY_OR_APPROACH",
                        "anatomy 与 approach 字段均不能为空",
                        dict(raw),
                    )
                )
                continue

            ok_diam, diameter_mm, err_diam = _parse_positive_float(
                raw.get("target_diameter_mm"),
                self.diameter_bounds_mm[0],
                self.diameter_bounds_mm[1],
                "TARGET_DIAMETER_MM",
            )
            if not ok_diam:
                rejected.append(RejectedOrderRow(row_idx, order_id, "INVALID_DIMENSION", err_diam, dict(raw)))
                continue

            ok_len, length_mm, err_len = _parse_positive_float(
                raw.get("target_length_mm"),
                self.length_bounds_mm[0],
                self.length_bounds_mm[1],
                "TARGET_LENGTH_MM",
            )
            if not ok_len:
                rejected.append(RejectedOrderRow(row_idx, order_id, "INVALID_DIMENSION", err_len, dict(raw)))
                continue

            ok_qty, quantity, err_qty = _parse_quantity(raw.get("quantity", "1"))
            if not ok_qty:
                rejected.append(RejectedOrderRow(row_idx, order_id, "INVALID_QUANTITY", err_qty, dict(raw)))
                continue

            note = str(raw.get("clinical_note") or "").strip()
            accepted.append(
                SurgicalOrder(
                    order_id=order_id,
                    surgery_date=surgery_date,
                    hospital_code=hospital_code,
                    anatomy=anatomy,
                    approach=approach,
                    requested_sku=req_sku,
                    requested_license=req_lic,
                    target_diameter_mm=diameter_mm,
                    target_length_mm=length_mm,
                    quantity=quantity,
                    clinical_note=note,
                    note_tokens=_tokenize_clinical_note(note),
                )
            )

        return OrderIntakeBatch(accepted=tuple(accepted), rejected=tuple(rejected))
