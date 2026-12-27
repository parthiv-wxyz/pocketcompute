"""Focused pairing lifecycle, expiry consistency, concurrency, and DB-path tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from services.coordinator.app import create_app
from services.coordinator.config import CoordinatorConfig, default_database_path
from services.coordinator.db import ACTIVE_PAIRING_STATUSES, Database, encode_time, utc_now
from services.coordinator.security import token_hash


ADMIN = "test-lifecycle-coordinator-token"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPO_DB_PATH = PROJECT_ROOT / "data" / "pocketcompute.sqlite3"


def request(app, method: str, path: str, **kwargs) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(run())


def admin_headers() -> dict[str, str]:
    return {"X-Coordinator-Token": ADMIN}


def node_body(node_id: str, display_name: str | None = None) -> dict:
    return {
        "node": {
            "node_id": node_id,
            "display_name": display_name or f"Worker {node_id}",
            "role": "worker",
            "agent_version": "0.3.0",
            "protocol_version": "1.0.0",
        }
    }


def make_app(db_path: Path, **config_overrides):
    cfg = CoordinatorConfig(
        database_path=db_path,
        admin_token=ADMIN,
        **config_overrides,
    )
    return create_app(config=cfg)


def sha256_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest(), path.stat().st_size


@pytest.fixture
def app(tmp_path: Path):
    return make_app(tmp_path / "lifecycle.sqlite3")


def test_first_and_duplicate_pairing_request_consistency(app):
    # 1. First pairing request -> 201 and immediately visible in GET /api/v1/pair/requests
    first = request(app, "POST", "/api/v1/pair/request", json=node_body("lc-node-1"))
    assert first.status_code == 201, first.text
    first_data = first.json()
    claim_token = first_data["claim_token"]

    listed = request(app, "GET", "/api/v1/pair/requests", headers=admin_headers())
    assert listed.status_code == 200, listed.text
    items = listed.json()["requests"]
    assert [item["request_id"] for item in items] == [first_data["request_id"]]
    assert items[0]["status"] == "pending"
    assert claim_token not in listed.text

    # 2. Repeated request -> 409 pairing_request_exists, actionable msg, never leaks claim_token
    dup = request(app, "POST", "/api/v1/pair/request", json=node_body("lc-node-1"))
    assert dup.status_code == 409
    err = dup.json()["error"]
    assert err["code"] == "pairing_request_exists"
    assert claim_token not in dup.text
    assert "admin console" in err["message"].lower()

    # 3. Existing pending request remains valid and visible in /api/v1/pair/requests
    listed_after = request(app, "GET", "/api/v1/pair/requests", headers=admin_headers())
    assert listed_after.status_code == 200
    assert [item["request_id"] for item in listed_after.json()["requests"]] == [first_data["request_id"]]
    assert app.state.database.get_active_pairing_for_node("lc-node-1") is not None


@pytest.mark.parametrize(
    "label,expires_at_str",
    [
        ("microseconds", encode_time(utc_now() - timedelta(seconds=2))),
        ("whole-second", (utc_now() - timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%S+00:00")),
        ("z-suffix", (utc_now() - timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")),
        (
            "plus-0530",
            (utc_now() - timedelta(seconds=2)).astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(),
        ),
    ],
)
def test_expired_request_variants_transition_and_allow_fresh_request(tmp_path: Path, label: str, expires_at_str: str):
    test_app = make_app(tmp_path / f"exp_{label}.sqlite3")
    node_id = f"lc-exp-{label}"
    first = request(test_app, "POST", "/api/v1/pair/request", json=node_body(node_id))
    assert first.status_code == 201
    old_id = first.json()["request_id"]

    with sqlite3.connect(test_app.state.database.path) as conn:
        conn.execute("UPDATE pairing_requests SET expires_at = ? WHERE request_id = ?", (expires_at_str, old_id))
        conn.commit()

    # Listing is empty and fresh request succeeds without 409.
    listed = request(test_app, "GET", "/api/v1/pair/requests", headers=admin_headers())
    assert listed.status_code == 200
    assert listed.json()["requests"] == []
    assert test_app.state.database.get_pairing_request(old_id)["status"] == "expired"

    fresh = request(test_app, "POST", "/api/v1/pair/request", json=node_body(node_id))
    assert fresh.status_code == 201, fresh.text
    assert fresh.json()["request_id"] != old_id


def test_rejected_request_immediately_allows_new_request(app):
    first = request(app, "POST", "/api/v1/pair/request", json=node_body("lc-rej-1"))
    assert first.status_code == 201
    rej = request(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers=admin_headers(),
        json={"request_id": first.json()["request_id"], "node_id": "lc-rej-1", "approve": False},
    )
    assert rej.status_code == 200
    assert rej.json()["status"] == "rejected"

    second = request(app, "POST", "/api/v1/pair/request", json=node_body("lc-rej-1"))
    assert second.status_code == 201
    assert second.json()["request_id"] != first.json()["request_id"]


def test_approved_claimed_node_replay_and_safe_repair(app):
    first = request(app, "POST", "/api/v1/pair/request", json=node_body("lc-claimed-1"))
    assert first.status_code == 201
    p1 = first.json()

    approve = request(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers=admin_headers(),
        json={
            "request_id": p1["request_id"],
            "node_id": "lc-claimed-1",
            "approve": True,
            "verification_code": p1["verification_code"],
        },
    )
    assert approve.status_code == 200
    assert approve.json()["status"] == "approved"

    claim = request(
        app,
        "POST",
        "/api/v1/pair/claim",
        json={"request_id": p1["request_id"], "node_id": "lc-claimed-1", "claim_token": p1["claim_token"]},
    )
    assert claim.status_code == 200
    old_token = claim.json()["access_token"]

    nodes = request(app, "GET", "/api/v1/nodes", headers=admin_headers())
    assert nodes.status_code == 200
    assert [n["node_id"] for n in nodes.json()["nodes"]] == ["lc-claimed-1"]
    assert nodes.json()["nodes"][0]["session_active"] is True

    replay = request(
        app,
        "POST",
        "/api/v1/pair/claim",
        json={"request_id": p1["request_id"], "node_id": "lc-claimed-1", "claim_token": p1["claim_token"]},
    )
    assert replay.status_code == 409
    assert replay.json()["error"]["code"] == "pairing_claim_replayed"

    # Re-pairing rotates the old session safely.
    repair = request(app, "POST", "/api/v1/pair/request", json=node_body("lc-claimed-1"))
    assert repair.status_code == 201
    p2 = repair.json()
    assert request(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers=admin_headers(),
        json={
            "request_id": p2["request_id"],
            "node_id": "lc-claimed-1",
            "approve": True,
            "verification_code": p2["verification_code"],
        },
    ).status_code == 200
    old_me = request(app, "GET", "/api/v1/sessions/me", headers={"Authorization": f"Bearer {old_token}"})
    assert old_me.status_code == 401
    assert old_me.json()["error"]["code"] == "session_revoked"


def test_orphaned_approved_request_cancel_and_admin_ui(app):
    req = request(app, "POST", "/api/v1/pair/request", json=node_body("lc-orphan-1"))
    assert req.status_code == 201
    pairing = req.json()

    approve = request(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers=admin_headers(),
        json={
            "request_id": pairing["request_id"],
            "node_id": "lc-orphan-1",
            "approve": True,
            "verification_code": pairing["verification_code"],
        },
    )
    assert approve.status_code == 200

    # Admin UI includes Cancel action for approved rows awaiting claim.
    admin_page = request(app, "GET", "/admin")
    assert admin_page.status_code == 200
    assert "Awaiting worker claim" in admin_page.text
    assert '"Cancel"' in admin_page.text
    assert "confirmPairing(req.request_id, req.node_id, false, null)" in admin_page.text

    # Cancel orphaned approved request via approve=false.
    cancel = request(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers=admin_headers(),
        json={"request_id": pairing["request_id"], "node_id": "lc-orphan-1", "approve": False},
    )
    assert cancel.status_code == 200
    assert cancel.json()["status"] == "rejected"
    assert app.state.database.get_pairing_request(pairing["request_id"])["status"] == "rejected"

    # Cancelled claim fails 409, fresh pairing request succeeds 201.
    claim_after = request(
        app,
        "POST",
        "/api/v1/pair/claim",
        json={"request_id": pairing["request_id"], "node_id": "lc-orphan-1", "claim_token": pairing["claim_token"]},
    )
    assert claim_after.status_code == 409

    fresh = request(app, "POST", "/api/v1/pair/request", json=node_body("lc-orphan-1"))
    assert fresh.status_code == 201
    assert fresh.json()["request_id"] != pairing["request_id"]


def test_concurrent_duplicate_requests_allow_strictly_one(tmp_path: Path):
    test_app = make_app(
        tmp_path / "race.sqlite3",
        pair_request_rate_limit=50,
    )
    barrier = threading.Barrier(6)

    def fire(_: int) -> int:
        barrier.wait(timeout=5)
        resp = request(test_app, "POST", "/api/v1/pair/request", json=node_body("lc-race-node"))
        return resp.status_code

    with ThreadPoolExecutor(max_workers=6) as executor:
        codes = list(executor.map(fire, range(6)))

    assert codes.count(201) == 1
    assert codes.count(409) == 5

    listed = request(test_app, "GET", "/api/v1/pair/requests", headers=admin_headers())
    assert listed.status_code == 200
    assert len(listed.json()["requests"]) == 1
    assert listed.json()["requests"][0]["node_id"] == "lc-race-node"


def test_409_vs_empty_list_and_terminal_state_regressions(app):
    db: Database = app.state.database
    assert ACTIVE_PAIRING_STATUSES == ("pending", "approved")

    now = datetime(2026, 12, 26, 14, 0, 0, 250000, tzinfo=timezone.utc)
    # Seed valid active row for node-A, corrupt legacy row, and expired legacy rows without calling cleanup.
    valid_a = request(app, "POST", "/api/v1/pair/request", json=node_body("node-A"))
    assert valid_a.status_code == 201
    valid_id = valid_a.json()["request_id"]

    with sqlite3.connect(db.path) as conn:
        conn.execute(
            "INSERT INTO pairing_requests (request_id, node_id, node_payload, token_hash, status, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
            (
                "corrupt-legacy",
                "node-corrupt",
                "{broken-json",
                token_hash("corrupt-tok-123456"),
                encode_time(now - timedelta(minutes=1)),
                encode_time(utc_now() + timedelta(minutes=5)),
            ),
        )
        for req_id, node_id, exp_str in [
            ("legacy-plus", "node-plus", "2026-12-26T19:29:59+05:30"),
            ("legacy-z", "node-z", "2026-12-26T13:59:59Z"),
            ("legacy-whole", "node-whole", "2026-12-26T14:00:00+00:00"),
        ]:
            conn.execute(
                "INSERT INTO pairing_requests (request_id, node_id, node_payload, token_hash, status, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
                (req_id, node_id, json.dumps(node_body(node_id)["node"]), token_hash(f"tok-{req_id}"), "2026-12-26T13:50:00Z", exp_str),
            )
        conn.commit()

    # Without prior cleanup_expired_pairings(), DB helpers agree on active rows at `now`.
    active_ids_from_list = {r["request_id"] for r in db.list_pairing_requests(now=now)}
    assert active_ids_from_list == {valid_id, "corrupt-legacy"}
    assert db.count_active_pairings(now=now) == 2
    assert db.get_active_pairing_for_node("node-A", now=now)["request_id"] == valid_id
    assert db.get_active_pairing_for_node("node-plus", now=now) is None
    assert db.get_active_pairing_for_node("node-z", now=now) is None
    assert db.get_active_pairing_for_node("node-whole", now=now) is None

    # HTTP GET /api/v1/pair/requests does not 500 on corrupt row and always includes node-A.
    listed = request(app, "GET", "/api/v1/pair/requests", headers=admin_headers())
    assert listed.status_code == 200, listed.text
    assert [item["request_id"] for item in listed.json()["requests"]] == [valid_id]

    # Expired legacy rows never cause 409 on a fresh request.
    assert request(app, "POST", "/api/v1/pair/request", json=node_body("node-plus")).status_code == 201
    assert request(app, "POST", "/api/v1/pair/request", json=node_body("node-z")).status_code == 201
    assert request(app, "POST", "/api/v1/pair/request", json=node_body("node-whole")).status_code == 201

    # Terminal states cannot transition via set_pairing_status; approve=true rejects non-pending states.
    node_term = node_body("node-term")["node"]
    db.create_pairing_request("t-rej", "node-term", node_term, token_hash("t-rej-token-123"), utc_now(), utc_now() + timedelta(minutes=5))
    assert db.set_pairing_status("t-rej", "rejected") is True
    assert db.set_pairing_status("t-rej", "expired", utc_now()) is False
    assert (
        request(
            app,
            "POST",
            "/api/v1/pair/confirm",
            headers=admin_headers(),
            json={"request_id": "t-rej", "node_id": "node-term", "approve": True},
        ).status_code
        == 409
    )

    db.create_pairing_request("t-exp", "node-exp-term", node_body("node-exp-term")["node"], token_hash("t-exp-token-123"), utc_now(), utc_now() - timedelta(seconds=1))
    assert db.set_pairing_status("t-exp", "expired", utc_now()) is True
    assert db.set_pairing_status("t-exp", "rejected") is False
    assert (
        request(
            app,
            "POST",
            "/api/v1/pair/confirm",
            headers=admin_headers(),
            json={"request_id": "t-exp", "node_id": "node-exp-term", "approve": True},
        ).status_code
        == 409
    )

    # Claimed terminal state cannot transition either.
    pair_claim = request(app, "POST", "/api/v1/pair/request", json=node_body("node-claimed-term")).json()
    assert (
        request(
            app,
            "POST",
            "/api/v1/pair/confirm",
            headers=admin_headers(),
            json={
                "request_id": pair_claim["request_id"],
                "node_id": "node-claimed-term",
                "approve": True,
                "verification_code": pair_claim["verification_code"],
            },
        ).status_code
        == 200
    )
    # Re-approving an already approved request is rejected with 409.
    assert (
        request(
            app,
            "POST",
            "/api/v1/pair/confirm",
            headers=admin_headers(),
            json={"request_id": pair_claim["request_id"], "node_id": "node-claimed-term", "approve": True},
        ).status_code
        == 409
    )
    assert (
        request(
            app,
            "POST",
            "/api/v1/pair/claim",
            json={"request_id": pair_claim["request_id"], "node_id": "node-claimed-term", "claim_token": pair_claim["claim_token"]},
        ).status_code
        == 200
    )
    assert db.set_pairing_status(pair_claim["request_id"], "rejected") is False
    assert db.set_pairing_status(pair_claim["request_id"], "expired", utc_now()) is False
    assert (
        request(
            app,
            "POST",
            "/api/v1/pair/confirm",
            headers=admin_headers(),
            json={"request_id": pair_claim["request_id"], "node_id": "node-claimed-term", "approve": True},
        ).status_code
        == 409
    )


def test_database_path_config_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POCKETCOMPUTE_ADMIN_TOKEN", "z" * 24)
    monkeypatch.setenv("POCKETCOMPUTE_DATABASE", "   \t  ")
    cfg_blank = CoordinatorConfig.from_environment()
    assert cfg_blank.database_path == default_database_path()
    assert cfg_blank.database_path.is_absolute()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("POCKETCOMPUTE_DATABASE", "sub/rel.sqlite3")
    cfg_rel = CoordinatorConfig.from_environment()
    expected = (tmp_path / "sub" / "rel.sqlite3").resolve()
    assert cfg_rel.database_path == expected

    # create_app(admin_token=...) resolves the exact same default DB path as config.py
    # without touching the real repo database during tests.
    isolated_default = (tmp_path / "isolated_default.sqlite3").resolve()
    monkeypatch.setattr("services.coordinator.config.default_database_path", lambda: isolated_default)
    monkeypatch.setattr("services.coordinator.app.default_database_path", lambda: isolated_default)
    monkeypatch.delenv("POCKETCOMPUTE_DATABASE", raising=False)
    app_default = create_app(admin_token=ADMIN)
    assert app_default.state.config.database_path == isolated_default


def test_coordinator_restart_preserves_pending_request_and_allows_approval_claim(tmp_path: Path):
    db_path = tmp_path / "restart_pending.sqlite3"
    app1 = make_app(db_path)
    req = request(app1, "POST", "/api/v1/pair/request", json=node_body("lc-restart-pending"))
    assert req.status_code == 201
    pairing = req.json()

    # Recreate coordinator against the same DB file.
    app2 = make_app(db_path)
    listed = request(app2, "GET", "/api/v1/pair/requests", headers=admin_headers())
    assert listed.status_code == 200
    assert [r["request_id"] for r in listed.json()["requests"]] == [pairing["request_id"]]

    dup = request(app2, "POST", "/api/v1/pair/request", json=node_body("lc-restart-pending"))
    assert dup.status_code == 409

    assert (
        request(
            app2,
            "POST",
            "/api/v1/pair/confirm",
            headers=admin_headers(),
            json={
                "request_id": pairing["request_id"],
                "node_id": "lc-restart-pending",
                "approve": True,
                "verification_code": pairing["verification_code"],
            },
        ).status_code
        == 200
    )
    claim = request(
        app2,
        "POST",
        "/api/v1/pair/claim",
        json={"request_id": pairing["request_id"], "node_id": "lc-restart-pending", "claim_token": pairing["claim_token"]},
    )
    assert claim.status_code == 200
    me = request(app2, "GET", "/api/v1/sessions/me", headers={"Authorization": f"Bearer {claim.json()['access_token']}"})
    assert me.status_code == 200
    assert me.json()["node_id"] == "lc-restart-pending"


def test_backup_copy_of_repo_database_preserves_original(tmp_path: Path):
    if not REPO_DB_PATH.is_file():
        pytest.skip("data/pocketcompute.sqlite3 not present in this checkout")

    before_hash, before_size = sha256_and_size(REPO_DB_PATH)
    backup_path = tmp_path / "pocketcompute_backup.sqlite3"
    shutil.copy2(REPO_DB_PATH, backup_path)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{REPO_DB_PATH}{suffix}")
        if sidecar.is_file():
            shutil.copy2(sidecar, Path(f"{backup_path}{suffix}"))

    db = Database(backup_path)
    with sqlite3.connect(db.path) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    assert integrity == "ok"

    # Exercise full pairing lifecycle + cancel recovery + restart persistence on backup copy only.
    backup_app = make_app(backup_path)
    probe_id = "backup-lifecycle-probe"
    req1 = request(backup_app, "POST", "/api/v1/pair/request", json=node_body(probe_id))
    assert req1.status_code == 201
    p1 = req1.json()
    assert request(backup_app, "POST", "/api/v1/pair/request", json=node_body(probe_id)).status_code == 409
    assert (
        request(
            backup_app,
            "POST",
            "/api/v1/pair/confirm",
            headers=admin_headers(),
            json={
                "request_id": p1["request_id"],
                "node_id": probe_id,
                "approve": True,
                "verification_code": p1["verification_code"],
            },
        ).status_code
        == 200
    )
    assert (
        request(
            backup_app,
            "POST",
            "/api/v1/pair/confirm",
            headers=admin_headers(),
            json={"request_id": p1["request_id"], "node_id": probe_id, "approve": False},
        ).status_code
        == 200
    )

    # Restart against backup DB and confirm fresh pairing works end-to-end.
    restarted_app = make_app(backup_path)
    req2 = request(restarted_app, "POST", "/api/v1/pair/request", json=node_body(probe_id))
    assert req2.status_code == 201
    p2 = req2.json()
    assert (
        request(
            restarted_app,
            "POST",
            "/api/v1/pair/confirm",
            headers=admin_headers(),
            json={
                "request_id": p2["request_id"],
                "node_id": probe_id,
                "approve": True,
                "verification_code": p2["verification_code"],
            },
        ).status_code
        == 200
    )
    assert (
        request(
            restarted_app,
            "POST",
            "/api/v1/pair/claim",
            json={"request_id": p2["request_id"], "node_id": probe_id, "claim_token": p2["claim_token"]},
        ).status_code
        == 200
    )

    after_hash, after_size = sha256_and_size(REPO_DB_PATH)
    assert after_size == before_size
    assert after_hash == before_hash


def test_legacy_pairing_requests_fk_and_missing_claimed_migration(tmp_path: Path):
    db_path = tmp_path / "legacy_fk.sqlite3"
    now = encode_time(utc_now())
    future = encode_time(utc_now() + timedelta(minutes=10))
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
                capability_json TEXT,
                FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
            );
            """
        )
        conn.execute(
            "INSERT INTO pairing_requests (request_id, node_id, node_payload, token_hash, status, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
            (
                "legacy-existing-1",
                "legacy-existing-node",
                json.dumps(node_body("legacy-existing-node")["node"]),
                token_hash("legacy-existing-token-123"),
                now,
                future,
            ),
        )
        conn.commit()

    db = Database(db_path)
    # Existing row preserved, FK removed, and schema allows 'claimed'.
    assert db.get_pairing_request("legacy-existing-1")["status"] == "pending"
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA foreign_key_list(pairing_requests)").fetchall() == []
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='pairing_requests'"
        ).fetchone()[0]
        assert "'claimed'" in ddl

    # Idempotent on second initialize().
    Database(db_path)

    migrated_app = make_app(db_path)
    req = request(migrated_app, "POST", "/api/v1/pair/request", json=node_body("new-unpaired-node"))
    assert req.status_code == 201, req.text
    pairing = req.json()
    assert (
        request(
            migrated_app,
            "POST",
            "/api/v1/pair/confirm",
            headers=admin_headers(),
            json={
                "request_id": pairing["request_id"],
                "node_id": "new-unpaired-node",
                "approve": True,
                "verification_code": pairing["verification_code"],
            },
        ).status_code
        == 200
    )
    assert (
        request(
            migrated_app,
            "POST",
            "/api/v1/pair/claim",
            json={"request_id": pairing["request_id"], "node_id": "new-unpaired-node", "claim_token": pairing["claim_token"]},
        ).status_code
        == 200
    )
    assert migrated_app.state.database.get_pairing_request(pairing["request_id"])["status"] == "claimed"


def test_non_duplicate_integrity_error_returns_500_not_409(app, monkeypatch: pytest.MonkeyPatch):
    def fail_fk(*args, **kwargs):
        raise sqlite3.IntegrityError("FOREIGN KEY constraint failed")

    monkeypatch.setattr(app.state.database, "create_pairing_request_atomic", fail_fk)
    resp = request(app, "POST", "/api/v1/pair/request", json=node_body("fk-fail-node"))
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "database_integrity_error"
    assert resp.json()["error"]["code"] != "pairing_request_exists"
