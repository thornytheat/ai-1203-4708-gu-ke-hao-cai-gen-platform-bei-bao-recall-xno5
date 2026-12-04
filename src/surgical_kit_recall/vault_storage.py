"""基于 SQLite WAL 模式的骨科器械停售规则与无菌配包台账存储引擎。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

VAULT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ban_rule_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_hash TEXT NOT NULL UNIQUE,
    policy_version TEXT NOT NULL,
    rule_count INTEGER NOT NULL,
    overlap_count INTEGER NOT NULL,
    rules_json TEXT NOT NULL,
    overlaps_json TEXT NOT NULL,
    created_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sterile_dispatches (
    dispatch_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    hospital_code TEXT NOT NULL,
    surgery_date TEXT NOT NULL,
    ban_snapshot_hash TEXT NOT NULL,
    ban_policy_version TEXT NOT NULL,
    fusion_config_digest TEXT NOT NULL,
    ood_rejected INTEGER NOT NULL,
    approved_count INTEGER NOT NULL,
    blocked_count INTEGER NOT NULL,
    receipt_path TEXT NOT NULL,
    receipt_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    dispatched_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dispatches_order
ON sterile_dispatches(order_id, dispatched_utc);

CREATE INDEX IF NOT EXISTS idx_dispatches_ban_hash
ON sterile_dispatches(ban_snapshot_hash);

-- M8 排台备包入口固化的当次推荐顺位（每申请单一条，不可变）
CREATE TABLE IF NOT EXISTS recommendation_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    order_id TEXT NOT NULL UNIQUE,
    hospital_code TEXT NOT NULL,
    surgery_date TEXT NOT NULL,
    anatomy TEXT NOT NULL,
    approach TEXT NOT NULL,
    requested_sku TEXT NOT NULL,
    history_version_no INTEGER NOT NULL,
    ban_snapshot_hash TEXT NOT NULL,
    fusion_config_digest TEXT NOT NULL,
    displayed_skus_json TEXT NOT NULL,
    display_ranks_json TEXT NOT NULL,
    created_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reco_snapshots_batch
ON recommendation_snapshots(batch_id);

-- M8 耗用回传事件流水（仅追加，event_id 幂等键）
CREATE TABLE IF NOT EXISTS consumption_event_journal (
    event_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    sku_code TEXT NOT NULL,
    event_type TEXT NOT NULL,
    source_type TEXT NOT NULL,
    quantity INTEGER,
    used INTEGER,
    voucher_aligned INTEGER NOT NULL,
    expected_revision INTEGER,
    new_revision INTEGER NOT NULL,
    decision TEXT NOT NULL,
    decision_reason TEXT NOT NULL,
    was_displayed INTEGER NOT NULL,
    is_recommendation_hit INTEGER NOT NULL,
    history_version_after INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    recorded_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_consumption_journal_order
ON consumption_event_journal(order_id, sku_code);

-- M8 耗用行最新态（更正以新 revision 追加，旧 revision 保留审计）
CREATE TABLE IF NOT EXISTS consumption_lines (
    order_id TEXT NOT NULL,
    sku_code TEXT NOT NULL,
    revision INTEGER NOT NULL,
    source_type TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    used INTEGER NOT NULL,
    voucher_aligned INTEGER NOT NULL,
    display_rank INTEGER,
    was_displayed INTEGER NOT NULL,
    recall_status TEXT NOT NULL,
    is_recommendation_hit INTEGER NOT NULL,
    hold_reason TEXT NOT NULL,
    admitted_version INTEGER,
    last_event_id TEXT NOT NULL,
    updated_utc TEXT NOT NULL,
    PRIMARY KEY (order_id, sku_code, revision)
);

-- M8 不可变历史版本（append-only，版本内容全量快照，保证任意旧版本可重建召回引擎）
CREATE TABLE IF NOT EXISTS history_versions (
    version_no INTEGER PRIMARY KEY,
    parent_version_no INTEGER NOT NULL,
    trigger_event_id TEXT,
    cases_json TEXT NOT NULL,
    case_count INTEGER NOT NULL,
    version_hash TEXT NOT NULL,
    created_utc TEXT NOT NULL
);

-- M8 排台批次对历史版本的钉选（批次内全部单据共用同一版历史）
CREATE TABLE IF NOT EXISTS recall_batch_pins (
    batch_id TEXT PRIMARY KEY,
    pinned_version_no INTEGER NOT NULL,
    pinned_version_hash TEXT NOT NULL,
    order_ids_json TEXT NOT NULL,
    created_utc TEXT NOT NULL
);

-- M8 单据耗用确认态（确认后迟到的旧耗用上报不得覆盖）
CREATE TABLE IF NOT EXISTS order_consumption_confirmations (
    order_id TEXT PRIMARY KEY,
    confirmed INTEGER NOT NULL,
    via_event_id TEXT NOT NULL,
    confirmed_utc TEXT NOT NULL
);
"""


def utc_iso_now() -> str:
    """返回精确到秒的 UTC ISO-8601 时间戳。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def canonical_sha256(obj: Any) -> str:
    """对任意 JSON 可序列化对象计算规范化 SHA-256 摘要。"""
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def atomic_export_json(target_file: str | Path, content: dict[str, Any]) -> Path:
    """通过同目录临时文件落盘、fsync 与 os.replace 原子替换，保障导出 JSON 完整无半写。"""
    destination = Path(target_file)
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(content, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, staging_name = tempfile.mkstemp(
        prefix=".sterile_receipt_",
        suffix=".tmp",
        dir=str(destination.parent),
    )
    staging_path = Path(staging_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging_path, destination)
    except Exception:
        staging_path.unlink(missing_ok=True)
        raise
    return destination


class SterileVault:
    """线程安全的 SQLite WAL 持久化封装，供禁售快照与无菌配包日志共享使用。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._mutex = threading.RLock()
        self._initialize_tables()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=20.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=4000;")
        return conn

    def _initialize_tables(self) -> None:
        with self._mutex:
            conn = self._connect()
            try:
                conn.executescript(VAULT_SCHEMA_SQL)
                conn.commit()
            finally:
                conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """开启受锁保护的事务会话，异常自动回滚。"""
        with self._mutex:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def fetch_all(self, query_sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """只读查询并返回所有命中行字典。"""
        with self._mutex:
            conn = self._connect()
            try:
                rows = conn.execute(query_sql, params).fetchall()
                return [dict(item) for item in rows]
            finally:
                conn.close()

    def fetch_one(self, query_sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        """只读查询并返回首行字典或 None。"""
        items = self.fetch_all(query_sql, params)
        return items[0] if items else None

    def journal_mode(self) -> str:
        """查询当前 SQLite 日志模式以验证 WAL 生效。"""
        row = self.fetch_one("PRAGMA journal_mode;")
        if row is None:
            return "unknown"
        return str(next(iter(row.values()))).lower()
