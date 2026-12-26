"""Stage 2 pairing, authentication, renewal, rate-limiting, and admin UI tests."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from services.coordinator.app import create_app
from services.coordinator.config import CoordinatorConfig
from services.coordinator.db import Database, encode_time, utc_now
from services.coordinator.security import PairingRateLimiter, token_hash


ADMIN = "test-stage2-coordinator-token"


def request(
    app,
    method: str,
    path: str,
    *,
    client: tuple[str, int] = ("127.0.0.1", 50000),
    **kwargs,
) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, client=client)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http_client:
            return await http_client.request(method, path, **kwargs)

    return asyncio.run(run())


def admin_headers() -> dict[str, str]:
    return {"X-Coordinator-Token": ADMIN}


def bearer_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def node_payload(node_id: str = "android-stage2-1", protocol_version: str = "1.0.0") -> dict:
    return {
        "node": {
            "node_id": node_id,
            "display_name": f"Android {node_id}",
            "role": "worker",
            "agent_version": "0.2.0",
            "protocol_version": protocol_version,
        }
    }


def capability_payload(cpu_model: str = "stage2-arm64") -> dict:
    return {
        "os_name": "Android",
        "os_version": "14",
        "cpu_architecture": "arm64-v8a",
        "cpu_model": cpu_model,
        "logical_cores": 8,
        "physical_cores": 8,
        "cpu_utilization_percent": 15.0,
        "total_memory_bytes": 8_000_000_000,
        "available_memory_bytes": 4_500_000_000,
        "storage_free_bytes": 32_000_000_000,
        "runtimes": ["worker-runtime"],
        "battery_percent": 85,
        "charging": True,
        "thermal_state": "normal",
        "transports": ["usb-adb"],
    }


def heartbeat_payload(status: str = "available", protocol_version: str = "1.0.0") -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "type": "heartbeat",
        "message_id": "hb-stage2-test",
        "protocol_version": protocol_version,
        "timestamp_utc": now,
        "payload": {"status": status, "sent_at": now},
    }


def pair_request(app, node_id: str = "android-stage2-1", *, with_capability: bool = False) -> dict:
    body = node_payload(node_id)
    if with_capability:
        body["capability_profile"] = capability_payload()
    response = request(app, "POST", "/api/v1/pair/request", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def confirm_pairing(app, pairing: dict, *, approve: bool = True) -> httpx.Response:
    return request(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers=admin_headers(),
        json={"request_id": pairing["request_id"], "node_id": pairing["node_id"], "approve": approve},
    )


def claim_pairing(app, pairing: dict, *, claim_token: str | None = None) -> httpx.Response:
    return request(
        app,
        "POST",
        "/api/v1/pair/claim",
        json={
            "request_id": pairing["request_id"],
            "node_id": pairing["node_id"],
            "claim_token": claim_token if claim_token is not None else pairing["claim_token"],
        },
    )


def pair_status(app, pairing: dict, *, claim_token: str | None = None) -> httpx.Response:
    return request(
        app,
        "POST",
        "/api/v1/pair/status",
        json={
            "request_id": pairing["request_id"],
            "node_id": pairing["node_id"],
            "claim_token": claim_token if claim_token is not None else pairing["claim_token"],
        },
    )


def full_pair(app, node_id: str = "android-stage2-1", *, with_capability: bool = False) -> tuple[dict, dict]:
    pairing = pair_request(app, node_id, with_capability=with_capability)
    confirmed = confirm_pairing(app, pairing, approve=True)
    assert confirmed.status_code == 200, confirmed.text
    claimed = claim_pairing(app, pairing)
    assert claimed.status_code == 200, claimed.text
    return pairing, claimed.json()


@pytest.fixture
def app(tmp_path: Path):
    return create_app(tmp_path / "stage2.sqlite3", admin_token=ADMIN)


def test_full_pairing_workflow_with_capability_profile(app):
    pairing = pair_request(app, "android-flow-1", with_capability=True)
    claim_token = pairing["claim_token"]
    assert claim_token

    # Admin-only listing must reject missing/wrong admin tokens.
    assert request(app, "GET", "/api/v1/pair/requests").status_code == 401
    assert request(app, "GET", "/api/v1/pair/requests", headers={"X-Coordinator-Token": "wrong"}).status_code == 401

    pending_list = request(app, "GET", "/api/v1/pair/requests", headers=admin_headers())
    assert pending_list.status_code == 200, pending_list.text
    raw_list_text = pending_list.text
    assert claim_token not in raw_list_text
    assert "claim_token" not in raw_list_text
    assert "token_hash" not in raw_list_text
    assert token_hash(claim_token) not in raw_list_text

    items = pending_list.json()["requests"]
    assert len(items) == 1
    assert items[0]["request_id"] == pairing["request_id"]
    assert items[0]["node_id"] == "android-flow-1"
    assert items[0]["status"] == "pending"
    assert items[0]["capability_profile"]["cpu_model"] == "stage2-arm64"

    status_pending = pair_status(app, pairing)
    assert status_pending.status_code == 200, status_pending.text
    assert status_pending.json()["status"] == "pending"

    confirmed = confirm_pairing(app, pairing, approve=True)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "approved"
    assert "access_token" not in confirmed.json()

    status_approved = pair_status(app, pairing)
    assert status_approved.status_code == 200, status_approved.text
    assert status_approved.json()["status"] == "approved"

    claimed = claim_pairing(app, pairing)
    assert claimed.status_code == 200, claimed.text
    claim_data = claimed.json()
    access_token = claim_data["access_token"]
    assert access_token
    assert claim_data["node_id"] == "android-flow-1"

    # Capability profile passed at request time is stored on approval.
    stored_profile = app.state.database.get_profile("android-flow-1")
    assert stored_profile is not None
    assert json.loads(stored_profile["profile_json"])["cpu_model"] == "stage2-arm64"

    me = request(app, "GET", "/api/v1/sessions/me", headers=bearer_headers(access_token))
    assert me.status_code == 200, me.text
    me_data = me.json()
    assert me_data["status"] == "authenticated"
    assert me_data["node_id"] == "android-flow-1"
    assert me_data["session_id"] == claim_data["session"]["session_id"]
    assert me_data["protocol_version"] == "1.0.0"

    nodes = request(app, "GET", "/api/v1/nodes", headers=admin_headers())
    assert nodes.status_code == 200, nodes.text
    node_list = nodes.json()["nodes"]
    assert len(node_list) == 1
    assert node_list[0]["node_id"] == "android-flow-1"
    assert node_list[0]["session_active"] is True
    assert node_list[0]["connected"] is False
    assert node_list[0]["profile_updated_at"] is not None

    # Claimed request should no longer appear in active pairing list.
    after_claim_list = request(app, "GET", "/api/v1/pair/requests", headers=admin_headers())
    assert after_claim_list.status_code == 200
    assert after_claim_list.json()["requests"] == []


def test_pair_status_rejects_wrong_claim_token_without_disclosing_state(app):
    wrong_token = "wrong-claim-credential-long-enough"
    pairing = pair_request(app, "android-wrong-cred")

    wrong_while_pending = pair_status(app, pairing, claim_token=wrong_token)
    assert wrong_while_pending.status_code == 401
    assert wrong_while_pending.json()["error"]["code"] == "invalid_pairing_credential"
    assert "pending" not in wrong_while_pending.text.lower()
    assert "approved" not in wrong_while_pending.text.lower()

    assert confirm_pairing(app, pairing, approve=True).status_code == 200

    wrong_while_approved = pair_status(app, pairing, claim_token=wrong_token)
    assert wrong_while_approved.status_code == 401
    assert wrong_while_approved.json()["error"]["code"] == "invalid_pairing_credential"
    assert wrong_while_approved.json()["error"]["message"] == wrong_while_pending.json()["error"]["message"]
    assert "approved" not in wrong_while_approved.text.lower()

    # Unknown request_id returns 404 without leaking details.
    missing = request(
        app,
        "POST",
        "/api/v1/pair/status",
        json={"request_id": "does-not-exist", "node_id": "android-wrong-cred", "claim_token": wrong_token},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "pairing_request_not_found"


def test_rejection_workflow_prevents_claim(app):
    pairing = pair_request(app, "android-rejected")
    rejected = confirm_pairing(app, pairing, approve=False)
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"

    status_resp = pair_status(app, pairing)
    assert status_resp.status_code == 200
    assert status_resp.json()["status"] == "rejected"

    claim_resp = claim_pairing(app, pairing)
    assert claim_resp.status_code == 409
    assert claim_resp.json()["error"]["code"] == "pairing_not_approved"

    assert app.state.database.get_node("android-rejected") is None


def test_expired_pairing_status_transitions_and_claim_returns_410(app):
    pairing = pair_request(app, "android-expired-pair")
    past = encode_time(utc_now() - timedelta(seconds=5))
    with sqlite3.connect(app.state.database.path) as conn:
        conn.execute("UPDATE pairing_requests SET expires_at = ? WHERE request_id = ?", (past, pairing["request_id"]))

    status_resp = pair_status(app, pairing)
    assert status_resp.status_code == 200, status_resp.text
    assert status_resp.json()["status"] == "expired"

    row = app.state.database.get_pairing_request(pairing["request_id"])
    assert row is not None and row["status"] == "expired"

    claim_resp = claim_pairing(app, pairing)
    assert claim_resp.status_code == 410
    assert claim_resp.json()["error"]["code"] == "pairing_credential_expired"


def test_duplicate_pairing_request_returns_409(app):
    pair_request(app, "android-dup")
    duplicate = request(app, "POST", "/api/v1/pair/request", json=node_payload("android-dup"))
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "pairing_request_exists"


def test_concurrent_pairing_claim_only_one_succeeds(app):
    pairing = pair_request(app, "android-race")
    assert confirm_pairing(app, pairing, approve=True).status_code == 200

    with ThreadPoolExecutor(max_workers=5) as executor:
        responses = list(executor.map(lambda _: claim_pairing(app, pairing), range(5)))

    codes = sorted(resp.status_code for resp in responses)
    assert codes == [200, 409, 409, 409, 409]
    replays = [resp for resp in responses if resp.status_code == 409]
    assert all(resp.json()["error"]["code"] == "pairing_claim_replayed" for resp in replays)

    with sqlite3.connect(app.state.database.path) as conn:
        session_count = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE node_id = ?", (pairing["node_id"],)
        ).fetchone()[0]
    assert session_count == 1


def test_token_renewal_rotates_token_and_revokes_old(app):
    _, claim_data = full_pair(app, "android-renew", with_capability=True)
    old_token = claim_data["access_token"]
    old_session_id = claim_data["session"]["session_id"]

    renewed = request(app, "POST", "/api/v1/sessions/renew", headers=bearer_headers(old_token))
    assert renewed.status_code == 200, renewed.text
    renew_data = renewed.json()
    new_token = renew_data["access_token"]
    new_session_id = renew_data["session"]["session_id"]
    assert renew_data["status"] == "renewed"
    assert renew_data["node_id"] == "android-renew"
    assert new_token != old_token
    assert new_session_id != old_session_id

    old_me = request(app, "GET", "/api/v1/sessions/me", headers=bearer_headers(old_token))
    assert old_me.status_code == 401
    assert old_me.json()["error"]["code"] == "session_revoked"

    new_me = request(app, "GET", "/api/v1/sessions/me", headers=bearer_headers(new_token))
    assert new_me.status_code == 200, new_me.text
    assert new_me.json()["session_id"] == new_session_id

    new_profile = request(
        app,
        "PUT",
        "/api/v1/nodes/android-renew/profile",
        headers=bearer_headers(new_token),
        json=capability_payload("renewed-cpu"),
    )
    assert new_profile.status_code == 200, new_profile.text
    assert new_profile.json()["profile"]["cpu_model"] == "renewed-cpu"


def test_token_expiry_returns_distinct_session_expired_before_and_after_sweep(app):
    _, claim_data = full_pair(app, "android-exp-session")
    token = claim_data["access_token"]
    session_id = claim_data["session"]["session_id"]
    past = encode_time(utc_now() - timedelta(seconds=10))

    with sqlite3.connect(app.state.database.path) as conn:
        conn.execute(
            "UPDATE sessions SET expires_at = ?, revoked_at = NULL, revoked_reason = NULL WHERE session_id = ?",
            (past, session_id),
        )

    # Prevent cleanup sweep from firing so we test the pre-sweep path first.
    app.state.session_cleanup._last_cleanup = float("inf")
    before_sweep = request(app, "GET", "/api/v1/sessions/me", headers=bearer_headers(token))
    assert before_sweep.status_code == 401
    assert before_sweep.json()["error"]["code"] == "session_expired"

    # Now run the explicit expiry sweep and verify revoked_reason == 'expired'.
    swept = app.state.database.revoke_expired_sessions(utc_now())
    assert swept == 1
    row = app.state.database.get_session_by_hash(token_hash(token))
    assert row is not None and row["revoked_reason"] == "expired"

    after_sweep = request(app, "GET", "/api/v1/sessions/me", headers=bearer_headers(token))
    assert after_sweep.status_code == 401
    assert after_sweep.json()["error"]["code"] == "session_expired"


def test_admin_revocation_returns_distinct_session_revoked(app):
    _, claim_data = full_pair(app, "android-revoked")
    token = claim_data["access_token"]

    revoke_resp = request(
        app,
        "POST",
        "/api/v1/nodes/android-revoked/sessions/revoke",
        headers=admin_headers(),
    )
    assert revoke_resp.status_code == 200, revoke_resp.text
    assert revoke_resp.json()["revoked_sessions"] == 1

    me = request(app, "GET", "/api/v1/sessions/me", headers=bearer_headers(token))
    assert me.status_code == 401
    assert me.json()["error"]["code"] == "session_revoked"

    nodes = request(app, "GET", "/api/v1/nodes", headers=admin_headers()).json()["nodes"]
    assert len(nodes) == 1
    assert nodes[0]["session_active"] is False


def test_unpair_deletes_node_invalidates_token_and_rejects_active_pairing(app):
    _, claim_data = full_pair(app, "android-unpair")
    token = claim_data["access_token"]

    # Open a new active pairing request (e.g. re-pairing attempt) before unpairing.
    active_pairing = pair_request(app, "android-unpair")

    unpair_resp = request(app, "DELETE", "/api/v1/nodes/android-unpair", headers=admin_headers())
    assert unpair_resp.status_code == 200, unpair_resp.text

    assert app.state.database.get_node("android-unpair") is None
    assert request(app, "GET", "/api/v1/sessions/me", headers=bearer_headers(token)).status_code == 401
    assert request(
        app,
        "POST",
        "/api/v1/nodes/android-unpair/heartbeat",
        headers=bearer_headers(token),
        json=heartbeat_payload(),
    ).status_code == 401

    pairing_row = app.state.database.get_pairing_request(active_pairing["request_id"])
    assert pairing_row is not None and pairing_row["status"] == "rejected"
    assert claim_pairing(app, active_pairing).status_code == 409


def test_coordinator_restart_recovery_preserves_node_profile_and_session(tmp_path: Path):
    db_path = tmp_path / "restart.sqlite3"
    app_one = create_app(db_path, admin_token=ADMIN)
    _, claim_data = full_pair(app_one, "android-restart", with_capability=True)
    token = claim_data["access_token"]

    updated = request(
        app_one,
        "PUT",
        "/api/v1/nodes/android-restart/profile",
        headers=bearer_headers(token),
        json=capability_payload("persisted-cpu"),
    )
    assert updated.status_code == 200

    # Recreate a brand-new FastAPI app pointing at the same SQLite file.
    app_two = create_app(db_path, admin_token=ADMIN)
    me = request(app_two, "GET", "/api/v1/sessions/me", headers=bearer_headers(token))
    assert me.status_code == 200, me.text
    assert me.json()["node_id"] == "android-restart"

    hb = request(
        app_two,
        "POST",
        "/api/v1/nodes/android-restart/heartbeat",
        headers=bearer_headers(token),
        json=heartbeat_payload("available"),
    )
    assert hb.status_code == 200, hb.text
    assert hb.json()["status"] == "available"

    stored = app_two.state.database.get_profile("android-restart")
    assert stored is not None
    assert json.loads(stored["profile_json"])["cpu_model"] == "persisted-cpu"


def test_rate_limiting_pair_request_and_poll_endpoints(tmp_path: Path):
    cfg = CoordinatorConfig(
        database_path=tmp_path / "ratelimit.sqlite3",
        admin_token=ADMIN,
        pair_request_rate_limit=2,
        pair_poll_rate_limit=3,
        pair_rate_window_seconds=60.0,
    )
    rl_app = create_app(config=cfg)

    first = pair_request(rl_app, "rl-node-1")
    pair_request(rl_app, "rl-node-2")
    limited_req = request(rl_app, "POST", "/api/v1/pair/request", json=node_payload("rl-node-3"))
    assert limited_req.status_code == 429
    assert limited_req.json()["error"]["code"] == "rate_limit_exceeded"
    assert int(limited_req.headers["Retry-After"]) >= 1

    for _ in range(3):
        poll = pair_status(rl_app, first)
        assert poll.status_code == 200
    limited_poll = pair_status(rl_app, first)
    assert limited_poll.status_code == 429
    assert limited_poll.json()["error"]["code"] == "rate_limit_exceeded"
    assert int(limited_poll.headers["Retry-After"]) >= 1

    # Confirm the rate limiter keeps keys bounded.
    bounded = PairingRateLimiter(max_requests=2, window_seconds=60.0, max_keys=2)
    assert bounded.check("k1")[0] is True
    assert bounded.check("k2")[0] is True
    assert bounded.check("k3")[0] is True
    assert len(bounded._buckets) <= 2


def test_multiple_workers_cross_node_authorization_denied(app):
    _, claim_a = full_pair(app, "android-worker-a")
    _, claim_b = full_pair(app, "android-worker-b")
    token_a = claim_a["access_token"]
    token_b = claim_b["access_token"]
    assert token_a != token_b

    cross_profile = request(
        app,
        "PUT",
        "/api/v1/nodes/android-worker-b/profile",
        headers=bearer_headers(token_a),
        json=capability_payload(),
    )
    assert cross_profile.status_code == 403
    assert cross_profile.json()["error"]["code"] == "node_access_denied"

    cross_hb = request(
        app,
        "POST",
        "/api/v1/nodes/android-worker-b/heartbeat",
        headers=bearer_headers(token_a),
        json=heartbeat_payload(),
    )
    assert cross_hb.status_code == 403
    assert cross_hb.json()["error"]["code"] == "node_access_denied"

    # Worker B still has full access to its own endpoints.
    own_profile = request(
        app,
        "PUT",
        "/api/v1/nodes/android-worker-b/profile",
        headers=bearer_headers(token_b),
        json=capability_payload(),
    )
    assert own_profile.status_code == 200


def test_admin_ui_security_headers_csp_nonce_and_loopback_gate(app):
    pairing, claim_data = full_pair(app, "android-admin-ui")
    access_token = claim_data["access_token"]
    claim_token = pairing["claim_token"]

    resp = request(app, "GET", "/admin", client=("127.0.0.1", 51234))
    assert resp.status_code == 200
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Cache-Control"] == "no-store"

    csp = resp.headers["Content-Security-Policy"]
    nonce_match = re.search(r"script-src 'nonce-([^']+)'", csp)
    assert nonce_match is not None, f"Missing CSP script nonce in {csp!r}"
    nonce = nonce_match.group(1)
    assert "default-src 'none'" in csp
    assert "base-uri 'none'" in csp
    assert "form-action 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "connect-src 'self'" in csp
    assert f'<script nonce="{nonce}">' in resp.text

    # No secrets/tokens or unsafe HTML sinks in rendered admin UI.
    assert ADMIN not in resp.text
    assert access_token not in resp.text
    assert claim_token not in resp.text
    assert "innerHTML" not in resp.text

    # Second request must rotate the CSP nonce.
    resp_two = request(app, "GET", "/admin", client=("127.0.0.1", 51235))
    nonce_two = re.search(r"script-src 'nonce-([^']+)'", resp_two.headers["Content-Security-Policy"]).group(1)
    assert nonce_two != nonce

    # Non-loopback client must be rejected.
    remote = request(app, "GET", "/admin", client=("192.168.1.50", 51236))
    assert remote.status_code == 403
    assert remote.json()["error"]["code"] == "admin_ui_requires_loopback"


def test_stage1_legacy_db_migration_and_full_operation(tmp_path: Path):
    db_path = tmp_path / "legacy_stage1.sqlite3"
    now = encode_time(utc_now())
    future = encode_time(utc_now() + timedelta(hours=1))

    # Create a Milestone 1 schema without capability_json or revoked_reason.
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
                expires_at TEXT NOT NULL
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
            """
        )
        conn.execute(
            "INSERT INTO nodes (node_id, display_name, role, agent_version, protocol_version, status, created_at) "
            "VALUES ('legacy-node', 'Legacy Android', 'worker', '0.1.0', '1.0.0', 'available', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO sessions (session_id, node_id, token_hash, created_at, expires_at) "
            "VALUES ('legacy-session', 'legacy-node', ?, ?, ?)",
            (token_hash("legacy-bearer-token-123456"), now, future),
        )
        conn.commit()

    db = Database(db_path)
    with sqlite3.connect(db.path) as conn:
        pr_cols = {row[1] for row in conn.execute("PRAGMA table_info(pairing_requests)")}
        sess_cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    assert "capability_json" in pr_cols
    assert "revoked_reason" in sess_cols

    # Full pairing & session renewal work against migrated DB and legacy token stays valid.
    migrated_app = create_app(db_path, admin_token=ADMIN)
    legacy_me = request(
        migrated_app,
        "GET",
        "/api/v1/sessions/me",
        headers=bearer_headers("legacy-bearer-token-123456"),
    )
    assert legacy_me.status_code == 200
    assert legacy_me.json()["node_id"] == "legacy-node"

    _, claim_data = full_pair(migrated_app, "android-post-migration", with_capability=True)
    new_me = request(
        migrated_app,
        "GET",
        "/api/v1/sessions/me",
        headers=bearer_headers(claim_data["access_token"]),
    )
    assert new_me.status_code == 200
    assert new_me.json()["node_id"] == "android-post-migration"


def test_handshake_lists_all_stage2_endpoints(app):
    resp = request(app, "GET", "/api/v1/handshake")
    assert resp.status_code == 200
    endpoints = set(resp.json()["supported_endpoints"])
    expected = {
        "POST /api/v1/pair/request",
        "POST /api/v1/pair/status",
        "GET /api/v1/pair/requests",
        "POST /api/v1/pair/confirm",
        "POST /api/v1/pair/claim",
        "GET /api/v1/sessions/me",
        "POST /api/v1/sessions/renew",
        "GET /api/v1/nodes",
        "PUT /api/v1/nodes/{node_id}/profile",
        "POST /api/v1/nodes/{node_id}/heartbeat",
        "POST /api/v1/nodes/{node_id}/sessions/revoke",
        "DELETE /api/v1/nodes/{node_id}",
    }
    assert expected.issubset(endpoints)
