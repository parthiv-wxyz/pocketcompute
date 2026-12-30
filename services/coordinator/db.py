"""Small SQLite persistence layer for coordinator identity and pairing state."""

from __future__ import annotations

import hmac
import json
import logging
import math
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 3
ACTIVE_PAIRING_STATUSES: tuple[str, ...] = ("pending", "approved")
TERMINAL_PAIRING_STATUSES: tuple[str, ...] = ("expired", "rejected", "claimed")
AVAILABILITY_STATES: tuple[str, ...] = ("pending", "active", "paused")
EXECUTION_LOADS: tuple[str, ...] = ("idle", "busy", "unknown")
DEFAULT_RENEWAL_GRACE_SECONDS = 60.0
DEFAULT_RENEWAL_MAX_RETRIES = 3

RenewalOutcome = Literal[
    "renewed",
    "retried",
    "expired",
    "revoked",
    "grace_expired",
    "retry_limit_exceeded",
    "idempotency_mismatch",
]


@dataclass(frozen=True)
class RenewalResult:
    outcome: RenewalOutcome
    session_id: str | None = None
    grace_until: datetime | None = None

    @property
    def succeeded(self) -> bool:
        return self.outcome in ("renewed", "retried")

    @property
    def is_retry(self) -> bool:
        return self.outcome == "retried"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def encode_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def decode_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_utc_timestamp(raw_value: str | None) -> datetime | None:
    if raw_value is None:
        return None
    try:
        parsed = decode_time(raw_value)
    except ValueError:
        return None
    if parsed is None:
        return None
    return _to_utc(parsed)


