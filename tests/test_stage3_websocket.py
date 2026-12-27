"""Stage 3 authenticated WebSocket security and lifecycle tests."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from services.coordinator.app import create_app
from services.coordinator.config import CoordinatorConfig
from services.coordinator.db import encode_time, utc_now


ADMIN = "test-stage3-coordinator-token"


def make_app(tmp_path: Path, **config_overrides):
    cfg = CoordinatorConfig(
        database_path=tmp_path / "stage3_ws.sqlite3",
        admin_token=ADMIN,
        **config_overrides,
    )
    return create_app(config=cfg)


def admin_headers() -> dict[str, str]:
    return {"X-Coordinator-Token": ADMIN}


def bearer_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Host": "127.0.0.1:8000"}


def ws_host_headers() -> dict[str, str]:
    return {"Host": "127.0.0.1:8000"}


def tc(app) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000))


def heartbeat_msg(
    status: str = "available",
    *,
    message_id: str | None = None,
    protocol_version: str = "1.0.0",
) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "type": "heartbeat",
        "message_id": message_id or f"hb-{uuid4().hex}",
        "protocol_version": protocol_version,
        "timestamp_utc": now,
        "payload": {"status": status, "sent_at": now},
    }


def pair_node(client: TestClient, node_id: str = "android-ws-1") -> tuple[dict, dict]:
    req_resp = client.post(
        "/api/v1/pair/request",
        json={
            "node": {
                "node_id": node_id,
                "display_name": f"Android {node_id}",
                "role": "worker",
                "agent_version": "0.3.0",
                "protocol_version": "1.0.0",
            }
        },
    )
    assert req_resp.status_code == 201, req_resp.text
    pairing = req_resp.json()
    confirm_resp = client.post(
        "/api/v1/pair/confirm",
        headers=admin_headers(),
        json={
            "request_id": pairing["request_id"],
            "node_id": node_id,
            "approve": True,
            "verification_code": pairing["verification_code"],
        },
    )
    assert confirm_resp.status_code == 200, confirm_resp.text
    claim_resp = client.post(
        "/api/v1/pair/claim",
        json={
            "request_id": pairing["request_id"],
            "node_id": node_id,
            "claim_token": pairing["claim_token"],
        },
    )
    assert claim_resp.status_code == 200, claim_resp.text
    return pairing, claim_resp.json()


def test_valid_authenticated_ws_ready_and_connected_flag(tmp_path: Path):
    app = make_app(tmp_path, websocket_heartbeat_interval_seconds=15, websocket_idle_timeout_seconds=90)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-ready-1")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-ready-1", headers=bearer_headers(token)) as ws:
            ready = ws.receive_json()
            assert ready["type"] == "connection.ready"
            payload = ready["payload"]
            assert payload["node_id"] == "ws-ready-1"
            assert payload["connection_id"]
            assert payload["heartbeat_interval_seconds"] == "15"
            assert payload["idle_timeout_seconds"] == "90"

            node_row = app.state.database.get_node("ws-ready-1")
            assert node_row is not None and node_row["status"] == "available"

            nodes_resp = client.get("/api/v1/nodes", headers=admin_headers())
            assert nodes_resp.status_code == 200
            nodes = nodes_resp.json()["nodes"]
            assert len(nodes) == 1
            assert nodes[0]["connected"] is True
            assert nodes[0]["session_active"] is True


def test_ws_heartbeat_roundtrip_updates_status_and_last_seen(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-hb-1")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-hb-1", headers=bearer_headers(token)) as ws:
            ws.receive_json()
            before_row = app.state.database.get_node("ws-hb-1")
            assert before_row is not None

            hb = heartbeat_msg("busy", message_id="hb-unique-123")
            ws.send_json(hb)
            ack = ws.receive_json()
            assert ack["type"] == "heartbeat.ack"
            assert ack["payload"]["ack_message_id"] == "hb-unique-123"
            assert ack["payload"]["status"] == "busy"

            after_row = app.state.database.get_node("ws-hb-1")
            assert after_row is not None
            assert after_row["status"] == "busy"
            assert after_row["last_seen_at"] is not None


def test_ws_missing_and_wrong_bearer_token_rejected(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        pair_node(client, "ws-noauth-1")

        with pytest.raises(WebSocketDisconnect) as exc_missing:
            with client.websocket_connect("/api/v1/ws/worker/ws-noauth-1", headers=ws_host_headers()):
                pass
        assert exc_missing.value.code == 4401
        assert exc_missing.value.reason == "invalid_authentication"

        with pytest.raises(WebSocketDisconnect) as exc_wrong:
            with client.websocket_connect(
                "/api/v1/ws/worker/ws-noauth-1",
                headers=bearer_headers("not-a-real-bearer-token"),
            ):
                pass
        assert exc_wrong.value.code == 4401
        assert exc_wrong.value.reason == "invalid_authentication"


@pytest.mark.parametrize("param_name", ["token", "access_token", "authorization", "auth", "bearer"])
def test_ws_query_param_token_forbidden(tmp_path: Path, param_name: str):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, f"ws-qp-{param_name}")
        token = claim_data["access_token"]

        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(
                f"/api/v1/ws/worker/ws-qp-{param_name}?{param_name}={token}",
                headers=bearer_headers(token),
            ):
                pass
        assert exc.value.code == 4401
        assert exc.value.reason == "token_in_query_forbidden"


def test_ws_cross_node_bearer_token_denied(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_a = pair_node(client, "ws-node-a")
        pair_node(client, "ws-node-b")

        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(
                "/api/v1/ws/worker/ws-node-b",
                headers=bearer_headers(claim_a["access_token"]),
            ):
                pass
        assert exc.value.code == 4401
        assert exc.value.reason == "node_access_denied"


def test_ws_expired_session_at_connect_rejected(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-exp-connect")
        token = claim_data["access_token"]
        past = encode_time(utc_now() - timedelta(seconds=10))
        with sqlite3.connect(app.state.database.path) as conn:
            conn.execute(
                "UPDATE sessions SET expires_at = ? WHERE session_id = ?",
                (past, claim_data["session"]["session_id"]),
            )

        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/api/v1/ws/worker/ws-exp-connect", headers=bearer_headers(token)):
                pass
        assert exc.value.code == 4401
        assert exc.value.reason == "session_expired"


def test_ws_revoked_session_at_connect_rejected(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-rev-connect")
        token = claim_data["access_token"]
        resp = client.post("/api/v1/nodes/ws-rev-connect/sessions/revoke", headers=admin_headers())
        assert resp.status_code == 200

        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/api/v1/ws/worker/ws-rev-connect", headers=bearer_headers(token)):
                pass
        assert exc.value.code == 4401
        assert exc.value.reason == "session_revoked"


def test_ws_unpaired_deleted_node_token_rejected(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-unpaired-1")
        token = claim_data["access_token"]
        del_resp = client.delete("/api/v1/nodes/ws-unpaired-1", headers=admin_headers())
        assert del_resp.status_code == 200

        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/api/v1/ws/worker/ws-unpaired-1", headers=bearer_headers(token)):
                pass
        assert exc.value.code == 4401
        assert exc.value.reason in {"invalid_authentication", "access_revoked"}


def test_ws_mid_connection_revocation_closes_socket(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-mid-revoke")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-mid-revoke", headers=bearer_headers(token)) as ws:
            ws.receive_json()
            revoke_resp = client.post("/api/v1/nodes/ws-mid-revoke/sessions/revoke", headers=admin_headers())
            assert revoke_resp.status_code == 200

            with pytest.raises(WebSocketDisconnect) as exc:
                ws.send_json(heartbeat_msg("available"))
                ws.receive_json()
            assert exc.value.code in {4401, 4001}


def test_ws_mid_connection_expiry_closes_with_session_expired(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-mid-exp")
        token = claim_data["access_token"]
        session_id = claim_data["session"]["session_id"]

        with client.websocket_connect("/api/v1/ws/worker/ws-mid-exp", headers=bearer_headers(token)) as ws:
            ws.receive_json()
            past = encode_time(utc_now() - timedelta(seconds=5))
            with sqlite3.connect(app.state.database.path) as conn:
                conn.execute("UPDATE sessions SET expires_at = ? WHERE session_id = ?", (past, session_id))

            ws.send_json(heartbeat_msg("available"))
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 4401
            assert exc.value.reason == "session_expired"


def test_ws_malformed_json_returns_typed_error_without_echoing_payload(tmp_path: Path):
    app = make_app(tmp_path)
    secret_marker = "do-not-echo-this-secret-string"
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-bad-json")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-bad-json", headers=bearer_headers(token)) as ws:
            ws.receive_json()
            ws.send_text(f"{{not-valid-json-{secret_marker}")
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["payload"]["code"] == "invalid_message"
            assert secret_marker not in str(err)

            # Socket remains usable after invalid message.
            hb = heartbeat_msg("available")
            ws.send_json(hb)
            ack = ws.receive_json()
            assert ack["type"] == "heartbeat.ack"


def test_ws_schema_invalid_envelope_returns_typed_error(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-bad-schema")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-bad-schema", headers=bearer_headers(token)) as ws:
            ws.receive_json()
            ws.send_json({"type": "heartbeat", "unexpected": "field"})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["payload"]["code"] == "invalid_message"


def test_ws_protocol_version_major_mismatch_closes_4406(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-proto-mismatch")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-proto-mismatch", headers=bearer_headers(token)) as ws:
            ws.receive_json()
            ws.send_json(heartbeat_msg("available", protocol_version="2.0.0"))
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 4406
            assert exc.value.reason == "protocol version mismatch"


def test_ws_duplicate_message_id_rejected_without_updating_heartbeat(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-dup-msg")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-dup-msg", headers=bearer_headers(token)) as ws:
            ws.receive_json()
            first = heartbeat_msg("busy", message_id="dup-id-1")
            ws.send_json(first)
            ack = ws.receive_json()
            assert ack["type"] == "heartbeat.ack"
            assert ack["payload"]["status"] == "busy"
            first_seen = app.state.database.get_node("ws-dup-msg")["last_seen_at"]

            # Replay same message_id with a different status.
            replay = heartbeat_msg("paused", message_id="dup-id-1")
            ws.send_json(replay)
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["payload"]["code"] == "duplicate_message"

            node_row = app.state.database.get_node("ws-dup-msg")
            assert node_row["status"] == "busy"
            assert node_row["last_seen_at"] == first_seen


def test_ws_oversized_payload_rejected_with_1009(tmp_path: Path):
    app = make_app(tmp_path, websocket_max_message_bytes=64 * 1024)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-oversized")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-oversized", headers=bearer_headers(token)) as ws:
            ws.receive_json()
            ws.send_text("x" * (64 * 1024 + 1))
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["payload"]["code"] == "message_too_large"
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 1009
            assert exc.value.reason == "message_too_large"


def test_ws_rate_limit_exceeded_closes_1008(tmp_path: Path):
    app = make_app(tmp_path, websocket_message_rate_limit=2, websocket_rate_window_seconds=60.0)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-ratelimit")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-ratelimit", headers=bearer_headers(token)) as ws:
            ws.receive_json()
            for _ in range(2):
                ws.send_json(heartbeat_msg("available"))
                assert ws.receive_json()["type"] == "heartbeat.ack"

            ws.send_json(heartbeat_msg("available"))
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["payload"]["code"] == "rate_limit_exceeded"
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 1008
            assert exc.value.reason == "rate_limit_exceeded"


def test_ws_idle_timeout_closes_1000_and_marks_offline(tmp_path: Path):
    app = make_app(tmp_path, websocket_idle_timeout_seconds=1)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-idle")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-idle", headers=bearer_headers(token)) as ws:
            ws.receive_json()
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 1000
            assert exc.value.reason == "idle timeout"

        node_row = app.state.database.get_node("ws-idle")
        assert node_row is not None and node_row["status"] == "offline"


def test_ws_superseded_connection_closes_4001_and_keeps_new_online(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-supersede")
        token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-supersede", headers=bearer_headers(token)) as old_ws:
            old_ws.receive_json()
            with client.websocket_connect("/api/v1/ws/worker/ws-supersede", headers=bearer_headers(token)) as new_ws:
                new_ws.receive_json()
                with pytest.raises(WebSocketDisconnect) as exc:
                    old_ws.receive_json()
                assert exc.value.code == 4001
                assert exc.value.reason == "superseded"

                # New connection remains active and connected.
                new_ws.send_json(heartbeat_msg("available"))
                assert new_ws.receive_json()["type"] == "heartbeat.ack"
                nodes = client.get("/api/v1/nodes", headers=admin_headers()).json()["nodes"]
                assert nodes[0]["connected"] is True
                assert nodes[0]["status"] == "available"


def test_ws_session_renewal_closes_old_socket_and_accepts_new_token(tmp_path: Path):
    app = make_app(tmp_path)
    with tc(app) as client:
        _, claim_data = pair_node(client, "ws-renew")
        old_token = claim_data["access_token"]

        with client.websocket_connect("/api/v1/ws/worker/ws-renew", headers=bearer_headers(old_token)) as old_ws:
            old_ws.receive_json()
            renew_resp = client.post("/api/v1/sessions/renew", headers=bearer_headers(old_token))
            assert renew_resp.status_code == 200, renew_resp.text
            new_token = renew_resp.json()["access_token"]
            assert new_token != old_token

            with pytest.raises(WebSocketDisconnect) as exc:
                old_ws.receive_json()
            assert exc.value.code in {4001, 4401}

        # Old token rejected, new token connects cleanly.
        with pytest.raises(WebSocketDisconnect) as exc_old:
            with client.websocket_connect("/api/v1/ws/worker/ws-renew", headers=bearer_headers(old_token)):
                pass
        assert exc_old.value.code == 4401
        assert exc_old.value.reason == "session_revoked"

        with client.websocket_connect("/api/v1/ws/worker/ws-renew", headers=bearer_headers(new_token)) as new_ws:
            ready = new_ws.receive_json()
            assert ready["type"] == "connection.ready"
            new_ws.send_json(heartbeat_msg("available"))
            assert new_ws.receive_json()["type"] == "heartbeat.ack"


def test_ws_and_auth_secrets_absent_from_logs(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO)
    app = make_app(tmp_path)
    with tc(app) as client:
        pairing, claim_data = pair_node(client, "ws-logs-1")
        claim_token = pairing["claim_token"]
        access_token = claim_data["access_token"]

        # Trigger query-param token rejection, invalid auth, valid connect, renewal, and revocation.
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"/api/v1/ws/worker/ws-logs-1?token={access_token}", headers=ws_host_headers()):
                pass
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/api/v1/ws/worker/ws-logs-1",
                headers=bearer_headers("invalid-secret-probe-token"),
            ):
                pass
        with client.websocket_connect("/api/v1/ws/worker/ws-logs-1", headers=bearer_headers(access_token)) as ws:
            ws.receive_json()
            ws.send_json(heartbeat_msg("available"))
            ws.receive_json()
            renew_resp = client.post("/api/v1/sessions/renew", headers=bearer_headers(access_token))
            assert renew_resp.status_code == 200
            new_token = renew_resp.json()["access_token"]
        client.post("/api/v1/nodes/ws-logs-1/sessions/revoke", headers=admin_headers())

        log_text = caplog.text
        assert ADMIN not in log_text
        assert claim_token not in log_text
        assert access_token not in log_text
        assert new_token not in log_text
        assert "invalid-secret-probe-token" not in log_text
        assert "WS incoming connection node_id=ws-logs-1" in log_text
        assert "WS auth rejected node_id=ws-logs-1" in log_text
        assert "WS connected node_id=ws-logs-1" in log_text
        assert "WS heartbeat received node_id=ws-logs-1" in log_text
        assert "WS closed node_id=ws-logs-1" in log_text
        assert "Worker session renewed node_id=ws-logs-1" in log_text
        assert "Worker sessions revoked node_id=ws-logs-1" in log_text


def test_ws_coordinator_restart_preserves_session_and_changes_instance_id(tmp_path: Path):
    app1 = make_app(tmp_path)
    with tc(app1) as client1:
        _, claim_data = pair_node(client1, "ws-restart-1")
        token = claim_data["access_token"]
        with client1.websocket_connect("/api/v1/ws/worker/ws-restart-1", headers=bearer_headers(token)) as ws1:
            ready1 = ws1.receive_json()
            assert ready1["type"] == "connection.ready"
            instance1 = ready1["payload"]["coordinator_instance_id"]
            assert instance1
            ws1.send_json(heartbeat_msg("available"))
            assert ws1.receive_json()["type"] == "heartbeat.ack"

    # Simulate coordinator restart with a fresh app instance sharing the same SQLite DB.
    app2 = make_app(tmp_path)
    with TestClient(app2, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client2:
        with client2.websocket_connect("/api/v1/ws/worker/ws-restart-1", headers=bearer_headers(token)) as ws2:
            ready2 = ws2.receive_json()
            assert ready2["type"] == "connection.ready"
            instance2 = ready2["payload"]["coordinator_instance_id"]
            assert instance2
            assert instance2 != instance1
            ws2.send_json(heartbeat_msg("available"))
            ack2 = ws2.receive_json()
            assert ack2["type"] == "heartbeat.ack"
            snap = client2.get("/api/v1/admin/snapshot", headers=admin_headers())
            assert snap.status_code == 200
            nodes = snap.json()["nodes"]
            assert len(nodes) == 1
            assert nodes[0]["connected"] is True
            assert nodes[0]["session_active"] is True
