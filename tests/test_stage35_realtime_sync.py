"""Stage 3.5 tests for bidirectional real-time state synchronization."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from starlette.testclient import TestClient

from services.coordinator.adb import AdbClient, AdbCommandResult, AdbConfig, UsbTransportManager
from services.coordinator.app import create_app
from services.coordinator.events import CoordinatorEventHub, sanitize_event_payload
from shared.protocol.events import StateEventEnvelope, StateEventType

ADMIN_TOKEN = "stage35-admin-token-0123456789"
ADMIN_HEADERS = {"X-Coordinator-Token": ADMIN_TOKEN}


def _node_payload(node_id: str, display_name: str = "Worker") -> dict[str, Any]:
    return {
        "node": {
            "node_id": node_id,
            "display_name": display_name,
            "role": "worker",
            "agent_version": "0.1.0",
            "protocol_version": "1.0.0",
        }
    }


def _profile_payload() -> dict[str, Any]:
    return {
        "os_name": "Android",
        "os_version": "12",
        "cpu_architecture": "arm64-v8a",
        "logical_cores": 8,
        "total_memory_bytes": 8 * 1024**3,
        "available_memory_bytes": 4 * 1024**3,
        "battery_percent": 90.0,
        "charging": True,
        "thermal_state": "none",
    }


def _heartbeat_payload(status: str = "available") -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "message_id": f"hb-{uuid4().hex}",
        "protocol_version": "1.0.0",
        "timestamp_utc": now,
        "type": "heartbeat",
        "payload": {"status": status, "sent_at": now},
    }


def _req(app, method: str, path: str, **kwargs) -> httpx.Response:
    async def run() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50000)),
            base_url="http://127.0.0.1",
        ) as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(run())


def _pair_and_claim(app, node_id: str) -> tuple[str, str]:
    req_resp = _req(app, "POST", "/api/v1/pair/request", json=_node_payload(node_id))
    assert req_resp.status_code == 201
    req_data = req_resp.json()
    confirm_resp = _req(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers=ADMIN_HEADERS,
        json={
            "request_id": req_data["request_id"],
            "node_id": node_id,
            "approve": True,
            "verification_code": req_data["verification_code"],
        },
    )
    assert confirm_resp.status_code == 200
    claim_resp = _req(
        app,
        "POST",
        "/api/v1/pair/claim",
        json={
            "request_id": req_data["request_id"],
            "node_id": node_id,
            "claim_token": req_data["claim_token"],
        },
    )
    assert claim_resp.status_code == 200
    return claim_resp.json()["access_token"], req_data["claim_token"]


def test_sanitize_event_payload_strips_all_secret_fields() -> None:
    raw = {
        "request_id": "req-1",
        "claim_token": "secret-claim",
        "access_token": "secret-access",
        "admin_token": "secret-admin",
        "Authorization": "Bearer xyz",
        "bearer": "abc",
        "password": "pw",
        "credential": "cred",
        "nested": {"token_hash": "hash", "safe": "ok"},
        "items": [{"api_key": "k", "label": "v"}],
    }
    cleaned = sanitize_event_payload(raw)
    assert cleaned == {
        "request_id": "req-1",
        "nested": {"safe": "ok"},
        "items": [{"label": "v"}],
    }


def test_event_hub_bounded_history_and_monotonic_sequence() -> None:
    hub = CoordinatorEventHub(max_history=5, max_subscribers=2, subscriber_queue_size=3)
    for idx in range(10):
        evt = hub.publish("worker.heartbeat.updated", node_id="node-a", payload={"idx": idx})
        assert evt.sequence == idx + 1
    recent = hub.recent_events(limit=50)
    assert len(recent) == 5
    assert [e.sequence for e in recent] == [6, 7, 8, 9, 10]
    assert [e.sequence for e in hub.recent_events(since_sequence=8)] == [9, 10]


def test_event_hub_slow_subscriber_triggers_resync_without_blocking() -> None:
    async def run() -> None:
        hub = CoordinatorEventHub(max_history=20, max_subscribers=2, subscriber_queue_size=2)
        loop = asyncio.get_running_loop()
        hub.attach_loop(loop)
        sub = hub.subscribe(loop)
        assert sub is not None
        for idx in range(8):
            hub.publish("worker.heartbeat.updated", node_id="slow-node", payload={"idx": idx})
        await asyncio.sleep(0)
        assert sub.overflowed is True
        frames = []
        while not sub.queue.empty():
            frames.append(sub.queue.get_nowait())
        assert any(frame["event"] == "resync.required" and frame["data"]["reason"] == "slow_consumer" for frame in frames)
        hub.unsubscribe(sub)
        assert hub.subscriber_count() == 0

    asyncio.run(run())


def test_event_hub_subscriber_limit_and_shutdown() -> None:
    async def run() -> None:
        hub = CoordinatorEventHub(max_history=10, max_subscribers=1, subscriber_queue_size=4)
        loop = asyncio.get_running_loop()
        hub.attach_loop(loop)
        first = hub.subscribe(loop)
        assert first is not None
        assert hub.subscribe(loop) is None
        hub.shutdown()
        assert hub.is_shutdown() is True
        assert hub.subscriber_count() == 0
        frame = await asyncio.wait_for(first.queue.get(), timeout=1.0)
        assert frame["event"] == "stream.closed"
        assert hub.subscribe(loop) is None

    asyncio.run(run())


def test_all_fifteen_event_types_validate_against_envelope() -> None:
    all_types: tuple[StateEventType, ...] = (
        "coordinator.started",
        "coordinator.stopped",
        "worker.transport.connected",
        "worker.transport.disconnected",
        "worker.pairing.requested",
        "worker.pairing.approved",
        "worker.pairing.rejected",
        "worker.authenticated",
        "worker.session.renewed",
        "worker.session.revoked",
        "worker.websocket.connected",
        "worker.websocket.disconnected",
        "worker.heartbeat.updated",
        "worker.removed",
        "worker.capabilities.updated",
    )
    now = datetime.now(timezone.utc)
    for seq, event_type in enumerate(all_types, start=1):
        env = StateEventEnvelope(
            event_type=event_type,
            instance_id="inst-1",
            node_id=None if event_type.startswith("coordinator.") else "node-1",
            sequence=seq,
            occurred_at=now,
            payload={},
        )
        assert env.event_type == event_type


def test_admin_event_endpoints_auth_loopback_and_query_token_forbidden(tmp_path: Path) -> None:
    app = create_app(tmp_path / "auth.sqlite3", admin_token=ADMIN_TOKEN)

    assert _req(app, "GET", "/api/v1/admin/snapshot").status_code == 401
    assert _req(app, "GET", "/api/v1/events/recent").status_code == 401
    assert _req(app, "GET", "/api/v1/events/stream").status_code == 401
    assert _req(app, "GET", f"/api/v1/events/stream?token={ADMIN_TOKEN}").status_code == 401
    assert _req(app, "GET", f"/api/v1/events/stream?access_token={ADMIN_TOKEN}", headers=ADMIN_HEADERS).status_code == 401

    async def non_loopback() -> tuple[int, int, int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
            base_url="http://192.168.1.50",
        ) as client:
            r1 = await client.get("/api/v1/admin/snapshot", headers=ADMIN_HEADERS)
            r2 = await client.get("/api/v1/events/recent", headers=ADMIN_HEADERS)
            r3 = await client.get("/api/v1/events/stream", headers=ADMIN_HEADERS)
            return r1.status_code, r2.status_code, r3.status_code

    assert asyncio.run(non_loopback()) == (403, 403, 403)


def test_full_lifecycle_emits_all_expected_events_without_secrets(tmp_path: Path) -> None:
    app = create_app(tmp_path / "lifecycle.sqlite3", admin_token=ADMIN_TOKEN)
    # Emit pairing rejected first
    rej_req = _req(app, "POST", "/api/v1/pair/request", json=_node_payload("node-rej"))
    assert rej_req.status_code == 201
    rej_claim = rej_req.json()["claim_token"]
    rej_conf = _req(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers=ADMIN_HEADERS,
        json={"request_id": rej_req.json()["request_id"], "node_id": "node-rej", "approve": False},
    )
    assert rej_conf.status_code == 200

    # Full happy path + WS + renew + revoke + unpair
    access_token, claim_token = _pair_and_claim(app, "node-live")
    prof_resp = _req(
        app,
        "PUT",
        "/api/v1/nodes/node-live/profile",
        headers={"Authorization": f"Bearer {access_token}"},
        json=_profile_payload(),
    )
    assert prof_resp.status_code == 200

    hb_resp = _req(
        app,
        "POST",
        "/api/v1/nodes/node-live/heartbeat",
        headers={"Authorization": f"Bearer {access_token}"},
        json=_heartbeat_payload("available"),
    )
    assert hb_resp.status_code == 200

    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as tc:
        with tc.websocket_connect(
            "/api/v1/ws/worker/node-live",
            headers={"Authorization": f"Bearer {access_token}", "Host": "127.0.0.1:8000"},
        ) as ws:
            ready = ws.receive_json()
            assert ready["type"] == "connection.ready"
            ws.send_json(_heartbeat_payload("busy"))
            ack = ws.receive_json()
            assert ack["type"] == "heartbeat.ack"

    renew_resp = _req(
        app,
        "POST",
        "/api/v1/sessions/renew",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert renew_resp.status_code == 200
    new_token = renew_resp.json()["access_token"]

    revoke_resp = _req(
        app,
        "POST",
        "/api/v1/nodes/node-live/sessions/revoke",
        headers=ADMIN_HEADERS,
    )
    assert revoke_resp.status_code == 200

    unpair_resp = _req(
        app,
        "DELETE",
        "/api/v1/nodes/node-live",
        headers=ADMIN_HEADERS,
    )
    assert unpair_resp.status_code == 200

    events_resp = _req(app, "GET", "/api/v1/events/recent?limit=100", headers=ADMIN_HEADERS)
    assert events_resp.status_code == 200
    raw_text = events_resp.text
    for secret in (ADMIN_TOKEN, rej_claim, claim_token, access_token, new_token):
        assert secret not in raw_text

    event_types = {item["event_type"] for item in events_resp.json()["events"]}
    expected = {
        "coordinator.started",
        "coordinator.stopped",
        "worker.pairing.requested",
        "worker.pairing.rejected",
        "worker.pairing.approved",
        "worker.authenticated",
        "worker.capabilities.updated",
        "worker.heartbeat.updated",
        "worker.websocket.connected",
        "worker.websocket.disconnected",
        "worker.session.renewed",
        "worker.session.revoked",
        "worker.removed",
    }
    assert expected.issubset(event_types), f"Missing events: {sorted(expected - event_types)}"


def test_websocket_push_is_isolated_per_worker_node(tmp_path: Path) -> None:
    app = create_app(tmp_path / "multi.sqlite3", admin_token=ADMIN_TOKEN)
    token_a, _ = _pair_and_claim(app, "worker-a")
    token_b, _ = _pair_and_claim(app, "worker-b")

    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as tc:
        with (
            tc.websocket_connect("/api/v1/ws/worker/worker-a", headers={"Authorization": f"Bearer {token_a}", "Host": "127.0.0.1:8000"}) as ws_a,
            tc.websocket_connect("/api/v1/ws/worker/worker-b", headers={"Authorization": f"Bearer {token_b}", "Host": "127.0.0.1:8000"}) as ws_b,
        ):
            assert ws_a.receive_json()["type"] == "connection.ready"
            assert ws_b.receive_json()["type"] == "connection.ready"

            # Update worker-a capabilities: only worker-a must receive state.event push.
            resp = tc.put(
                "/api/v1/nodes/worker-a/profile",
                headers={"Authorization": f"Bearer {token_a}"},
                json=_profile_payload(),
            )
            assert resp.status_code == 200
            pushed_a = ws_a.receive_json()
            assert pushed_a["type"] == "state.event"
            assert pushed_a["payload"]["event_type"] == "worker.capabilities.updated"
            assert pushed_a["payload"]["node_id"] == "worker-a"

            # Verify worker-b receives heartbeat ack next (NOT worker-a's event).
            ws_b.send_json(_heartbeat_payload("available"))
            msg_b = ws_b.receive_json()
            assert msg_b["type"] == "heartbeat.ack"


def test_revoking_and_removing_node_closes_socket_and_emits_events(tmp_path: Path) -> None:
    app = create_app(tmp_path / "revoke_push.sqlite3", admin_token=ADMIN_TOKEN)
    token, _ = _pair_and_claim(app, "worker-r")

    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as tc:
        with tc.websocket_connect("/api/v1/ws/worker/worker-r", headers={"Authorization": f"Bearer {token}", "Host": "127.0.0.1:8000"}) as ws:
            assert ws.receive_json()["type"] == "connection.ready"
            assert tc.post("/api/v1/nodes/worker-r/sessions/revoke", headers=ADMIN_HEADERS).status_code == 200
            close_msg = ws.receive()
            assert close_msg["type"] == "websocket.close"
            assert close_msg["code"] == 4001
            assert close_msg["reason"] == "session revoked"

    # Re-pair and test worker removal close + event
    token2, _ = _pair_and_claim(app, "worker-r")
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as tc:
        with tc.websocket_connect("/api/v1/ws/worker/worker-r", headers={"Authorization": f"Bearer {token2}", "Host": "127.0.0.1:8000"}) as ws:
            assert ws.receive_json()["type"] == "connection.ready"
            assert tc.delete("/api/v1/nodes/worker-r", headers=ADMIN_HEADERS).status_code == 200
            close_msg = ws.receive()
            assert close_msg["type"] == "websocket.close"
            assert close_msg["code"] == 4001
            assert close_msg["reason"] == "node unpaired"

    events = _req(app, "GET", "/api/v1/events/recent?limit=100", headers=ADMIN_HEADERS).json()["events"]
    types = {e["event_type"] for e in events if e.get("node_id") == "worker-r"}
    assert "worker.session.revoked" in types
    assert "worker.removed" in types


def test_coordinator_restart_changes_instance_id_and_preserves_snapshot(tmp_path: Path) -> None:
    db_path = tmp_path / "restart.sqlite3"
    app1 = create_app(db_path, admin_token=ADMIN_TOKEN)
    _pair_and_claim(app1, "persist-node")
    snap1 = _req(app1, "GET", "/api/v1/admin/snapshot", headers=ADMIN_HEADERS).json()

    app2 = create_app(db_path, admin_token=ADMIN_TOKEN)
    snap2 = _req(app2, "GET", "/api/v1/admin/snapshot", headers=ADMIN_HEADERS).json()

    assert snap1["instance_id"] != snap2["instance_id"]
    assert [n["node_id"] for n in snap2["nodes"]] == ["persist-node"]
    assert snap2["nodes"][0]["session_active"] is True


def test_usb_transport_manager_emits_connected_and_disconnected_events() -> None:
    transitions: list[tuple[bool, dict[str, object]]] = []
    calls = {"list_reverses": 0}

    def runner(command, **_kwargs):
        if command[1:] == ["devices", "-l"]:
            return AdbCommandResult("List of devices attached\nSER123 device product:p\n", "") if False else _Completed(
                0, "List of devices attached\nSER123 device product:p\n"
            )
        if "reverse" in command and "--list" in command:
            calls["list_reverses"] += 1
            return _Completed(0, "UsbFfs tcp:8000 tcp:8000\n")
        return _Completed(0, "")

    client = AdbClient(AdbConfig(executable="adb", reverse_port=8000), runner=runner)
    manager = UsbTransportManager(client, on_state_change=lambda fw, snap: transitions.append((fw, snap)))
    manager.reconcile()
    manager.reconcile()  # No duplicate event for unchanged state
    manager.mark_disconnected(reason="usb unplugged")
    manager.mark_disconnected(reason="still unplugged")  # No duplicate event

    assert [t[0] for t in transitions] == [True, False]
    assert transitions[0][1]["serial"] == "SER123"
    assert transitions[1][1]["state"] == "disconnected"


class _Completed:
    def __init__(self, returncode: int, stdout: str, stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_admin_snapshot_and_handshake_advertise_stage35_endpoints(tmp_path: Path) -> None:
    app = create_app(tmp_path / "hs.sqlite3", admin_token=ADMIN_TOKEN)
    hs = _req(app, "GET", "/api/v1/handshake")
    assert hs.status_code == 200
    endpoints = hs.json()["supported_endpoints"]
    assert "POST /api/v1/auth/challenge" in endpoints
    assert "GET /api/v1/admin/snapshot" not in endpoints
    assert "GET /api/v1/events/stream" not in endpoints
    assert "GET /api/v1/events/recent" not in endpoints


def test_admin_ui_html_js_security_and_realtime_sync_contract(tmp_path: Path) -> None:
    app = create_app(tmp_path / "ui.sqlite3", admin_token=ADMIN_TOKEN)
    resp = _req(app, "GET", "/admin")
    assert resp.status_code == 200
    html = resp.text

    # No browser storage, no innerHTML, no query-string token usage.
    assert "localStorage" not in html
    assert "sessionStorage" not in html
    assert "document.cookie" not in html
    assert "innerHTML" not in html
    assert "?token=" not in html
    assert "EventSource(" not in html

    # Realtime stream & snapshot recovery elements present.
    for marker in (
        "/api/v1/events/stream",
        "/api/v1/admin/snapshot",
        "stream-state",
        "transport-summary",
        "stream.ready",
        "resync.required",
        "coordinator.stopped",
        "scheduleReconnect",
        "lastInstanceId",
        "lastSequence",
        "Cancel",
        "Refresh",
    ):
        assert marker in html

    # Syntax-check inline JS with node when available.
    node_bin = shutil.which("node")
    if node_bin:
        match = re.search(r"<script nonce=\"[^\"]+\">(.*)</script>", html, re.S)
        assert match is not None
        js_file = tmp_path / "admin.js"
        js_file.write_text(match.group(1), encoding="utf-8")
        checked = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, check=False)
        assert checked.returncode == 0, checked.stderr


def test_reconnect_lifecycle_emits_auth_and_ws_events_without_repairing(tmp_path: Path) -> None:
    app = create_app(tmp_path / "reconnect.sqlite3", admin_token=ADMIN_TOKEN)
    access_token, _ = _pair_and_claim(app, "reconn-worker")

    # Simulate USB reconnect: worker re-verifies existing session over HTTP (no new pairing request!)
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as tc:
        me = tc.get("/api/v1/sessions/me", headers={"Authorization": f"Bearer {access_token}"})
        assert me.status_code == 200
        with tc.websocket_connect(
            "/api/v1/ws/worker/reconn-worker",
            headers={"Authorization": f"Bearer {access_token}", "Host": "127.0.0.1:8000"},
        ) as ws:
            assert ws.receive_json()["type"] == "connection.ready"
            ws.send_json(_heartbeat_payload("available"))
            assert ws.receive_json()["type"] == "heartbeat.ack"

            # While WS is connected, session/me must not emit redundant worker.authenticated.
            events_before = tc.get("/api/v1/events/recent?limit=100", headers=ADMIN_HEADERS).json()["events"]
            auth_count_before = sum(
                1 for e in events_before if e["event_type"] == "worker.authenticated" and e["node_id"] == "reconn-worker"
            )
            assert tc.get("/api/v1/sessions/me", headers={"Authorization": f"Bearer {access_token}"}).status_code == 200
            events_after = tc.get("/api/v1/events/recent?limit=100", headers=ADMIN_HEADERS).json()["events"]
            auth_count_after = sum(
                1 for e in events_after if e["event_type"] == "worker.authenticated" and e["node_id"] == "reconn-worker"
            )
            assert auth_count_after == auth_count_before

    all_events = _req(app, "GET", "/api/v1/events/recent?limit=100", headers=ADMIN_HEADERS).json()["events"]
    pair_requests = [e for e in all_events if e["event_type"] == "worker.pairing.requested" and e["node_id"] == "reconn-worker"]
    assert len(pair_requests) == 1
    types = [e["event_type"] for e in all_events if e["node_id"] == "reconn-worker"]
    assert "worker.authenticated" in types
    assert "worker.websocket.connected" in types
    assert "worker.heartbeat.updated" in types
    assert "worker.websocket.disconnected" in types
    assert access_token not in json.dumps(all_events)


def test_admin_ui_distinguishes_worker_states_and_guards_stale_snapshots(tmp_path: Path) -> None:
    app = create_app(tmp_path / "ui_states.sqlite3", admin_token=ADMIN_TOKEN)
    html = _req(app, "GET", "/admin").text
    for marker in (
        "snapshotInFlight",
        "snapshotPending",
        "applyImmediateNodeEvent",
        "resolveWorkerBadge",
        "ws connected",
        "connecting / reconnecting",
        "revoked / inactive",
        "awaiting claim",
        "snapshot.sequence < lastSequence",
        "new Map()",
    ):
        assert marker in html
