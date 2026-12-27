"""Small SQLite persistence layer for coordinator identity and pairing state."""

from __future__ import annotations

import hmac
import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2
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
