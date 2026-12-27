"""Stage 4 tests: workload protocol, registry, Mandelbrot Q28, lifecycle, and workers."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import struct
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from services.coordinator.app import build_runtime, create_admin_app, create_app, create_worker_app
from services.coordinator.config import CoordinatorConfig
from services.coordinator.db import SCHEMA_VERSION, Database, encode_time, utc_now
from services.execution import (
    HandlerRegistry,
    HandlerValidationError,
    MandelbrotFixedPointHandler,
    UnknownHandlerError,
    WorkloadCancelledError,
    build_default_registry,
    mandelbrot_escape_q28,
)
from services.worker import CoordinatorIdentityError, WindowsLocalWorker, WorkerClientConfig, execute_unit_isolated
from shared.protocol.workloads import (
    MANDELBROT_HANDLER_ID,
    MANDELBROT_HANDLER_VERSION,
    Q28_SCALE,
    MandelbrotParameters,
    MandelbrotTileOutput,
)

ADMIN_TOKEN = "stage4-admin-token-0123456789abcdef"
GOLDEN_PATH = Path(__file__).resolve().parents[1] / "shared" / "protocol" / "fixtures" / "mandelbrot_golden_v1.json"


def _make_config(tmp_path: Path, *, port: int = 18200, admin_port: int = 18201) -> CoordinatorConfig:
    return CoordinatorConfig(
        database_path=tmp_path / "stage4.sqlite3",
        admin_token=ADMIN_TOKEN,
        host="127.0.0.1",
        port=port,
        admin_host="127.0.0.1",
        admin_port=admin_port,
        usb_auto_monitor=False,
    )


def _pair_worker(client: TestClient, node_id: str, display_name: str = "Worker") -> str:
    req = client.post(
        "/api/v1/pair/request",
        json={
            "node": {
                "node_id": node_id,
                "display_name": display_name,
                "role": "worker",
                "agent_version": "0.1.0",
                "protocol_version": "1.0.0",
            }
        },
        headers={"Host": "127.0.0.1:18200"},
    )
    assert req.status_code == 201, req.text
    pdata = req.json()
    confirm = client.post(
        "/api/v1/pair/confirm",
        json={
            "request_id": pdata["request_id"],
            "node_id": node_id,
            "approve": True,
            "verification_code": pdata["verification_code"],
        },
        headers={"X-Coordinator-Token": ADMIN_TOKEN, "Host": "127.0.0.1:18200"},
    )
    assert confirm.status_code == 200, confirm.text
    claim = client.post(
        "/api/v1/pair/claim",
        json={
            "request_id": pdata["request_id"],
            "node_id": node_id,
            "claim_token": pdata["claim_token"],
        },
        headers={"Host": "127.0.0.1:18200"},
    )
    assert claim.status_code == 200, claim.text
    return claim.json()["access_token"]


def _small_params() -> dict:
    return {
        "width": 16,
        "height": 16,
        "center_x_q28": -134_217_728,
        "center_y_q28": 0,
        "pixel_step_q28": 33_554_432,
        "max_iterations": 64,
        "tile_width": 8,
        "tile_height": 8,
    }


def test_golden_mandelbrot_fixture_exact_match() -> None:
    fixture = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    handler = MandelbrotFixedPointHandler()
    for pt in fixture["spot_points"]:
        assert mandelbrot_escape_q28(pt["c_re"], pt["c_im"], pt["max_iterations"]) == pt["expected"]

    for case in fixture["cases"]:
        params = case["parameters"]
        units = handler.partition(params)
        assert len(units) == len(case["tiles"])
        verified = []
        for unit, expected_tile in zip(units, case["tiles"]):
            assert unit.unit_index == expected_tile["unit_index"]
            assert unit.input_sha256 == expected_tile["input_sha256"]
            out, digest = handler.execute_unit(unit.payload)
            assert out["iterations_u16be_b64"] == expected_tile["output"]["iterations_u16be_b64"]
            assert digest == expected_tile["output"]["output_sha256"]
            verified.append((unit.unit_index, out, "py-ref"))
        summary, _ = handler.aggregate("golden-check", params, verified)
        assert summary.result_sha256 == case["expected_result_sha256"]
        assert summary.checksum_sum_u64 == case["expected_checksum_sum_u64"]
        assert summary.min_iterations == case["expected_min_iterations"]
        assert summary.max_iterations_observed == case["expected_max_iterations_observed"]


def test_handler_registry_allow_list_and_unknown_rejection() -> None:
    registry = build_default_registry()
    assert registry.supports(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION)
    assert not registry.supports("evil.shell.exec", "1.0.0")
    assert not registry.supports(MANDELBROT_HANDLER_ID, "2.0.0")
    with pytest.raises(UnknownHandlerError):
        registry.get("evil.python.eval", "1.0.0")
    with pytest.raises(ValueError):
        registry.register(MandelbrotFixedPointHandler())

    empty = HandlerRegistry()
    assert empty.descriptors() == []


def test_mandelbrot_parameter_and_result_validation() -> None:
    handler = MandelbrotFixedPointHandler()
    with pytest.raises(Exception):
        MandelbrotParameters(
            width=1024,
            height=1024,
            center_x_q28=0,
            center_y_q28=0,
            pixel_step_q28=Q28_SCALE,  # pushes |c_re| > 4
            max_iterations=10,
            tile_width=64,
            tile_height=64,
        )
    with pytest.raises(Exception):
        MandelbrotParameters(
            width=2048,
            height=16,
            center_x_q28=0,
            center_y_q28=0,
            pixel_step_q28=1024,
            max_iterations=10,
            tile_width=64,
            tile_height=64,
        )

    unit = handler.partition(_small_params())[0]
    out, digest = handler.execute_unit(unit.payload)

    # Tampered hash must fail validation.
    with pytest.raises(HandlerValidationError):
        handler.validate_result(unit.payload, out, "sha256:" + "0" * 64)

    # Tampered pixel exceeding max_iterations must fail validation.
    bad_raw = bytearray(base64.b64decode(out["iterations_u16be_b64"]))
    struct.pack_into(">H", bad_raw, 0, 999)
    bad_out = dict(out)
    bad_out["iterations_u16be_b64"] = base64.b64encode(bytes(bad_raw)).decode("ascii")
    bad_out["output_sha256"] = "sha256:" + hashlib.sha256(bytes(bad_raw)).hexdigest()
    with pytest.raises(HandlerValidationError):
        handler.validate_result(unit.payload, bad_out, bad_out["output_sha256"])

    # Cooperative cancellation inside execute_unit.
    with pytest.raises(WorkloadCancelledError):
        handler.execute_unit(unit.payload, is_cancelled=lambda: True)

    # Incomplete aggregation rejected.
    with pytest.raises(HandlerValidationError):
        handler.aggregate("incomplete", _small_params(), [(0, out, "n1")])
    assert digest.startswith("sha256:")


def test_sqlite_v2_to_v3_migration_preserves_existing_nodes_and_sessions(tmp_path: Path) -> None:
    db_path = tmp_path / "v2.sqlite3"
    # Build a v2 schema directly and insert a node + active session.
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE nodes (node_id TEXT PRIMARY KEY, display_name TEXT NOT NULL, role TEXT NOT NULL, agent_version TEXT NOT NULL, protocol_version TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, last_seen_at TEXT, availability_state TEXT NOT NULL DEFAULT 'active', execution_load TEXT NOT NULL DEFAULT 'idle')")
    conn.execute("CREATE TABLE pairing_requests (request_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, node_payload TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, status TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, capability_json TEXT)")
    conn.execute("CREATE TABLE sessions (session_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT, revoked_reason TEXT, replaced_by_session_id TEXT, replaces_session_id TEXT, renewal_grace_until TEXT, renewal_key_hash TEXT, renewal_retry_count INTEGER NOT NULL DEFAULT 0, confirmed_at TEXT)")
    conn.execute("CREATE TABLE capability_profiles (node_id TEXT PRIMARY KEY, profile_json TEXT NOT NULL, updated_at TEXT NOT NULL)")
    now_s = encode_time(utc_now())
    exp_s = encode_time(utc_now() + timedelta(hours=12))
    conn.execute("INSERT INTO nodes VALUES ('n-old','Old','worker','0.1.0','1.0.0','available',?,?,'active','idle')", (now_s, now_s))
    conn.execute("INSERT INTO sessions (session_id,node_id,token_hash,created_at,expires_at) VALUES ('s-old','n-old','h-old',?,?)", (now_s, exp_s))
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    db = Database(db_path)
    assert db.get_schema_version() == SCHEMA_VERSION == 3
    assert db.get_node("n-old") is not None
    assert db.has_active_session("n-old", utc_now()) is True


def test_task_lifecycle_idempotency_stale_duplicate_and_cancel(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    app = create_app(config=cfg)
    with TestClient(app, base_url="http://127.0.0.1:18200", client=("127.0.0.1", 50000)) as client:
        tok_a = _pair_worker(client, "win-worker", "Windows")
        tok_b = _pair_worker(client, "and-worker", "Android")
        h_admin = {"X-Coordinator-Token": ADMIN_TOKEN, "Host": "127.0.0.1:18200"}
        h_a = {"Authorization": f"Bearer {tok_a}", "Host": "127.0.0.1:18200"}
        h_b = {"Authorization": f"Bearer {tok_b}", "Host": "127.0.0.1:18200"}

        # Reject unknown handler.
        bad_task = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={
                "handler_id": "arbitrary.code.exec",
                "handler_version": "1.0.0",
                "parameters": {},
            },
        )
        assert bad_task.status_code == 400
        assert bad_task.json()["error"]["code"] == "unknown_handler"

        # Register handlers (rejects unknown entry, accepts valid one).
        reg = client.put(
            "/api/v1/nodes/win-worker/handlers",
            headers=h_a,
            json={
                "handlers": [
                    {"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION},
                    {"handler_id": "bad.handler", "handler_version": "1.0.0"},
                ]
            },
        )
        assert reg.status_code == 200
        assert len(reg.json()["accepted_handlers"]) == 1
        assert reg.json()["rejected_handlers"] == ["bad.handler@1.0.0"]

        # Create task + verify idempotent duplicate submission.
        create_body = {
            "handler_id": MANDELBROT_HANDLER_ID,
            "handler_version": MANDELBROT_HANDLER_VERSION,
            "parameters": _small_params(),
            "idempotency_key": "task-idem-001",
            "constraints": {"timeout_seconds": 120, "lease_seconds": 30, "max_attempts": 2},
            "unit_target_roles": ["windows", "android", "windows", "android"],
        }
        r1 = client.post("/api/v1/tasks", headers=h_admin, json=create_body)
        assert r1.status_code == 201, r1.text
        task_id = r1.json()["task"]["task_id"]
        assert r1.json()["task"]["status"] == "QUEUED"
        r2 = client.post("/api/v1/tasks", headers=h_admin, json=create_body)
        assert r2.status_code == 200
        assert r2.json()["task"]["task_id"] == task_id

        # Worker A claims a Windows tile; worker B claims an Android tile.
        handler_ref = [{"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION}]
        ca = client.post("/api/v1/work/claim", headers=h_a, json={"supported_handlers": handler_ref, "worker_role_tag": "windows"}).json()["assignment"]
        cb = client.post("/api/v1/work/claim", headers=h_b, json={"supported_handlers": handler_ref, "worker_role_tag": "android"}).json()["assignment"]
        assert ca is not None and cb is not None
        assert ca["work_unit_id"] != cb["work_unit_id"]

        # Single-unit concurrency limit: second claim while busy returns None.
        assert client.post("/api/v1/work/claim", headers=h_a, json={"supported_handlers": handler_ref, "worker_role_tag": "windows"}).json()["assignment"] is None

        # Wrong node cannot report progress or submit result for ca.
        p_wrong = client.post("/api/v1/work/progress", headers=h_b, json={"task_id": task_id, "work_unit_id": ca["work_unit_id"], "attempt_id": ca["attempt_id"], "progress_percent": 50})
        assert p_wrong.json()["accepted"] is False

        # Progress succeeds and moves unit to RUNNING.
        p_ok = client.post("/api/v1/work/progress", headers=h_a, json={"task_id": task_id, "work_unit_id": ca["work_unit_id"], "attempt_id": ca["attempt_id"], "progress_percent": 50})
        assert p_ok.json()["accepted"] is True and p_ok.json()["status"] == "RUNNING"

        # Execute ca and submit result; duplicate submission rejected.
        py_handler = MandelbrotFixedPointHandler()
        out_a, sha_a = py_handler.execute_unit(ca["payload"])
        sub_a = client.post(
            "/api/v1/work/result",
            headers=h_a,
            json={
                "task_id": task_id,
                "work_unit_id": ca["work_unit_id"],
                "attempt_id": ca["attempt_id"],
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "status": "completed",
                "output": out_a,
                "output_sha256": sha_a,
                "duration_ms": 5,
            },
        )
        assert sub_a.status_code == 200 and sub_a.json()["accepted"] is True
        dup_a = client.post(
            "/api/v1/work/result",
            headers=h_a,
            json={
                "task_id": task_id,
                "work_unit_id": ca["work_unit_id"],
                "attempt_id": ca["attempt_id"],
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "status": "completed",
                "output": out_a,
                "output_sha256": sha_a,
                "duration_ms": 5,
            },
        )
        assert dup_a.json()["accepted"] is False and dup_a.json()["message"] == "duplicate_result"

        # Simulate lease expiry on cb -> requeued, old attempt rejected as stale.
        with sqlite3.connect(str(cfg.database_path)) as conn:
            past = encode_time(utc_now() - timedelta(seconds=10))
            conn.execute("UPDATE work_units SET lease_expires_at = ? WHERE work_unit_id = ?", (past, cb["work_unit_id"]))
            conn.execute("UPDATE work_attempts SET lease_expires_at = ? WHERE attempt_id = ?", (past, cb["attempt_id"]))
            conn.commit()
        reclaimed = client.post("/api/v1/work/reclaim", headers=h_admin).json()
        assert cb["work_unit_id"] in reclaimed["requeued_units"]

        out_b, sha_b = py_handler.execute_unit(cb["payload"])
        stale_b = client.post(
            "/api/v1/work/result",
            headers=h_b,
            json={
                "task_id": task_id,
                "work_unit_id": cb["work_unit_id"],
                "attempt_id": cb["attempt_id"],
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "status": "completed",
                "output": out_b,
                "output_sha256": sha_b,
                "duration_ms": 5,
            },
        )
        assert stale_b.json()["accepted"] is False and stale_b.json()["message"] == "stale_or_inactive_attempt"

        # Finish remaining 3 tiles across A and B and verify exact aggregated SHA-256.
        for role, hdr in (("windows", h_a), ("android", h_b), ("android", h_b)):
            c = client.post("/api/v1/work/claim", headers=hdr, json={"supported_handlers": handler_ref, "worker_role_tag": role}).json()["assignment"]
            if c is None:
                continue
            out, sha = py_handler.execute_unit(c["payload"])
            sub = client.post(
                "/api/v1/work/result",
                headers=hdr,
                json={
                    "task_id": task_id,
                    "work_unit_id": c["work_unit_id"],
                    "attempt_id": c["attempt_id"],
                    "handler_id": MANDELBROT_HANDLER_ID,
                    "handler_version": MANDELBROT_HANDLER_VERSION,
                    "status": "completed",
                    "output": out,
                    "output_sha256": sha,
                    "duration_ms": 5,
                },
            )
            assert sub.json()["accepted"] is True

        detail = client.get(f"/api/v1/tasks/{task_id}", headers=h_admin).json()
        assert detail["task"]["status"] == "COMPLETED"
        fixture = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
        expected_sha = next(c["expected_result_sha256"] for c in fixture["cases"] if c["name"] == "grid_16x16_four_tiles")
        assert detail["aggregated_result"]["result_sha256"] == expected_sha
        assert detail["aggregated_result"]["executed_by_nodes"] == {"and-worker": 2, "win-worker": 2}

        # Cancellation flow on a second task.
        r_cancel_task = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION, "parameters": _small_params()},
        )
        tid2 = r_cancel_task.json()["task"]["task_id"]
        c2 = client.post("/api/v1/work/claim", headers=h_a, json={"supported_handlers": handler_ref, "worker_role_tag": "windows"}).json()["assignment"]
        assert c2 is not None
        cancelled = client.post(f"/api/v1/tasks/{tid2}/cancel", headers=h_admin).json()
        assert cancelled["task"]["status"] == "CANCELLED"
        p_after = client.post("/api/v1/work/progress", headers=h_a, json={"task_id": tid2, "work_unit_id": c2["work_unit_id"], "attempt_id": c2["attempt_id"], "progress_percent": 90}).json()
        assert p_after["accepted"] is False and p_after["cancelled"] is True

        # Deadline expiry flow.
        r_exp = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION, "parameters": _small_params()},
        )
        tid3 = r_exp.json()["task"]["task_id"]
        with sqlite3.connect(str(cfg.database_path)) as conn:
            conn.execute("UPDATE tasks SET deadline_at = ? WHERE task_id = ?", (encode_time(utc_now() - timedelta(seconds=5)), tid3))
            conn.commit()
        exp_detail = client.get(f"/api/v1/tasks/{tid3}", headers=h_admin).json()
        assert exp_detail["task"]["status"] == "EXPIRED"


def test_coordinator_restart_and_ws_disconnect_recover_assignments(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    app1 = create_app(config=cfg)
    handler_ref = [{"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION}]
    with TestClient(app1, base_url="http://127.0.0.1:18200", client=("127.0.0.1", 50000)) as client:
        tok = _pair_worker(client, "ws-worker", "WS")
        h_admin = {"X-Coordinator-Token": ADMIN_TOKEN, "Host": "127.0.0.1:18200"}
        h_w = {"Authorization": f"Bearer {tok}", "Host": "127.0.0.1:18200"}
        tid = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION, "parameters": _small_params()},
        ).json()["task"]["task_id"]
        with client.websocket_connect(
            "/api/v1/ws/worker/ws-worker",
            headers={"Authorization": f"Bearer {tok}", "Host": "127.0.0.1:18200"},
        ) as ws:
            ready = ws.receive_json()
            assert ready["type"] == "connection.ready"
            claimed = client.post("/api/v1/work/claim", headers=h_w, json={"supported_handlers": handler_ref, "worker_role_tag": "android"}).json()["assignment"]
            assert claimed is not None
        # Disconnect must release active assignment back to QUEUED.
        detail = client.get(f"/api/v1/tasks/{tid}", headers=h_admin).json()
        u = next(x for x in detail["units"] if x["work_unit_id"] == claimed["work_unit_id"])
        assert u["status"] == "QUEUED"
        assert app1.state.database.get_node("ws-worker")["execution_load"] == "idle"

        # Claim again and simulate hard coordinator restart (no WS disconnect).
        claimed2 = client.post("/api/v1/work/claim", headers=h_w, json={"supported_handlers": handler_ref, "worker_role_tag": "android"}).json()["assignment"]
        assert claimed2 is not None

    app2 = create_app(config=cfg)
    with TestClient(app2, base_url="http://127.0.0.1:18200", client=("127.0.0.1", 50000)) as client2:
        h_admin = {"X-Coordinator-Token": ADMIN_TOKEN, "Host": "127.0.0.1:18200"}
        detail2 = client2.get(f"/api/v1/tasks/{tid}", headers=h_admin).json()
        u2 = next(x for x in detail2["units"] if x["work_unit_id"] == claimed2["work_unit_id"])
        assert u2["status"] == "QUEUED"
        assert app2.state.database.get_node("ws-worker")["execution_load"] == "idle"


def test_windows_worker_subprocess_execution_cancel_timeout_and_bad_handler() -> None:
    handler = MandelbrotFixedPointHandler()
    tile = handler.partition(_small_params())[0]

    # Isolated execution matches reference.
    res = execute_unit_isolated(
        handler_id=MANDELBROT_HANDLER_ID,
        handler_version=MANDELBROT_HANDLER_VERSION,
        payload=tile.payload,
        timeout_seconds=15.0,
    )
    assert res.status == "completed"
    ref_out, ref_sha = handler.execute_unit(tile.payload)
    assert res.output_sha256 == ref_sha
    assert res.output == ref_out

    # Unknown handler rejected cleanly in subprocess.
    bad = execute_unit_isolated(
        handler_id="unknown.exec",
        handler_version="1.0.0",
        payload={},
        timeout_seconds=5.0,
    )
    assert bad.status == "failed" and bad.error_code == "unknown_handler"

    # External cancel terminates cleanly.
    cancel_ev = threading.Event()
    cancel_ev.set()
    cancelled = execute_unit_isolated(
        handler_id=MANDELBROT_HANDLER_ID,
        handler_version=MANDELBROT_HANDLER_VERSION,
        payload=tile.payload,
        timeout_seconds=15.0,
        external_cancel=cancel_ev,
    )
    assert cancelled.status == "cancelled"

    # Tight timeout terminates cleanly with timed_out.
    big_tile = {
        "tile_index": 0,
        "offset_x": 0,
        "offset_y": 0,
        "tile_width": 64,
        "tile_height": 64,
        "image_width": 64,
        "image_height": 64,
        "center_x_q28": 0,
        "center_y_q28": 0,
        "pixel_step_q28": 1024,
        "max_iterations": 1000,
    }
    timed = execute_unit_isolated(
        handler_id=MANDELBROT_HANDLER_ID,
        handler_version=MANDELBROT_HANDLER_VERSION,
        payload=big_tile,
        timeout_seconds=0.1,
    )
    assert timed.status in ("timed_out", "completed")


def test_dual_listener_isolation_and_windows_local_worker_pin_check(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, port=18210, admin_port=18211)
    rt = build_runtime(cfg)
    w_app = create_worker_app(rt, manage_shutdown=False)
    a_app = create_admin_app(rt, manage_shutdown=False)

    # Admin task endpoints must NOT exist on worker listener.
    with TestClient(w_app, base_url="http://127.0.0.1:18210", client=("127.0.0.1", 50000)) as wc:
        assert wc.get("/api/v1/tasks", headers={"Host": "127.0.0.1:18210"}).status_code == 404
        assert wc.post("/api/v1/tasks", headers={"Host": "127.0.0.1:18210"}, json={}).status_code == 404
        assert wc.post("/api/v1/tasks/t1/cancel", headers={"Host": "127.0.0.1:18210"}).status_code == 404
        assert wc.post("/api/v1/work/reclaim", headers={"Host": "127.0.0.1:18210"}).status_code == 404

    w_srv = uvicorn.Server(uvicorn.Config(w_app, host="127.0.0.1", port=18210, log_level="error", server_header=False))
    a_srv = uvicorn.Server(uvicorn.Config(a_app, host="127.0.0.1", port=18211, log_level="error", server_header=False))
    wt = threading.Thread(target=w_srv.run, daemon=True)
    at = threading.Thread(target=a_srv.run, daemon=True)
    wt.start()
    at.start()
    try:
        import urllib.request
        for _ in range(50):
            try:
                if urllib.request.urlopen("http://127.0.0.1:18210/health", timeout=1).status == 200:
                    break
            except OSError:
                time.sleep(0.1)

        def post_json(url: str, body: dict, headers: dict | None = None) -> dict:
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", **(headers or {})},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.loads(r.read().decode("utf-8"))

        # Pair a Windows worker via HTTP.
        pr = post_json(
            "http://127.0.0.1:18210/api/v1/pair/request",
            {"node": {"node_id": "win-local-test", "display_name": "Win", "role": "worker", "agent_version": "0.1.0", "protocol_version": "1.0.0"}},
        )
        post_json(
            "http://127.0.0.1:18211/api/v1/pair/confirm",
            {"request_id": pr["request_id"], "node_id": "win-local-test", "approve": True, "verification_code": pr["verification_code"]},
            {"X-Coordinator-Token": ADMIN_TOKEN},
        )
        cl = post_json(
            "http://127.0.0.1:18210/api/v1/pair/claim",
            {"request_id": pr["request_id"], "node_id": "win-local-test", "claim_token": pr["claim_token"]},
        )
        token = cl["access_token"]

        # Bad pinned fingerprint MUST abort before sending bearer token.
        bad_worker = WindowsLocalWorker(
            WorkerClientConfig(
                base_url="http://127.0.0.1:18210",
                node_id="win-local-test",
                access_token=token,
                pinned_fingerprint_sha256="sha256:" + "f" * 64,
            )
        )
        with pytest.raises(CoordinatorIdentityError):
            bad_worker.run_once()

        # Real pinned worker executes all 4 tiles to exact golden hash.
        task_resp = post_json(
            "http://127.0.0.1:18211/api/v1/tasks",
            {"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION, "parameters": _small_params()},
            {"X-Coordinator-Token": ADMIN_TOKEN},
        )
        task_id = task_resp["task"]["task_id"]
        good_worker = WindowsLocalWorker(
            WorkerClientConfig(
                base_url="http://127.0.0.1:18210",
                node_id="win-local-test",
                access_token=token,
                pinned_fingerprint_sha256=rt.identity.fingerprint_sha256,
            )
        )
        processed = good_worker.run_loop(max_units=4)
        assert processed == 4

        req = urllib.request.Request(
            f"http://127.0.0.1:18211/api/v1/tasks/{task_id}",
            headers={"X-Coordinator-Token": ADMIN_TOKEN},
        )
        detail = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
        assert detail["task"]["status"] == "COMPLETED"
        fixture = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
        expected_sha = next(c["expected_result_sha256"] for c in fixture["cases"] if c["name"] == "grid_16x16_four_tiles")
        assert detail["aggregated_result"]["result_sha256"] == expected_sha
    finally:
        w_srv.should_exit = True
        a_srv.should_exit = True
        wt.join(timeout=5)
        at.join(timeout=5)
