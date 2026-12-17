"""Milestone 1 coordinator and protocol tests."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from services.coordinator.app import create_app
from shared.protocol.models import CapabilityProfile, PairConfirmRequest


@pytest.fixture
def app(tmp_path: Path):
    return create_app(tmp_path / "test.sqlite3", admin_token="test-coordinator-token")


def request(app, method: str, path: str, **kwargs) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(run())


def node_payload(node_id: str = "android-1") -> dict:
    return {
        "node": {
            "node_id": node_id,
            "display_name": "Test Android",
            "role": "worker",
            "agent_version": "0.1.0",
            "protocol_version": "1.0.0",
        }
    }


def pair(app, node_id: str = "android-1") -> tuple[str, str]:
    response = request(app, "POST", "/api/v1/pair/request", json=node_payload(node_id))
    assert response.status_code == 201
    pairing = response.json()
    confirmed = request(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers={"X-Coordinator-Token": "test-coordinator-token"},
        json={
            "request_id": pairing["request_id"],
            "node_id": node_id,
            "pairing_token": pairing["pairing_token"],
            "approve": True,
        },
    )
    assert confirmed.status_code == 200
    return confirmed.json()["access_token"], pairing["request_id"]


def profile_payload() -> dict:
    return {
        "os_name": "Android",
        "os_version": "12",
        "cpu_architecture": "arm64-v8a",
        "cpu_model": "test-cpu",
        "logical_cores": 8,
        "physical_cores": 8,
        "cpu_utilization_percent": 12.5,
        "total_memory_bytes": 8_000_000_000,
        "available_memory_bytes": 4_000_000_000,
        "storage_free_bytes": 20_000_000_000,
        "runtimes": ["python-worker-protocol"],
        "battery_percent": 90,
        "charging": True,
        "transports": ["wifi", "usb-adb"],
    }


def test_health_and_handshake(app):
    health = request(app, "GET", "/health")
    handshake = request(app, "GET", "/api/v1/handshake")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["protocol_version"] == "1.0.0"
    assert handshake.status_code == 200
    assert handshake.json()["role"] == "coordinator"
    assert "WS /api/v1/ws/worker/{node_id}" in handshake.json()["supported_endpoints"]


def test_protocol_validation_rejects_invalid_profile():
    with pytest.raises(ValidationError):
        CapabilityProfile(
            os_name="Android",
            os_version="12",
            cpu_architecture="arm64",
            logical_cores=0,
            total_memory_bytes=10,
            available_memory_bytes=11,
        )
    with pytest.raises(ValidationError):
        PairConfirmRequest(request_id="r", node_id="n", pairing_token="short", approve=True)


def test_successful_pairing_and_node_registration(app):
    access_token, _ = pair(app)
    nodes = request(app, "GET", "/api/v1/nodes", headers={"X-Coordinator-Token": "test-coordinator-token"})
    assert access_token
    assert nodes.status_code == 200
    assert nodes.json()["nodes"][0]["node_id"] == "android-1"


def test_rejected_pairing_does_not_register_node(app):
    requested = request(app, "POST", "/api/v1/pair/request", json=node_payload())
    pairing = requested.json()
    rejected = request(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers={"X-Coordinator-Token": "test-coordinator-token"},
        json={**{k: pairing[k] for k in ("request_id", "node_id", "pairing_token")}, "approve": False},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    nodes = request(app, "GET", "/api/v1/nodes", headers={"X-Coordinator-Token": "test-coordinator-token"})
    assert nodes.json()["nodes"] == []


def test_expired_pairing_is_rejected(app):
    requested = request(app, "POST", "/api/v1/pair/request", json=node_payload())
    pairing = requested.json()
    with sqlite3.connect(app.state.database.path) as connection:
        connection.execute(
            "UPDATE pairing_requests SET expires_at = ? WHERE request_id = ?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), pairing["request_id"]),
        )
    response = request(
        app,
        "POST",
        "/api/v1/pair/confirm",
        headers={"X-Coordinator-Token": "test-coordinator-token"},
        json={**{k: pairing[k] for k in ("request_id", "node_id", "pairing_token")}, "approve": True},
    )
    assert response.status_code == 410
    assert response.json()["error"]["code"] == "pairing_request_expired"


def test_invalid_authentication_is_rejected(app):
    pair(app)
    response = request(app, "PUT", "/api/v1/nodes/android-1/profile", json=profile_payload())
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_authentication"


def test_profile_and_heartbeat_persist(app):
    token, _ = pair(app)
    headers = {"Authorization": f"Bearer {token}"}
    profile = request(app, "PUT", "/api/v1/nodes/android-1/profile", headers=headers, json=profile_payload())
    heartbeat = request(
        app,
        "POST",
        "/api/v1/nodes/android-1/heartbeat",
        headers=headers,
        json={"status": "busy", "sent_at": datetime.now(timezone.utc).isoformat()},
    )
    assert profile.status_code == 200
    assert profile.json()["profile"]["cpu_architecture"] == "arm64-v8a"
    assert heartbeat.status_code == 200
    assert heartbeat.json()["status"] == "busy"
    persisted = app.state.database.get_profile("android-1")
    node = app.state.database.get_node("android-1")
    assert persisted is not None
    assert json.loads(persisted["profile_json"])["logical_cores"] == 8
    assert node["status"] == "busy"
    assert node["last_seen_at"] is not None


def test_node_token_cannot_operate_on_another_node(app):
    token_a, _ = pair(app, "android-a")
    pair(app, "android-b")
    response = request(
        app,
        "POST",
        "/api/v1/nodes/android-b/heartbeat",
        headers={"Authorization": f"Bearer {token_a}"},
        json={"status": "available", "sent_at": datetime.now(timezone.utc).isoformat()},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "node_access_denied"


def test_database_survives_new_repository_instance(app):
    pair(app)
    from services.coordinator.db import Database

    reopened = Database(app.state.database.path)
    node = reopened.get_node("android-1")
    request_row = reopened.get_pairing_request(
        request(app, "POST", "/api/v1/pair/request", json=node_payload("android-2")).json()["request_id"]
    )
    assert node is not None
    assert node["node_id"] == "android-1"
    assert request_row is not None
