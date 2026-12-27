"""Milestone 1 coordinator hardening tests."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from services.coordinator.app import create_app
from services.coordinator.connections import ActiveConnection, ConnectionRegistry
from services.coordinator.config import CoordinatorConfig
from services.coordinator.db import Database, utc_now
from shared.protocol.models import CapabilityProfile, HeartbeatMessage, PairConfirmRequest


ADMIN = "test-coordinator-token"


@pytest.fixture
def app(tmp_path: Path):
    return create_app(tmp_path / "test.sqlite3", admin_token=ADMIN)


def loopback_client(app) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000))


def ws_headers(token: str | None = None) -> dict[str, str]:
    headers = {"Host": "127.0.0.1:8000"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def request(app, method: str, path: str, **kwargs) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(run())


def node_payload(node_id: str = "android-1", protocol_version: str = "1.0.0") -> dict:
    return {"node": {"node_id": node_id, "display_name": "Test Android", "role": "worker", "agent_version": "0.1.0", "protocol_version": protocol_version}}


def heartbeat_payload(status: str = "available", protocol_version: str = "1.0.0") -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return {"type": "heartbeat", "message_id": f"heartbeat-{uuid4().hex}", "protocol_version": protocol_version, "timestamp_utc": now, "payload": {"status": status, "sent_at": now}}


def profile_payload() -> dict:
    return {"os_name": "Android", "os_version": "12", "cpu_architecture": "arm64-v8a", "cpu_model": "test-cpu", "logical_cores": 8, "physical_cores": 8, "cpu_utilization_percent": 12.5, "total_memory_bytes": 8_000_000_000, "available_memory_bytes": 4_000_000_000, "storage_free_bytes": 20_000_000_000, "runtimes": ["worker-runtime"], "battery_percent": 90, "charging": True, "transports": ["wifi", "usb-adb"]}


def pair_request(app, node_id: str = "android-1", protocol_version: str = "1.0.0") -> dict:
    response = request(app, "POST", "/api/v1/pair/request", json=node_payload(node_id, protocol_version))
    assert response.status_code == 201, response.text
    return response.json()


def approve(app, pairing: dict, approve_value: bool = True) -> httpx.Response:
    body = {"request_id": pairing["request_id"], "node_id": pairing["node_id"], "approve": approve_value}
    if approve_value:
        body["verification_code"] = pairing["verification_code"]
    return request(app, "POST", "/api/v1/pair/confirm", headers={"X-Coordinator-Token": ADMIN}, json=body)


def pair(app, node_id: str = "android-1") -> tuple[str, str, dict]:
    pairing = pair_request(app, node_id)
    confirmed = approve(app, pairing)
    assert confirmed.status_code == 200, confirmed.text
    assert "access_token" not in confirmed.json()
    claimed = request(app, "POST", "/api/v1/pair/claim", json={"request_id": pairing["request_id"], "node_id": node_id, "claim_token": pairing["claim_token"]})
    assert claimed.status_code == 200, claimed.text
    return claimed.json()["access_token"], pairing["request_id"], pairing


def test_health_and_handshake(app):
    health = request(app, "GET", "/health")
    handshake = request(app, "GET", "/api/v1/handshake")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "protocol_version": "1.0.0"}
    assert handshake.status_code == 200
    assert "POST /api/v1/pair/claim" in handshake.json()["supported_endpoints"]


def test_protocol_validation_semver_datetime_and_list_elements():
    with pytest.raises(ValidationError):
        CapabilityProfile(os_name="Android", os_version="12", cpu_architecture="arm64", logical_cores=0, total_memory_bytes=10, available_memory_bytes=11)
    with pytest.raises(ValidationError):
        PairConfirmRequest(request_id="r", node_id="n", approve=True, unexpected="x")
    with pytest.raises(ValidationError):
        HeartbeatMessage(message_id="m", protocol_version="1.0", timestamp_utc="2026-12-17T00:00:00", payload={"status": "available", "sent_at": "2026-12-17T00:00:00+00:00"})


def test_protocol_major_mismatch_is_rejected(app):
    response = request(app, "POST", "/api/v1/pair/request", json=node_payload(protocol_version="2.0.0"))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "protocol_version_incompatible"


def test_worker_claim_success_and_admin_never_receives_session(app):
    token, _, pairing = pair(app)
    assert token
    assert pairing["claim_token"]
    with sqlite3.connect(app.state.database.path) as connection:
        row = connection.execute("SELECT token_hash, status FROM pairing_requests WHERE request_id = ?", (pairing["request_id"],)).fetchone()
    assert row[1] == "claimed"
    assert row[0] != pairing["claim_token"]


def test_wrong_claim_credential_and_replay_are_rejected(app):
    pairing = pair_request(app)
    assert approve(app, pairing).status_code == 200
    wrong = request(app, "POST", "/api/v1/pair/claim", json={"request_id": pairing["request_id"], "node_id": pairing["node_id"], "claim_token": "wrong-credential-that-is-long-enough"})
    assert wrong.status_code == 401
    claimed = request(app, "POST", "/api/v1/pair/claim", json={"request_id": pairing["request_id"], "node_id": pairing["node_id"], "claim_token": pairing["claim_token"]})
    replay = request(app, "POST", "/api/v1/pair/claim", json={"request_id": pairing["request_id"], "node_id": pairing["node_id"], "claim_token": pairing["claim_token"]})
    assert claimed.status_code == 200
    assert replay.status_code == 409


def test_wrong_claim_credential_does_not_disclose_approval_state(app):
    pairing = pair_request(app)
    response = request(app, "POST", "/api/v1/pair/claim", json={"request_id": pairing["request_id"], "node_id": pairing["node_id"], "claim_token": "wrong-credential-that-is-long-enough"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_pairing_credential"


def test_expired_claim_credential_is_rejected(app):
    pairing = pair_request(app)
    assert approve(app, pairing).status_code == 200
    with sqlite3.connect(app.state.database.path) as connection:
        connection.execute("UPDATE pairing_requests SET expires_at = ? WHERE request_id = ?", ((utc_now() - timedelta(seconds=1)).isoformat(), pairing["request_id"]))
    response = request(app, "POST", "/api/v1/pair/claim", json={"request_id": pairing["request_id"], "node_id": pairing["node_id"], "claim_token": pairing["claim_token"]})
    assert response.status_code == 410


def test_concurrent_claim_only_one_succeeds(app):
    pairing = pair_request(app)
    assert approve(app, pairing).status_code == 200
    body = {"request_id": pairing["request_id"], "node_id": pairing["node_id"], "claim_token": pairing["claim_token"]}
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _: request(app, "POST", "/api/v1/pair/claim", json=body), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    with sqlite3.connect(app.state.database.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM sessions WHERE node_id = ?", (pairing["node_id"],)).fetchone()[0] == 1


def test_pairing_terminal_states_and_invalid_credentials(app):
    rejected = pair_request(app, "rejected-node")
    assert approve(app, rejected, approve_value=False).status_code == 200
    wrong_rejected = request(app, "POST", "/api/v1/pair/claim", json={"request_id": rejected["request_id"], "node_id": rejected["node_id"], "claim_token": "wrong-credential-that-is-long-enough"})
    right_rejected = request(app, "POST", "/api/v1/pair/claim", json={"request_id": rejected["request_id"], "node_id": rejected["node_id"], "claim_token": rejected["claim_token"]})
    assert wrong_rejected.status_code == 401
    assert right_rejected.status_code == 409

    expired = pair_request(app, "expired-node")
    with sqlite3.connect(app.state.database.path) as connection:
        connection.execute("UPDATE pairing_requests SET expires_at = ? WHERE request_id = ?", ((utc_now() - timedelta(seconds=1)).isoformat(), expired["request_id"]))
    wrong_expired = request(app, "POST", "/api/v1/pair/claim", json={"request_id": expired["request_id"], "node_id": expired["node_id"], "claim_token": "wrong-credential-that-is-long-enough"})
    right_expired = request(app, "POST", "/api/v1/pair/claim", json={"request_id": expired["request_id"], "node_id": expired["node_id"], "claim_token": expired["claim_token"]})
    assert wrong_expired.status_code == 401
    assert right_expired.status_code == 410

    _, _, claimed = pair(app, "claimed-node")
    wrong_claimed = request(app, "POST", "/api/v1/pair/claim", json={"request_id": claimed["request_id"], "node_id": claimed["node_id"], "claim_token": "wrong-credential-that-is-long-enough"})
    right_claimed = request(app, "POST", "/api/v1/pair/claim", json={"request_id": claimed["request_id"], "node_id": claimed["node_id"], "claim_token": claimed["claim_token"]})
    assert wrong_claimed.status_code == 401
    assert right_claimed.status_code == 409


def test_pairing_status_transition_cannot_overwrite_terminal_states(tmp_path: Path):
    database = Database(tmp_path / "pairing-states.sqlite3")
    request_id = "request-1"
    database.create_pairing_request(request_id, "node-1", node_payload("node-1")["node"], "hash-1", utc_now(), utc_now() + timedelta(minutes=5))
    assert database.set_pairing_status(request_id, "rejected") is True
    assert database.set_pairing_status(request_id, "expired", utc_now()) is False
    assert database.get_pairing_request(request_id)["status"] == "rejected"


def test_claimed_pairing_cannot_be_expired_by_later_cleanup(tmp_path: Path):
    database = Database(tmp_path / "claimed-cleanup.sqlite3")
    request_id = "request-claimed"
    node = node_payload("node-claimed")["node"]
    now = utc_now()
    database.create_pairing_request(request_id, "node-claimed", node, "hash-claimed", now, now + timedelta(seconds=1))
    assert database.approve_pairing(request_id, node, now) is True
    assert database.claim_pairing(request_id, "node-claimed", "hash-claimed", now, "session-claimed", "session-hash", now + timedelta(hours=1)) is True
    assert database.set_pairing_status(request_id, "expired", now + timedelta(minutes=1)) is False
    assert database.cleanup_expired_pairings(now + timedelta(minutes=1)) == 0
    assert database.get_pairing_request(request_id)["status"] == "claimed"


def test_session_revocation_expiration_unpair_and_repair(app):
    token, _, _ = pair(app)
    headers = {"Authorization": f"Bearer {token}"}
    new_token, _, _ = pair(app, "android-1")
    assert request(app, "PUT", "/api/v1/nodes/android-1/profile", headers=headers, json=profile_payload()).status_code == 401
    revoked = request(app, "POST", "/api/v1/nodes/android-1/sessions/revoke", headers={"X-Coordinator-Token": ADMIN})
    assert revoked.status_code == 200
    with sqlite3.connect(app.state.database.path) as connection:
        connection.execute("UPDATE sessions SET expires_at = ? WHERE node_id = ? AND revoked_at IS NULL", ((utc_now() - timedelta(seconds=1)).isoformat(), "android-1"))
    assert request(app, "PUT", "/api/v1/nodes/android-1/profile", headers={"Authorization": f"Bearer {new_token}"}, json=profile_payload()).status_code == 401
    unpaired = request(app, "DELETE", "/api/v1/nodes/android-1", headers={"X-Coordinator-Token": ADMIN})
    assert unpaired.status_code == 200
    assert request(app, "PUT", "/api/v1/nodes/android-1/profile", headers=headers, json=profile_payload()).status_code == 401
    repaired_token, _, _ = pair(app, "android-1")
    assert repaired_token


def test_profile_heartbeat_persistence_and_authorization(app):
    token, _, _ = pair(app)
    headers = {"Authorization": f"Bearer {token}"}
    profile = request(app, "PUT", "/api/v1/nodes/android-1/profile", headers=headers, json=profile_payload())
    heartbeat = request(app, "POST", "/api/v1/nodes/android-1/heartbeat", headers=headers, json=heartbeat_payload("busy"))
    assert profile.status_code == 200
    assert heartbeat.status_code == 200
    assert heartbeat.json()["status"] == "busy"
    assert app.state.database.get_node("android-1")["last_seen_at"] is not None
    assert request(app, "GET", "/api/v1/nodes", headers={"X-Coordinator-Token": ADMIN}).json()["nodes"][0]["profile_updated_at"]
    assert request(app, "POST", "/api/v1/nodes/android-1/heartbeat", json=heartbeat_payload()).status_code == 401


def test_http_heartbeat_rejects_incompatible_protocol(app):
    token, _, _ = pair(app)
    response = request(app, "POST", "/api/v1/nodes/android-1/heartbeat", headers={"Authorization": f"Bearer {token}"}, json=heartbeat_payload(protocol_version="2.0.0"))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "protocol_version_incompatible"


def test_invalid_admin_and_cross_node_access(app):
    token_a, _, _ = pair(app, "android-a")
    pair(app, "android-b")
    assert request(app, "GET", "/api/v1/nodes").status_code == 401
    response = request(app, "POST", "/api/v1/nodes/android-b/heartbeat", headers={"Authorization": f"Bearer {token_a}"}, json=heartbeat_payload())
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "node_access_denied"


def test_duplicate_and_expired_pairing_cleanup(app):
    pairing = pair_request(app)
    duplicate = request(app, "POST", "/api/v1/pair/request", json=node_payload())
    assert duplicate.status_code == 409
    with sqlite3.connect(app.state.database.path) as connection:
        connection.execute("UPDATE pairing_requests SET expires_at = ? WHERE request_id = ?", ((utc_now() - timedelta(seconds=1)).isoformat(), pairing["request_id"]))
    replacement = pair_request(app)
    assert replacement["request_id"] != pairing["request_id"]


def test_database_wal_connection_cleanup_and_concurrent_operations(tmp_path: Path):
    path = tmp_path / "lifecycle.sqlite3"
    database = Database(path)
    with database.connection() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    database.create_pairing_request("a", "node-a", node_payload("node-a")["node"], "hash-a", utc_now(), utc_now() + timedelta(minutes=5))
    database.create_pairing_request("b", "node-b", node_payload("node-b")["node"], "hash-b", utc_now(), utc_now() + timedelta(minutes=5))
    assert path.exists()
    del database
    path.unlink()
    assert not path.exists()


def test_websocket_auth_typed_heartbeat_and_disconnect(app):
    token, _, _ = pair(app)
    with loopback_client(app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as websocket:
            ready = websocket.receive_json()
            assert ready["type"] == "connection.ready"
            websocket.send_json(heartbeat_payload("busy"))
            assert websocket.receive_json()["type"] == "heartbeat.ack"
            websocket.close()
        time.sleep(0.05)
        assert app.state.database.get_node("android-1")["status"] == "offline"


def test_websocket_rejects_missing_and_mismatched_auth(app):
    token, _, _ = pair(app)
    with loopback_client(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/v1/ws/worker/other-node", headers=ws_headers(token)):
                pass
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers()):
                pass


def test_rejected_pairing_and_pairing_limit(tmp_path: Path):
    config = CoordinatorConfig(database_path=tmp_path / "limited.sqlite3", admin_token=ADMIN, max_pending_pairings=1)
    limited_app = create_app(config=config)
    first = pair_request(limited_app, "android-a")
    rejected = approve(limited_app, first, approve_value=False)
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    second = pair_request(limited_app, "android-b")
    assert second["status"] == "pending"
    third = request(limited_app, "POST", "/api/v1/pair/request", json=node_payload("android-c"))
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "pairing_limit_reached"


def test_invalid_node_identifier_and_validation_error_are_consistent(app):
    invalid_node = request(app, "POST", "/api/v1/pair/request", json=node_payload("../outside"))
    assert invalid_node.status_code == 422
    assert invalid_node.json()["error"]["code"] == "validation_error"
    token, _, _ = pair(app)
    malformed_profile = request(app, "PUT", "/api/v1/nodes/android-1/profile", headers={"Authorization": f"Bearer {token}"}, json={})
    assert malformed_profile.status_code == 422
    assert malformed_profile.json()["error"]["code"] == "validation_error"


def test_unknown_unpair_does_not_modify_pairing_state(app):
    pairing = pair_request(app)
    before = app.state.database.get_pairing_request(pairing["request_id"])
    response = request(app, "DELETE", "/api/v1/nodes/not-registered", headers={"X-Coordinator-Token": ADMIN})
    after = app.state.database.get_pairing_request(pairing["request_id"])
    assert response.status_code == 404
    assert before["status"] == after["status"] == "pending"
    assert before["expires_at"] == after["expires_at"]


def test_authentication_cleanup_is_throttled_but_expiry_is_immediate(app):
    token, _, _ = pair(app)
    original_cleanup = app.state.database.revoke_expired_sessions
    cleanup = Mock(wraps=original_cleanup)
    app.state.database.revoke_expired_sessions = cleanup
    headers = {"Authorization": f"Bearer {token}"}
    assert request(app, "PUT", "/api/v1/nodes/android-1/profile", headers=headers, json=profile_payload()).status_code == 200
    assert request(app, "PUT", "/api/v1/nodes/android-1/profile", headers=headers, json=profile_payload()).status_code == 200
    assert cleanup.call_count == 1
    with sqlite3.connect(app.state.database.path) as connection:
        connection.execute("UPDATE sessions SET expires_at = ? WHERE node_id = ? AND revoked_at IS NULL", ((utc_now() - timedelta(seconds=1)).isoformat(), "android-1"))
    expired = request(app, "PUT", "/api/v1/nodes/android-1/profile", headers=headers, json=profile_payload())
    assert expired.status_code == 401


def test_websocket_typed_error_and_reconnect_race_does_not_mark_new_connection_offline(app):
    token, _, _ = pair(app)
    with loopback_client(app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as websocket:
            websocket.receive_json()
            websocket.send_text("not-json")
            assert websocket.receive_json()["type"] == "error"
            websocket.send_json(heartbeat_payload("busy"))
            assert websocket.receive_json()["type"] == "heartbeat.ack"
            assert app.state.database.get_node("android-1")["status"] == "busy"
    assert app.state.database.get_node("android-1")["status"] == "offline"
    assert app.state.connections.has_current("android-1") is False


@pytest.mark.parametrize("status", ["busy", "available", "paused"])
def test_websocket_disconnect_after_heartbeat_marks_node_offline_and_emits_event(app, status: str):
    token, _, _ = pair(app)
    with loopback_client(app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as websocket:
            ready = websocket.receive_json()
            connection_id = ready["payload"]["connection_id"]
            websocket.send_json(heartbeat_payload(status))
            assert websocket.receive_json()["type"] == "heartbeat.ack"
            assert app.state.database.get_node("android-1")["status"] == status
            assert app.state.connections.has_current("android-1") is True
    expected_after = "paused" if status == "paused" else "offline"
    assert app.state.database.get_node("android-1")["status"] == expected_after
    assert app.state.connections.has_current("android-1") is False
    events = [
        ev for ev in app.state.events.recent_events(limit=50)
        if ev.node_id == "android-1" and ev.event_type == "worker.websocket.disconnected"
    ]
    assert len(events) == 1
    assert events[0].payload["connection_id"] == connection_id
    assert events[0].payload["status"] == "offline"


def test_websocket_disconnect_cleanup_is_idempotent_and_reconnect_restores_online(app):
    token, _, _ = pair(app)
    with loopback_client(app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as ws1:
            ready1 = ws1.receive_json()
            conn1_id = ready1["payload"]["connection_id"]
            ws1.send_json(heartbeat_payload("busy"))
            assert ws1.receive_json()["type"] == "heartbeat.ack"
            assert app.state.database.get_node("android-1")["status"] == "busy"
        assert app.state.database.get_node("android-1")["status"] == "offline"
        # Duplicate cleanup for an already-removed connection must be a no-op.
        assert app.state.connections.remove_if_current(conn1_id, "android-1") is False
        assert app.state.database.get_node("android-1")["status"] == "offline"
        disconnect_events = [
            ev for ev in app.state.events.recent_events(limit=50)
            if ev.node_id == "android-1" and ev.event_type == "worker.websocket.disconnected"
        ]
        assert len(disconnect_events) == 1

        # Reconnect after disconnect restores online state and registry tracking.
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as ws2:
            ready2 = ws2.receive_json()
            assert ready2["payload"]["connection_id"] != conn1_id
            assert app.state.database.get_node("android-1")["status"] == "available"
            assert app.state.connections.has_current("android-1") is True
            ws2.send_json(heartbeat_payload("busy"))
            assert ws2.receive_json()["type"] == "heartbeat.ack"
            assert app.state.database.get_node("android-1")["status"] == "busy"
        assert app.state.database.get_node("android-1")["status"] == "offline"
        assert app.state.connections.has_current("android-1") is False


def test_websocket_disconnect_persists_offline_under_immediate_task_cancellation(app):
    """Repeated rapid context-manager exits (which trigger cancel immediately) never stay busy."""
    token, _, _ = pair(app)
    with loopback_client(app) as client:
        for _ in range(15):
            with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as ws:
                ws.receive_json()
                ws.send_text("not-json")
                assert ws.receive_json()["type"] == "error"
                ws.send_json(heartbeat_payload("busy"))
                assert ws.receive_json()["type"] == "heartbeat.ack"
            assert app.state.database.get_node("android-1")["status"] == "offline"
            assert app.state.connections.has_current("android-1") is False


def test_websocket_and_transport_disconnect_events_remain_distinct(tmp_path: Path):
    import subprocess
    from services.coordinator.adb import AdbClient, AdbConfig, UsbTransportManager

    class FakeAdbRunner:
        def __init__(self) -> None:
            self.connected = True

        def __call__(self, args, **kwargs):
            if args[1:3] == ["devices", "-l"]:
                out = "List of devices attached\nSER123\tdevice\n" if self.connected else "List of devices attached\n"
                return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")
            if args[-2:] == ["reverse", "--list"]:
                return subprocess.CompletedProcess(args, 0, stdout="UsbFfs tcp:8000 tcp:8000\n", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    runner = FakeAdbRunner()
    manager = UsbTransportManager(AdbClient(AdbConfig(executable="adb", reverse_port=8000), runner=runner))
    cfg = CoordinatorConfig(database_path=tmp_path / "events.sqlite3", admin_token=ADMIN)
    evt_app = create_app(config=cfg)
    manager.set_state_change_callback(
        lambda forwarded, snap: evt_app.state.events.publish(
            "worker.transport.connected" if forwarded else "worker.transport.disconnected",
            payload={"state": snap.get("state"), "forwarded": forwarded},
        )
    )
    manager.reconcile()
    runner.connected = False
    manager.mark_disconnected(reason="usb_unplugged")
    types = [ev.event_type for ev in evt_app.state.events.recent_events(limit=20)]
    assert "worker.transport.connected" in types
    assert "worker.transport.disconnected" in types


def test_application_websocket_reconnect_does_not_allow_old_disconnect_to_mark_new_offline(tmp_path: Path):
    config = CoordinatorConfig(database_path=tmp_path / "ws-race.sqlite3", admin_token=ADMIN, websocket_idle_timeout_seconds=5)
    reconnect_app = create_app(config=config)
    token, _, _ = pair(reconnect_app)
    with loopback_client(reconnect_app) as first_client, loopback_client(reconnect_app) as second_client:
        with first_client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as first:
            first.receive_json()
            with second_client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as second:
                second.receive_json()
                with pytest.raises(WebSocketDisconnect):
                    first.receive_json()
                second.send_json(heartbeat_payload("busy"))
                assert second.receive_json()["type"] == "heartbeat.ack"
                assert reconnect_app.state.database.get_node("android-1")["status"] == "busy"


def test_old_connection_timeout_cannot_mark_replacement_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def suppress_registry_close(*args, **kwargs):
        return None

    monkeypatch.setattr("services.coordinator.connections.close_websocket", suppress_registry_close)
    config = CoordinatorConfig(database_path=tmp_path / "ws-timeout-race.sqlite3", admin_token=ADMIN, websocket_idle_timeout_seconds=1, session_ttl_seconds=30)
    timeout_app = create_app(config=config)
    token, _, _ = pair(timeout_app)
    with loopback_client(timeout_app) as first_client, loopback_client(timeout_app) as second_client:
        with first_client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as first:
            first.receive_json()
            with second_client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as second:
                second.receive_json()
                time.sleep(0.7)
                second.send_json(heartbeat_payload("available"))
                assert second.receive_json()["type"] == "heartbeat.ack"
                time.sleep(0.6)
                second.send_json(heartbeat_payload("busy"))
                assert second.receive_json()["type"] == "heartbeat.ack"
                assert timeout_app.state.database.get_node("android-1")["status"] == "busy"


def test_session_expiry_close_is_distinct_from_idle_timeout(tmp_path: Path):
    config = CoordinatorConfig(database_path=tmp_path / "ws-expiry.sqlite3", admin_token=ADMIN, websocket_idle_timeout_seconds=5, session_ttl_seconds=1)
    expiry_app = create_app(config=config)
    token, _, _ = pair(expiry_app)
    with loopback_client(expiry_app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as websocket:
            websocket.receive_json()
            time.sleep(1.2)
            with pytest.raises(WebSocketDisconnect) as expired:
                websocket.receive_json()
            assert expired.value.code == 4401
            assert expired.value.reason == "session expired"

    idle_config = CoordinatorConfig(database_path=tmp_path / "ws-idle.sqlite3", admin_token=ADMIN, websocket_idle_timeout_seconds=1, session_ttl_seconds=30)
    idle_app = create_app(config=idle_config)
    idle_token, _, _ = pair(idle_app)
    with loopback_client(idle_app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(idle_token)) as websocket:
            websocket.receive_json()
            with pytest.raises(WebSocketDisconnect) as idle:
                websocket.receive_json()
            assert idle.value.code == 1000
            assert idle.value.reason == "idle timeout"


def test_websocket_protocol_mismatch_returns_4406(app):
    token, _, _ = pair(app)
    with loopback_client(app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as websocket:
            websocket.receive_json()
            websocket.send_json(heartbeat_payload(protocol_version="2.0.0"))
            with pytest.raises(WebSocketDisconnect) as mismatch:
                websocket.receive_json()
            assert mismatch.value.code == 4406
            assert mismatch.value.reason == "protocol version mismatch"


def test_revocation_during_websocket_establishment_is_rejected(app, monkeypatch: pytest.MonkeyPatch):
    token, _, _ = pair(app)
    original_register = app.state.connections.register

    async def revoke_before_revalidation(connection):
        await original_register(connection)
        app.state.database.revoke_sessions("android-1", utc_now())

    monkeypatch.setattr(app.state.connections, "register", revoke_before_revalidation)
    with loopback_client(app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as websocket:
            with pytest.raises(WebSocketDisconnect) as revoked:
                websocket.receive_json()
        assert revoked.value.code == 4401


def test_session_expiration_is_independent_from_revocation(app):
    token, _, _ = pair(app)
    with sqlite3.connect(app.state.database.path) as connection:
        connection.execute("UPDATE sessions SET expires_at = ? WHERE token_hash = (SELECT token_hash FROM sessions LIMIT 1)", ((utc_now() - timedelta(seconds=1)).isoformat(),))
    expired = request(app, "PUT", "/api/v1/nodes/android-1/profile", headers={"Authorization": f"Bearer {token}"}, json=profile_payload())
    assert expired.status_code == 401
    with sqlite3.connect(app.state.database.path) as connection:
        expires_at = connection.execute("SELECT expires_at FROM sessions LIMIT 1").fetchone()[0]
    assert datetime.fromisoformat(expires_at) <= utc_now()


def test_connection_registry_reconnect_race_is_stale_disconnect_safe():
    class RecordingSocket:
        def __init__(self):
            self.closed = []

        async def close(self, **kwargs):
            self.closed.append(kwargs)

    async def exercise():
        registry = ConnectionRegistry()
        first_socket = RecordingSocket()
        second_socket = RecordingSocket()
        first = ActiveConnection("first", "android-1", "session-1", first_socket)
        second = ActiveConnection("second", "android-1", "session-2", second_socket)
        await registry.register(first)
        await registry.register(second)
        assert first_socket.closed
        assert registry.remove_if_current(first.connection_id, first.node_id) is False
        assert registry.has_current("android-1") is True
        assert registry.remove_if_current(second.connection_id, second.node_id) is True

    asyncio.run(exercise())


def test_revocation_and_unpair_close_active_websocket(app):
    token, _, _ = pair(app)
    with loopback_client(app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as websocket:
            websocket.receive_json()
            revoked = client.post("/api/v1/nodes/android-1/sessions/revoke", headers={"X-Coordinator-Token": ADMIN})
            assert revoked.status_code == 200
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_json()

    token, _, _ = pair(app, "android-1")
    with loopback_client(app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers=ws_headers(token)) as websocket:
            websocket.receive_json()
            unpaired = client.delete("/api/v1/nodes/android-1", headers={"X-Coordinator-Token": ADMIN})
            assert unpaired.status_code == 200
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_json()
    assert app.state.database.get_node("android-1") is None


def test_startup_configuration_requires_admin_token_and_supports_host_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("POCKETCOMPUTE_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("POCKETCOMPUTE_ADMIN_TOKEN_FILE", raising=False)
    with pytest.raises(ValueError, match="POCKETCOMPUTE_ADMIN_TOKEN"):
        CoordinatorConfig.from_environment(tmp_path / "missing.sqlite3")
    with pytest.raises(ValueError, match="loopback"):
        CoordinatorConfig(database_path=tmp_path / "nonloopback.sqlite3", admin_token=ADMIN, host="192.168.1.4", port=8123)
    config = CoordinatorConfig(database_path=tmp_path / "configured.sqlite3", admin_token=ADMIN, host="127.0.0.1", port=8123, admin_port=8124)
    configured = create_app(config=config)
    assert configured.state.config.host == "127.0.0.1"
    assert configured.state.config.port == 8123
    assert configured.state.config.admin_port == 8124


def test_token_file_configuration_prefers_direct_token_and_rejects_invalid_network_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    token_file = tmp_path / "admin-token.txt"
    token_file.write_text("file-admin-token-1234", encoding="utf-8")
    monkeypatch.setenv("POCKETCOMPUTE_ADMIN_TOKEN", "direct-admin-token-1234")
    monkeypatch.setenv("POCKETCOMPUTE_ADMIN_TOKEN_FILE", str(tmp_path / "missing-token.txt"))
    configured = CoordinatorConfig.from_environment(tmp_path / "direct.sqlite3")
    assert configured.admin_token == "direct-admin-token-1234"
    monkeypatch.delenv("POCKETCOMPUTE_ADMIN_TOKEN")
    monkeypatch.setenv("POCKETCOMPUTE_ADMIN_TOKEN_FILE", str(token_file))
    configured = CoordinatorConfig.from_environment(tmp_path / "file.sqlite3")
    assert configured.admin_token == "file-admin-token-1234"
    monkeypatch.setenv("POCKETCOMPUTE_HOST", " ")
    with pytest.raises(ValueError, match="POCKETCOMPUTE_HOST"):
        CoordinatorConfig.from_environment(tmp_path / "host.sqlite3")
    monkeypatch.setenv("POCKETCOMPUTE_HOST", "127.0.0.1")
    monkeypatch.setenv("POCKETCOMPUTE_PORT", "not-a-port")
    with pytest.raises(ValueError, match="POCKETCOMPUTE_PORT"):
        CoordinatorConfig.from_environment(tmp_path / "port.sqlite3")
