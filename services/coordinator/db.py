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
        with self._lock, sqlite3.connect(self.path, timeout=10) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            yield connection

    def initialize(self) -> None:
        with self.connection() as connection:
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
                    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    node_id TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked_at TEXT,
                    FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS capability_profiles (
                    node_id TEXT PRIMARY KEY,
                    profile_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_pairing_requests_node ON pairing_requests(node_id);
                CREATE INDEX IF NOT EXISTS idx_sessions_node ON sessions(node_id);
                """
            )

    def create_pairing_request(
        self,
        request_id: str,
        node_id: str,
        node_payload: dict[str, Any],
        token_hash: str,
        created_at: datetime,
        expires_at: datetime,
    ) -> None:
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO pairing_requests
                (request_id, node_id, node_payload, token_hash, status, created_at, expires_at)
                VALUES (?, ?, ?, ?, 'pending', ?, ?)""",
                (
                    request_id,
                    node_id,
                    json.dumps(node_payload, separators=(",", ":")),
                    token_hash,
                    encode_time(created_at),
                    encode_time(expires_at),
                ),
            )

    def get_pairing_request(self, request_id: str) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute(
                "SELECT * FROM pairing_requests WHERE request_id = ?", (request_id,)
            ).fetchone()

    def set_pairing_status(self, request_id: str, status: str) -> None:
        with self.connection() as connection:
            connection.execute(
                "UPDATE pairing_requests SET status = ? WHERE request_id = ?",
                (status, request_id),
            )

    def approve_pairing(
        self,
        request_id: str,
        node: dict[str, Any],
        session_id: str,
        session_token_hash: str,
        created_at: datetime,
        session_expires_at: datetime,
    ) -> None:
        """Atomically register a node, close its request, and issue its session."""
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
            connection.execute(
                "UPDATE pairing_requests SET status = 'approved' WHERE request_id = ?",
                (request_id,),
            )
            connection.execute(
                """INSERT INTO sessions
                (session_id, node_id, token_hash, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)""",
                (
                    session_id,
                    node["node_id"],
                    session_token_hash,
                    encode_time(created_at),
                    encode_time(session_expires_at),
                ),
            )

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
            return list(connection.execute("SELECT * FROM nodes ORDER BY created_at"))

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
