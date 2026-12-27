"""Tests for SQLite schema versioning, PRAGMAs, renewal grace, node state separation, retention, and registry pop."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.coordinator.connections import ActiveConnection, ConnectionRegistry
from services.coordinator.db import (
    SCHEMA_VERSION,
    Database,
    decode_time,
    encode_time,
    utc_now,
)
from services.coordinator.security import token_hash


def _node_dict(node_id: str, display_name: str | None = None) -> dict:
    return {
        "node_id": node_id,
        "display_name": display_name or f"Worker {node_id}",
        "role": "worker",
        "agent_version": "0.3.0",
        "protocol_version": "1.0.0",
    }


def _seed_paired_node(db: Database, node_id: str = "node-1", session_id: str = "sess-1", token: str = "tok-1") -> datetime:
    now = utc_now()
    node = _node_dict(node_id)
    req_id = f"req-{node_id}-{session_id}"
    db.create_pairing_request(
        req_id,
        node_id,
        node,
        token_hash(f"claim-{req_id}"),
        now,
        now + timedelta(minutes=5),
    )
    assert db.approve_pairing(req_id, node, now) is True
    assert (
        db.claim_pairing(
            req_id,
            node_id,
            token_hash(f"claim-{req_id}"),
            now,
            session_id,
            token_hash(token),
            now + timedelta(hours=1),
        )
        is True
    )
    return now


def test_pragma_consistency_across_all_connection_helpers(tmp_path: Path):
    db = Database(tmp_path / "pragmas.sqlite3")
    assert db.get_schema_version() == SCHEMA_VERSION == 3

    with db.connection() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
        # 1 == NORMAL
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1

    with db.immediate_transaction() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1


def test_unsupported_future_schema_version_raises(tmp_path: Path):
    db_path = tmp_path / "future.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
    with pytest.raises(RuntimeError, match="Unsupported database schema version 99"):
        Database(db_path)


def test_v0_legacy_database_migrates_to_v2_preserving_data(tmp_path: Path):
    db_path = tmp_path / "legacy_v0.sqlite3"
    now = encode_time(utc_now())
    future = encode_time(utc_now() + timedelta(hours=2))
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            PRAGMA foreign_keys = OFF;
            CREATE TABLE nodes (
                node_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('coordinator', 'worker', 'hybrid')),
                agent_version TEXT NOT NULL,
                protocol_version TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'available', 'busy', 'paused', 'offline')),
                created_at TEXT NOT NULL,
                last_seen_at TEXT
            );
            CREATE TABLE pairing_requests (
                request_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                node_payload TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
            );
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT,
                FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
            );
            CREATE TABLE capability_profiles (
                node_id TEXT PRIMARY KEY,
                profile_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
            );
            PRAGMA user_version = 0;
            """
        )
        conn.execute(
            "INSERT INTO nodes VALUES ('infinix-x6815b', 'Infinix', 'worker', '0.3.0', '1.0.0', 'busy', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('infinix-sess', 'infinix-x6815b', ?, ?, ?, NULL)",
            (token_hash("infinix-existing-token"), now, future),
        )
        conn.execute(
            "INSERT INTO pairing_requests VALUES ('old-req', 'unpaired-node', ?, ?, 'pending', ?, ?)",
            (json.dumps(_node_dict("unpaired-node")), token_hash("old-claim"), now, future),
        )
        conn.execute(
            "INSERT INTO capability_profiles VALUES ('infinix-x6815b', ?, ?)",
            (json.dumps({"os_name": "Android"}), now),
        )
        conn.commit()

    db = Database(db_path)
    assert db.get_schema_version() == SCHEMA_VERSION

    # Existing Infinix node, session, profile, and pending pairing are all preserved.
    node = db.get_node("infinix-x6815b")
    assert node is not None
    assert node["status"] == "busy"
    assert node["availability_state"] == "active"
    assert node["execution_load"] == "busy"
    assert db.get_session_by_hash(token_hash("infinix-existing-token"))["session_id"] == "infinix-sess"
    assert db.get_profile("infinix-x6815b") is not None
    assert db.get_pairing_request("old-req")["status"] == "pending"

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA foreign_key_list(pairing_requests)").fetchall() == []
        pr_ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='pairing_requests'"
        ).fetchone()[0]
        assert "'claimed'" in pr_ddl
        sess_cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
        assert {
            "revoked_reason",
            "replaced_by_session_id",
            "replaces_session_id",
            "renewal_grace_until",
            "renewal_key_hash",
            "renewal_retry_count",
            "confirmed_at",
        }.issubset(sess_cols)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    # Re-initializing is idempotent.
    db2 = Database(db_path)
    assert db2.get_schema_version() == SCHEMA_VERSION


