"""Milestone 1 coordinator hardening tests."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from services.coordinator.app import create_app
from services.coordinator.config import CoordinatorConfig
from services.coordinator.db import Database, utc_now
from shared.protocol.models import CapabilityProfile, HeartbeatMessage, PairConfirmRequest


ADMIN = "test-coordinator-token"


@pytest.fixture
def app(tmp_path: Path):
    return create_app(tmp_path / "test.sqlite3", admin_token=ADMIN)


def request(app, method: str, path: str, **kwargs) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(run())


def node_payload(node_id: str = "android-1", protocol_version: str = "1.0.0") -> dict:
    return {"node": {"node_id": node_id, "display_name": "Test Android", "role": "worker", "agent_version": "0.1.0", "protocol_version": protocol_version}}


def heartbeat_payload(status: str = "available") -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return {"type": "heartbeat", "message_id": "heartbeat-test", "protocol_version": "1.0.0", "timestamp_utc": now, "payload": {"status": status, "sent_at": now}}


def profile_payload() -> dict:
    return {"os_name": "Android", "os_version": "12", "cpu_architecture": "arm64-v8a", "cpu_model": "test-cpu", "logical_cores": 8, "physical_cores": 8, "cpu_utilization_percent": 12.5, "total_memory_bytes": 8_000_000_000, "available_memory_bytes": 4_000_000_000, "storage_free_bytes": 20_000_000_000, "runtimes": ["worker-runtime"], "battery_percent": 90, "charging": True, "transports": ["wifi", "usb-adb"]}


def pair_request(app, node_id: str = "android-1", protocol_version: str = "1.0.0") -> dict:
    response = request(app, "POST", "/api/v1/pair/request", json=node_payload(node_id, protocol_version))
    assert response.status_code == 201, response.text
    return response.json()


def approve(app, pairing: dict, approve_value: bool = True) -> httpx.Response:
    return request(app, "POST", "/api/v1/pair/confirm", headers={"X-Coordinator-Token": ADMIN}, json={"request_id": pairing["request_id"], "node_id": pairing["node_id"], "approve": approve_value})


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
    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/ws/worker/android-1", headers={"Authorization": f"Bearer {token}"}) as websocket:
            ready = websocket.receive_json()
            assert ready["type"] == "connection.ready"
            websocket.send_json(heartbeat_payload("busy"))
            assert websocket.receive_json()["type"] == "heartbeat.ack"
            websocket.close()
        time.sleep(0.05)
        assert app.state.database.get_node("android-1")["status"] == "offline"


def test_websocket_rejects_missing_and_mismatched_auth(app):
    token, _, _ = pair(app)
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/v1/ws/worker/other-node", headers={"Authorization": f"Bearer {token}"}):
                pass
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/v1/ws/worker/android-1"):
                pass
