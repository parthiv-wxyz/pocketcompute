"""Integration tests for Phase 2B security boundaries, listener separation, and renewal grace."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from services.coordinator.app import build_runtime, create_admin_app, create_worker_app
from services.coordinator.config import CoordinatorConfig
from services.coordinator.db import utc_now
from services.coordinator.identity import generate_nonce, verify_challenge_signature
from services.coordinator.security import derive_pairing_verification_code, token_hash

ADMIN_TOKEN = "admin-boundary-secret-token-1234567890"
WORKER_PORT = 8000
ADMIN_PORT = 8001


def _make_runtime(
    tmp_path: Path,
    *,
    admin_auth_rate_limit: int = 60,
    http_max_body_bytes: int = 65_536,
    session_renewal_grace_seconds: float = 60.0,
    session_renewal_max_retries: int = 3,
):
    cfg = CoordinatorConfig(
        database_path=tmp_path / "coord.sqlite3",
        admin_token=ADMIN_TOKEN,
        host="127.0.0.1",
        port=WORKER_PORT,
        admin_host="127.0.0.1",
        admin_port=ADMIN_PORT,
        admin_auth_rate_limit=admin_auth_rate_limit,
        http_max_body_bytes=http_max_body_bytes,
        session_renewal_grace_seconds=session_renewal_grace_seconds,
        session_renewal_max_retries=session_renewal_max_retries,
    )
    return build_runtime(cfg)


def _node_payload(node_id: str = "android-test01") -> dict:
    return {
        "node": {
            "node_id": node_id,
            "display_name": "Test Phone",
            "role": "worker",
            "agent_version": "0.1.0",
            "protocol_version": "1.0.0",
        }
    }


def _pair_and_claim(worker_client: TestClient, admin_client: TestClient, node_id: str = "android-test01"):
    req = worker_client.post("/api/v1/pair/request", json=_node_payload(node_id))
    assert req.status_code == 201, req.text
    req_data = req.json()
    confirm = admin_client.post(
        "/api/v1/pair/confirm",
        headers={"X-Coordinator-Token": ADMIN_TOKEN},
        json={
            "request_id": req_data["request_id"],
            "node_id": node_id,
            "approve": True,
            "verification_code": req_data["verification_code"],
        },
    )
    assert confirm.status_code == 200, confirm.text
    claim = worker_client.post(
        "/api/v1/pair/claim",
        json={
            "request_id": req_data["request_id"],
            "node_id": node_id,
            "claim_token": req_data["claim_token"],
        },
    )
    assert claim.status_code == 200, claim.text
    return req_data, claim.json()


def _loopback_client(app, port: int) -> TestClient:
    return TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 50000))


def test_worker_app_exposes_no_admin_routes_and_handshake_is_worker_only(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    worker = _loopback_client(create_worker_app(runtime), WORKER_PORT)

    admin_routes = [
        ("GET", "/admin"),
        ("GET", "/api/v1/admin/snapshot"),
        ("GET", "/api/v1/events/recent"),
        ("GET", "/api/v1/events/stream"),
        ("GET", "/api/v1/pair/requests"),
        ("POST", "/api/v1/pair/confirm"),
        ("GET", "/api/v1/nodes"),
        ("POST", "/api/v1/nodes/n1/sessions/revoke"),
        ("DELETE", "/api/v1/nodes/n1"),
    ]
    for method, path in admin_routes:
        resp = worker.request(method, path, headers={"X-Coordinator-Token": ADMIN_TOKEN})
        assert resp.status_code in (404, 405), f"Expected 404/405 for {method} {path}, got {resp.status_code}"

    hs = worker.get("/api/v1/handshake")
    assert hs.status_code == 200
    body = hs.json()
    endpoints = body["supported_endpoints"]
    assert "POST /api/v1/auth/challenge" in endpoints
    for forbidden in ("/admin", "/pair/requests", "/pair/confirm", "/events/", "GET /api/v1/nodes", "revoke", "DELETE "):
        assert not any(forbidden in ep for ep in endpoints), f"Admin endpoint leaked in handshake: {forbidden}"
    assert body["coordinator_public_key_spki_b64"] == runtime.identity.public_key_spki_b64
    assert body["coordinator_fingerprint_sha256"] == runtime.identity.fingerprint_sha256


def test_auth_challenge_signature_and_bad_nonce(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    worker = TestClient(create_worker_app(runtime), base_url=f"http://127.0.0.1:{WORKER_PORT}")

    nonce = generate_nonce()
    resp = worker.post("/api/v1/auth/challenge", json={"nonce": nonce})
    assert resp.status_code == 200
    data = resp.json()
    assert data["nonce"] == nonce
    assert data["signature_algorithm"] == "ECDSA_P256_SHA256"
    assert verify_challenge_signature(
        data["coordinator_public_key_spki_b64"],
        data["coordinator_id"],
        data["nonce"],
        data["issued_at_utc"],
        data["signature_b64"],
    )

    bad = worker.post("/api/v1/auth/challenge", json={"nonce": "not-hex"})
    assert bad.status_code == 422


def test_admin_app_requires_loopback_handles_non_ascii_and_rate_limits(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path, admin_auth_rate_limit=3)
    admin_app = create_admin_app(runtime)

    async def _check_non_loopback() -> None:
        transport = httpx.ASGITransport(app=admin_app, client=("203.0.113.9", 54321))
        async with httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{ADMIN_PORT}") as client:
            for method, path, body in [
                ("GET", "/admin", None),
                ("GET", "/api/v1/admin/snapshot", None),
                ("GET", "/api/v1/events/recent", None),
                ("GET", "/api/v1/events/stream", None),
                ("GET", "/api/v1/pair/requests", None),
                ("POST", "/api/v1/pair/confirm", {"request_id": "r1", "node_id": "n1", "approve": True}),
                ("GET", "/api/v1/nodes", None),
                ("POST", "/api/v1/nodes/n1/sessions/revoke", None),
                ("DELETE", "/api/v1/nodes/n1", None),
            ]:
                resp = await client.request(
                    method,
                    path,
                    json=body,
                    headers={"X-Coordinator-Token": ADMIN_TOKEN},
                )
                assert resp.status_code == 403, f"Expected 403 for {method} {path}, got {resp.status_code}: {resp.text}"

    asyncio.run(_check_non_loopback())

    # Non-ASCII X-Coordinator-Token must return 401 (never HTTP 500 TypeError) and raw brute force hits 429.
    async def _check_non_ascii_and_rate_limit() -> None:
        transport = httpx.ASGITransport(app=admin_app, client=("127.0.0.1", 50001))
        async with httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{ADMIN_PORT}") as client:
            non_ascii_resp = await client.get(
                "/api/v1/nodes",
                headers={b"x-coordinator-token": b"\xe9" * 32},
            )
            assert non_ascii_resp.status_code == 401
            assert non_ascii_resp.json()["error"]["code"] == "invalid_coordinator_authentication"
            assert (await client.get("/api/v1/nodes", headers={"X-Coordinator-Token": "wrong1"})).status_code == 401
            assert (await client.get("/api/v1/nodes", headers={"X-Coordinator-Token": "wrong2"})).status_code == 401
            limited = await client.get("/api/v1/nodes", headers={"X-Coordinator-Token": "wrong3"})
            assert limited.status_code == 429
            assert "retry-after" in limited.headers

    asyncio.run(_check_non_ascii_and_rate_limit())


def test_sas_verification_code_end_to_end_and_mismatch_rejected(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    worker = _loopback_client(create_worker_app(runtime), WORKER_PORT)
    admin = _loopback_client(create_admin_app(runtime), ADMIN_PORT)

    req = worker.post("/api/v1/pair/request", json=_node_payload("android-sas"))
    assert req.status_code == 201
    data = req.json()
    expected = derive_pairing_verification_code(
        data["request_id"],
        "android-sas",
        runtime.identity.fingerprint_sha256,
        token_hash(data["claim_token"]),
    )
    assert data["verification_code"] == expected
    assert data["coordinator_fingerprint_sha256"] == runtime.identity.fingerprint_sha256

    st = worker.post(
        "/api/v1/pair/status",
        json={"request_id": data["request_id"], "node_id": "android-sas", "claim_token": data["claim_token"]},
    )
    assert st.status_code == 200
    assert st.json()["verification_code"] == expected

    listing = admin.get("/api/v1/pair/requests", headers={"X-Coordinator-Token": ADMIN_TOKEN})
    assert listing.status_code == 200
    row = listing.json()["requests"][0]
    assert row["verification_code"] == expected
    assert "claim_token" not in row
    assert "token_hash" not in row

    # Missing verification_code on approve MUST be rejected (reject does not require it).
    missing_confirm = admin.post(
        "/api/v1/pair/confirm",
        headers={"X-Coordinator-Token": ADMIN_TOKEN},
        json={
            "request_id": data["request_id"],
            "node_id": "android-sas",
            "approve": True,
        },
    )
    assert missing_confirm.status_code == 409
    assert missing_confirm.json()["error"]["code"] == "verification_code_required"

    wrong_code = "000-000" if expected != "000-000" else "999-999"
    bad_confirm = admin.post(
        "/api/v1/pair/confirm",
        headers={"X-Coordinator-Token": ADMIN_TOKEN},
        json={
            "request_id": data["request_id"],
            "node_id": "android-sas",
            "approve": True,
            "verification_code": wrong_code,
        },
    )
    assert bad_confirm.status_code == 409
    assert bad_confirm.json()["error"]["code"] == "verification_code_mismatch"

    ok_confirm = admin.post(
        "/api/v1/pair/confirm",
        headers={"X-Coordinator-Token": ADMIN_TOKEN},
        json={
            "request_id": data["request_id"],
            "node_id": "android-sas",
            "approve": True,
            "verification_code": expected,
        },
    )
    assert ok_confirm.status_code == 200
    assert ok_confirm.json()["status"] == "approved"


def test_http_body_limit_rejects_content_length_and_chunked(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path, http_max_body_bytes=512)
    worker_app = create_worker_app(runtime)
    worker = TestClient(worker_app, base_url=f"http://127.0.0.1:{WORKER_PORT}")

    big_payload = b'{"x":"' + b"a" * 1024 + b'"}'
    resp = worker.post(
        "/api/v1/pair/request",
        content=big_payload,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "payload_too_large"

    # Simulate chunked request with NO Content-Length header directly via ASGI.
    async def _send_chunked() -> int:
        chunks = [b'{"x":"' + b"b" * 300, b"c" * 300 + b'"}']
        sent_messages: list[dict] = []

        async def receive():
            if chunks:
                data = chunks.pop(0)
                return {"type": "http.request", "body": data, "more_body": bool(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            sent_messages.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/pair/request",
            "raw_path": b"/api/v1/pair/request",
            "query_string": b"",
            "headers": [(b"host", f"127.0.0.1:{WORKER_PORT}".encode()), (b"content-type", b"application/json")],
            "client": ("127.0.0.1", 50002),
            "server": ("127.0.0.1", WORKER_PORT),
        }
        await worker_app(scope, receive, send)
        start = next(m for m in sent_messages if m["type"] == "http.response.start")
        return start["status"]

    assert asyncio.run(_send_chunked()) == 413


def test_host_origin_headers_and_request_id_sanitization(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    worker_app = create_worker_app(runtime)
    admin_app = create_admin_app(runtime)
    worker = _loopback_client(worker_app, WORKER_PORT)
    admin = _loopback_client(admin_app, ADMIN_PORT)

    # Invalid Host rejected on HTTP and WS.
    bad_host = worker.get("/health", headers={"Host": "evil.example"})
    assert bad_host.status_code == 403
    assert bad_host.json()["error"]["code"] == "invalid_host"

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with worker.websocket_connect(
            "/api/v1/ws/worker/n1",
            headers={"Host": "evil.example"},
        ):
            pass
    assert exc_info.value.code == 4403

    # Any Origin rejected on worker HTTP and WS.
    bad_origin = worker.get("/health", headers={"Origin": "http://127.0.0.1:8000"})
    assert bad_origin.status_code == 403
    assert bad_origin.json()["error"]["code"] == "invalid_origin"

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with worker.websocket_connect(
            "/api/v1/ws/worker/n1",
            headers={"Origin": "https://evil.example"},
        ):
            pass
    assert exc_info.value.code == 4403

    # Admin allows exact same-origin and rejects cross-origin.
    ok_origin = admin.get(
        "/api/v1/nodes",
        headers={"X-Coordinator-Token": ADMIN_TOKEN, "Origin": f"http://127.0.0.1:{ADMIN_PORT}"},
    )
    assert ok_origin.status_code == 200
    assert ok_origin.headers.get("x-content-type-options") == "nosniff"
    assert ok_origin.headers.get("cache-control") == "no-store"
    assert ok_origin.headers.get("referrer-policy") == "no-referrer"

    bad_admin_origin = admin.get(
        "/api/v1/nodes",
        headers={"X-Coordinator-Token": ADMIN_TOKEN, "Origin": "http://evil.example"},
    )
    assert bad_admin_origin.status_code == 403
    assert bad_admin_origin.json()["error"]["code"] == "invalid_origin"

    # /admin carries X-Frame-Options: DENY.
    html_resp = admin.get("/admin")
    assert html_resp.status_code == 200
    assert html_resp.headers.get("x-frame-options") == "DENY"

    # CRLF / invalid X-Request-ID is replaced rather than echoed.
    err_resp = worker.post(
        "/api/v1/pair/request",
        json={"invalid": True},
        headers={"X-Request-ID": "bad\r\nheader"},
    )
    assert err_resp.status_code == 422
    req_id = err_resp.json()["error"]["request_id"]
    assert "\r" not in req_id and "\n" not in req_id and req_id != "bad\r\nheader"


def test_ws_query_keys_and_case_insensitive_bearer(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    worker = _loopback_client(create_worker_app(runtime), WORKER_PORT)
    admin = _loopback_client(create_admin_app(runtime), ADMIN_PORT)
    _, claim = _pair_and_claim(worker, admin, "android-ws-sec")
    token = claim["access_token"]

    for key in ("token", "coordinator_token", "x-coordinator-token", "api_key", "secret"):
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with worker.websocket_connect(
                f"/api/v1/ws/worker/android-ws-sec?{key}=abc",
                headers={"Host": f"127.0.0.1:{WORKER_PORT}"},
            ):
                pass
        assert exc_info.value.code == 4401

    # Lowercase RFC 7235 Bearer scheme accepted.
    with worker.websocket_connect(
        "/api/v1/ws/worker/android-ws-sec",
        headers={"Host": f"127.0.0.1:{WORKER_PORT}", "Authorization": f"bearer {token}"},
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "connection.ready"
        assert ready["payload"]["node_id"] == "android-ws-sec"


def test_renewal_grace_retry_confirm_revoke_and_no_stale_busy(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path, session_renewal_grace_seconds=60.0, session_renewal_max_retries=2)
    worker = _loopback_client(create_worker_app(runtime), WORKER_PORT)
    admin = _loopback_client(create_admin_app(runtime), ADMIN_PORT)
    _, claim = _pair_and_claim(worker, admin, "android-grace")
    old_token = claim["access_token"]
    idem_key = "idem-key-1234567890-abcdef"

    # Mark node busy via heartbeat.
    hb = worker.post(
        "/api/v1/nodes/android-grace/heartbeat",
        headers={"Authorization": f"Bearer {old_token}"},
        json={
            "message_id": "hb-1",
            "protocol_version": "1.0.0",
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "type": "heartbeat",
            "payload": {"status": "busy", "sent_at": datetime.now(timezone.utc).isoformat()},
        },
    )
    assert hb.status_code == 200
    assert hb.json()["status"] == "busy"
    assert hb.json()["session_active"] is True

    # First renewal rotates session and clears busy -> offline.
    r1 = worker.post(
        "/api/v1/sessions/renew",
        headers={"Authorization": f"Bearer {old_token}", "X-Idempotency-Key": idem_key},
    )
    assert r1.status_code == 200
    token_v2 = r1.json()["access_token"]
    assert runtime.database.get_node("android-grace")["status"] == "offline"

    # old_token MUST be rejected on /sessions/me and WS even during grace window!
    me_old = worker.get("/api/v1/sessions/me", headers={"Authorization": f"Bearer {old_token}"})
    assert me_old.status_code == 401
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with worker.websocket_connect(
            "/api/v1/ws/worker/android-grace",
            headers={"Host": f"127.0.0.1:{WORKER_PORT}", "Authorization": f"Bearer {old_token}"},
        ):
            pass
    assert exc_info.value.code == 4401

    # Simulated lost response retry with SAME X-Idempotency-Key succeeds with fresh token_v3.
    r2 = worker.post(
        "/api/v1/sessions/renew",
        headers={"Authorization": f"Bearer {old_token}", "X-Idempotency-Key": idem_key},
    )
    assert r2.status_code == 200
    token_v3 = r2.json()["access_token"]
    assert token_v3 != token_v2
    # Superseded token_v2 no longer valid.
    assert worker.get("/api/v1/sessions/me", headers={"Authorization": f"Bearer {token_v2}"}).status_code == 401

    # Confirming token_v3 via /sessions/me closes the grace window immediately.
    me_v3 = worker.get("/api/v1/sessions/me", headers={"Authorization": f"Bearer {token_v3}"})
    assert me_v3.status_code == 200
    assert worker.post(
        "/api/v1/sessions/renew",
        headers={"Authorization": f"Bearer {old_token}", "X-Idempotency-Key": idem_key},
    ).status_code == 401

    # Admin revoke clears busy status even with no open WS and clears any active grace window.
    idem_key_2 = "idem-key-0987654321-fedcba"
    r3 = worker.post(
        "/api/v1/sessions/renew",
        headers={"Authorization": f"Bearer {token_v3}", "X-Idempotency-Key": idem_key_2},
    )
    assert r3.status_code == 200
    token_v4 = r3.json()["access_token"]
    worker.post(
        "/api/v1/nodes/android-grace/heartbeat",
        headers={"Authorization": f"Bearer {token_v4}"},
        json={
            "message_id": "hb-2",
            "protocol_version": "1.0.0",
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "type": "heartbeat",
            "payload": {"status": "busy", "sent_at": datetime.now(timezone.utc).isoformat()},
        },
    )
    rev = admin.post(
        "/api/v1/nodes/android-grace/sessions/revoke",
        headers={"X-Coordinator-Token": ADMIN_TOKEN},
    )
    assert rev.status_code == 200
    assert runtime.database.get_node("android-grace")["status"] == "offline"
    assert worker.post(
        "/api/v1/sessions/renew",
        headers={"Authorization": f"Bearer {token_v3}", "X-Idempotency-Key": idem_key_2},
    ).status_code == 401

    # Startup recovery resets stale busy node to offline.
    runtime.database.update_heartbeat("android-grace", "busy", utc_now())
    restarted = _make_runtime(tmp_path)
    assert restarted.database.get_node("android-grace")["status"] == "offline"


def test_repair_disconnect_event_reports_pending_and_reject_needs_no_code(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    worker = _loopback_client(create_worker_app(runtime), WORKER_PORT)
    admin = _loopback_client(create_admin_app(runtime), ADMIN_PORT)
    _, claim = _pair_and_claim(worker, admin, "android-repair")
    token = claim["access_token"]

    with worker.websocket_connect(
        "/api/v1/ws/worker/android-repair",
        headers={"Host": f"127.0.0.1:{WORKER_PORT}", "Authorization": f"Bearer {token}"},
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "connection.ready"

        req = worker.post("/api/v1/pair/request", json=_node_payload("android-repair"))
        assert req.status_code == 201
        req_data = req.json()
        approved = admin.post(
            "/api/v1/pair/confirm",
            headers={"X-Coordinator-Token": ADMIN_TOKEN},
            json={
                "request_id": req_data["request_id"],
                "node_id": "android-repair",
                "approve": True,
                "verification_code": req_data["verification_code"],
            },
        )
        assert approved.status_code == 200
        assert runtime.database.get_node("android-repair")["status"] == "pending"

    recent = admin.get("/api/v1/events/recent", headers={"X-Coordinator-Token": ADMIN_TOKEN}).json()["events"]
    disc_events = [
        ev for ev in recent
        if ev["event_type"] == "worker.websocket.disconnected"
        and ev["node_id"] == "android-repair"
        and ev["payload"].get("reason") == "session_rotated_by_repair"
    ]
    assert len(disc_events) == 1
    assert disc_events[0]["payload"]["status"] == "pending"

    # Rejecting a pending request does NOT require verification_code.
    req2 = worker.post("/api/v1/pair/request", json=_node_payload("android-reject-nocode"))
    assert req2.status_code == 201
    rej = admin.post(
        "/api/v1/pair/confirm",
        headers={"X-Coordinator-Token": ADMIN_TOKEN},
        json={"request_id": req2.json()["request_id"], "node_id": "android-reject-nocode", "approve": False},
    )
    assert rej.status_code == 200
    assert rej.json()["status"] == "rejected"


def test_ws_log_sanitizes_node_id(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    runtime = _make_runtime(tmp_path)
    worker = _loopback_client(create_worker_app(runtime), WORKER_PORT)
    caplog.set_level("INFO", logger="services.coordinator.app")
    dirty_node_id = "bad!node$id"
    with pytest.raises(WebSocketDisconnect):
        with worker.websocket_connect(
            f"/api/v1/ws/worker/{dirty_node_id}",
            headers={"Host": f"127.0.0.1:{WORKER_PORT}"},
        ):
            pass
    assert any("bad?node?id" in rec.message for rec in caplog.records)
    assert not any(dirty_node_id in rec.message for rec in caplog.records)