def _is_expired_timestamp(raw_value: str | None, now: datetime) -> bool:
    expires_at = _parse_utc_timestamp(raw_value)
    if expires_at is None:
        return True
    return expires_at <= _to_utc(now)


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._trace_writes_since_prune = 0
        self.initialize()

    def _open_connection(
        self,
        *,
        isolation_level: str | None = "",
        foreign_keys: bool = True,
    ) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=isolation_level)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute(f"PRAGMA foreign_keys = {'ON' if foreign_keys else 'OFF'}")
        return connection

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self._open_connection(isolation_level="", foreign_keys=True)
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.close()

    @contextmanager
    def immediate_transaction(self, *, foreign_keys: bool = True) -> Iterator[sqlite3.Connection]:
        """Open an explicit BEGIN IMMEDIATE transaction for atomic check-and-write."""
        with self._lock:
            connection = self._open_connection(isolation_level=None, foreign_keys=foreign_keys)
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                if connection.in_transaction:
                    connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            finally:
                if not foreign_keys:
                    try:
                        connection.execute("PRAGMA foreign_keys = ON")
                    finally:
                        connection.close()
                else:
                    connection.close()

    def get_schema_version(self) -> int:
        with self.connection() as connection:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])

    def initialize(self) -> None:
        with self._lock:
            connection = self._open_connection(isolation_level=None, foreign_keys=True)
            try:
                mode_row = connection.execute("PRAGMA journal_mode = WAL").fetchone()
                mode = str(mode_row[0]).lower() if mode_row is not None else "unknown"
                if mode != "wal":
                    logger.warning("SQLite journal_mode is %s (expected wal) for %s", mode, self.path)
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            finally:
                connection.close()

            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Unsupported database schema version {version} (maximum supported: {SCHEMA_VERSION})"
                )
            if version < 1:
                self._migrate_v0_to_v1()
            if version < 2:
                self._migrate_v1_to_v2()
            if version < 3:
                self._migrate_v2_to_v3()
            self._ensure_execution_traces_table()

    def _ensure_execution_traces_table(self) -> None:
        """Create bounded observability table on both fresh and existing v3 databases."""
        with self.immediate_transaction(foreign_keys=True) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS execution_traces (
                    trace_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    work_unit_id TEXT,
                    attempt_id TEXT,
                    node_id TEXT,
                    handler_id TEXT,
                    handler_version TEXT,
                    stage TEXT NOT NULL,
                    status TEXT,
                    duration_ms REAL,
                    correlation_id TEXT,
                    occurred_at TEXT NOT NULL,
                    metadata_json TEXT,
                    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_execution_traces_task ON execution_traces(task_id, trace_id)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_execution_traces_occurred ON execution_traces(occurred_at)"
            )

    def _migrate_v0_to_v1(self) -> None:
        """Create/upgrade base schema to version 1 atomically without executescript()."""
        rebuilt_legacy = False
        needs_fk_removal = False
        needs_claimed_status = False
        preserved_rows = 0
        with self.immediate_transaction(foreign_keys=False) as connection:
            current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if current_version >= 1:
                return
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS nodes (
                    node_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('coordinator', 'worker', 'hybrid')),
                    agent_version TEXT NOT NULL,
                    protocol_version TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'available', 'busy', 'paused', 'offline')),
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS pairing_requests (
                    request_id TEXT PRIMARY KEY,
                    node_id TEXT NOT NULL,
                    node_payload TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired', 'claimed')),
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    capability_json TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    node_id TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked_at TEXT,
                    revoked_reason TEXT,
                    FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS capability_profiles (
                    node_id TEXT PRIMARY KEY,
                    profile_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
                )
                """
            )
            self._ensure_column(connection, "pairing_requests", "capability_json", "TEXT")
            self._ensure_column(connection, "sessions", "revoked_reason", "TEXT")

            row = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'pairing_requests'"
            ).fetchone()
            table_sql = row["sql"] if row is not None and row["sql"] is not None else ""
            fk_rows = connection.execute("PRAGMA foreign_key_list(pairing_requests)").fetchall()
            needs_fk_removal = bool(fk_rows) or "FOREIGN KEY" in table_sql.upper()
            needs_claimed_status = "'claimed'" not in table_sql.lower()
            if needs_fk_removal or needs_claimed_status:
                preserved_rows = self._rebuild_pairing_requests_in_tx(connection)
                rebuilt_legacy = True

            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_pairing_requests_node ON pairing_requests(node_id)"
            )
            connection.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_pairing_per_node
                ON pairing_requests(node_id) WHERE status IN ('pending', 'approved')"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_node ON sessions(node_id)"
            )
            connection.execute("PRAGMA user_version = 1")

        if rebuilt_legacy:
            logger.info(
                "Migrated legacy pairing_requests table schema (removed_fk=%s, added_claimed=%s, preserved_rows=%d)",
                needs_fk_removal,
                needs_claimed_status,
                preserved_rows,
            )

    @staticmethod
    def _rebuild_pairing_requests_in_tx(connection: sqlite3.Connection) -> int:
        columns = {r["name"] for r in connection.execute("PRAGMA table_info(pairing_requests)")}
        capability_expr = "capability_json" if "capability_json" in columns else "NULL"
        expected_count = int(connection.execute("SELECT COUNT(*) FROM pairing_requests").fetchone()[0])
        connection.execute("DROP TABLE IF EXISTS pairing_requests_new")
        connection.execute(
            """CREATE TABLE pairing_requests_new (
                request_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                node_payload TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired', 'claimed')),
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                capability_json TEXT
            )"""
        )
        connection.execute(
            f"""INSERT INTO pairing_requests_new
            (request_id, node_id, node_payload, token_hash, status, created_at, expires_at, capability_json)
            SELECT request_id, node_id, node_payload, token_hash, status, created_at, expires_at, {capability_expr}
            FROM pairing_requests"""
        )
        migrated_count = int(connection.execute("SELECT COUNT(*) FROM pairing_requests_new").fetchone()[0])
        if migrated_count != expected_count:
            raise RuntimeError(
                f"pairing_requests migration row-count mismatch: expected {expected_count}, got {migrated_count}"
            )
        connection.execute("DROP TABLE pairing_requests")
        connection.execute("ALTER TABLE pairing_requests_new RENAME TO pairing_requests")
        return expected_count

    def _migrate_v1_to_v2(self) -> None:
        """Add renewal-grace tracking columns on sessions and state separation columns on nodes."""
        with self.immediate_transaction() as connection:
            current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if current_version >= 2:
                return

            self._ensure_column(connection, "sessions", "replaced_by_session_id", "TEXT")
            self._ensure_column(connection, "sessions", "replaces_session_id", "TEXT")
            self._ensure_column(connection, "sessions", "renewal_grace_until", "TEXT")
            self._ensure_column(connection, "sessions", "renewal_key_hash", "TEXT")
            self._ensure_column(
                connection, "sessions", "renewal_retry_count", "INTEGER NOT NULL DEFAULT 0"
            )
            self._ensure_column(connection, "sessions", "confirmed_at", "TEXT")

            added_availability = self._ensure_column(
                connection,
                "nodes",
                "availability_state",
                "TEXT NOT NULL DEFAULT 'active' CHECK (availability_state IN ('pending', 'active', 'paused'))",
            )
            added_execution_load = self._ensure_column(
                connection,
                "nodes",
                "execution_load",
                "TEXT NOT NULL DEFAULT 'unknown' CHECK (execution_load IN ('idle', 'busy', 'unknown'))",
            )
            if added_availability:
                connection.execute(
                    """UPDATE nodes SET availability_state = CASE
                        WHEN status = 'pending' THEN 'pending'
                        WHEN status = 'paused' THEN 'paused'
                        ELSE 'active'
                    END"""
                )
            if added_execution_load:
                connection.execute(
                    """UPDATE nodes SET execution_load = CASE
                        WHEN status = 'busy' THEN 'busy'
                        WHEN status = 'pending' THEN 'unknown'
                        ELSE 'idle'
                    END"""
                )

            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_replaced_by ON sessions(replaced_by_session_id)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_replaces ON sessions(replaces_session_id)"
            )
            connection.execute("PRAGMA user_version = 2")

    def _migrate_v2_to_v3(self) -> None:
        """Add Stage 4 persistent workload tables (tasks, work_units, work_attempts, node_handlers)."""
        with self.immediate_transaction() as connection:
            current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if current_version >= 3:
                return

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS node_handlers (
                    node_id TEXT NOT NULL,
                    handler_id TEXT NOT NULL,
                    handler_version TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (node_id, handler_id, handler_version),
                    FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    handler_id TEXT NOT NULL,
                    handler_version TEXT NOT NULL,
                    parameters_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (
                        status IN ('CREATED', 'QUEUED', 'ASSIGNED', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED', 'EXPIRED')
                    ),
                    total_units INTEGER NOT NULL CHECK (total_units >= 1),
                    completed_units INTEGER NOT NULL DEFAULT 0 CHECK (completed_units >= 0),
                    failed_units INTEGER NOT NULL DEFAULT 0 CHECK (failed_units >= 0),
                    deadline_at TEXT NOT NULL,
                    lease_seconds INTEGER NOT NULL CHECK (lease_seconds >= 5),
                    max_attempts INTEGER NOT NULL CHECK (max_attempts >= 1),
                    result_sha256 TEXT,
                    aggregated_summary_json TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS work_units (
                    work_unit_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    unit_index INTEGER NOT NULL CHECK (unit_index >= 0),
                    payload_json TEXT NOT NULL,
                    input_sha256 TEXT NOT NULL,
                    target_role TEXT NOT NULL DEFAULT 'any' CHECK (target_role IN ('any', 'windows', 'android')),
                    status TEXT NOT NULL CHECK (
                        status IN ('CREATED', 'QUEUED', 'ASSIGNED', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED', 'EXPIRED')
                    ),
                    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
                    max_attempts INTEGER NOT NULL CHECK (max_attempts >= 1),
                    current_attempt_id TEXT,
                    assigned_node_id TEXT,
                    lease_expires_at TEXT,
                    progress_percent INTEGER NOT NULL DEFAULT 0 CHECK (progress_percent >= 0 AND progress_percent <= 100),
                    result_sha256 TEXT,
                    result_json TEXT,
                    completed_by_node_id TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    UNIQUE (task_id, unit_index),
                    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS work_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    work_unit_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
                    status TEXT NOT NULL CHECK (
                        status IN ('ASSIGNED', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED', 'EXPIRED')
                    ),
                    lease_expires_at TEXT NOT NULL,
                    progress_percent INTEGER NOT NULL DEFAULT 0 CHECK (progress_percent >= 0 AND progress_percent <= 100),
                    result_sha256 TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    duration_ms INTEGER,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    UNIQUE (work_unit_id, attempt_number),
                    FOREIGN KEY (work_unit_id) REFERENCES work_units(work_unit_id) ON DELETE CASCADE,
                    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, created_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_units_task_status ON work_units(task_id, status, unit_index)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_units_assigned_node ON work_units(assigned_node_id, status)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_attempts_unit ON work_attempts(work_unit_id, attempt_number)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_attempts_node ON work_attempts(node_id, status)"
            )
            connection.execute("PRAGMA user_version = 3")

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection,
        table: str,
        column: str,
        column_definition: str,
    ) -> bool:
        columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
        if column in columns:
            return False
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_definition}")
        return True

    def create_pairing_request(
        self,
        request_id: str,
        node_id: str,
        node_payload: dict[str, Any],
        token_hash: str,
        created_at: datetime,
        expires_at: datetime,
        capability_profile: dict[str, Any] | None = None,
    ) -> None:
        encoded_capability = (
            json.dumps(capability_profile, separators=(",", ":"))
            if capability_profile is not None
            else None
        )
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO pairing_requests
                (request_id, node_id, node_payload, token_hash, status, created_at, expires_at, capability_json)
                VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)""",
                (
                    request_id,
                    node_id,
                    json.dumps(node_payload, separators=(",", ":")),
                    token_hash,
                    encode_time(created_at),
                    encode_time(expires_at),
                    encoded_capability,
                ),
            )

    def get_pairing_request(self, request_id: str) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute(
                "SELECT * FROM pairing_requests WHERE request_id = ?", (request_id,)
            ).fetchone()

    def _expire_stale_pairings_in_tx(self, connection: sqlite3.Connection, now: datetime) -> int:
        placeholders = ", ".join("?" for _ in ACTIVE_PAIRING_STATUSES)
        rows = connection.execute(
            f"SELECT request_id, expires_at FROM pairing_requests WHERE status IN ({placeholders})",
            ACTIVE_PAIRING_STATUSES,
        ).fetchall()
        expired_ids = [
            row["request_id"]
            for row in rows
            if _is_expired_timestamp(row["expires_at"], now)
        ]
        if not expired_ids:
            return 0
        id_placeholders = ", ".join("?" for _ in expired_ids)
        cursor = connection.execute(
            f"UPDATE pairing_requests SET status = 'expired' "
            f"WHERE status IN ({placeholders}) AND request_id IN ({id_placeholders})",
            (*ACTIVE_PAIRING_STATUSES, *expired_ids),
        )
        return cursor.rowcount

    def create_pairing_request_atomic(
        self,
        request_id: str,
        node_id: str,
        node_payload: dict[str, Any],
        token_hash: str,
        created_at: datetime,
        expires_at: datetime,
        *,
        max_active: int,
        capability_profile: dict[str, Any] | None = None,
    ) -> Literal["created", "limit_reached", "exists"]:
        """Atomically expire stale requests, enforce limits, and create a pending request."""
        encoded_capability = (
            json.dumps(capability_profile, separators=(",", ":"))
            if capability_profile is not None
            else None
        )
        placeholders = ", ".join("?" for _ in ACTIVE_PAIRING_STATUSES)
        with self.immediate_transaction() as connection:
            self._expire_stale_pairings_in_tx(connection, created_at)
            active_rows = connection.execute(
                f"SELECT node_id, expires_at FROM pairing_requests WHERE status IN ({placeholders})",
                ACTIVE_PAIRING_STATUSES,
            ).fetchall()
            live_rows = [
                row for row in active_rows if not _is_expired_timestamp(row["expires_at"], created_at)
            ]
            if len(live_rows) >= max_active:
                return "limit_reached"
            if any(row["node_id"] == node_id for row in live_rows):
                return "exists"
            connection.execute(
                """INSERT INTO pairing_requests
                (request_id, node_id, node_payload, token_hash, status, created_at, expires_at, capability_json)
                VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)""",
                (
                    request_id,
                    node_id,
                    json.dumps(node_payload, separators=(",", ":")),
                    token_hash,
                    encode_time(created_at),
                    encode_time(expires_at),
                    encoded_capability,
                ),
            )
            return "created"

    def list_pairing_requests(
        self,
        statuses: tuple[str, ...] = ACTIVE_PAIRING_STATUSES,
        now: datetime | None = None,
    ) -> list[sqlite3.Row]:
        if not statuses:
            return []
        placeholders = ", ".join("?" for _ in statuses)
        with self.connection() as connection:
            rows = list(
                connection.execute(
                    f"SELECT * FROM pairing_requests WHERE status IN ({placeholders}) "
                    "ORDER BY created_at ASC",
                    statuses,
                )
            )
        if now is None:
            return rows
        active_set = set(ACTIVE_PAIRING_STATUSES)
        return [
            row
            for row in rows
            if row["status"] not in active_set or not _is_expired_timestamp(row["expires_at"], now)
        ]

    def cleanup_expired_pairings(self, now: datetime) -> int:
        with self.immediate_transaction() as connection:
            return self._expire_stale_pairings_in_tx(connection, now)

    def prune_terminal_pairings(self, before: datetime) -> int:
        """Delete expired/rejected/claimed pairing requests whose expiry (or creation) is <= before."""
        cutoff = _to_utc(before)
        placeholders = ", ".join("?" for _ in TERMINAL_PAIRING_STATUSES)
        with self.immediate_transaction() as connection:
            rows = connection.execute(
                f"SELECT request_id, expires_at, created_at FROM pairing_requests "
                f"WHERE status IN ({placeholders})",
                TERMINAL_PAIRING_STATUSES,
            ).fetchall()
            to_delete: list[str] = []
            for row in rows:
                ts = _parse_utc_timestamp(row["expires_at"]) or _parse_utc_timestamp(row["created_at"])
                if ts is not None and ts <= cutoff:
                    to_delete.append(row["request_id"])
            if not to_delete:
                return 0
            id_placeholders = ", ".join("?" for _ in to_delete)
            cursor = connection.execute(
                f"DELETE FROM pairing_requests WHERE status IN ({placeholders}) "
                f"AND request_id IN ({id_placeholders})",
                (*TERMINAL_PAIRING_STATUSES, *to_delete),
            )
            return cursor.rowcount

    def get_active_pairing_for_node(
        self, node_id: str, now: datetime | None = None
    ) -> sqlite3.Row | None:
        effective_now = now if now is not None else utc_now()
        placeholders = ", ".join("?" for _ in ACTIVE_PAIRING_STATUSES)
        with self.connection() as connection:
            rows = connection.execute(
                f"""SELECT * FROM pairing_requests
                WHERE node_id = ? AND status IN ({placeholders})
                ORDER BY created_at DESC""",
                (node_id, *ACTIVE_PAIRING_STATUSES),
            ).fetchall()
        for row in rows:
            if not _is_expired_timestamp(row["expires_at"], effective_now):
                return row
        return None

    def count_active_pairings(self, now: datetime | None = None) -> int:
        effective_now = now if now is not None else utc_now()
        placeholders = ", ".join("?" for _ in ACTIVE_PAIRING_STATUSES)
        with self.connection() as connection:
            rows = connection.execute(
                f"SELECT expires_at FROM pairing_requests WHERE status IN ({placeholders})",
                ACTIVE_PAIRING_STATUSES,
            ).fetchall()
        return sum(1 for row in rows if not _is_expired_timestamp(row["expires_at"], effective_now))

    def set_pairing_status(self, request_id: str, status: str, now: datetime | None = None) -> bool:
        allowed_sources = {
            "rejected": ACTIVE_PAIRING_STATUSES,
            "expired": ACTIVE_PAIRING_STATUSES,
        }.get(status)
        if allowed_sources is None:
            raise ValueError(f"Unsupported pairing status transition: {status}")
        placeholders = ", ".join("?" for _ in allowed_sources)
        with self.immediate_transaction() as connection:
            if status == "expired":
                if now is None:
                    raise ValueError("An expiration time is required for expired transitions")
                row = connection.execute(
                    f"SELECT status, expires_at FROM pairing_requests "
                    f"WHERE request_id = ? AND status IN ({placeholders})",
                    (request_id, *allowed_sources),
                ).fetchone()
                if row is None or not _is_expired_timestamp(row["expires_at"], now):
                    return False
            cursor = connection.execute(
                f"UPDATE pairing_requests SET status = ? WHERE request_id = ? "
                f"AND status IN ({placeholders})",
                (status, request_id, *allowed_sources),
            )
            return cursor.rowcount == 1

    def approve_pairing(
        self,
        request_id: str,
        node: dict[str, Any],
        created_at: datetime,
    ) -> bool:
        """Atomically register/update a node, revoke old sessions/grace links, and approve."""
        with self.immediate_transaction() as connection:
            current = connection.execute(
                "SELECT status, capability_json FROM pairing_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if current is None or current["status"] != "pending":
                return False
            encoded_time = encode_time(created_at)
            connection.execute(
                """INSERT INTO nodes
                (node_id, display_name, role, agent_version, protocol_version, status, availability_state, execution_load, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', 'pending', 'unknown', ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    role = excluded.role,
                    agent_version = excluded.agent_version,
                    protocol_version = excluded.protocol_version,
                    status = 'pending',
                    availability_state = 'pending',
                    execution_load = 'unknown'""",
                (
                    node["node_id"],
                    node["display_name"],
                    node["role"],
                    node["agent_version"],
                    node["protocol_version"],
                    encoded_time,
                ),
            )
            raw_capability = current["capability_json"]
            if raw_capability:
                try:
                    parsed_capability = json.loads(raw_capability)
                except (TypeError, ValueError):
                    parsed_capability = None
                if isinstance(parsed_capability, dict):
                    connection.execute(
                        """INSERT INTO capability_profiles (node_id, profile_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(node_id) DO UPDATE SET
                            profile_json = excluded.profile_json,
                            updated_at = excluded.updated_at""",
                        (
                            node["node_id"],
                            json.dumps(parsed_capability, separators=(",", ":")),
                            encoded_time,
                        ),
                    )
            connection.execute(
                """UPDATE sessions SET revoked_at = ?, revoked_reason = 'repaired', renewal_grace_until = NULL
                WHERE node_id = ? AND revoked_at IS NULL""",
                (encoded_time, node["node_id"]),
            )
            connection.execute(
                "UPDATE sessions SET renewal_grace_until = NULL WHERE node_id = ? AND renewal_grace_until IS NOT NULL",
                (node["node_id"],),
            )
            connection.execute(
                "UPDATE pairing_requests SET status = 'approved' WHERE request_id = ?",
                (request_id,),
            )
            return True

    def claim_pairing(
        self,
        request_id: str,
        node_id: str,
        claim_hash: str,
        now: datetime,
        session_id: str,
        session_token_hash: str,
        session_expires_at: datetime,
    ) -> bool:
        """Atomically consume the one-time claim and create the node session."""
        with self.immediate_transaction() as connection:
            row = connection.execute(
                """SELECT status, expires_at FROM pairing_requests
                WHERE request_id = ? AND node_id = ? AND token_hash = ?""",
                (request_id, node_id, claim_hash),
            ).fetchone()
            if (
                row is None
                or row["status"] != "approved"
                or _is_expired_timestamp(row["expires_at"], now)
            ):
                return False
            updated = connection.execute(
                """UPDATE pairing_requests SET status = 'claimed'
                WHERE request_id = ? AND node_id = ? AND token_hash = ? AND status = 'approved'""",
                (request_id, node_id, claim_hash),
            )
            if updated.rowcount != 1:
                return False
            connection.execute(
                """INSERT INTO sessions
                (session_id, node_id, token_hash, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)""",
                (session_id, node_id, session_token_hash, encode_time(now), encode_time(session_expires_at)),
            )
            connection.execute(
                """UPDATE nodes
                SET status = 'available', availability_state = 'active', execution_load = 'idle'
                WHERE node_id = ?""",
                (node_id,),
            )
            return True

    def create_node(self, node: dict[str, Any], created_at: datetime) -> None:
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO nodes
                (node_id, display_name, role, agent_version, protocol_version, status, availability_state, execution_load, created_at)
                VALUES (?, ?, ?, ?, ?, 'available', 'active', 'idle', ?)""",
                (
                    node["node_id"],
                    node["display_name"],
                    node["role"],
                    node["agent_version"],
                    node["protocol_version"],
                    encode_time(created_at),
                ),
            )

    def get_node(self, node_id: str) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()

    def list_nodes(self) -> list[sqlite3.Row]:
        with self.connection() as connection:
            return list(
                connection.execute(
                    """SELECT n.*, p.updated_at AS profile_updated_at
                    FROM nodes n LEFT JOIN capability_profiles p ON p.node_id = n.node_id
                    ORDER BY n.created_at"""
                )
            )

    def update_profile(self, node_id: str, profile: dict[str, Any], updated_at: datetime) -> None:
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO capability_profiles (node_id, profile_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET profile_json = excluded.profile_json,
                updated_at = excluded.updated_at""",
                (node_id, json.dumps(profile, separators=(",", ":")), encode_time(updated_at)),
            )

    def get_profile(self, node_id: str) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute(
                "SELECT * FROM capability_profiles WHERE node_id = ?", (node_id,)
            ).fetchone()

    def recover_stale_node_states(self, now: datetime | None = None) -> int:
        """Reset online/busy nodes to offline/idle on coordinator startup, preserving pending/paused."""
        _ = now
        with self.immediate_transaction() as connection:
            cursor = connection.execute(
                """UPDATE nodes
                SET status = CASE WHEN status IN ('available', 'busy') THEN 'offline' ELSE status END,
                    execution_load = CASE WHEN status IN ('pending') THEN execution_load ELSE 'idle' END
                WHERE status IN ('available', 'busy')
                   OR (status != 'pending' AND execution_load = 'busy')"""
            )
            return cursor.rowcount

    def set_node_offline(self, node_id: str, seen_at: datetime | None = None) -> bool:
        """Mark a node offline and idle while preserving pending/paused availability intent."""
        with self.immediate_transaction() as connection:
            row = connection.execute(
                "SELECT status, availability_state FROM nodes WHERE node_id = ?",
                (node_id,),
            ).fetchone()
            if row is None:
                return False
            current_status = row["status"]
            current_availability = row["availability_state"]
            if current_status == "pending":
                next_status = "pending"
                next_load = "unknown"
            elif current_status == "paused" or current_availability == "paused":
                next_status = "paused"
                next_load = "idle"
            else:
                next_status = "offline"
                next_load = "idle"
            if seen_at is not None:
                connection.execute(
                    "UPDATE nodes SET status = ?, execution_load = ?, last_seen_at = ? WHERE node_id = ?",
                    (next_status, next_load, encode_time(seen_at), node_id),
                )
            else:
                connection.execute(
                    "UPDATE nodes SET status = ?, execution_load = ? WHERE node_id = ?",
                    (next_status, next_load, node_id),
                )
            return True

    def update_heartbeat(
        self,
        node_id: str,
        status: str,
        seen_at: datetime,
        *,
        execution_load: str | None = None,
        availability_state: str | None = None,
        preserve_busy: bool = False,
    ) -> None:
        if execution_load is not None and execution_load not in EXECUTION_LOADS:
            raise ValueError(f"Unsupported execution_load: {execution_load}")
        if availability_state is not None and availability_state not in AVAILABILITY_STATES:
            raise ValueError(f"Unsupported availability_state: {availability_state}")
        encoded_seen = encode_time(seen_at)
        with self.immediate_transaction() as connection:
            current = connection.execute(
                "SELECT status, availability_state, execution_load FROM nodes WHERE node_id = ?",
                (node_id,),
            ).fetchone()
            if current is None:
                return
            current_availability = current["availability_state"]
            current_load = current["execution_load"]

            next_availability = availability_state if availability_state is not None else current_availability
            if availability_state is None and status == "paused":
                next_availability = "paused"

            if status == "offline":
                next_load = execution_load if execution_load is not None else "idle"
                if current_availability == "paused" and availability_state is None:
                    next_status = "paused"
                else:
                    next_status = "offline"
            elif next_availability == "paused":
                next_status = "paused"
                next_load = execution_load if execution_load is not None else "idle"
            elif status == "busy":
                next_status = "busy"
                next_load = execution_load if execution_load is not None else "busy"
            elif status == "available":
                if preserve_busy and current_load == "busy" and execution_load is None:
                    next_status = "busy"
                    next_load = "busy"
                else:
                    next_load = execution_load if execution_load is not None else "idle"
                    next_status = "busy" if next_load == "busy" else "available"
            elif status == "paused":
                next_status = "paused"
                next_load = execution_load if execution_load is not None else "idle"
            else:
                next_status = status
                next_load = execution_load if execution_load is not None else current_load

            connection.execute(
                """UPDATE nodes
                SET status = ?, availability_state = ?, execution_load = ?, last_seen_at = ?
                WHERE node_id = ?""",
                (next_status, next_availability, next_load, encoded_seen, node_id),
            )

    def create_session(
        self,
        session_id: str,
        node_id: str,
        token_hash: str,
        created_at: datetime,
        expires_at: datetime,
    ) -> None:
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO sessions
                (session_id, node_id, token_hash, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)""",
                (session_id, node_id, token_hash, encode_time(created_at), encode_time(expires_at)),
            )

    def get_session_by_hash(self, token_hash: str) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute(
                "SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)
            ).fetchone()

    def confirm_session(self, session_id: str, now: datetime) -> bool:
        """Mark a renewed session confirmed and immediately close its predecessor's grace window."""
        with self.connection() as read_conn:
            preview = read_conn.execute(
                "SELECT replaces_session_id, confirmed_at FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if preview is None or preview["replaces_session_id"] is None or preview["confirmed_at"] is not None:
                return False

        now_encoded = encode_time(now)
        with self.immediate_transaction() as connection:
            row = connection.execute(
                "SELECT replaces_session_id, confirmed_at FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None or row["replaces_session_id"] is None:
                return False
            changed = False
            if row["confirmed_at"] is None:
                updated = connection.execute(
                    "UPDATE sessions SET confirmed_at = ? WHERE session_id = ? AND confirmed_at IS NULL",
                    (now_encoded, session_id),
                )
                changed = updated.rowcount == 1
            cleared = connection.execute(
                """UPDATE sessions SET renewal_grace_until = NULL
                WHERE session_id = ? AND renewal_grace_until IS NOT NULL""",
                (row["replaces_session_id"],),
            )
            return changed or cleared.rowcount > 0

    def revoke_sessions(
        self, node_id: str, revoked_at: datetime, reason: str = "revoked"
    ) -> int:
        with self.immediate_transaction() as connection:
            cursor = connection.execute(
                """UPDATE sessions SET revoked_at = ?, revoked_reason = ?, renewal_grace_until = NULL
                WHERE node_id = ? AND revoked_at IS NULL""",
                (encode_time(revoked_at), reason, node_id),
            )
            connection.execute(
                "UPDATE sessions SET renewal_grace_until = NULL WHERE node_id = ? AND renewal_grace_until IS NOT NULL",
                (node_id,),
            )
            return cursor.rowcount

    def revoke_expired_sessions(self, now: datetime) -> int:
        with self.immediate_transaction() as connection:
            rows = connection.execute(
                "SELECT session_id, expires_at FROM sessions WHERE revoked_at IS NULL"
            ).fetchall()
            expired_ids = [
                row["session_id"]
                for row in rows
                if _is_expired_timestamp(row["expires_at"], now)
            ]
            if not expired_ids:
                return 0
            placeholders = ", ".join("?" for _ in expired_ids)
            cursor = connection.execute(
                f"""UPDATE sessions
                SET revoked_at = expires_at, revoked_reason = 'expired', renewal_grace_until = NULL
                WHERE revoked_at IS NULL AND session_id IN ({placeholders})""",
                expired_ids,
            )
            return cursor.rowcount

    def prune_ended_sessions(self, before: datetime, *, now: datetime | None = None) -> int:
        """Delete revoked/expired sessions older than `before`, preserving any active renewal grace row."""
        cutoff = _to_utc(before)
        effective_now = _to_utc(now if now is not None else utc_now())
        grace_ref = max(cutoff, effective_now)
        with self.immediate_transaction() as connection:
            rows = connection.execute(
                """SELECT session_id, revoked_at, renewal_grace_until
                FROM sessions WHERE revoked_at IS NOT NULL"""
            ).fetchall()
            to_delete: list[str] = []
            for row in rows:
                grace_raw = row["renewal_grace_until"]
                if grace_raw is not None and not _is_expired_timestamp(grace_raw, grace_ref):
                    continue
                revoked_dt = _parse_utc_timestamp(row["revoked_at"])
                if revoked_dt is not None and revoked_dt <= cutoff:
                    to_delete.append(row["session_id"])
            if not to_delete:
                return 0
            placeholders = ", ".join("?" for _ in to_delete)
            cursor = connection.execute(
                f"DELETE FROM sessions WHERE revoked_at IS NOT NULL AND session_id IN ({placeholders})",
                to_delete,
            )
            return cursor.rowcount

    def has_active_session(self, node_id: str, now: datetime) -> bool:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT expires_at FROM sessions WHERE node_id = ? AND revoked_at IS NULL",
                (node_id,),
            ).fetchall()
            return any(not _is_expired_timestamp(row["expires_at"], now) for row in rows)

    def renew_session_with_grace(
        self,
        old_session_id: str,
        node_id: str,
        new_session_id: str,
        new_token_hash: str,
        now: datetime,
        new_expires_at: datetime,
        *,
        idempotency_key_hash: str | None = None,
        grace_seconds: float = DEFAULT_RENEWAL_GRACE_SECONDS,
        max_retries: int = DEFAULT_RENEWAL_MAX_RETRIES,
    ) -> RenewalResult:
        """Atomically rotate a session, supporting bounded idempotent lost-response retry."""
        if grace_seconds < 0:
            raise ValueError("grace_seconds must be non-negative")
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        now_encoded = encode_time(now)
        with self.immediate_transaction() as connection:
            old = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ? AND node_id = ?",
                (old_session_id, node_id),
            ).fetchone()
            if old is None:
                return RenewalResult("revoked")
            if _is_expired_timestamp(old["expires_at"], now):
                return RenewalResult("expired")

            if old["revoked_at"] is None:
                if old["replaces_session_id"] is not None:
                    connection.execute(
                        "UPDATE sessions SET confirmed_at = ? WHERE session_id = ? AND confirmed_at IS NULL",
                        (now_encoded, old_session_id),
                    )
                    connection.execute(
                        """UPDATE sessions SET renewal_grace_until = NULL
                        WHERE session_id = ? AND renewal_grace_until IS NOT NULL""",
                        (old["replaces_session_id"],),
                    )
                grace_until_dt = _to_utc(now) + timedelta(seconds=grace_seconds) if grace_seconds > 0 else None
                grace_until_encoded = encode_time(grace_until_dt) if grace_until_dt is not None else None
                connection.execute(
                    """UPDATE sessions
                    SET revoked_at = ?,
                        revoked_reason = 'renewed',
                        replaced_by_session_id = ?,
                        renewal_grace_until = ?,
                        renewal_key_hash = ?,
                        renewal_retry_count = 0
                    WHERE session_id = ? AND node_id = ? AND revoked_at IS NULL""",
                    (
                        now_encoded,
                        new_session_id,
                        grace_until_encoded,
                        idempotency_key_hash,
                        old_session_id,
                        node_id,
                    ),
                )
                connection.execute(
                    """INSERT INTO sessions
                    (session_id, node_id, token_hash, created_at, expires_at, replaces_session_id)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        new_session_id,
                        node_id,
                        new_token_hash,
                        now_encoded,
                        encode_time(new_expires_at),
                        old_session_id,
                    ),
                )
                return RenewalResult(
                    outcome="renewed",
                    session_id=new_session_id,
                    grace_until=grace_until_dt,
                )

            if old["revoked_reason"] != "renewed":
                return RenewalResult("revoked")
            replaced_by = old["replaced_by_session_id"]
            grace_raw = old["renewal_grace_until"]
            if not replaced_by or not grace_raw:
                return RenewalResult("revoked")
            if _is_expired_timestamp(grace_raw, now):
                return RenewalResult("grace_expired")
            stored_key_hash = old["renewal_key_hash"]
            if (
                not idempotency_key_hash
                or not stored_key_hash
                or not hmac.compare_digest(idempotency_key_hash, stored_key_hash)
            ):
                return RenewalResult("idempotency_mismatch")
            retry_count = int(old["renewal_retry_count"] or 0)
            if retry_count >= max_retries:
                return RenewalResult("retry_limit_exceeded")

            successor = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ? AND node_id = ?",
                (replaced_by, node_id),
            ).fetchone()
            if (
                successor is None
                or successor["revoked_at"] is not None
                or successor["confirmed_at"] is not None
                or _is_expired_timestamp(successor["expires_at"], now)
            ):
                return RenewalResult("revoked")

            connection.execute(
                """UPDATE sessions
                SET revoked_at = ?, revoked_reason = 'renewal_retry_superseded', renewal_grace_until = NULL
                WHERE session_id = ? AND node_id = ? AND revoked_at IS NULL""",
                (now_encoded, replaced_by, node_id),
            )
            connection.execute(
                """INSERT INTO sessions
                (session_id, node_id, token_hash, created_at, expires_at, replaces_session_id)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    new_session_id,
                    node_id,
                    new_token_hash,
                    now_encoded,
                    encode_time(new_expires_at),
                    old_session_id,
                ),
            )
            # Keep the original renewal_grace_until fixed so retries can never extend the grace window.
            connection.execute(
                """UPDATE sessions
                SET replaced_by_session_id = ?, renewal_retry_count = ?
                WHERE session_id = ? AND node_id = ?""",
                (new_session_id, retry_count + 1, old_session_id, node_id),
            )
            return RenewalResult(
                outcome="retried",
                session_id=new_session_id,
                grace_until=_parse_utc_timestamp(grace_raw),
            )

    def renew_session(
        self,
        old_session_id: str,
        node_id: str,
        new_session_id: str,
        new_token_hash: str,
        now: datetime,
        new_expires_at: datetime,
        *,
        idempotency_key_hash: str | None = None,
        grace_seconds: float = DEFAULT_RENEWAL_GRACE_SECONDS,
        max_retries: int = DEFAULT_RENEWAL_MAX_RETRIES,
    ) -> bool:
        """Atomically rotate an active, unexpired session (or retry within grace window)."""
        return self.renew_session_with_grace(
            old_session_id,
            node_id,
            new_session_id,
            new_token_hash,
            now,
            new_expires_at,
            idempotency_key_hash=idempotency_key_hash,
            grace_seconds=grace_seconds,
            max_retries=max_retries,
        ).succeeded

    def unpair_node(self, node_id: str) -> bool:
        with self.immediate_transaction() as connection:
            node = connection.execute("SELECT 1 FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
            if node is None:
                return False
            connection.execute(
                """UPDATE sessions SET renewal_grace_until = NULL
                WHERE node_id = ? AND renewal_grace_until IS NOT NULL""",
                (node_id,),
            )
            connection.execute(
                """UPDATE pairing_requests SET status = 'rejected'
                WHERE node_id = ? AND status IN ('pending', 'approved')""",
                (node_id,),
            )
            cursor = connection.execute("DELETE FROM nodes WHERE node_id = ?", (node_id,))
            return cursor.rowcount == 1

    # ------------------------------------------------------------------
    # Stage 4: Registered handlers, tasks, work units, and attempts
    # ------------------------------------------------------------------

    def set_node_handlers(
        self,
        node_id: str,
        handlers: list[tuple[str, str]],
        now: datetime,
    ) -> None:
        encoded = encode_time(now)
        with self.immediate_transaction() as connection:
            exists = connection.execute("SELECT 1 FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
            if exists is None:
                raise LookupError(f"Unknown node {node_id}")
            connection.execute("DELETE FROM node_handlers WHERE node_id = ?", (node_id,))
            for handler_id, handler_version in handlers:
                connection.execute(
                    """INSERT INTO node_handlers (node_id, handler_id, handler_version, updated_at)
                    VALUES (?, ?, ?, ?)""",
                    (node_id, handler_id, handler_version, encoded),
                )

    def get_node_handlers(self, node_id: str) -> list[tuple[str, str]]:
        with self.connection() as connection:
            rows = connection.execute(
                """SELECT handler_id, handler_version FROM node_handlers
                WHERE node_id = ? ORDER BY handler_id, handler_version""",
                (node_id,),
            ).fetchall()
            return [(str(r["handler_id"]), str(r["handler_version"])) for r in rows]

    def create_task_with_units(
        self,
        *,
        task_id: str,
        idempotency_key: str | None,
        handler_id: str,
        handler_version: str,
        parameters_json: str,
        deadline_at: datetime,
        lease_seconds: int,
        max_attempts: int,
        units: list[dict[str, Any]],
        now: datetime,
        trace_validation_ms: float | None = None,
        trace_submitted_at: datetime | None = None,
        trace_correlation_id: str | None = None,
        emit_traces: bool = True,
    ) -> tuple[sqlite3.Row, bool]:
        """Atomically insert a task and its work units in QUEUED state.

        Returns ``(task_row, created)``. When ``idempotency_key`` already exists,
        returns ``(existing_task_row, False)`` without creating duplicates.
        """
        if not units:
            raise ValueError("Task must include at least one work unit")
        now_encoded = encode_time(now)
        deadline_encoded = encode_time(deadline_at)
        with self.immediate_transaction() as connection:
            if idempotency_key is not None:
                existing = connection.execute(
                    "SELECT * FROM tasks WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                if existing is not None:
                    return existing, False
            connection.execute(
                """INSERT INTO tasks (
                    task_id, idempotency_key, handler_id, handler_version, parameters_json,
                    status, total_units, completed_units, failed_units,
                    deadline_at, lease_seconds, max_attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'CREATED', ?, 0, 0, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    idempotency_key,
                    handler_id,
                    handler_version,
                    parameters_json,
                    len(units),
                    deadline_encoded,
                    lease_seconds,
                    max_attempts,
                    now_encoded,
                    now_encoded,
                ),
            )
            for unit in units:
                connection.execute(
                    """INSERT INTO work_units (
                        work_unit_id, task_id, unit_index, payload_json, input_sha256,
                        target_role, status, attempt_count, max_attempts,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'QUEUED', 0, ?, ?, ?)""",
                    (
                        unit["work_unit_id"],
                        task_id,
                        unit["unit_index"],
                        unit["payload_json"],
                        unit["input_sha256"],
                        unit["target_role"],
                        max_attempts,
                        now_encoded,
                        now_encoded,
                    ),
                )
            connection.execute(
                "UPDATE tasks SET status = 'QUEUED', updated_at = ? WHERE task_id = ?",
                (now_encoded, task_id),
            )
            created_row = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            assert created_row is not None
            if emit_traces:
                self._insert_trace_in_tx(
                    connection,
                    task_id=task_id,
                    handler_id=handler_id,
                    handler_version=handler_version,
                    stage="task.submitted",
                    status="CREATED",
                    correlation_id=trace_correlation_id,
                    occurred_at=trace_submitted_at if trace_submitted_at is not None else now,
                )
                if trace_validation_ms is not None:
                    self._insert_trace_in_tx(
                        connection,
                        task_id=task_id,
                        handler_id=handler_id,
                        handler_version=handler_version,
                        stage="task.validated",
                        status="VALID",
                        duration_ms=trace_validation_ms,
                        correlation_id=trace_correlation_id,
                        occurred_at=now,
                        metadata={"total_units": len(units)},
                    )
                self._insert_trace_in_tx(
                    connection,
                    task_id=task_id,
                    handler_id=handler_id,
                    handler_version=handler_version,
                    stage="task.persisted",
                    status="QUEUED",
                    correlation_id=trace_correlation_id,
                    occurred_at=now,
                    metadata={"total_units": len(units), "created": True},
                )
            return created_row, True

    def get_task(self, task_id: str) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()

    def list_tasks(self, *, limit: int = 50) -> list[sqlite3.Row]:
        safe_limit = max(1, min(int(limit), 200))
        with self.connection() as connection:
            return list(
                connection.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (safe_limit,)
                ).fetchall()
            )

    def get_task_units(self, task_id: str) -> list[sqlite3.Row]:
        with self.connection() as connection:
            return list(
                connection.execute(
                    "SELECT * FROM work_units WHERE task_id = ? ORDER BY unit_index ASC",
                    (task_id,),
                ).fetchall()
            )

    def _recompute_task_status_in_tx(
        self,
        connection: sqlite3.Connection,
        task_id: str,
        now_encoded: str,
    ) -> sqlite3.Row | None:
        task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if task is None:
            return None
        if task["status"] in ("COMPLETED", "FAILED", "CANCELLED", "EXPIRED"):
            return task
        counts = connection.execute(
            """SELECT
                SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed,
                SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN status = 'CANCELLED' THEN 1 ELSE 0 END) AS cancelled,
                SUM(CASE WHEN status = 'EXPIRED' THEN 1 ELSE 0 END) AS expired,
                SUM(CASE WHEN status = 'RUNNING' THEN 1 ELSE 0 END) AS running,
                SUM(CASE WHEN status = 'ASSIGNED' THEN 1 ELSE 0 END) AS assigned,
                SUM(CASE WHEN status = 'QUEUED' THEN 1 ELSE 0 END) AS queued,
                COUNT(*) AS total
            FROM work_units WHERE task_id = ?""",
            (task_id,),
        ).fetchone()
        total = int(counts["total"] or 0)
        completed = int(counts["completed"] or 0)
        failed = int(counts["failed"] or 0)
        cancelled = int(counts["cancelled"] or 0)
        expired = int(counts["expired"] or 0)
        running = int(counts["running"] or 0)
        assigned = int(counts["assigned"] or 0)

        new_status: str = str(task["status"])
        completed_at = task["completed_at"]
        error_code = task["error_code"]
        error_message = task["error_message"]

        if total > 0 and expired > 0 and (completed + failed + cancelled + expired) == total:
            new_status = "EXPIRED"
            completed_at = now_encoded
            error_code = error_code or "task_deadline_expired"
            error_message = error_message or "Task deadline expired before completion"
        elif total > 0 and failed > 0 and (running + assigned + int(counts["queued"] or 0)) == 0:
            new_status = "FAILED"
            completed_at = now_encoded
            error_code = error_code or "work_unit_failed"
            error_message = error_message or "One or more work units failed permanently"
        elif total > 0 and cancelled > 0 and (running + assigned + int(counts["queued"] or 0)) == 0:
            new_status = "CANCELLED"
            completed_at = now_encoded
        elif running > 0:
            new_status = "RUNNING"
        elif assigned > 0:
            new_status = "ASSIGNED"
        elif completed < total:
            new_status = "QUEUED"

        connection.execute(
            """UPDATE tasks SET
                status = ?, completed_units = ?, failed_units = ?,
                error_code = ?, error_message = ?,
                updated_at = ?, completed_at = ?
            WHERE task_id = ?""",
            (new_status, completed, failed, error_code, error_message, now_encoded, completed_at, task_id),
        )
        return connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()

    def _expire_and_reclaim_in_tx(
        self,
        connection: sqlite3.Connection,
        now: datetime,
    ) -> dict[str, list[str]]:
        """Expire past-deadline tasks and reclaim expired leases inside an active transaction."""
        now_encoded = encode_time(now)
        affected_tasks: set[str] = set()
        expired_tasks: list[str] = []
        requeued_units: list[str] = []
        failed_units: list[str] = []

        # 1. Expire active tasks past their deadline.
        active_tasks = connection.execute(
            "SELECT * FROM tasks WHERE status IN ('CREATED', 'QUEUED', 'ASSIGNED', 'RUNNING')"
        ).fetchall()
        for task in active_tasks:
            if _is_expired_timestamp(task["deadline_at"], now):
                tid = str(task["task_id"])
                expired_tasks.append(tid)
                affected_tasks.add(tid)
                connection.execute(
                    """UPDATE work_attempts SET
                        status = 'EXPIRED', error_code = 'task_deadline_expired',
                        error_message = 'Task deadline expired', finished_at = ?
                    WHERE task_id = ? AND status IN ('ASSIGNED', 'RUNNING')""",
                    (now_encoded, tid),
                )
                connection.execute(
                    """UPDATE work_units SET
                        status = 'EXPIRED', current_attempt_id = NULL, assigned_node_id = NULL,
                        lease_expires_at = NULL, error_code = 'task_deadline_expired',
                        error_message = 'Task deadline expired', updated_at = ?, completed_at = ?
                    WHERE task_id = ? AND status IN ('CREATED', 'QUEUED', 'ASSIGNED', 'RUNNING')""",
                    (now_encoded, now_encoded, tid),
                )
                connection.execute(
                    """UPDATE tasks SET
                        status = 'EXPIRED', error_code = 'task_deadline_expired',
                        error_message = 'Task deadline expired', updated_at = ?, completed_at = ?
                    WHERE task_id = ?""",
                    (now_encoded, now_encoded, tid),
                )

        # 2. Reclaim expired leases on still-active tasks.
        leased_units = connection.execute(
            """SELECT u.*, t.deadline_at FROM work_units u
            JOIN tasks t ON t.task_id = u.task_id
            WHERE u.status IN ('ASSIGNED', 'RUNNING')
              AND t.status IN ('QUEUED', 'ASSIGNED', 'RUNNING')"""
        ).fetchall()
        for unit in leased_units:
            if not _is_expired_timestamp(unit["lease_expires_at"], now):
                continue
            uid = str(unit["work_unit_id"])
            tid = str(unit["task_id"])
            aid = unit["current_attempt_id"]
            node_id = unit["assigned_node_id"]
            affected_tasks.add(tid)
            if aid is not None:
                connection.execute(
                    """UPDATE work_attempts SET
                        status = 'EXPIRED', error_code = 'lease_expired',
                        error_message = 'Worker lease expired', finished_at = ?
                    WHERE attempt_id = ? AND status IN ('ASSIGNED', 'RUNNING')""",
                    (now_encoded, aid),
                )
            if int(unit["attempt_count"]) >= int(unit["max_attempts"]):
                failed_units.append(uid)
                connection.execute(
                    """UPDATE work_units SET
                        status = 'FAILED', current_attempt_id = NULL, assigned_node_id = NULL,
                        lease_expires_at = NULL, error_code = 'max_attempts_exceeded',
                        error_message = 'Work unit lease expired and max attempts reached',
                        updated_at = ?, completed_at = ?
                    WHERE work_unit_id = ?""",
                    (now_encoded, now_encoded, uid),
                )
                self._insert_trace_in_tx(
                    connection,
                    task_id=tid,
                    work_unit_id=uid,
                    attempt_id=str(aid) if aid is not None else None,
                    node_id=str(node_id) if node_id is not None else None,
                    stage="work.reclaimed",
                    status="FAILED",
                    occurred_at=now,
                    metadata={"reason": "max_attempts_exceeded"},
                )
            else:
                requeued_units.append(uid)
                connection.execute(
                    """UPDATE work_units SET
                        status = 'QUEUED', current_attempt_id = NULL, assigned_node_id = NULL,
                        lease_expires_at = NULL, progress_percent = 0,
                        error_code = 'lease_expired', error_message = 'Requeued after lease expiry',
                        updated_at = ?
                    WHERE work_unit_id = ?""",
                    (now_encoded, uid),
                )
                self._insert_trace_in_tx(
                    connection,
                    task_id=tid,
                    work_unit_id=uid,
                    attempt_id=str(aid) if aid is not None else None,
                    node_id=str(node_id) if node_id is not None else None,
                    stage="work.reclaimed",
                    status="QUEUED",
                    occurred_at=now,
                    metadata={"reason": "lease_expired"},
                )
            if node_id is not None:
                self._refresh_node_execution_load_in_tx(connection, str(node_id))

        for tid in affected_tasks:
            self._recompute_task_status_in_tx(connection, tid, now_encoded)
        return {
            "expired_tasks": expired_tasks,
            "requeued_units": requeued_units,
            "failed_units": failed_units,
        }

    @staticmethod
    def _refresh_node_execution_load_in_tx(connection: sqlite3.Connection, node_id: str) -> None:
        active = connection.execute(
            """SELECT 1 FROM work_units
            WHERE assigned_node_id = ? AND status IN ('ASSIGNED', 'RUNNING') LIMIT 1""",
            (node_id,),
        ).fetchone()
        new_load = "busy" if active is not None else "idle"
        connection.execute(
            "UPDATE nodes SET execution_load = ? WHERE node_id = ?",
            (new_load, node_id),
        )

    def reclaim_expired_work(self, now: datetime) -> dict[str, list[str]]:
        with self.immediate_transaction() as connection:
            return self._expire_and_reclaim_in_tx(connection, now)

    def recover_active_work_on_startup(self, now: datetime) -> dict[str, int]:
        """Requeue all ASSIGNED/RUNNING work units on coordinator startup."""
        now_encoded = encode_time(now)
        requeued = 0
        failed = 0
        affected_tasks: set[str] = set()
        with self.immediate_transaction() as connection:
            expired_info = self._expire_and_reclaim_in_tx(connection, now)
            rows = connection.execute(
                """SELECT u.* FROM work_units u
                JOIN tasks t ON t.task_id = u.task_id
                WHERE u.status IN ('ASSIGNED', 'RUNNING')
                  AND t.status IN ('QUEUED', 'ASSIGNED', 'RUNNING')"""
            ).fetchall()
            for unit in rows:
                uid = str(unit["work_unit_id"])
                tid = str(unit["task_id"])
                aid = unit["current_attempt_id"]
                affected_tasks.add(tid)
                if aid is not None:
                    connection.execute(
                        """UPDATE work_attempts SET
                            status = 'FAILED', error_code = 'coordinator_restart',
                            error_message = 'Coordinator restarted during execution', finished_at = ?
                        WHERE attempt_id = ? AND status IN ('ASSIGNED', 'RUNNING')""",
                        (now_encoded, aid),
                    )
                if int(unit["attempt_count"]) >= int(unit["max_attempts"]):
                    failed += 1
                    connection.execute(
                        """UPDATE work_units SET
                            status = 'FAILED', current_attempt_id = NULL, assigned_node_id = NULL,
                            lease_expires_at = NULL, error_code = 'max_attempts_exceeded',
                            error_message = 'Coordinator restarted and max attempts reached',
                            updated_at = ?, completed_at = ?
                        WHERE work_unit_id = ?""",
                        (now_encoded, now_encoded, uid),
                    )
                else:
                    requeued += 1
                    connection.execute(
                        """UPDATE work_units SET
                            status = 'QUEUED', current_attempt_id = NULL, assigned_node_id = NULL,
                            lease_expires_at = NULL, progress_percent = 0,
                            error_code = 'coordinator_restart',
                            error_message = 'Requeued after coordinator restart',
                            updated_at = ?
                        WHERE work_unit_id = ?""",
                        (now_encoded, uid),
                    )
            for tid in affected_tasks:
                self._recompute_task_status_in_tx(connection, tid, now_encoded)
            connection.execute("UPDATE nodes SET execution_load = 'idle' WHERE execution_load = 'busy'")
        return {
            "expired_tasks": len(expired_info["expired_tasks"]),
            "requeued": requeued + len(expired_info["requeued_units"]),
            "failed": failed + len(expired_info["failed_units"]),
        }

    def release_node_assignments(self, node_id: str, now: datetime, *, reason: str = "worker_disconnected") -> int:
        """Requeue active assignments held by a disconnected/revoked worker."""
        now_encoded = encode_time(now)
        released = 0
        affected_tasks: set[str] = set()
        with self.immediate_transaction() as connection:
            rows = connection.execute(
                """SELECT u.* FROM work_units u
                JOIN tasks t ON t.task_id = u.task_id
                WHERE u.assigned_node_id = ?
                  AND u.status IN ('ASSIGNED', 'RUNNING')
                  AND t.status IN ('QUEUED', 'ASSIGNED', 'RUNNING')""",
                (node_id,),
            ).fetchall()
            for unit in rows:
                uid = str(unit["work_unit_id"])
                tid = str(unit["task_id"])
                aid = unit["current_attempt_id"]
                affected_tasks.add(tid)
                if aid is not None:
                    connection.execute(
                        """UPDATE work_attempts SET
                            status = 'FAILED', error_code = ?, error_message = ?, finished_at = ?
                        WHERE attempt_id = ? AND status IN ('ASSIGNED', 'RUNNING')""",
                        (reason, f"Assignment released: {reason}", now_encoded, aid),
                    )
                if int(unit["attempt_count"]) >= int(unit["max_attempts"]):
                    connection.execute(
                        """UPDATE work_units SET
                            status = 'FAILED', current_attempt_id = NULL, assigned_node_id = NULL,
                            lease_expires_at = NULL, error_code = 'max_attempts_exceeded',
                            error_message = 'Worker disconnected and max attempts reached',
                            updated_at = ?, completed_at = ?
                        WHERE work_unit_id = ?""",
                        (now_encoded, now_encoded, uid),
                    )
                else:
                    connection.execute(
                        """UPDATE work_units SET
                            status = 'QUEUED', current_attempt_id = NULL, assigned_node_id = NULL,
                            lease_expires_at = NULL, progress_percent = 0,
                            error_code = ?, error_message = ?, updated_at = ?
                        WHERE work_unit_id = ?""",
                        (reason, f"Requeued after {reason}", now_encoded, uid),
                    )
                released += 1
            for tid in affected_tasks:
                self._recompute_task_status_in_tx(connection, tid, now_encoded)
            connection.execute(
                "UPDATE nodes SET execution_load = 'idle' WHERE node_id = ?", (node_id,)
            )
        return released

    def claim_next_work_unit(
        self,
        *,
        node_id: str,
        supported_handlers: list[tuple[str, str]],
        worker_role_tag: str,
        attempt_id: str,
        now: datetime,
        trace_correlation_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically lease the next eligible QUEUED work unit for this worker."""
        if not supported_handlers or worker_role_tag not in ("windows", "android"):
            return None
        now_encoded = encode_time(now)
        with self.immediate_transaction() as connection:
            self._expire_and_reclaim_in_tx(connection, now)
            node = connection.execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
            if node is None or node["availability_state"] == "paused" or node["status"] == "pending":
                return None
            # Single-unit concurrency limit per worker in Stage 4 to protect 8 GB hosts & mobile thermals.
            busy_row = connection.execute(
                """SELECT 1 FROM work_units
                WHERE assigned_node_id = ? AND status IN ('ASSIGNED', 'RUNNING') LIMIT 1""",
                (node_id,),
            ).fetchone()
            if busy_row is not None:
                return None

            handler_pairs = list(dict.fromkeys(supported_handlers))
            pair_clauses = " OR ".join("(t.handler_id = ? AND t.handler_version = ?)" for _ in handler_pairs)
            pair_params: list[Any] = []
            for h_id, h_ver in handler_pairs:
                pair_params.extend([h_id, h_ver])
            candidates = connection.execute(
                f"""SELECT u.*, t.handler_id, t.handler_version, t.deadline_at, t.lease_seconds
                FROM work_units u
                JOIN tasks t ON t.task_id = u.task_id
                WHERE u.status = 'QUEUED'
                  AND t.status IN ('QUEUED', 'ASSIGNED', 'RUNNING')
                  AND u.target_role IN ('any', ?)
                  AND ({pair_clauses})
                ORDER BY t.created_at ASC, u.unit_index ASC
                LIMIT 64""",
                (worker_role_tag, *pair_params),
            ).fetchall()
            chosen = None
            for row in candidates:
                if not _is_expired_timestamp(row["deadline_at"], now):
                    chosen = row
                    break
            if chosen is None:
                return None

            uid = str(chosen["work_unit_id"])
            tid = str(chosen["task_id"])
            attempt_number = int(chosen["attempt_count"]) + 1
            deadline_dt = _parse_utc_timestamp(chosen["deadline_at"]) or now
            lease_seconds = int(chosen["lease_seconds"])
            lease_dt = min(now + timedelta(seconds=lease_seconds), deadline_dt)
            lease_encoded = encode_time(lease_dt)
            timeout_seconds = max(1, int((lease_dt - now).total_seconds()))

            connection.execute(
                """INSERT INTO work_attempts (
                    attempt_id, work_unit_id, task_id, node_id, attempt_number,
                    status, lease_expires_at, progress_percent, started_at
                ) VALUES (?, ?, ?, ?, ?, 'ASSIGNED', ?, 0, ?)""",
                (attempt_id, uid, tid, node_id, attempt_number, lease_encoded, now_encoded),
            )
            connection.execute(
                """UPDATE work_units SET
                    status = 'ASSIGNED', attempt_count = ?, current_attempt_id = ?,
                    assigned_node_id = ?, lease_expires_at = ?, progress_percent = 0,
                    error_code = NULL, error_message = NULL, updated_at = ?
                WHERE work_unit_id = ?""",
                (attempt_number, attempt_id, node_id, lease_encoded, now_encoded, uid),
            )
            self._recompute_task_status_in_tx(connection, tid, now_encoded)
            self._refresh_node_execution_load_in_tx(connection, node_id)
            self._insert_trace_in_tx(
                connection,
                task_id=tid,
                work_unit_id=uid,
                attempt_id=attempt_id,
                node_id=node_id,
                handler_id=str(chosen["handler_id"]),
                handler_version=str(chosen["handler_version"]),
                stage="work.assigned",
                status="ASSIGNED",
                correlation_id=trace_correlation_id,
                occurred_at=now,
                metadata={"attempt_number": attempt_number},
            )
            return {
                "task_id": tid,
                "work_unit_id": uid,
                "unit_index": int(chosen["unit_index"]),
                "attempt_id": attempt_id,
                "attempt_number": attempt_number,
                "handler_id": str(chosen["handler_id"]),
                "handler_version": str(chosen["handler_version"]),
                "input_sha256": str(chosen["input_sha256"]),
                "payload": json.loads(chosen["payload_json"]),
                "lease_expires_at": lease_dt,
                "deadline_at": deadline_dt,
                "timeout_seconds": timeout_seconds,
            }

    def record_work_progress(
        self,
        *,
        task_id: str,
        work_unit_id: str,
        attempt_id: str,
        node_id: str,
        progress_percent: int,
        now: datetime,
        trace_correlation_id: str | None = None,
    ) -> dict[str, Any]:
        now_encoded = encode_time(now)
        with self.immediate_transaction() as connection:
            self._expire_and_reclaim_in_tx(connection, now)
            attempt = connection.execute(
                """SELECT * FROM work_attempts
                WHERE attempt_id = ? AND work_unit_id = ? AND task_id = ?""",
                (attempt_id, work_unit_id, task_id),
            ).fetchone()
            if attempt is None or str(attempt["node_id"]) != node_id:
                return {"accepted": False, "status": "FAILED", "cancelled": False, "lease_expires_at": None}
            unit = connection.execute("SELECT * FROM work_units WHERE work_unit_id = ?", (work_unit_id,)).fetchone()
            task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if unit is None or task is None:
                return {"accepted": False, "status": "FAILED", "cancelled": False, "lease_expires_at": None}
            if task["status"] == "CANCELLED" or attempt["status"] == "CANCELLED" or unit["status"] == "CANCELLED":
                return {"accepted": False, "status": "CANCELLED", "cancelled": True, "lease_expires_at": None}
            if (
                unit["current_attempt_id"] != attempt_id
                or attempt["status"] not in ("ASSIGNED", "RUNNING")
                or _is_expired_timestamp(attempt["lease_expires_at"], now)
            ):
                return {
                    "accepted": False,
                    "status": str(attempt["status"]),
                    "cancelled": False,
                    "lease_expires_at": None,
                }
            clamped = max(int(attempt["progress_percent"]), min(100, int(progress_percent)))
            deadline_dt = _parse_utc_timestamp(task["deadline_at"]) or now
            lease_dt = min(now + timedelta(seconds=int(task["lease_seconds"])), deadline_dt)
            lease_encoded = encode_time(lease_dt)
            connection.execute(
                """UPDATE work_attempts SET
                    status = 'RUNNING', progress_percent = ?, lease_expires_at = ?
                WHERE attempt_id = ?""",
                (clamped, lease_encoded, attempt_id),
            )
            connection.execute(
                """UPDATE work_units SET
                    status = 'RUNNING', progress_percent = ?, lease_expires_at = ?, updated_at = ?
                WHERE work_unit_id = ?""",
                (clamped, lease_encoded, now_encoded, work_unit_id),
            )
            self._recompute_task_status_in_tx(connection, task_id, now_encoded)
            self._insert_trace_in_tx(
                connection,
                task_id=task_id,
                work_unit_id=work_unit_id,
                attempt_id=attempt_id,
                node_id=node_id,
                stage="work.progress",
                status="RUNNING",
                correlation_id=trace_correlation_id,
                occurred_at=now,
                metadata={"progress_percent": clamped},
            )
            return {
                "accepted": True,
                "status": "RUNNING",
                "cancelled": False,
                "lease_expires_at": lease_dt,
            }

    def commit_work_result(
        self,
        *,
        task_id: str,
        work_unit_id: str,
        attempt_id: str,
        node_id: str,
        succeeded: bool,
        result_json: str | None,
        result_sha256: str | None,
        error_code: str | None,
        error_message: str | None,
        duration_ms: int,
        now: datetime,
        handler_id: str | None = None,
        handler_version: str | None = None,
        trace_validate_ms: float | None = None,
        trace_correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically accept/reject a work-unit result with strict stale/duplicate guards."""
        now_encoded = encode_time(now)
        with self.immediate_transaction() as connection:
            self._expire_and_reclaim_in_tx(connection, now)
            attempt = connection.execute(
                """SELECT * FROM work_attempts
                WHERE attempt_id = ? AND work_unit_id = ? AND task_id = ?""",
                (attempt_id, work_unit_id, task_id),
            ).fetchone()
            unit = connection.execute("SELECT * FROM work_units WHERE work_unit_id = ?", (work_unit_id,)).fetchone()
            task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if attempt is None or unit is None or task is None:
                return {
                    "accepted": False,
                    "reason": "attempt_not_found",
                    "task_status": str(task["status"]) if task is not None else "FAILED",
                    "unit_status": str(unit["status"]) if unit is not None else "FAILED",
                    "attempt_status": str(attempt["status"]) if attempt is not None else "FAILED",
                    "all_units_completed": False,
                }
            if str(attempt["node_id"]) != node_id:
                return {
                    "accepted": False,
                    "reason": "node_mismatch",
                    "task_status": str(task["status"]),
                    "unit_status": str(unit["status"]),
                    "attempt_status": str(attempt["status"]),
                    "all_units_completed": False,
                }
            if unit["status"] == "COMPLETED" or attempt["status"] == "COMPLETED":
                return {
                    "accepted": False,
                    "reason": "duplicate_result",
                    "task_status": str(task["status"]),
                    "unit_status": str(unit["status"]),
                    "attempt_status": str(attempt["status"]),
                    "all_units_completed": False,
                }
            if (
                task["status"] in ("CANCELLED", "EXPIRED", "FAILED", "COMPLETED")
                or unit["current_attempt_id"] != attempt_id
                or attempt["status"] not in ("ASSIGNED", "RUNNING")
            ):
                return {
                    "accepted": False,
                    "reason": "stale_or_inactive_attempt",
                    "task_status": str(task["status"]),
                    "unit_status": str(unit["status"]),
                    "attempt_status": str(attempt["status"]),
                    "all_units_completed": False,
                }

            if succeeded:
                connection.execute(
                    """UPDATE work_attempts SET
                        status = 'COMPLETED', progress_percent = 100, result_sha256 = ?,
                        duration_ms = ?, finished_at = ?
                    WHERE attempt_id = ?""",
                    (result_sha256, duration_ms, now_encoded, attempt_id),
                )
                connection.execute(
                    """UPDATE work_units SET
                        status = 'COMPLETED', progress_percent = 100,
                        current_attempt_id = NULL, assigned_node_id = NULL, lease_expires_at = NULL,
                        result_sha256 = ?, result_json = ?, completed_by_node_id = ?,
                        error_code = NULL, error_message = NULL,
                        updated_at = ?, completed_at = ?
                    WHERE work_unit_id = ?""",
                    (result_sha256, result_json, node_id, now_encoded, now_encoded, work_unit_id),
                )
                message_reason = "accepted"
            else:
                connection.execute(
                    """UPDATE work_attempts SET
                        status = 'FAILED', error_code = ?, error_message = ?,
                        duration_ms = ?, finished_at = ?
                    WHERE attempt_id = ?""",
                    (error_code or "execution_failed", error_message or "Worker execution failed", duration_ms, now_encoded, attempt_id),
                )
                if int(unit["attempt_count"]) >= int(unit["max_attempts"]):
                    connection.execute(
                        """UPDATE work_units SET
                            status = 'FAILED', current_attempt_id = NULL, assigned_node_id = NULL,
                            lease_expires_at = NULL, error_code = ?, error_message = ?,
                            updated_at = ?, completed_at = ?
                        WHERE work_unit_id = ?""",
                        (error_code or "execution_failed", error_message or "Worker execution failed", now_encoded, now_encoded, work_unit_id),
                    )
                    message_reason = "failed_terminal"
                else:
                    connection.execute(
                        """UPDATE work_units SET
                            status = 'QUEUED', current_attempt_id = NULL, assigned_node_id = NULL,
                            lease_expires_at = NULL, progress_percent = 0,
                            error_code = ?, error_message = ?, updated_at = ?
                        WHERE work_unit_id = ?""",
                        (error_code or "execution_failed", error_message or "Requeued after failure", now_encoded, work_unit_id),
                    )
                    message_reason = "failed_requeued"

            self._refresh_node_execution_load_in_tx(connection, node_id)
            updated_task = self._recompute_task_status_in_tx(connection, task_id, now_encoded)
            updated_unit = connection.execute("SELECT * FROM work_units WHERE work_unit_id = ?", (work_unit_id,)).fetchone()
            updated_attempt = connection.execute("SELECT * FROM work_attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            all_completed = (
                updated_task is not None
                and int(updated_task["completed_units"]) == int(updated_task["total_units"])
                and updated_task["status"] not in ("COMPLETED", "FAILED", "CANCELLED", "EXPIRED")
            )
            # Only record accepted result traces AFTER ownership, duplicate, and stale-attempt checks pass.
            self._insert_trace_in_tx(
                connection,
                task_id=task_id,
                work_unit_id=work_unit_id,
                attempt_id=attempt_id,
                node_id=node_id,
                handler_id=handler_id,
                handler_version=handler_version,
                stage="work.result_received",
                status="COMPLETED" if succeeded else "FAILED",
                correlation_id=trace_correlation_id,
                occurred_at=now,
                metadata={"worker_duration_ms": duration_ms},
            )
            if succeeded and trace_validate_ms is not None:
                self._insert_trace_in_tx(
                    connection,
                    task_id=task_id,
                    work_unit_id=work_unit_id,
                    attempt_id=attempt_id,
                    node_id=node_id,
                    handler_id=handler_id,
                    handler_version=handler_version,
                    stage="work.result_validated",
                    status="VALID",
                    duration_ms=trace_validate_ms,
                    correlation_id=trace_correlation_id,
                    occurred_at=now,
                )
            fail_meta: dict[str, Any] = {"worker_duration_ms": duration_ms}
            if not succeeded and error_code:
                fail_meta["error_code"] = error_code
            self._insert_trace_in_tx(
                connection,
                task_id=task_id,
                work_unit_id=work_unit_id,
                attempt_id=attempt_id,
                node_id=node_id,
                handler_id=handler_id,
                handler_version=handler_version,
                stage="work.completed" if succeeded else "work.failed",
                status=str(updated_unit["status"]) if updated_unit is not None else "FAILED",
                correlation_id=trace_correlation_id,
                occurred_at=now,
                metadata=fail_meta,
            )
            return {
                "accepted": True,
                "reason": message_reason,
                "task_status": str(updated_task["status"]) if updated_task is not None else "FAILED",
                "unit_status": str(updated_unit["status"]) if updated_unit is not None else "FAILED",
                "attempt_status": str(updated_attempt["status"]) if updated_attempt is not None else "FAILED",
                "all_units_completed": all_completed,
            }

    def finalize_task_completed(
        self,
        *,
        task_id: str,
        result_sha256: str,
        summary_json: str,
        now: datetime,
        handler_id: str | None = None,
        handler_version: str | None = None,
        trace_aggregation_ms: float | None = None,
        trace_unit_count: int | None = None,
        trace_correlation_id: str | None = None,
    ) -> bool:
        now_encoded = encode_time(now)
        with self.immediate_transaction() as connection:
            cursor = connection.execute(
                """UPDATE tasks SET
                    status = 'COMPLETED', result_sha256 = ?, aggregated_summary_json = ?,
                    completed_units = total_units, error_code = NULL, error_message = NULL,
                    updated_at = ?, completed_at = ?
                WHERE task_id = ? AND status NOT IN ('COMPLETED', 'FAILED', 'CANCELLED', 'EXPIRED')""",
                (result_sha256, summary_json, now_encoded, now_encoded, task_id),
            )
            if cursor.rowcount == 1:
                if trace_aggregation_ms is not None:
                    self._insert_trace_in_tx(
                        connection,
                        task_id=task_id,
                        handler_id=handler_id,
                        handler_version=handler_version,
                        stage="task.aggregation_completed",
                        status="COMPLETED",
                        duration_ms=trace_aggregation_ms,
                        correlation_id=trace_correlation_id,
                        occurred_at=now,
                    )
                self._insert_trace_in_tx(
                    connection,
                    task_id=task_id,
                    handler_id=handler_id,
                    handler_version=handler_version,
                    stage="task.completed",
                    status="COMPLETED",
                    correlation_id=trace_correlation_id,
                    occurred_at=now,
                    metadata={"unit_count": trace_unit_count} if trace_unit_count is not None else None,
                )
            return cursor.rowcount == 1

    def finalize_task_failed(
        self,
        *,
        task_id: str,
        error_code: str,
        error_message: str,
        now: datetime,
    ) -> bool:
        now_encoded = encode_time(now)
        with self.immediate_transaction() as connection:
            cursor = connection.execute(
                """UPDATE tasks SET
                    status = 'FAILED', error_code = ?, error_message = ?,
                    updated_at = ?, completed_at = ?
                WHERE task_id = ? AND status NOT IN ('COMPLETED', 'FAILED', 'CANCELLED', 'EXPIRED')""",
                (error_code, error_message, now_encoded, now_encoded, task_id),
            )
            return cursor.rowcount == 1

    def cancel_task(
        self,
        task_id: str,
        now: datetime,
        *,
        trace_correlation_id: str | None = None,
    ) -> tuple[sqlite3.Row | None, list[tuple[str, str]]]:
        """Cancel a task and return ``(task_row, [(node_id, attempt_id), ...])`` to notify."""
        now_encoded = encode_time(now)
        with self.immediate_transaction() as connection:
            task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task is None:
                return None, []
            if task["status"] in ("COMPLETED", "FAILED", "CANCELLED", "EXPIRED"):
                return task, []
            active_rows = connection.execute(
                """SELECT assigned_node_id, current_attempt_id FROM work_units
                WHERE task_id = ? AND status IN ('ASSIGNED', 'RUNNING')
                  AND assigned_node_id IS NOT NULL AND current_attempt_id IS NOT NULL""",
                (task_id,),
            ).fetchall()
            notify = [(str(r["assigned_node_id"]), str(r["current_attempt_id"])) for r in active_rows]
            connection.execute(
                """UPDATE work_attempts SET
                    status = 'CANCELLED', error_code = 'task_cancelled',
                    error_message = 'Task cancelled by coordinator', finished_at = ?
                WHERE task_id = ? AND status IN ('ASSIGNED', 'RUNNING')""",
                (now_encoded, task_id),
            )
            connection.execute(
                """UPDATE work_units SET
                    status = 'CANCELLED', current_attempt_id = NULL, assigned_node_id = NULL,
                    lease_expires_at = NULL, error_code = 'task_cancelled',
                    error_message = 'Task cancelled by coordinator', updated_at = ?, completed_at = ?
                WHERE task_id = ? AND status IN ('CREATED', 'QUEUED', 'ASSIGNED', 'RUNNING')""",
                (now_encoded, now_encoded, task_id),
            )
            connection.execute(
                """UPDATE tasks SET
                    status = 'CANCELLED', error_code = 'task_cancelled',
                    error_message = 'Task cancelled by coordinator', updated_at = ?, completed_at = ?
                WHERE task_id = ?""",
                (now_encoded, now_encoded, task_id),
            )
            for node_id, _ in notify:
                self._refresh_node_execution_load_in_tx(connection, node_id)
            self._insert_trace_in_tx(
                connection,
                task_id=task_id,
                handler_id=str(task["handler_id"]),
                handler_version=str(task["handler_version"]),
                stage="task.cancelled",
                status="CANCELLED",
                correlation_id=trace_correlation_id,
                occurred_at=now,
            )
            updated = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return updated, notify

    def has_queued_work_for_node(
        self, node_id: str, worker_role_tag: str = "android", *, now: datetime | None = None
    ) -> bool:
        effective_now = now if now is not None else utc_now()
        with self.connection() as connection:
            handlers = connection.execute(
                "SELECT handler_id, handler_version FROM node_handlers WHERE node_id = ?", (node_id,)
            ).fetchall()
            handler_set = [(str(r["handler_id"]), str(r["handler_version"])) for r in handlers]
            if not handler_set:
                return False
            pair_clauses = " OR ".join("(t.handler_id = ? AND t.handler_version = ?)" for _ in handler_set)
            pair_params: list[Any] = []
            for h_id, h_ver in handler_set:
                pair_params.extend([h_id, h_ver])
            rows = connection.execute(
                f"""SELECT t.deadline_at FROM work_units u
                JOIN tasks t ON t.task_id = u.task_id
                WHERE u.status = 'QUEUED' AND t.status IN ('QUEUED', 'ASSIGNED', 'RUNNING')
                  AND u.target_role IN ('any', ?)
                  AND ({pair_clauses})
                LIMIT 64""",
                (worker_role_tag, *pair_params),
            ).fetchall()
            return any(not _is_expired_timestamp(r["deadline_at"], effective_now) for r in rows)

    _TRACE_SAFE_METADATA_KEYS: frozenset[str] = frozenset(
        {
            "total_units",
            "attempt_number",
            "worker_duration_ms",
            "progress_percent",
            "error_code",
            "target_role",
            "created",
            "accepted",
            "reason",
            "reclaimed_count",
            "unit_count",
        }
    )
    _TRACE_SLUG_KEYS: frozenset[str] = frozenset({"error_code", "reason", "target_role"})
    _TRACE_SLUG_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,48}$")

    def _sanitize_trace_metadata(
        self,
        metadata: dict[str, Any] | None,
    ) -> str | None:
        if not metadata:
            return None
        filtered: dict[str, Any] = {}
        for k, v in metadata.items():
            if k not in self._TRACE_SAFE_METADATA_KEYS:
                continue
            if k in self._TRACE_SLUG_KEYS:
                if isinstance(v, str) and self._TRACE_SLUG_RE.match(v):
                    filtered[k] = v
                continue
            if isinstance(v, bool):
                filtered[k] = v
            elif isinstance(v, int):
                filtered[k] = v
            elif isinstance(v, float):
                if math.isfinite(v):
                    filtered[k] = v
            elif isinstance(v, str) and self._TRACE_SLUG_RE.match(v):
                filtered[k] = v
        if not filtered:
            return None
        return json.dumps(filtered, separators=(",", ":"), sort_keys=True, allow_nan=False)

    def _insert_trace_in_tx(
        self,
        connection: sqlite3.Connection,
        *,
        task_id: str,
        stage: str,
        occurred_at: datetime | None = None,
        work_unit_id: str | None = None,
        attempt_id: str | None = None,
        node_id: str | None = None,
        handler_id: str | None = None,
        handler_version: str | None = None,
        status: str | None = None,
        duration_ms: float | None = None,
        correlation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        max_rows: int = 10_000,
    ) -> int | None:
        """Insert a trace row inside the caller's open transaction using a SAVEPOINT.

        Any trace error rolls back only the savepoint, never the enclosing task transaction.
        """
        encoded_meta = self._sanitize_trace_metadata(metadata)
        rounded_dur: float | None = None
        if duration_ms is not None and not isinstance(duration_ms, bool):
            f_dur = float(duration_ms)
            if math.isfinite(f_dur):
                rounded_dur = round(max(0.0, f_dur), 3)
        safe_stage = stage[:64] if self._TRACE_SLUG_RE.match(stage[:64]) else "unknown"
        safe_status = status[:32] if (status is not None and self._TRACE_SLUG_RE.match(status[:32])) else None
        safe_corr = correlation_id[:64] if (correlation_id is not None and self._TRACE_SLUG_RE.match(correlation_id[:64])) else None
        when = encode_time(occurred_at if occurred_at is not None else utc_now())
        bounded_max = max(100, min(int(max_rows), 50_000))
        sp_name = "pc_trace_sp"
        try:
            connection.execute(f"SAVEPOINT {sp_name}")
            cur = connection.execute(
                """INSERT INTO execution_traces (
                    task_id, work_unit_id, attempt_id, node_id,
                    handler_id, handler_version, stage, status,
                    duration_ms, correlation_id, occurred_at, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    work_unit_id,
                    attempt_id,
                    node_id,
                    handler_id,
                    handler_version,
                    safe_stage,
                    safe_status,
                    rounded_dur,
                    safe_corr,
                    when,
                    encoded_meta,
                ),
            )
            row_id = int(cur.lastrowid) if cur.lastrowid is not None else None
            self._trace_writes_since_prune += 1
            # Prune strictly for small custom bounds (<10_000) or every 50 inserts at the default 10,000 soft bound.
            should_prune = bounded_max < 10_000 or self._trace_writes_since_prune >= 50
            if should_prune:
                self._trace_writes_since_prune = 0
                count_row = connection.execute("SELECT COUNT(*) AS cnt FROM execution_traces").fetchone()
                total = int(count_row["cnt"]) if count_row is not None else 0
                if total > bounded_max:
                    excess = total - bounded_max
                    cur_del = connection.execute(
                        """DELETE FROM execution_traces WHERE trace_id IN (
                            SELECT et.trace_id FROM execution_traces et
                            LEFT JOIN tasks t ON t.task_id = et.task_id
                            WHERE t.status IS NULL OR t.status IN ('COMPLETED', 'FAILED', 'CANCELLED', 'EXPIRED')
                            ORDER BY et.trace_id ASC LIMIT ?
                        )""",
                        (excess,),
                    )
                    removed = cur_del.rowcount if cur_del.rowcount and cur_del.rowcount > 0 else 0
                    remaining_excess = excess - removed
                    if remaining_excess > 0:
                        connection.execute(
                            """DELETE FROM execution_traces WHERE trace_id IN (
                                SELECT trace_id FROM execution_traces ORDER BY trace_id ASC LIMIT ?
                            )""",
                            (remaining_excess,),
                        )
            connection.execute(f"RELEASE SAVEPOINT {sp_name}")
            return row_id
        except sqlite3.Error as exc:
            try:
                connection.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                connection.execute(f"RELEASE SAVEPOINT {sp_name}")
            except sqlite3.Error:
                pass
            logger.debug("Execution trace write skipped task_id=%s stage=%s: %s", task_id, safe_stage, type(exc).__name__)
            return None

    def record_execution_trace(
        self,
        *,
        task_id: str,
        stage: str,
        occurred_at: datetime | None = None,
        work_unit_id: str | None = None,
        attempt_id: str | None = None,
        node_id: str | None = None,
        handler_id: str | None = None,
        handler_version: str | None = None,
        status: str | None = None,
        duration_ms: float | None = None,
        correlation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        max_rows: int = 10_000,
    ) -> int | None:
        """Persist a bounded, privacy-safe execution lifecycle trace record (standalone tx)."""
        try:
            with self.connection() as connection:
                return self._insert_trace_in_tx(
                    connection,
                    task_id=task_id,
                    stage=stage,
                    occurred_at=occurred_at,
                    work_unit_id=work_unit_id,
                    attempt_id=attempt_id,
                    node_id=node_id,
                    handler_id=handler_id,
                    handler_version=handler_version,
                    status=status,
                    duration_ms=duration_ms,
                    correlation_id=correlation_id,
                    metadata=metadata,
                    max_rows=max_rows,
                )
        except sqlite3.Error as exc:
            logger.debug("Execution trace write skipped task_id=%s stage=%s: %s", task_id, stage, type(exc).__name__)
            return None

    @staticmethod
    def _row_to_trace_dict(r: sqlite3.Row) -> dict[str, Any]:
        meta = json.loads(r["metadata_json"]) if r["metadata_json"] else None
        return {
            "trace_id": int(r["trace_id"]),
            "task_id": str(r["task_id"]),
            "work_unit_id": r["work_unit_id"],
            "attempt_id": r["attempt_id"],
            "node_id": r["node_id"],
            "handler_id": r["handler_id"],
            "handler_version": r["handler_version"],
            "stage": str(r["stage"]),
            "status": r["status"],
            "duration_ms": float(r["duration_ms"]) if r["duration_ms"] is not None else None,
            "correlation_id": r["correlation_id"],
            "occurred_at": str(r["occurred_at"]),
            "metadata": meta,
        }

    def get_task_traces(self, task_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit), 1000))
        with self.connection() as connection:
            rows = connection.execute(
                """SELECT trace_id, task_id, work_unit_id, attempt_id, node_id,
                          handler_id, handler_version, stage, status,
                          duration_ms, correlation_id, occurred_at, metadata_json
                   FROM execution_traces
                   WHERE task_id = ?
                   ORDER BY trace_id ASC
                   LIMIT ?""",
                (task_id, bounded),
            ).fetchall()
        return [self._row_to_trace_dict(r) for r in rows]

    def build_task_trace_summary(self, task_id: str, *, limit: int = 200) -> dict[str, Any]:
        """Compute accurate, retry-isolated stage latency summary independent of page limit.

        Stage durations (`validation_ms`, `persist_ms`, `aggregation_ms`, `validate_ms`,
        `commit_ms`) come from monotonic `perf_counter()` measurements where recorded.
        Chronology deltas (`total_server_ms`, `queue_wait_ms`, `assign_to_result_ms`) are
        UTC wall-clock timestamp differences and are documented as such.
        Missing stages are represented as None (never fabricated as 0).
        """
        bounded = max(1, min(int(limit), 1000))
        with self.connection() as connection:
            total_trace_count = int(
                connection.execute(
                    "SELECT COUNT(*) AS cnt FROM execution_traces WHERE task_id = ?", (task_id,)
                ).fetchone()["cnt"]
            )
            page_rows = connection.execute(
                """SELECT trace_id, task_id, work_unit_id, attempt_id, node_id,
                          handler_id, handler_version, stage, status,
                          duration_ms, correlation_id, occurred_at, metadata_json
                   FROM execution_traces
                   WHERE task_id = ?
                   ORDER BY trace_id ASC
                   LIMIT ?""",
                (task_id, bounded),
            ).fetchall()
            # Compute summary over all lifecycle rows (excluding noisy intermediate work.progress)
            # so truncation of the returned trace page never hides task completion or aggregation metrics.
            summary_rows = connection.execute(
                """SELECT trace_id, task_id, work_unit_id, attempt_id, node_id,
                          handler_id, handler_version, stage, status,
                          duration_ms, correlation_id, occurred_at, metadata_json
                   FROM execution_traces
                   WHERE task_id = ? AND stage != 'work.progress'
                   ORDER BY trace_id ASC""",
                (task_id,),
            ).fetchall()
        traces = [self._row_to_trace_dict(r) for r in page_rows]
        lifecycle = [self._row_to_trace_dict(r) for r in summary_rows]

        task_submitted_at: datetime | None = None
        task_persisted_at: datetime | None = None
        task_completed_at: datetime | None = None
        validation_ms: float | None = None
        persist_ms: float | None = None
        aggregation_ms: float | None = None
        reclaim_count = 0
        cancelled = False

        # Track attempts independently so retries NEVER contaminate assign_to_result_ms or exec totals.
        attempt_map: dict[tuple[str, str], dict[str, Any]] = {}
        unit_order: dict[str, list[tuple[str, str]]] = {}
        unit_latest_status: dict[str, str | None] = {}
        unit_latest_node: dict[str, str | None] = {}
        all_attempt_ids: set[str] = set()
        queue_waits: list[float] = []
        completed_worker_execs: list[float] = []
        failed_worker_execs: list[float] = []
        validate_totals: list[float] = []
        commit_totals: list[float] = []

        for row in lifecycle:
            stage = row["stage"]
            ts = _parse_utc_timestamp(row["occurred_at"])
            dur = row["duration_ms"]
            meta = row["metadata"] or {}
            uid = row["work_unit_id"]
            aid = row["attempt_id"]
            if aid:
                all_attempt_ids.add(aid)

            if stage == "task.submitted" and ts is not None and task_submitted_at is None:
                task_submitted_at = ts
            elif stage == "task.validated" and dur is not None:
                validation_ms = dur
            elif stage == "task.persisted":
                if ts is not None and task_persisted_at is None:
                    task_persisted_at = ts
                if dur is not None:
                    persist_ms = dur
            elif stage == "task.aggregation_completed" and dur is not None:
                aggregation_ms = dur
            elif stage == "task.completed" and ts is not None:
                task_completed_at = ts
            elif stage == "task.cancelled":
                cancelled = True
                if ts is not None and task_completed_at is None:
                    task_completed_at = ts
            elif stage == "work.reclaimed":
                reclaim_count += 1

            if uid and aid:
                key = (uid, aid)
                if key not in attempt_map:
                    attempt_map[key] = {
                        "work_unit_id": uid,
                        "attempt_id": aid,
                        "node_id": None,
                        "status": None,
                        "queue_wait_ms": None,
                        "assign_to_result_ms": None,
                        "worker_duration_ms": None,
                        "validate_ms": None,
                        "commit_ms": None,
                        "_assigned_at": None,
                    }
                    unit_order.setdefault(uid, []).append(key)
                att = attempt_map[key]
                if row["node_id"]:
                    att["node_id"] = row["node_id"]
                    unit_latest_node[uid] = row["node_id"]
                if stage == "work.assigned":
                    if att["_assigned_at"] is None and ts is not None:
                        att["_assigned_at"] = ts
                        if task_persisted_at is not None:
                            qw = round(max(0.0, (ts - task_persisted_at).total_seconds() * 1000.0), 2)
                            att["queue_wait_ms"] = qw
                            # Record initial queue wait once per unit (first attempt).
                            if len(unit_order[uid]) == 1:
                                queue_waits.append(qw)
                    att["status"] = "ASSIGNED"
                    unit_latest_status[uid] = "ASSIGNED"
                elif stage == "work.result_received":
                    if ts is not None and att["_assigned_at"] is not None:
                        att["assign_to_result_ms"] = round(
                            max(0.0, (ts - att["_assigned_at"]).total_seconds() * 1000.0), 2
                        )
                elif stage == "work.result_validated" and dur is not None:
                    att["validate_ms"] = round(dur, 2)
                    validate_totals.append(dur)
                elif stage in ("work.completed", "work.failed"):
                    att["status"] = "COMPLETED" if stage == "work.completed" else "FAILED"
                    unit_latest_status[uid] = att["status"]
                    if dur is not None:
                        att["commit_ms"] = round(dur, 2)
                        commit_totals.append(dur)
                    wd = meta.get("worker_duration_ms")
                    if isinstance(wd, (int, float)) and not isinstance(wd, bool) and math.isfinite(float(wd)):
                        att["worker_duration_ms"] = round(float(wd), 2)
                        if stage == "work.completed":
                            completed_worker_execs.append(float(wd))
                        else:
                            failed_worker_execs.append(float(wd))
                elif stage == "work.reclaimed":
                    att["status"] = row["status"] or "RECLAIMED"
                    unit_latest_status[uid] = att["status"]

        per_unit = []
        for uid in sorted(unit_order):
            keys = unit_order[uid]
            # Prefer the completed attempt if present; otherwise use the most recent attempt.
            chosen_key = next(
                (k for k in reversed(keys) if attempt_map[k]["status"] == "COMPLETED"),
                keys[-1],
            )
            chosen = attempt_map[chosen_key]
            per_unit.append(
                {
                    "work_unit_id": uid,
                    "node_id": chosen["node_id"] or unit_latest_node.get(uid),
                    "attempt_id": chosen["attempt_id"],
                    "attempt_count": len(keys),
                    "status": chosen["status"] or unit_latest_status.get(uid),
                    "queue_wait_ms": attempt_map[keys[0]]["queue_wait_ms"],
                    "assign_to_result_ms": chosen["assign_to_result_ms"],
                    "worker_duration_ms": chosen["worker_duration_ms"],
                    "validate_ms": chosen["validate_ms"],
                    "commit_ms": chosen["commit_ms"],
                    "attempts": [
                        {
                            "attempt_id": attempt_map[k]["attempt_id"],
                            "node_id": attempt_map[k]["node_id"],
                            "status": attempt_map[k]["status"],
                            "assign_to_result_ms": attempt_map[k]["assign_to_result_ms"],
                            "worker_duration_ms": attempt_map[k]["worker_duration_ms"],
                            "validate_ms": attempt_map[k]["validate_ms"],
                            "commit_ms": attempt_map[k]["commit_ms"],
                        }
                        for k in keys
                    ],
                }
            )

        total_server_ms = None
        if task_submitted_at is not None and task_completed_at is not None:
            total_server_ms = round(max(0.0, (task_completed_at - task_submitted_at).total_seconds() * 1000.0), 2)

        return {
            "task_id": task_id,
            "trace_count": len(traces),
            "total_trace_count": total_trace_count,
            "truncated": total_trace_count > len(traces),
            "timing_semantics": {
                "monotonic_ms_fields": ["validation_ms", "persist_ms", "aggregation_ms", "validate_ms", "commit_ms"],
                "utc_wall_delta_ms_fields": ["total_server_ms", "queue_wait_ms", "assign_to_result_ms"],
            },
            "summary": {
                "total_server_ms": total_server_ms,
                "validation_ms": round(validation_ms, 2) if validation_ms is not None else None,
                "persist_ms": round(persist_ms, 2) if persist_ms is not None else None,
                "aggregation_ms": round(aggregation_ms, 2) if aggregation_ms is not None else None,
                "queue_to_claim_avg_ms": round(sum(queue_waits) / len(queue_waits), 2) if queue_waits else None,
                "queue_to_claim_max_ms": round(max(queue_waits), 2) if queue_waits else None,
                "worker_exec_total_ms": round(sum(completed_worker_execs), 2) if completed_worker_execs else None,
                "worker_exec_avg_ms": (
                    round(sum(completed_worker_execs) / len(completed_worker_execs), 2)
                    if completed_worker_execs
                    else None
                ),
                "failed_worker_exec_total_ms": round(sum(failed_worker_execs), 2) if failed_worker_execs else None,
                "result_validate_total_ms": round(sum(validate_totals), 2) if validate_totals else None,
                "result_commit_total_ms": round(sum(commit_totals), 2) if commit_totals else None,
                "attempt_count": len(all_attempt_ids),
                "reclaim_count": reclaim_count,
                "cancelled": cancelled,
            },
            "per_unit": per_unit,
            "traces": traces,
        }
