"""Small SQLite persistence layer for coordinator identity and pairing state."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def encode_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def decode_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self.initialize()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            connection = sqlite3.connect(self.path, timeout=10)
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("PRAGMA busy_timeout = 10000")
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.close()

    def initialize(self) -> None:
        with self.connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.executescript(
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
                );
                CREATE TABLE IF NOT EXISTS pairing_requests (
                    request_id TEXT PRIMARY KEY,
                    node_id TEXT NOT NULL,
                    node_payload TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired', 'claimed')),
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    capability_json TEXT
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    node_id TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked_at TEXT,
                    revoked_reason TEXT,
                    FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS capability_profiles (
                    node_id TEXT PRIMARY KEY,
                    profile_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_pairing_requests_node ON pairing_requests(node_id);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_pairing_per_node
                    ON pairing_requests(node_id) WHERE status IN ('pending', 'approved');
                CREATE INDEX IF NOT EXISTS idx_sessions_node ON sessions(node_id);
                """
            )
            self._ensure_column(connection, "pairing_requests", "capability_json", "TEXT")
            self._ensure_column(connection, "sessions", "revoked_reason", "TEXT")

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection,
        table: str,
        column: str,
        column_type: str,
    ) -> None:
        columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")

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

    def list_pairing_requests(
        self, statuses: tuple[str, ...] = ("pending", "approved")
    ) -> list[sqlite3.Row]:
        if not statuses:
            return []
        placeholders = ", ".join("?" for _ in statuses)
        with self.connection() as connection:
            return list(
                connection.execute(
                    f"SELECT * FROM pairing_requests WHERE status IN ({placeholders}) "
                    "ORDER BY created_at ASC",
                    statuses,
                )
            )

    def cleanup_expired_pairings(self, now: datetime) -> int:
        with self.connection() as connection:
            cursor = connection.execute(
                """UPDATE pairing_requests SET status = 'expired'
                WHERE status IN ('pending', 'approved') AND expires_at <= ?""",
                (encode_time(now),),
            )
            return cursor.rowcount

    def get_active_pairing_for_node(self, node_id: str) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute(
                """SELECT * FROM pairing_requests
                WHERE node_id = ? AND status IN ('pending', 'approved')
                ORDER BY created_at DESC LIMIT 1""",
                (node_id,),
            ).fetchone()

    def count_active_pairings(self) -> int:
        with self.connection() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM pairing_requests WHERE status IN ('pending', 'approved')"
                ).fetchone()[0]
            )

    def set_pairing_status(self, request_id: str, status: str, now: datetime | None = None) -> bool:
        allowed_sources = {
            "rejected": ("pending",),
            "expired": ("pending", "approved"),
        }.get(status)
        if allowed_sources is None:
            raise ValueError(f"Unsupported pairing status transition: {status}")
        placeholders = ", ".join("?" for _ in allowed_sources)
        with self.connection() as connection:
            parameters: list[Any] = [status, request_id, *allowed_sources]
            expiry_clause = ""
            if status == "expired":
                if now is None:
                    raise ValueError("An expiration time is required for expired transitions")
                expiry_clause = " AND expires_at <= ?"
                parameters.append(encode_time(now))
            cursor = connection.execute(
                f"UPDATE pairing_requests SET status = ? WHERE request_id = ? "
                f"AND status IN ({placeholders}){expiry_clause}",
                parameters,
            )
            return cursor.rowcount == 1

    def approve_pairing(
        self,
        request_id: str,
        node: dict[str, Any],
        created_at: datetime,
    ) -> bool:
        """Atomically register/update a node and approve its claim request."""
        with self.connection() as connection:
            current = connection.execute(
                "SELECT status, capability_json FROM pairing_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if current is None or current["status"] != "pending":
                return False
            encoded_time = encode_time(created_at)
            connection.execute(
                """INSERT INTO nodes
                (node_id, display_name, role, agent_version, protocol_version, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    role = excluded.role,
                    agent_version = excluded.agent_version,
                    protocol_version = excluded.protocol_version,
                    status = 'pending'""",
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
                """UPDATE sessions SET revoked_at = ?, revoked_reason = 'repaired'
                WHERE node_id = ? AND revoked_at IS NULL""",
                (encoded_time, node["node_id"]),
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
        with self.connection() as connection:
            updated = connection.execute(
                """UPDATE pairing_requests SET status = 'claimed'
                WHERE request_id = ? AND node_id = ? AND token_hash = ?
                AND status = 'approved' AND expires_at > ?""",
                (request_id, node_id, claim_hash, encode_time(now)),
            )
            if updated.rowcount != 1:
                return False
            connection.execute(
                """INSERT INTO sessions
                (session_id, node_id, token_hash, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)""",
                (session_id, node_id, session_token_hash, encode_time(now), encode_time(session_expires_at)),
            )
            connection.execute("UPDATE nodes SET status = 'available' WHERE node_id = ?", (node_id,))
            return True

    def create_node(self, node: dict[str, Any], created_at: datetime) -> None:
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO nodes
                (node_id, display_name, role, agent_version, protocol_version, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'available', ?)""",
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

    def update_heartbeat(self, node_id: str, status: str, seen_at: datetime) -> None:
        with self.connection() as connection:
            connection.execute(
                "UPDATE nodes SET status = ?, last_seen_at = ? WHERE node_id = ?",
                (status, encode_time(seen_at), node_id),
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

    def revoke_sessions(
        self, node_id: str, revoked_at: datetime, reason: str = "revoked"
    ) -> int:
        with self.connection() as connection:
            cursor = connection.execute(
                """UPDATE sessions SET revoked_at = ?, revoked_reason = ?
                WHERE node_id = ? AND revoked_at IS NULL""",
                (encode_time(revoked_at), reason, node_id),
            )
            return cursor.rowcount

    def revoke_expired_sessions(self, now: datetime) -> int:
        with self.connection() as connection:
            cursor = connection.execute(
                """UPDATE sessions SET revoked_at = expires_at, revoked_reason = 'expired'
                WHERE revoked_at IS NULL AND expires_at <= ?""",
                (encode_time(now),),
            )
            return cursor.rowcount

    def has_active_session(self, node_id: str, now: datetime) -> bool:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT 1 FROM sessions
                WHERE node_id = ? AND revoked_at IS NULL AND expires_at > ?
                LIMIT 1""",
                (node_id, encode_time(now)),
            ).fetchone()
            return row is not None

    def renew_session(
        self,
        old_session_id: str,
        node_id: str,
        new_session_id: str,
        new_token_hash: str,
        now: datetime,
        new_expires_at: datetime,
    ) -> bool:
        """Atomically rotate an active, unexpired session into a new session."""
        now_encoded = encode_time(now)
        with self.connection() as connection:
            cursor = connection.execute(
                """UPDATE sessions SET revoked_at = ?, revoked_reason = 'renewed'
                WHERE session_id = ? AND node_id = ? AND revoked_at IS NULL AND expires_at > ?""",
                (now_encoded, old_session_id, node_id, now_encoded),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                """INSERT INTO sessions
                (session_id, node_id, token_hash, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)""",
                (new_session_id, node_id, new_token_hash, now_encoded, encode_time(new_expires_at)),
            )
            return True

    def unpair_node(self, node_id: str) -> bool:
        with self.connection() as connection:
            node = connection.execute("SELECT 1 FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
            if node is None:
                return False
            connection.execute(
                """UPDATE pairing_requests SET status = 'rejected'
                WHERE node_id = ? AND status IN ('pending', 'approved')""",
                (node_id,),
            )
            cursor = connection.execute("DELETE FROM nodes WHERE node_id = ?", (node_id,))
            return cursor.rowcount == 1