def test_v1_to_v2_migration_backfills_all_node_states(tmp_path: Path):
    db_path = tmp_path / "v1.sqlite3"
    now = encode_time(utc_now())
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE nodes (
                node_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('coordinator', 'worker', 'hybrid')),
                agent_version TEXT NOT NULL,
                protocol_version TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'available', 'busy', 'paused', 'offline')),
                created_at TEXT NOT NULL,
                last_seen_at TEXT
            );
            CREATE TABLE pairing_requests (
                request_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                node_payload TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired', 'claimed')),
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                capability_json TEXT
            );
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT,
                revoked_reason TEXT,
                FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
            );
            CREATE TABLE capability_profiles (
                node_id TEXT PRIMARY KEY,
                profile_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
            );
            PRAGMA user_version = 1;
            """
        )
        for status_val in ("pending", "available", "busy", "paused", "offline"):
            conn.execute(
                "INSERT INTO nodes VALUES (?, ?, 'worker', '0.3.0', '1.0.0', ?, ?, NULL)",
                (f"n-{status_val}", status_val, status_val, now),
            )
        conn.commit()

    db = Database(db_path)
    assert db.get_schema_version() == SCHEMA_VERSION
    assert (db.get_node("n-pending")["availability_state"], db.get_node("n-pending")["execution_load"]) == ("pending", "unknown")
    assert (db.get_node("n-paused")["availability_state"], db.get_node("n-paused")["execution_load"]) == ("paused", "idle")
    assert (db.get_node("n-busy")["availability_state"], db.get_node("n-busy")["execution_load"]) == ("active", "busy")
    assert (db.get_node("n-available")["availability_state"], db.get_node("n-available")["execution_load"]) == ("active", "idle")
    assert (db.get_node("n-offline")["availability_state"], db.get_node("n-offline")["execution_load"]) == ("active", "idle")


def test_mixed_legacy_timestamps_for_sessions_and_claims(tmp_path: Path):
    db = Database(tmp_path / "ts.sqlite3")
    now = datetime(2026, 12, 27, 12, 0, 0, 500000, tzinfo=timezone.utc)
    node = _node_dict("ts-node")
    db.create_node(node, now)

    with db.connection() as conn:
        # Whole-second exact boundary (expired at .500000)
        conn.execute(
            "INSERT INTO sessions (session_id, node_id, token_hash, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            ("s-whole", "ts-node", token_hash("s-whole"), "2026-12-27T11:00:00Z", "2026-12-27T12:00:00+00:00"),
        )
        # Non-UTC offset already expired (17:30:00+05:30 == 12:00:00+00:00)
        conn.execute(
            "INSERT INTO sessions (session_id, node_id, token_hash, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            ("s-offset", "ts-node", token_hash("s-offset"), "2026-12-27T11:00:00Z", "2026-12-27T17:30:00+05:30"),
        )
        # Live Z-suffix timestamp (+5 min)
        conn.execute(
            "INSERT INTO sessions (session_id, node_id, token_hash, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            ("s-live-z", "ts-node", token_hash("s-live-z"), "2026-12-27T11:00:00Z", "2026-12-27T12:05:00Z"),
        )
        # Approved pairing with +05:30 expired timestamp
        conn.execute(
            "INSERT INTO pairing_requests (request_id, node_id, node_payload, token_hash, status, created_at, expires_at) "
            "VALUES ('pr-exp', 'ts-node', ?, ?, 'approved', '2026-12-27T11:50:00Z', '2026-12-27T17:30:00+05:30')",
            (json.dumps(node), token_hash("claim-exp")),
        )

    assert db.claim_pairing("pr-exp", "ts-node", token_hash("claim-exp"), now, "s-nope", token_hash("nope"), now + timedelta(hours=1)) is False
    assert db.has_active_session("ts-node", now) is True
    assert db.renew_session_with_grace("s-offset", "ts-node", "s-offset-new", token_hash("off-new"), now, now + timedelta(hours=1)).outcome == "expired"
    assert db.revoke_expired_sessions(now) == 2
    assert db.get_session_by_hash(token_hash("s-whole"))["revoked_reason"] == "expired"
    assert db.get_session_by_hash(token_hash("s-offset"))["revoked_reason"] == "expired"
    assert db.get_session_by_hash(token_hash("s-live-z"))["revoked_at"] is None


def test_renewal_grace_retry_fixed_deadline_and_confirmation(tmp_path: Path):
    db = Database(tmp_path / "grace.sqlite3")
    now = _seed_paired_node(db, "g-node", "old-sess", "old-tok")
    key_hash = token_hash("idem-key-1234567890")
    wrong_key_hash = token_hash("wrong-key-1234567890")

    # Initial renewal revokes old immediately and records grace window.
    res1 = db.renew_session_with_grace(
        "old-sess",
        "g-node",
        "new-sess-1",
        token_hash("new-tok-1"),
        now,
        now + timedelta(hours=1),
        idempotency_key_hash=key_hash,
        grace_seconds=60.0,
        max_retries=2,
    )
    assert res1.outcome == "renewed"
    assert res1.succeeded is True
    assert res1.is_retry is False
    assert res1.grace_until is not None

    old_row = db.get_session_by_hash(token_hash("old-tok"))
    assert old_row["revoked_at"] is not None
    assert old_row["revoked_reason"] == "renewed"
    assert old_row["replaced_by_session_id"] == "new-sess-1"
    assert old_row["renewal_retry_count"] == 0
    original_grace_until = decode_time(old_row["renewal_grace_until"])

    # Wrong or missing idempotency key is rejected.
    assert (
        db.renew_session_with_grace(
            "old-sess", "g-node", "bad-1", token_hash("bad-1"), now + timedelta(seconds=5), now + timedelta(hours=1),
            idempotency_key_hash=None, grace_seconds=60.0, max_retries=2,
        ).outcome
        == "idempotency_mismatch"
    )
    assert (
        db.renew_session_with_grace(
            "old-sess", "g-node", "bad-2", token_hash("bad-2"), now + timedelta(seconds=5), now + timedelta(hours=1),
            idempotency_key_hash=wrong_key_hash, grace_seconds=60.0, max_retries=2,
        ).outcome
        == "idempotency_mismatch"
    )

    # First retry with matching key supersedes new-sess-1 and keeps original grace deadline fixed.
    retry_time = now + timedelta(seconds=20)
    res2 = db.renew_session_with_grace(
        "old-sess", "g-node", "new-sess-2", token_hash("new-tok-2"), retry_time, retry_time + timedelta(hours=1),
        idempotency_key_hash=key_hash, grace_seconds=60.0, max_retries=2,
    )
    assert res2.outcome == "retried"
    assert res2.is_retry is True
    assert res2.grace_until == original_grace_until
    assert db.get_session_by_hash(token_hash("new-tok-1"))["revoked_reason"] == "renewal_retry_superseded"
    assert db.get_session_by_hash(token_hash("old-tok"))["renewal_retry_count"] == 1
    assert decode_time(db.get_session_by_hash(token_hash("old-tok"))["renewal_grace_until"]) == original_grace_until

    # Second retry succeeds (hits max_retries=2); third fails with retry_limit_exceeded.
    res3 = db.renew_session_with_grace(
        "old-sess", "g-node", "new-sess-3", token_hash("new-tok-3"), now + timedelta(seconds=30), now + timedelta(hours=1),
        idempotency_key_hash=key_hash, grace_seconds=60.0, max_retries=2,
    )
    assert res3.outcome == "retried"
    res4 = db.renew_session_with_grace(
        "old-sess", "g-node", "new-sess-4", token_hash("new-tok-4"), now + timedelta(seconds=35), now + timedelta(hours=1),
        idempotency_key_hash=key_hash, grace_seconds=60.0, max_retries=2,
    )
    assert res4.outcome == "retry_limit_exceeded"

    # Confirming new-sess-3 immediately clears old-sess's grace window.
    assert db.confirm_session("new-sess-3", now + timedelta(seconds=36)) is True
    assert db.confirm_session("new-sess-3", now + timedelta(seconds=37)) is False
    assert db.get_session_by_hash(token_hash("old-tok"))["renewal_grace_until"] is None
    assert (
        db.renew_session_with_grace(
            "old-sess", "g-node", "new-sess-5", token_hash("new-tok-5"), now + timedelta(seconds=38), now + timedelta(hours=1),
            idempotency_key_hash=key_hash, grace_seconds=60.0, max_retries=5,
        ).outcome
        == "revoked"
    )


def test_renewal_grace_expiry_and_admin_revoke_repair_unpair(tmp_path: Path):
    db = Database(tmp_path / "grace_security.sqlite3")
    key_hash = token_hash("idem-sec-1234567890")

    # 1. Grace expiry
    now = _seed_paired_node(db, "exp-node", "e-old", "e-old-tok")
    assert db.renew_session_with_grace(
        "e-old", "exp-node", "e-new", token_hash("e-new-tok"), now, now + timedelta(hours=1),
        idempotency_key_hash=key_hash, grace_seconds=10.0,
    ).succeeded
    assert (
        db.renew_session_with_grace(
            "e-old", "exp-node", "e-late", token_hash("e-late-tok"), now + timedelta(seconds=11), now + timedelta(hours=1),
            idempotency_key_hash=key_hash, grace_seconds=10.0,
        ).outcome
        == "grace_expired"
    )

    # 2. Admin revoke clears grace immediately
    now2 = _seed_paired_node(db, "rev-node", "r-old", "r-old-tok")
    assert db.renew_session_with_grace(
        "r-old", "rev-node", "r-new", token_hash("r-new-tok"), now2, now2 + timedelta(hours=1),
        idempotency_key_hash=key_hash, grace_seconds=60.0,
    ).succeeded
    assert db.revoke_sessions("rev-node", now2 + timedelta(seconds=2)) == 1
    assert db.get_session_by_hash(token_hash("r-old-tok"))["renewal_grace_until"] is None
    assert (
        db.renew_session_with_grace(
            "r-old", "rev-node", "r-after", token_hash("r-after-tok"), now2 + timedelta(seconds=3), now2 + timedelta(hours=1),
            idempotency_key_hash=key_hash, grace_seconds=60.0,
        ).outcome
        == "revoked"
    )

    # 3. Re-pair approval clears grace immediately
    now3 = _seed_paired_node(db, "rep-node", "p-old", "p-old-tok")
    assert db.renew_session_with_grace(
        "p-old", "rep-node", "p-new", token_hash("p-new-tok"), now3, now3 + timedelta(hours=1),
        idempotency_key_hash=key_hash, grace_seconds=60.0,
    ).succeeded
    rep_node = _node_dict("rep-node")
    db.create_pairing_request("rep-req-2", "rep-node", rep_node, token_hash("rep-claim-2"), now3, now3 + timedelta(minutes=5))
    assert db.approve_pairing("rep-req-2", rep_node, now3 + timedelta(seconds=2)) is True
    assert db.get_session_by_hash(token_hash("p-old-tok"))["renewal_grace_until"] is None
    assert (
        db.renew_session_with_grace(
            "p-old", "rep-node", "p-after", token_hash("p-after-tok"), now3 + timedelta(seconds=3), now3 + timedelta(hours=1),
            idempotency_key_hash=key_hash, grace_seconds=60.0,
        ).outcome
        == "revoked"
    )

    # 4. Unpair deletes node and clears grace
    now4 = _seed_paired_node(db, "unp-node", "u-old", "u-old-tok")
    assert db.renew_session_with_grace(
        "u-old", "unp-node", "u-new", token_hash("u-new-tok"), now4, now4 + timedelta(hours=1),
        idempotency_key_hash=key_hash, grace_seconds=60.0,
    ).succeeded
    assert db.unpair_node("unp-node") is True
    assert db.get_session_by_hash(token_hash("u-old-tok")) is None


def test_concurrent_renew_without_idempotency_key_single_winner(tmp_path: Path):
    db = Database(tmp_path / "conc_renew.sqlite3")
    now = _seed_paired_node(db, "c-node", "c-old", "c-old-tok")

    def attempt(idx: int) -> bool:
        return db.renew_session(
            "c-old", "c-node", f"c-new-{idx}", token_hash(f"c-tok-{idx}"), now, now + timedelta(hours=1)
        )

    with ThreadPoolExecutor(max_workers=5) as ex:
        results = list(ex.map(attempt, range(5)))
    assert results.count(True) == 1
    assert results.count(False) == 4


def test_worker_status_recovery_and_state_separation(tmp_path: Path):
    db = Database(tmp_path / "status.sqlite3")
    now = utc_now()
    for node_id in ("n-busy", "n-avail", "n-paused", "n-pending"):
        db.create_node(_node_dict(node_id), now)

    db.update_heartbeat("n-busy", "busy", now)
    assert db.get_node("n-busy")["status"] == "busy"
    assert db.get_node("n-busy")["execution_load"] == "busy"

    # preserve_busy prevents plain available heartbeat from overwriting busy.
    db.update_heartbeat("n-busy", "available", now + timedelta(seconds=1), preserve_busy=True)
    assert db.get_node("n-busy")["status"] == "busy"
    assert db.get_node("n-busy")["execution_load"] == "busy"

    # Paused intent is preserved across plain available heartbeats until explicitly resumed.
    db.update_heartbeat("n-paused", "paused", now)
    assert db.get_node("n-paused")["availability_state"] == "paused"
    db.update_heartbeat("n-paused", "available", now + timedelta(seconds=1))
    assert db.get_node("n-paused")["status"] == "paused"
    assert db.get_node("n-paused")["availability_state"] == "paused"
    db.update_heartbeat("n-paused", "available", now + timedelta(seconds=2), availability_state="active")
    assert db.get_node("n-paused")["status"] == "available"
    db.update_heartbeat("n-paused", "paused", now + timedelta(seconds=3))

    # Pending node stays pending across startup recovery.
    pend_node = _node_dict("n-pending")
    db.create_pairing_request("p-pend", "n-pending", pend_node, token_hash("claim-pend"), now, now + timedelta(minutes=5))
    assert db.approve_pairing("p-pend", pend_node, now) is True
    assert db.get_node("n-pending")["status"] == "pending"
    assert db.get_node("n-pending")["availability_state"] == "pending"

    # Startup recovery resets available/busy -> offline/idle, preserves paused/pending.
    recovered = db.recover_stale_node_states(now + timedelta(seconds=10))
    assert recovered == 2
    assert (db.get_node("n-busy")["status"], db.get_node("n-busy")["execution_load"]) == ("offline", "idle")
    assert (db.get_node("n-avail")["status"], db.get_node("n-avail")["execution_load"]) == ("offline", "idle")
    assert db.get_node("n-paused")["status"] == "paused"
    assert db.get_node("n-pending")["status"] == "pending"

    # set_node_offline resets busy -> offline/idle and preserves paused/pending.
    db.update_heartbeat("n-busy", "busy", now + timedelta(seconds=15))
    assert db.set_node_offline("n-busy", now + timedelta(seconds=16)) is True
    assert (db.get_node("n-busy")["status"], db.get_node("n-busy")["execution_load"]) == ("offline", "idle")
    assert db.set_node_offline("n-paused") is True
    assert db.get_node("n-paused")["status"] == "paused"
    assert db.set_node_offline("n-pending") is True
    assert db.get_node("n-pending")["status"] == "pending"
    assert db.set_node_offline("missing-node") is False


def test_non_destructive_retention_cleanup(tmp_path: Path):
    db = Database(tmp_path / "retention.sqlite3")
    now = utc_now()
    old = now - timedelta(days=40)
    recent = now - timedelta(days=2)
    cutoff = now - timedelta(days=30)

    node = _node_dict("ret-node")
    db.create_node(node, old)

    # Pairing requests: old expired, old rejected, old claimed, old pending (never pruned!), recent expired.
    db.create_pairing_request("p-old-exp", "ret-node", node, token_hash("pe1"), old, old + timedelta(minutes=5))
    db.set_pairing_status("p-old-exp", "expired", old + timedelta(minutes=10))
    db.create_pairing_request("p-old-rej", "ret-node", node, token_hash("pe2"), old, old + timedelta(minutes=5))
    db.set_pairing_status("p-old-rej", "rejected")
    db.create_pairing_request("p-old-claim", "ret-node", node, token_hash("pe3"), old, old + timedelta(minutes=5))
    db.approve_pairing("p-old-claim", node, old)
    db.claim_pairing("p-old-claim", "ret-node", token_hash("pe3"), old, "s-old-claim", token_hash("sc1"), old + timedelta(hours=1))
    db.create_pairing_request("p-recent-exp", "ret-node", node, token_hash("pe4"), recent, recent + timedelta(minutes=5))
    db.set_pairing_status("p-recent-exp", "expired", recent + timedelta(minutes=10))
    db.create_pairing_request("p-active", "ret-node", node, token_hash("pe5"), old, now + timedelta(minutes=5))

    assert db.prune_terminal_pairings(cutoff) == 3
    for deleted_id in ("p-old-exp", "p-old-rej", "p-old-claim"):
        assert db.get_pairing_request(deleted_id) is None
    assert db.get_pairing_request("p-recent-exp") is not None
    assert db.get_pairing_request("p-active") is not None

    # Sessions: old revoked, old revoked with active grace window (preserved!), recent revoked, active session.
    db.create_session("s-old-rev", "ret-node", token_hash("sr1"), old, old + timedelta(hours=1))
    db.create_session("s-recent-rev", "ret-node", token_hash("sr2"), recent, recent + timedelta(hours=1))
    db.revoke_sessions("ret-node", old + timedelta(hours=2))
    with db.connection() as conn:
        conn.execute(
            "UPDATE sessions SET revoked_at = ? WHERE session_id = 's-recent-rev'",
            (encode_time(recent),),
        )
        conn.execute(
            "UPDATE sessions SET revoked_at = ?, renewal_grace_until = ? WHERE session_id = 's-old-claim'",
            (encode_time(old), encode_time(now + timedelta(seconds=60))),
        )
    db.create_session("s-active", "ret-node", token_hash("sa1"), now, now + timedelta(hours=1))

    assert db.prune_ended_sessions(cutoff, now=now) == 1
    assert db.get_session_by_hash(token_hash("sr1")) is None
    assert db.get_session_by_hash(token_hash("sc1")) is not None  # active grace preserved
    assert db.get_session_by_hash(token_hash("sr2")) is not None  # recent preserved
    assert db.get_session_by_hash(token_hash("sa1")) is not None  # active preserved


def test_connection_registry_pop_node():
    class FakeSocket:
        def __init__(self) -> None:
            self.closed = []

        async def close(self, **kwargs) -> None:
            self.closed.append(kwargs)

    async def exercise() -> None:
        registry = ConnectionRegistry()
        sock = FakeSocket()
        conn = ActiveConnection("c1", "n1", "s1", sock)
        await registry.register(conn)
        assert registry.has_current("n1") is True

        popped = registry.pop_node("n1")
        assert popped == conn
        assert registry.pop_node("n1") is None
        assert registry.has_current("n1") is False
        assert registry.remove_if_current("c1", "n1") is False
        assert sock.closed == []  # pop_node does not await close

        # invalidate_node still closes socket cleanly
        sock2 = FakeSocket()
        conn2 = ActiveConnection("c2", "n1", "s1", sock2)
        await registry.register(conn2)
        inv = await registry.invalidate_node("n1", "done")
        assert inv == conn2
        assert len(sock2.closed) == 1
        assert registry.has_current("n1") is False

    asyncio.run(exercise())
