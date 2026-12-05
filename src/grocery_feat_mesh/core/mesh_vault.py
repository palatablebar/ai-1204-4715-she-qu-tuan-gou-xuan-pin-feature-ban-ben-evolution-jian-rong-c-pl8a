"""SQLite WAL state store shared via explicit records across mesh subsystems."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class VaultConflictError(RuntimeError):
    """Raised when an optimistic-lock mutation observes a stale lock_version."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


SCHEMA_DDL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS feature_contracts (
    contract_id TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT NOT NULL,
    fields_json TEXT NOT NULL,
    schema_fingerprint TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    lock_version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (contract_id, schema_version)
);

CREATE TABLE IF NOT EXISTS order_logs (
    order_id TEXT PRIMARY KEY,
    captain_id TEXT NOT NULL,
    buyer_id TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    event_ts TEXT NOT NULL,
    gmv_fen INTEGER NOT NULL,
    redeemed INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_order_logs_captain_ts
    ON order_logs (captain_id, event_ts);

CREATE TABLE IF NOT EXISTS feature_cache (
    cache_key TEXT PRIMARY KEY,
    captain_id TEXT NOT NULL,
    contract_id TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    schema_fingerprint TEXT NOT NULL,
    transform_digest TEXT NOT NULL,
    as_of TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_epoch REAL NOT NULL,
    ttl_seconds INTEGER NOT NULL,
    invalidated INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_feature_cache_captain
    ON feature_cache (captain_id, contract_id);

CREATE TABLE IF NOT EXISTS cushion_switches (
    switch_key TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    timeout_budget_ms REAL NOT NULL,
    max_missing_ratio REAL NOT NULL,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    lock_version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    opened_at_epoch REAL NOT NULL DEFAULT 0.0,
    region TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS static_fallback_items (
    sku_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    region TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'all',
    hot_score REAL NOT NULL,
    unit_price_fen INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS lineage_vouchers (
    voucher_id TEXT PRIMARY KEY,
    captain_id TEXT NOT NULL,
    contract_id TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    schema_fingerprint TEXT NOT NULL,
    transform_digest TEXT NOT NULL,
    cache_status TEXT NOT NULL,
    serving_mode TEXT NOT NULL,
    fallback_reason TEXT NOT NULL DEFAULT '',
    top_skus_json TEXT NOT NULL,
    voucher_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    stale_age_seconds REAL NOT NULL DEFAULT 0.0,
    circuit_phase TEXT NOT NULL DEFAULT ''
);
"""


class MeshVault:
    """Thread-safe SQLite WAL repository coordinating cross-module state."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self._db_path,
            check_same_thread=False,
            timeout=15.0,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA_DDL)
            self._migrate_legacy_columns()

    def _migrate_legacy_columns(self) -> None:
        """Add per-region/self-healing and voucher columns to legacy vaults without dropping state."""
        cushion_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(cushion_switches)")}
        if "opened_at_epoch" not in cushion_cols:
            self._conn.execute(
                "ALTER TABLE cushion_switches ADD COLUMN opened_at_epoch REAL NOT NULL DEFAULT 0.0"
            )
        if "region" not in cushion_cols:
            self._conn.execute(
                "ALTER TABLE cushion_switches ADD COLUMN region TEXT NOT NULL DEFAULT ''"
            )
        voucher_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(lineage_vouchers)")}
        if "stale_age_seconds" not in voucher_cols:
            self._conn.execute(
                "ALTER TABLE lineage_vouchers ADD COLUMN stale_age_seconds REAL NOT NULL DEFAULT 0.0"
            )
        if "circuit_phase" not in voucher_cols:
            self._conn.execute(
                "ALTER TABLE lineage_vouchers ADD COLUMN circuit_phase TEXT NOT NULL DEFAULT ''"
            )

    @property
    def db_path(self) -> str:
        return self._db_path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    # ---- Feature Contracts ----

    def insert_contract(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO feature_contracts (
                    contract_id, schema_version, effective_from, effective_to,
                    fields_json, schema_fingerprint, description, status,
                    lock_version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["contract_id"],
                    record["schema_version"],
                    record["effective_from"],
                    record["effective_to"],
                    json.dumps(record["fields"], ensure_ascii=False, sort_keys=True),
                    record["schema_fingerprint"],
                    record.get("description", ""),
                    record.get("status", "active"),
                    int(record.get("lock_version", 1)),
                    record.get("updated_at") or utc_now_iso(),
                ),
            )

    def fetch_contracts(self, contract_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if contract_id is None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM feature_contracts
                    ORDER BY contract_id ASC, effective_from ASC, schema_version ASC
                    """
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM feature_contracts
                    WHERE contract_id = ?
                    ORDER BY effective_from ASC, schema_version ASC
                    """,
                    (contract_id,),
                ).fetchall()
            return [self._row_to_contract(r) for r in rows]

    def fetch_contract(self, contract_id: str, schema_version: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM feature_contracts
                WHERE contract_id = ? AND schema_version = ?
                """,
                (contract_id, schema_version),
            ).fetchone()
            return self._row_to_contract(row) if row else None

    def upgrade_contract_cas(
        self,
        contract_id: str,
        from_version: str,
        expected_lock_version: int,
        new_record: dict[str, Any],
        retire_previous: bool = True,
    ) -> dict[str, Any]:
        """Atomically verify expected lock_version on source contract and insert new version."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    SELECT lock_version, status FROM feature_contracts
                    WHERE contract_id = ? AND schema_version = ?
                    """,
                    (contract_id, from_version),
                ).fetchone()
                if cur is None:
                    raise KeyError(f"Contract not found: {contract_id}@{from_version}")
                actual_lock = int(cur["lock_version"])
                if actual_lock != expected_lock_version:
                    raise VaultConflictError(
                        f"Stale lock_version for {contract_id}@{from_version}: "
                        f"expected={expected_lock_version}, actual={actual_lock}"
                    )
                next_lock = actual_lock + 1
                now_ts = utc_now_iso()
                prev_status = "superseded" if retire_previous else cur["status"]
                updated = self._conn.execute(
                    """
                    UPDATE feature_contracts
                    SET status = ?, lock_version = ?, updated_at = ?
                    WHERE contract_id = ? AND schema_version = ? AND lock_version = ?
                    """,
                    (prev_status, next_lock, now_ts, contract_id, from_version, expected_lock_version),
                )
                if updated.rowcount != 1:
                    raise VaultConflictError("Concurrent update detected during contract CAS upgrade")

                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO feature_contracts (
                        contract_id, schema_version, effective_from, effective_to,
                        fields_json, schema_fingerprint, description, status,
                        lock_version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_record["contract_id"],
                        new_record["schema_version"],
                        new_record["effective_from"],
                        new_record["effective_to"],
                        json.dumps(new_record["fields"], ensure_ascii=False, sort_keys=True),
                        new_record["schema_fingerprint"],
                        new_record.get("description", ""),
                        "active",
                        next_lock,
                        now_ts,
                    ),
                )
                self._conn.execute("COMMIT")
                out = self.fetch_contract(new_record["contract_id"], new_record["schema_version"])
                assert out is not None
                return out
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _row_to_contract(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "contract_id": row["contract_id"],
            "schema_version": row["schema_version"],
            "effective_from": row["effective_from"],
            "effective_to": row["effective_to"],
            "fields": json.loads(row["fields_json"]),
            "schema_fingerprint": row["schema_fingerprint"],
            "description": row["description"],
            "status": row["status"],
            "lock_version": int(row["lock_version"]),
            "updated_at": row["updated_at"],
        }

    # ---- Order Logs (for Point-in-Time Extraction) ----

    def upsert_order_logs(self, logs: list[dict[str, Any]]) -> int:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                count = 0
                for item in logs:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO order_logs (
                            order_id, captain_id, buyer_id, sku_id,
                            event_ts, gmv_fen, redeemed
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item["order_id"],
                            item["captain_id"],
                            item["buyer_id"],
                            item["sku_id"],
                            item["event_ts"],
                            int(item["gmv_fen"]),
                            1 if item.get("redeemed", True) else 0,
                        ),
                    )
                    count += 1
                self._conn.execute("COMMIT")
                return count
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def fetch_order_logs(self, captain_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT order_id, captain_id, buyer_id, sku_id, event_ts, gmv_fen, redeemed
                FROM order_logs
                WHERE captain_id = ?
                ORDER BY event_ts ASC, order_id ASC
                """,
                (captain_id,),
            ).fetchall()
            return [
                {
                    "order_id": r["order_id"],
                    "captain_id": r["captain_id"],
                    "buyer_id": r["buyer_id"],
                    "sku_id": r["sku_id"],
                    "event_ts": r["event_ts"],
                    "gmv_fen": int(r["gmv_fen"]),
                    "redeemed": bool(r["redeemed"]),
                }
                for r in rows
            ]

    # ---- Feature Cache ----

    def put_feature_cache(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO feature_cache (
                    cache_key, captain_id, contract_id, schema_version,
                    schema_fingerprint, transform_digest, as_of,
                    payload_json, created_epoch, ttl_seconds, invalidated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["cache_key"],
                    entry["captain_id"],
                    entry["contract_id"],
                    entry["schema_version"],
                    entry["schema_fingerprint"],
                    entry["transform_digest"],
                    entry["as_of"],
                    json.dumps(entry["payload"], ensure_ascii=False, sort_keys=True),
                    float(entry["created_epoch"]),
                    int(entry["ttl_seconds"]),
                    int(entry.get("invalidated", 0)),
                ),
            )

    def get_feature_cache(self, cache_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM feature_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            return self._row_to_cache(row) if row else None

    def list_feature_cache(self, captain_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if captain_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM feature_cache ORDER BY created_epoch DESC, cache_key ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM feature_cache
                    WHERE captain_id = ?
                    ORDER BY created_epoch DESC, cache_key ASC
                    """,
                    (captain_id,),
                ).fetchall()
            return [self._row_to_cache(r) for r in rows]

    def invalidate_cache_by_contract(
        self, contract_id: str, keep_schema_version: str, keep_transform_digest: str
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE feature_cache
                SET invalidated = 1
                WHERE contract_id = ?
                  AND invalidated = 0
                  AND (schema_version != ? OR transform_digest != ?)
                """,
                (contract_id, keep_schema_version, keep_transform_digest),
            )
            return int(cur.rowcount)

    @staticmethod
    def _row_to_cache(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "cache_key": row["cache_key"],
            "captain_id": row["captain_id"],
            "contract_id": row["contract_id"],
            "schema_version": row["schema_version"],
            "schema_fingerprint": row["schema_fingerprint"],
            "transform_digest": row["transform_digest"],
            "as_of": row["as_of"],
            "payload": json.loads(row["payload_json"]),
            "created_epoch": float(row["created_epoch"]),
            "ttl_seconds": int(row["ttl_seconds"]),
            "invalidated": bool(row["invalidated"]),
        }

    # ---- Timeout Cushion Switches & Static Fallback Catalog ----

    def ensure_cushion_switch(
        self,
        switch_key: str,
        timeout_budget_ms: float = 180.0,
        max_missing_ratio: float = 0.35,
        region: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cushion_switches WHERE switch_key = ?",
                (switch_key,),
            ).fetchone()
            if row is None:
                now_ts = utc_now_iso()
                self._conn.execute(
                    """
                    INSERT INTO cushion_switches (
                        switch_key, mode, timeout_budget_ms, max_missing_ratio,
                        consecutive_failures, reason, lock_version, updated_at,
                        opened_at_epoch, region
                    ) VALUES (?, 'normal', ?, ?, 0, 'initialized', 1, ?, 0.0, ?)
                    """,
                    (switch_key, float(timeout_budget_ms), float(max_missing_ratio), now_ts, region),
                )
                row = self._conn.execute(
                    "SELECT * FROM cushion_switches WHERE switch_key = ?",
                    (switch_key,),
                ).fetchone()
            assert row is not None
            return self._row_to_switch(row)

    def update_cushion_switch_cas(
        self,
        switch_key: str,
        expected_lock_version: int,
        mode: str,
        timeout_budget_ms: float,
        max_missing_ratio: float,
        consecutive_failures: int,
        reason: str,
        opened_at_epoch: float | None = None,
        region: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "SELECT lock_version, opened_at_epoch, region FROM cushion_switches WHERE switch_key = ?",
                    (switch_key,),
                ).fetchone()
                if cur is None:
                    raise KeyError(f"Cushion switch not found: {switch_key}")
                actual = int(cur["lock_version"])
                if actual != expected_lock_version:
                    raise VaultConflictError(
                        f"Stale lock_version for switch {switch_key}: "
                        f"expected={expected_lock_version}, actual={actual}"
                    )
                next_lock = actual + 1
                now_ts = utc_now_iso()
                next_opened = float(cur["opened_at_epoch"]) if opened_at_epoch is None else float(opened_at_epoch)
                next_region = str(cur["region"]) if region is None else str(region)
                res = self._conn.execute(
                    """
                    UPDATE cushion_switches
                    SET mode = ?, timeout_budget_ms = ?, max_missing_ratio = ?,
                        consecutive_failures = ?, reason = ?, lock_version = ?, updated_at = ?,
                        opened_at_epoch = ?, region = ?
                    WHERE switch_key = ? AND lock_version = ?
                    """,
                    (
                        mode,
                        float(timeout_budget_ms),
                        float(max_missing_ratio),
                        int(consecutive_failures),
                        reason,
                        next_lock,
                        now_ts,
                        next_opened,
                        next_region,
                        switch_key,
                        expected_lock_version,
                    ),
                )
                if res.rowcount != 1:
                    raise VaultConflictError("Concurrent update detected on cushion switch")
                self._conn.execute("COMMIT")
                row = self._conn.execute(
                    "SELECT * FROM cushion_switches WHERE switch_key = ?",
                    (switch_key,),
                ).fetchone()
                assert row is not None
                return self._row_to_switch(row)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _row_to_switch(row: sqlite3.Row) -> dict[str, Any]:
        key_set = set(row.keys())
        return {
            "switch_key": row["switch_key"],
            "mode": row["mode"],
            "timeout_budget_ms": float(row["timeout_budget_ms"]),
            "max_missing_ratio": float(row["max_missing_ratio"]),
            "consecutive_failures": int(row["consecutive_failures"]),
            "reason": row["reason"],
            "lock_version": int(row["lock_version"]),
            "updated_at": row["updated_at"],
            "opened_at_epoch": float(row["opened_at_epoch"]) if "opened_at_epoch" in key_set else 0.0,
            "region": str(row["region"]) if "region" in key_set else "",
        }

    def list_cushion_switches(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM cushion_switches ORDER BY switch_key ASC"
            ).fetchall()
            return [self._row_to_switch(r) for r in rows]

    def upsert_static_fallback_items(self, items: list[dict[str, Any]]) -> int:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                count = 0
                for item in items:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO static_fallback_items (
                            sku_id, title, region, tier, hot_score, unit_price_fen
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item["sku_id"],
                            item["title"],
                            item["region"],
                            item.get("tier", "all"),
                            float(item["hot_score"]),
                            int(item["unit_price_fen"]),
                        ),
                    )
                    count += 1
                self._conn.execute("COMMIT")
                return count
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def fetch_static_fallback_items(self, region: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if region is None:
                rows = self._conn.execute(
                    "SELECT * FROM static_fallback_items ORDER BY hot_score DESC, sku_id ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM static_fallback_items
                    WHERE region = ? OR region = 'all'
                    ORDER BY hot_score DESC, sku_id ASC
                    """,
                    (region,),
                ).fetchall()
            return [
                {
                    "sku_id": r["sku_id"],
                    "title": r["title"],
                    "region": r["region"],
                    "tier": r["tier"],
                    "hot_score": float(r["hot_score"]),
                    "unit_price_fen": int(r["unit_price_fen"]),
                }
                for r in rows
            ]

    # ---- Lineage Vouchers ----

    def insert_lineage_voucher(self, voucher: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO lineage_vouchers (
                    voucher_id, captain_id, contract_id, schema_version,
                    schema_fingerprint, transform_digest, cache_status,
                    serving_mode, fallback_reason, top_skus_json,
                    voucher_digest, created_at, stale_age_seconds, circuit_phase
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    voucher["voucher_id"],
                    voucher["captain_id"],
                    voucher["contract_id"],
                    voucher["schema_version"],
                    voucher["schema_fingerprint"],
                    voucher["transform_digest"],
                    voucher["cache_status"],
                    voucher["serving_mode"],
                    voucher.get("fallback_reason", ""),
                    json.dumps(voucher["top_skus"], ensure_ascii=False),
                    voucher["voucher_digest"],
                    voucher.get("created_at") or utc_now_iso(),
                    float(voucher.get("stale_age_seconds", 0.0) or 0.0),
                    voucher.get("circuit_phase", ""),
                ),
            )

    def fetch_lineage_vouchers(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM lineage_vouchers
                ORDER BY created_at DESC, voucher_id DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            col_set = {name for name in rows[0].keys()} if rows else set()
            return [
                {
                    "voucher_id": r["voucher_id"],
                    "captain_id": r["captain_id"],
                    "contract_id": r["contract_id"],
                    "schema_version": r["schema_version"],
                    "schema_fingerprint": r["schema_fingerprint"],
                    "transform_digest": r["transform_digest"],
                    "cache_status": r["cache_status"],
                    "serving_mode": r["serving_mode"],
                    "fallback_reason": r["fallback_reason"],
                    "top_skus": json.loads(r["top_skus_json"]),
                    "voucher_digest": r["voucher_digest"],
                    "created_at": r["created_at"],
                    "stale_age_seconds": float(r["stale_age_seconds"]) if "stale_age_seconds" in col_set else 0.0,
                    "circuit_phase": str(r["circuit_phase"]) if "circuit_phase" in col_set else "",
                }
                for r in rows
            ]
