"""M7 无菌配包台账持久化与原子 JSON 导出服务。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from surgical_kit_recall.kit_rank_fuser import FusedKitPlan
from surgical_kit_recall.license_ban_enforcer import LicenseBanSnapshot
from surgical_kit_recall.sterile_dispatch_log.schemas import (
    DispatchLedgerAudit,
    DispatchReceiptVerification,
    SterileDispatchEntry,
)
from surgical_kit_recall.vault_storage import (
    SterileVault,
    atomic_export_json,
    canonical_sha256,
    utc_iso_now,
)


class SterileDispatchLogService:
    """持久化每次跟台配包结果、固化停售快照哈希并原子导出无菌配包 JSON 凭证。"""

    def __init__(self, vault: SterileVault, export_dir: str | Path) -> None:
        self.vault = vault
        self.export_dir = Path(export_dir)
        self.export_dir.mkdir(parents=True, exist_ok=True)

    def record_dispatch(
        self,
        plan: FusedKitPlan,
        ban_snapshot: LicenseBanSnapshot,
        packer_name: str = "center_packer",
    ) -> SterileDispatchEntry:
        """将配包计划写入 SQLite 台账并原子落盘 JSON 凭证，严格校验停售快照哈希绑定。"""
        if plan.ban_snapshot_hash != ban_snapshot.snapshot_hash:
            raise ValueError(
                f"BAN_SNAPSHOT_HASH_MISMATCH:{plan.ban_snapshot_hash}!={ban_snapshot.snapshot_hash}"
            )

        dispatch_id = f"DSP-{uuid.uuid4().hex[:12].upper()}"
        dispatched_utc = utc_iso_now()
        body_payload: dict[str, Any] = {
            "packer_name": packer_name.strip() or "center_packer",
            "plan": plan.to_dict(),
            "ban_snapshot_meta": {
                "snapshot_id": ban_snapshot.snapshot_id,
                "snapshot_hash": ban_snapshot.snapshot_hash,
                "policy_version": ban_snapshot.policy_version,
                "rule_count": len(ban_snapshot.rules),
                "overlap_count": len(ban_snapshot.overlaps),
            },
        }
        receipt_sha = canonical_sha256(body_payload)

        envelope = {
            "dispatch_id": dispatch_id,
            "order_id": plan.order_id,
            "hospital_code": plan.hospital_code,
            "surgery_date": plan.surgery_date,
            "ban_snapshot_hash": plan.ban_snapshot_hash,
            "ban_policy_version": plan.ban_policy_version,
            "fusion_config_digest": plan.fusion_config_digest,
            "receipt_sha256": receipt_sha,
            "dispatched_utc": dispatched_utc,
            "payload": body_payload,
        }
        out_file = self.export_dir / f"{plan.surgery_date}_{plan.order_id}_{dispatch_id}.json"
        written_path = atomic_export_json(out_file, envelope)

        with self.vault.transaction() as conn:
            conn.execute(
                """
                INSERT INTO sterile_dispatches
                (dispatch_id, order_id, hospital_code, surgery_date,
                 ban_snapshot_hash, ban_policy_version, fusion_config_digest,
                 ood_rejected, approved_count, blocked_count,
                 receipt_path, receipt_sha256, payload_json, dispatched_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dispatch_id,
                    plan.order_id,
                    plan.hospital_code,
                    plan.surgery_date,
                    plan.ban_snapshot_hash,
                    plan.ban_policy_version,
                    plan.fusion_config_digest,
                    1 if plan.ood_rejected else 0,
                    len(plan.approved_items),
                    len(plan.blocked_items),
                    str(written_path),
                    receipt_sha,
                    json.dumps(body_payload, ensure_ascii=False),
                    dispatched_utc,
                ),
            )

        return SterileDispatchEntry(
            dispatch_id=dispatch_id,
            order_id=plan.order_id,
            hospital_code=plan.hospital_code,
            surgery_date=plan.surgery_date,
            ban_snapshot_hash=plan.ban_snapshot_hash,
            ban_policy_version=plan.ban_policy_version,
            fusion_config_digest=plan.fusion_config_digest,
            ood_rejected=plan.ood_rejected,
            approved_count=len(plan.approved_items),
            blocked_count=len(plan.blocked_items),
            receipt_path=str(written_path),
            receipt_sha256=receipt_sha,
            payload=body_payload,
            dispatched_utc=dispatched_utc,
        )

    def _row_to_entry(self, row: dict[str, Any]) -> SterileDispatchEntry:
        return SterileDispatchEntry(
            dispatch_id=str(row["dispatch_id"]),
            order_id=str(row["order_id"]),
            hospital_code=str(row["hospital_code"]),
            surgery_date=str(row["surgery_date"]),
            ban_snapshot_hash=str(row["ban_snapshot_hash"]),
            ban_policy_version=str(row["ban_policy_version"]),
            fusion_config_digest=str(row["fusion_config_digest"]),
            ood_rejected=bool(int(row["ood_rejected"])),
            approved_count=int(row["approved_count"]),
            blocked_count=int(row["blocked_count"]),
            receipt_path=str(row["receipt_path"]),
            receipt_sha256=str(row["receipt_sha256"]),
            payload=json.loads(str(row["payload_json"])),
            dispatched_utc=str(row["dispatched_utc"]),
        )

    def find_dispatch(self, dispatch_id: str) -> SterileDispatchEntry | None:
        """按配包凭证编号查询单条台账。"""
        row = self.vault.fetch_one(
            "SELECT * FROM sterile_dispatches WHERE dispatch_id = ?",
            (dispatch_id,),
        )
        return self._row_to_entry(row) if row is not None else None

    def list_dispatches(
        self,
        order_id: str | None = None,
        ban_snapshot_hash: str | None = None,
        limit: int = 50,
    ) -> list[SterileDispatchEntry]:
        """按申请单号或停售快照哈希筛选历史配包台账。"""
        predicates: list[str] = []
        params: list[Any] = []
        if order_id:
            predicates.append("order_id = ?")
            params.append(order_id.strip())
        if ban_snapshot_hash:
            predicates.append("ban_snapshot_hash = ?")
            params.append(ban_snapshot_hash.strip())
        sql = "SELECT * FROM sterile_dispatches"
        if predicates:
            sql += " WHERE " + " AND ".join(predicates)
        sql += " ORDER BY rowid DESC LIMIT ?"
        params.append(max(1, int(limit)))
        return [self._row_to_entry(item) for item in self.vault.fetch_all(sql, tuple(params))]

    def verify_receipt(self, dispatch_id: str) -> DispatchReceiptVerification:
        """核验磁盘原子 JSON 凭证文件存在、未被篡改且停售快照哈希与数据库完全一致。"""
        entry = self.find_dispatch(dispatch_id)
        if entry is None:
            return DispatchReceiptVerification(
                dispatch_id=dispatch_id,
                receipt_path="",
                valid=False,
                file_present=False,
                json_readable=False,
                sha256_matched=False,
                ban_hash_matched=False,
                diagnostic="DISPATCH_NOT_FOUND",
            )

        path = Path(entry.receipt_path)
        if not path.is_file():
            return DispatchReceiptVerification(
                dispatch_id=dispatch_id,
                receipt_path=entry.receipt_path,
                valid=False,
                file_present=False,
                json_readable=False,
                sha256_matched=False,
                ban_hash_matched=False,
                diagnostic="RECEIPT_FILE_MISSING",
            )

        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return DispatchReceiptVerification(
                dispatch_id=dispatch_id,
                receipt_path=entry.receipt_path,
                valid=False,
                file_present=True,
                json_readable=False,
                sha256_matched=False,
                ban_hash_matched=False,
                diagnostic=f"RECEIPT_CORRUPT_JSON:{exc}",
            )

        payload = doc.get("payload") if isinstance(doc, dict) else None
        if not isinstance(payload, dict):
            return DispatchReceiptVerification(
                dispatch_id=dispatch_id,
                receipt_path=entry.receipt_path,
                valid=False,
                file_present=True,
                json_readable=True,
                sha256_matched=False,
                ban_hash_matched=False,
                diagnostic="RECEIPT_MISSING_PAYLOAD",
            )

        recomputed_sha = canonical_sha256(payload)
        sha_ok = recomputed_sha == entry.receipt_sha256 and doc.get("receipt_sha256") == entry.receipt_sha256
        ban_ok = str(doc.get("ban_snapshot_hash", "")) == entry.ban_snapshot_hash
        valid = sha_ok and ban_ok
        return DispatchReceiptVerification(
            dispatch_id=dispatch_id,
            receipt_path=entry.receipt_path,
            valid=valid,
            file_present=True,
            json_readable=True,
            sha256_matched=sha_ok,
            ban_hash_matched=ban_ok,
            diagnostic="OK" if valid else "RECEIPT_DIGEST_OR_BAN_HASH_MISMATCH",
        )

    def audit_ledger(self) -> DispatchLedgerAudit:
        """对全部历史配包台账与原子 JSON 凭证执行批量一致性审计。"""
        entries = self.list_dispatches(limit=1000)
        ready = sum(1 for item in entries if not item.ood_rejected and item.approved_count > 0)
        ood_cnt = sum(1 for item in entries if item.ood_rejected)
        blocked_sum = sum(item.blocked_count for item in entries)
        ban_hashes = {item.ban_snapshot_hash for item in entries}

        intact = 0
        broken = 0
        for item in entries:
            check = self.verify_receipt(item.dispatch_id)
            if check.valid:
                intact += 1
            else:
                broken += 1

        return DispatchLedgerAudit(
            total_dispatches=len(entries),
            ready_dispatches=ready,
            ood_rejected_dispatches=ood_cnt,
            total_blocked_skus=blocked_sum,
            distinct_ban_snapshots=len(ban_hashes),
            intact_receipts=intact,
            broken_receipts=broken,
        )
