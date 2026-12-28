"""Stage 4.1 comprehensive reliability, concurrency, recovery, and security tests."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import multiprocessing
import sqlite3
import struct
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import ValidationError

from services.coordinator.app import build_runtime, create_admin_app, create_app, create_worker_app
from services.coordinator.config import CoordinatorConfig
from services.coordinator.db import Database, encode_time, utc_now
from services.coordinator.identity import CoordinatorIdentity
from services.execution import (
    HandlerValidationError,
    MandelbrotFixedPointHandler,
    UnknownHandlerError,
    WorkloadCancelledError,
    build_default_registry,
)
from services.worker import CoordinatorIdentityError, WindowsLocalWorker, WorkerClientConfig, execute_unit_isolated
from shared.protocol.workloads import (
    ALLOWED_ATTEMPT_TRANSITIONS,
    ALLOWED_TASK_TRANSITIONS,
    MANDELBROT_HANDLER_ID,
    MANDELBROT_HANDLER_VERSION,
    Q28_SCALE,
    TERMINAL_TASK_STATES,
    ExecutionConstraints,
    MandelbrotParameters,
    MandelbrotTileInput,
    MandelbrotTileOutput,
    WorkProgressRequest,
    WorkResultRequest,
    canonical_json,
    canonical_sha256,
    sha256_prefixed,
)

ADMIN_TOKEN = "stage41-reliability-admin-token-0123456789"
GOLDEN_PATH = Path(__file__).resolve().parents[1] / "shared" / "protocol" / "fixtures" / "mandelbrot_golden_v1.json"
HANDLER_REF = [{"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION}]


def _make_config(
    tmp_path: Path,
    *,
    port: int = 18300,
    admin_port: int = 18301,
    general_rate_limit: int = 500,
) -> CoordinatorConfig:
    return CoordinatorConfig(
        database_path=tmp_path / "stage41.sqlite3",
        admin_token=ADMIN_TOKEN,
        host="127.0.0.1",
        port=port,
        admin_host="127.0.0.1",
        admin_port=admin_port,
        usb_auto_monitor=False,
        general_rate_limit=general_rate_limit,
    )


def _pair_worker(client: TestClient, node_id: str, *, host: str = "127.0.0.1:18300") -> str:
    req = client.post(
        "/api/v1/pair/request",
        json={
            "node": {
                "node_id": node_id,
                "display_name": f"Worker {node_id}",
                "role": "worker",
                "agent_version": "0.1.0",
                "protocol_version": "1.0.0",
            }
        },
        headers={"Host": host},
    )
    assert req.status_code == 201, req.text
    pd = req.json()
    confirm = client.post(
        "/api/v1/pair/confirm",
        json={
            "request_id": pd["request_id"],
            "node_id": node_id,
            "approve": True,
            "verification_code": pd["verification_code"],
        },
        headers={"X-Coordinator-Token": ADMIN_TOKEN, "Host": host},
    )
    assert confirm.status_code == 200, confirm.text
    claim = client.post(
        "/api/v1/pair/claim",
        json={"request_id": pd["request_id"], "node_id": node_id, "claim_token": pd["claim_token"]},
        headers={"Host": host},
    )
    assert claim.status_code == 200, claim.text
    return claim.json()["access_token"]


def _small_params(*, width: int = 16, height: int = 16, tile_w: int = 8, tile_h: int = 8, max_iter: int = 64) -> dict:
    return {
        "width": width,
        "height": height,
        "center_x_q28": -134_217_728,
        "center_y_q28": 0,
        "pixel_step_q28": 33_554_432,
        "max_iterations": max_iter,
        "tile_width": tile_w,
        "tile_height": tile_h,
    }


def _complete_unit_http(
    client: TestClient,
    headers: dict[str, str],
    assignment: dict,
    *,
    duration_ms: int = 5,
) -> dict:
    handler = MandelbrotFixedPointHandler()
    out, digest = handler.execute_unit(assignment["payload"])
    resp = client.post(
        "/api/v1/work/result",
        headers=headers,
        json={
            "task_id": assignment["task_id"],
            "work_unit_id": assignment["work_unit_id"],
            "attempt_id": assignment["attempt_id"],
            "handler_id": assignment["handler_id"],
            "handler_version": assignment["handler_version"],
            "status": "completed",
            "output": out,
            "output_sha256": digest,
            "duration_ms": duration_ms,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# A. Protocol & deterministic execution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", [True, False, 16.0, 16.5, "16", None])
def test_strict_int_rejects_bool_float_string_coercion_in_parameters(bad_value: object) -> None:
    params = _small_params()
    params["width"] = bad_value
    with pytest.raises(ValidationError):
        MandelbrotParameters.model_validate(params)


@pytest.mark.parametrize("bad_value", [True, False, 8.0, "8"])
def test_strict_int_rejects_coercion_in_tile_constraints_progress_result(bad_value: object) -> None:
    handler = MandelbrotFixedPointHandler()
    tile = handler.partition(_small_params())[0].payload
    bad_tile = dict(tile)
    bad_tile["tile_width"] = bad_value
    with pytest.raises(ValidationError):
        MandelbrotTileInput.model_validate(bad_tile)

    with pytest.raises(ValidationError):
        ExecutionConstraints.model_validate({"timeout_seconds": bad_value, "lease_seconds": 30, "max_attempts": 2})

    with pytest.raises(ValidationError):
        WorkProgressRequest.model_validate(
            {
                "task_id": "t1",
                "work_unit_id": "u1",
                "attempt_id": "a1",
                "progress_percent": bad_value,
            }
        )

    with pytest.raises(ValidationError):
        WorkResultRequest.model_validate(
            {
                "task_id": "t1",
                "work_unit_id": "u1",
                "attempt_id": "a1",
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "status": "failed",
                "duration_ms": bad_value,
            }
        )

    out, _ = handler.execute_unit(tile)
    bad_out = dict(out)
    bad_out["pixel_count"] = bad_value
    with pytest.raises(ValidationError):
        MandelbrotTileOutput.model_validate(bad_out)


def test_tile_boundaries_cover_every_pixel_exactly_once_including_non_multiples() -> None:
    handler = MandelbrotFixedPointHandler()
    params = {
        "width": 19,
        "height": 13,
        "center_x_q28": 0,
        "center_y_q28": 0,
        "pixel_step_q28": 16_777_216,
        "max_iterations": 16,
        "tile_width": 6,
        "tile_height": 5,
    }
    units = handler.partition(params)
    seen: set[tuple[int, int]] = set()
    for unit in units:
        p = unit.payload
        for y in range(p["offset_y"], p["offset_y"] + p["tile_height"]):
            for x in range(p["offset_x"], p["offset_x"] + p["tile_width"]):
                assert (x, y) not in seen, f"Overlapping pixel {(x, y)}"
                seen.add((x, y))
    expected = {(x, y) for y in range(params["height"]) for x in range(params["width"])}
    assert seen == expected

    # Deterministic aggregation regardless of input ordering.
    results = [(u.unit_index, handler.execute_unit(u.payload)[0], f"node-{u.unit_index % 2}") for u in units]
    agg_forward, bytes_forward = handler.aggregate("t-fwd", params, results)
    agg_reverse, bytes_reverse = handler.aggregate("t-rev", params, list(reversed(results)))
    assert agg_forward.result_sha256 == agg_reverse.result_sha256
    assert agg_forward.tile_hashes == agg_reverse.tile_hashes
    assert bytes_forward == bytes_reverse
    assert agg_forward.result_sha256 == sha256_prefixed(bytes_forward)

    # Canonical JSON key-order independence.
    assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})
    assert canonical_sha256({"b": 1, "a": 2}) == canonical_sha256({"a": 2, "b": 1})


def test_tampered_tile_base64_length_and_metadata_rejected() -> None:
    handler = MandelbrotFixedPointHandler()
    params = _small_params()
    unit = handler.partition(params)[0]
    out, digest = handler.execute_unit(unit.payload)

    # Corrupted base64.
    bad_b64 = dict(out, iterations_u16be_b64="!!!not-base64!!!")
    with pytest.raises(HandlerValidationError):
        handler.validate_result(unit.payload, bad_b64, digest)

    # Truncated byte buffer with matching forged hash.
    short_bytes = b"\x00\x01"
    bad_len = dict(
        out,
        iterations_u16be_b64=base64.b64encode(short_bytes).decode("ascii"),
        output_sha256=sha256_prefixed(short_bytes),
    )
    with pytest.raises(HandlerValidationError):
        handler.validate_result(unit.payload, bad_len, bad_len["output_sha256"])

    # Wrong tile_index metadata.
    bad_idx = dict(out, tile_index=99)
    with pytest.raises(HandlerValidationError):
        handler.validate_result(unit.payload, bad_idx, digest)

    # Unsupported protocol version rejected by coordinator endpoints.
    registry = build_default_registry()
    with pytest.raises(UnknownHandlerError):
        registry.get("pocketcompute.mandelbrot.fixed_point", "9.9.9")


def test_invalid_dimensions_tile_sizes_and_iterations_rejected() -> None:
    for override in (
        {"width": 0},
        {"width": 1025},
        {"height": -1},
        {"tile_width": 0},
        {"tile_width": 65},
        {"max_iterations": 0},
        {"max_iterations": 1001},
        {"pixel_step_q28": 0},
        {"pixel_step_q28": Q28_SCALE + 1},
    ):
        params = _small_params()
        params.update(override)
        with pytest.raises(ValidationError):
            MandelbrotParameters.model_validate(params)

    # Excess total tiles (> 256).
    with pytest.raises(ValidationError):
        MandelbrotParameters.model_validate(
            {
                "width": 1024,
                "height": 1024,
                "center_x_q28": 0,
                "center_y_q28": 0,
                "pixel_step_q28": 1024,
                "max_iterations": 10,
                "tile_width": 32,
                "tile_height": 32,  # 32*32 = 1024 tiles > 256
            }
        )


# ---------------------------------------------------------------------------
# B. Task lifecycle & database concurrency/correctness
# ---------------------------------------------------------------------------


def test_terminal_states_have_no_outgoing_transitions() -> None:
    for state in TERMINAL_TASK_STATES:
        assert ALLOWED_TASK_TRANSITIONS[state] == frozenset()
        assert ALLOWED_ATTEMPT_TRANSITIONS[state] == frozenset()


def test_concurrent_workers_never_claim_same_work_unit(tmp_path: Path) -> None:
    db = Database(tmp_path / "concurrent.sqlite3")
    now = utc_now()
    for i in range(8):
        db.create_node(
            {
                "node_id": f"w-{i}",
                "display_name": f"W{i}",
                "role": "worker",
                "agent_version": "0.1.0",
                "protocol_version": "1.0.0",
            },
            now,
        )
    handler = MandelbrotFixedPointHandler()
    units_raw = handler.partition(_small_params())
    unit_rows = [
        {
            "work_unit_id": f"t-conc-u{u.unit_index:04d}",
            "unit_index": u.unit_index,
            "payload_json": canonical_json(u.payload),
            "input_sha256": u.input_sha256,
            "target_role": "any",
        }
        for u in units_raw
    ]
    db.create_task_with_units(
        task_id="t-conc",
        idempotency_key="idem-conc",
        handler_id=MANDELBROT_HANDLER_ID,
        handler_version=MANDELBROT_HANDLER_VERSION,
        parameters_json=canonical_json(_small_params()),
        deadline_at=now + timedelta(seconds=60),
        lease_seconds=30,
        max_attempts=2,
        units=unit_rows,
        now=now,
    )

    barrier = threading.Barrier(8)

    def _claim(idx: int):
        barrier.wait()
        return db.claim_next_work_unit(
            node_id=f"w-{idx}",
            supported_handlers=[(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION)],
            worker_role_tag="windows",
            attempt_id=f"att-conc-{idx}",
            now=utc_now(),
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_claim, range(8)))

    claimed = [r for r in results if r is not None]
    assert len(claimed) == 4  # exactly 4 work units exist
    claimed_unit_ids = [c["work_unit_id"] for c in claimed]
    assert len(set(claimed_unit_ids)) == 4  # zero duplicates


def test_claim_skips_pending_node_and_avoids_unsupported_handler_starvation(tmp_path: Path) -> None:
    db = Database(tmp_path / "filter.sqlite3")
    now = utc_now()
    db.create_node(
        {"node_id": "pending-node", "display_name": "P", "role": "worker", "agent_version": "0.1.0", "protocol_version": "1.0.0"},
        now,
    )
    with sqlite3.connect(str(tmp_path / "filter.sqlite3")) as conn:
        conn.execute("UPDATE nodes SET status='pending', availability_state='pending' WHERE node_id='pending-node'")
        conn.commit()
    db.create_node(
        {"node_id": "ok-node", "display_name": "O", "role": "worker", "agent_version": "0.1.0", "protocol_version": "1.0.0"},
        now,
    )

    # Queue 70 units for an unsupported handler BEFORE a supported unit.
    unsupported_units = [
        {
            "work_unit_id": f"t-old-u{i:04d}",
            "unit_index": i,
            "payload_json": "{}",
            "input_sha256": "sha256:" + "a" * 64,
            "target_role": "any",
        }
        for i in range(70)
    ]
    db.create_task_with_units(
        task_id="t-old",
        idempotency_key=None,
        handler_id="other.handler",
        handler_version="1.0.0",
        parameters_json="{}",
        deadline_at=now + timedelta(seconds=60),
        lease_seconds=30,
        max_attempts=1,
        units=unsupported_units,
        now=now,
    )
    db.create_task_with_units(
        task_id="t-good",
        idempotency_key=None,
        handler_id=MANDELBROT_HANDLER_ID,
        handler_version=MANDELBROT_HANDLER_VERSION,
        parameters_json=canonical_json(_small_params()),
        deadline_at=now + timedelta(seconds=60),
        lease_seconds=30,
        max_attempts=2,
        units=[
            {
                "work_unit_id": "t-good-u0000",
                "unit_index": 0,
                "payload_json": canonical_json(MandelbrotFixedPointHandler().partition(_small_params())[0].payload),
                "input_sha256": "sha256:" + "b" * 64,
                "target_role": "any",
            }
        ],
        now=now + timedelta(seconds=1),
    )

    assert (
        db.claim_next_work_unit(
            node_id="pending-node",
            supported_handlers=[(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION)],
            worker_role_tag="windows",
            attempt_id="att-p",
            now=now + timedelta(seconds=2),
        )
        is None
    )
    claimed = db.claim_next_work_unit(
        node_id="ok-node",
        supported_handlers=[(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION)],
        worker_role_tag="windows",
        attempt_id="att-ok",
        now=now + timedelta(seconds=2),
    )
    assert claimed is not None and claimed["task_id"] == "t-good"

    # Expired task must not report queued work.
    db.set_node_handlers("ok-node", [(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION)], now)
    assert (
        db.has_queued_work_for_node("ok-node", "windows", now=now + timedelta(seconds=120))
        is False
    )


def test_max_attempts_completed_immutability_and_cross_worker_rejection(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    app = create_app(config=cfg)
    with TestClient(app, base_url="http://127.0.0.1:18300", client=("127.0.0.1", 50000)) as client:
        tok_a = _pair_worker(client, "worker-a")
        tok_b = _pair_worker(client, "worker-b")
        h_admin = {"X-Coordinator-Token": ADMIN_TOKEN, "Host": "127.0.0.1:18300"}
        h_a = {"Authorization": f"Bearer {tok_a}", "Host": "127.0.0.1:18300"}
        h_b = {"Authorization": f"Bearer {tok_b}", "Host": "127.0.0.1:18300"}

        # Single-tile task with max_attempts=2.
        params = _small_params(width=8, height=8, tile_w=8, tile_h=8)
        tid = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "parameters": params,
                "constraints": {"timeout_seconds": 60, "lease_seconds": 30, "max_attempts": 2},
            },
        ).json()["task"]["task_id"]

        c1 = client.post("/api/v1/work/claim", headers=h_a, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "windows"}).json()["assignment"]
        assert c1 is not None and c1["attempt_number"] == 1

        # Cross-worker result rejected.
        cross = client.post(
            "/api/v1/work/result",
            headers=h_b,
            json={
                "task_id": tid,
                "work_unit_id": c1["work_unit_id"],
                "attempt_id": c1["attempt_id"],
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "status": "failed",
                "error": {"code": "spoof", "message": "wrong worker"},
                "duration_ms": 1,
            },
        ).json()
        assert cross["accepted"] is False and cross["message"] == "node_mismatch"

        # First real failure requeues (attempt 1 < max_attempts 2).
        f1 = client.post(
            "/api/v1/work/result",
            headers=h_a,
            json={
                "task_id": tid,
                "work_unit_id": c1["work_unit_id"],
                "attempt_id": c1["attempt_id"],
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "status": "failed",
                "error": {"code": "transient", "message": "boom"},
                "duration_ms": 2,
            },
        ).json()
        assert f1["accepted"] is True and f1["unit_status"] == "QUEUED"

        # Second failure exhausts max_attempts -> terminal FAILED.
        c2 = client.post("/api/v1/work/claim", headers=h_b, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "android"}).json()["assignment"]
        assert c2 is not None and c2["attempt_number"] == 2
        f2 = client.post(
            "/api/v1/work/result",
            headers=h_b,
            json={
                "task_id": tid,
                "work_unit_id": c2["work_unit_id"],
                "attempt_id": c2["attempt_id"],
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "status": "failed",
                "error": {"code": "permanent", "message": "boom2"},
                "duration_ms": 2,
            },
        ).json()
        assert f2["accepted"] is True and f2["unit_status"] == "FAILED" and f2["task_status"] == "FAILED"

        # Cannot cancel a FAILED task into CANCELLED.
        after_cancel = client.post(f"/api/v1/tasks/{tid}/cancel", headers=h_admin).json()
        assert after_cancel["task"]["status"] == "FAILED"

        # Completed task cannot be reopened or cancelled.
        tid_ok = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION, "parameters": params},
        ).json()["task"]["task_id"]
        ck = client.post("/api/v1/work/claim", headers=h_a, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "windows"}).json()["assignment"]
        done = _complete_unit_http(client, h_a, ck)
        assert done["accepted"] is True and done["task_status"] == "COMPLETED"
        cancel_done = client.post(f"/api/v1/tasks/{tid_ok}/cancel", headers=h_admin).json()
        assert cancel_done["task"]["status"] == "COMPLETED"


# ---------------------------------------------------------------------------
# C. Cancellation, race with finalize, and recovery on revoke/unpair
# ---------------------------------------------------------------------------


def test_cancel_before_assignment_after_partial_and_during_aggregation(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    app = create_app(config=cfg)
    with TestClient(app, base_url="http://127.0.0.1:18300", client=("127.0.0.1", 50000)) as client:
        tok = _pair_worker(client, "cancel-worker")
        h_admin = {"X-Coordinator-Token": ADMIN_TOKEN, "Host": "127.0.0.1:18300"}
        h_w = {"Authorization": f"Bearer {tok}", "Host": "127.0.0.1:18300"}

        # 1. Cancel before any assignment.
        tid1 = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION, "parameters": _small_params()},
        ).json()["task"]["task_id"]
        c1 = client.post(f"/api/v1/tasks/{tid1}/cancel", headers=h_admin).json()
        assert c1["task"]["status"] == "CANCELLED"
        assert client.post("/api/v1/work/claim", headers=h_w, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "windows"}).json()["assignment"] is None

        # 2. Cancel after partial completion (1 of 4 tiles done).
        tid2 = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION, "parameters": _small_params()},
        ).json()["task"]["task_id"]
        a1 = client.post("/api/v1/work/claim", headers=h_w, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "windows"}).json()["assignment"]
        _complete_unit_http(client, h_w, a1)
        a2 = client.post("/api/v1/work/claim", headers=h_w, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "windows"}).json()["assignment"]
        c2 = client.post(f"/api/v1/tasks/{tid2}/cancel", headers=h_admin).json()
        assert c2["task"]["status"] == "CANCELLED"
        # Late result for a2 must be rejected and must not corrupt task.
        late = _complete_unit_http(client, h_w, a2)
        assert late["accepted"] is False and late["task_status"] == "CANCELLED"

        # 3. Aggregation failure clears final_result_sha and marks task FAILED.
        tid3 = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "parameters": _small_params(width=8, height=8, tile_w=8, tile_h=8),
            },
        ).json()["task"]["task_id"]
        a3 = client.post("/api/v1/work/claim", headers=h_w, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "windows"}).json()["assignment"]
        handler = app.state.runtime.handler_registry.get(MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION)
        with patch.object(handler, "aggregate", side_effect=ValueError("simulated agg bug")):
            agg_fail = _complete_unit_http(client, h_w, a3)
        assert agg_fail["accepted"] is True
        assert agg_fail["task_status"] == "FAILED"
        assert agg_fail["result_sha256"] is None

        # 4. Cancellation racing with finalize_task_completed reports actual CANCELLED status.
        tid4 = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "parameters": _small_params(width=8, height=8, tile_w=8, tile_h=8),
            },
        ).json()["task"]["task_id"]
        a4 = client.post("/api/v1/work/claim", headers=h_w, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "windows"}).json()["assignment"]
        real_aggregate = handler.aggregate

        def _agg_then_cancel(*args, **kwargs):
            res = real_aggregate(*args, **kwargs)
            app.state.database.cancel_task(tid4, utc_now())
            return res

        with patch.object(handler, "aggregate", side_effect=_agg_then_cancel):
            race_res = _complete_unit_http(client, h_w, a4)
        assert race_res["task_status"] == "CANCELLED"
        assert race_res["result_sha256"] is None


def test_revoke_and_unpair_release_assigned_work_safely(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    app = create_app(config=cfg)
    with TestClient(app, base_url="http://127.0.0.1:18300", client=("127.0.0.1", 50000)) as client:
        tok_r = _pair_worker(client, "revoked-w")
        tok_u = _pair_worker(client, "unpaired-w")
        h_admin = {"X-Coordinator-Token": ADMIN_TOKEN, "Host": "127.0.0.1:18300"}
        h_r = {"Authorization": f"Bearer {tok_r}", "Host": "127.0.0.1:18300"}
        h_u = {"Authorization": f"Bearer {tok_u}", "Host": "127.0.0.1:18300"}

        tid = client.post(
            "/api/v1/tasks",
            headers=h_admin,
            json={"handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION, "parameters": _small_params()},
        ).json()["task"]["task_id"]
        ar = client.post("/api/v1/work/claim", headers=h_r, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "windows"}).json()["assignment"]
        au = client.post("/api/v1/work/claim", headers=h_u, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "android"}).json()["assignment"]
        assert ar is not None and au is not None

        # Revoke revokes session and requeues work unit.
        assert client.post("/api/v1/nodes/revoked-w/sessions/revoke", headers=h_admin).status_code == 200
        assert client.post("/api/v1/work/claim", headers=h_r, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "windows"}).status_code == 401
        d1 = client.get(f"/api/v1/tasks/{tid}", headers=h_admin).json()
        assert next(u for u in d1["units"] if u["work_unit_id"] == ar["work_unit_id"])["status"] == "QUEUED"

        # Unpair removes node and requeues work unit.
        assert client.delete("/api/v1/nodes/unpaired-w", headers=h_admin).status_code == 200
        assert client.post("/api/v1/work/claim", headers=h_u, json={"supported_handlers": HANDLER_REF, "worker_role_tag": "android"}).status_code == 401
        d2 = client.get(f"/api/v1/tasks/{tid}", headers=h_admin).json()
        assert next(u for u in d2["units"] if u["work_unit_id"] == au["work_unit_id"])["status"] == "QUEUED"


# ---------------------------------------------------------------------------
# E. Windows multiprocessing robustness
# ---------------------------------------------------------------------------


def test_windows_subprocess_invalid_payload_repeated_runs_and_no_orphans() -> None:
    # Invalid payload fails cleanly inside spawned process.
    bad = execute_unit_isolated(
        handler_id=MANDELBROT_HANDLER_ID,
        handler_version=MANDELBROT_HANDLER_VERSION,
        payload={"tile_index": "not-an-int"},
        timeout_seconds=10.0,
    )
    assert bad.status == "failed" and bad.error_code == "invalid_payload"

    # Repeated execution produces identical hash and leaves no live child processes.
    handler = MandelbrotFixedPointHandler()
    tile = handler.partition(_small_params())[0]
    ref_out, ref_sha = handler.execute_unit(tile.payload)
    for _ in range(3):
        out = execute_unit_isolated(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload=tile.payload,
            timeout_seconds=15.0,
        )
        assert out.status == "completed"
        assert out.output_sha256 == ref_sha
        assert out.output == ref_out
    assert multiprocessing.active_children() == []


# ---------------------------------------------------------------------------
# G. Security & challenge-cache invalidation
# ---------------------------------------------------------------------------


def test_all_work_endpoints_require_auth_and_reject_bad_protocol(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    app = create_app(config=cfg)
    with TestClient(app, base_url="http://127.0.0.1:18300", client=("127.0.0.1", 50000)) as client:
        h = {"Host": "127.0.0.1:18300"}
        # Unauthenticated calls must all fail with 401.
        assert client.put("/api/v1/nodes/n1/handlers", headers=h, json={"handlers": HANDLER_REF}).status_code == 401
        assert client.post("/api/v1/work/claim", headers=h, json={"supported_handlers": HANDLER_REF}).status_code == 401
        assert client.post("/api/v1/work/progress", headers=h, json={"task_id": "t", "work_unit_id": "u", "attempt_id": "a", "progress_percent": 10}).status_code == 401
        assert client.post("/api/v1/work/result", headers=h, json={"task_id": "t", "work_unit_id": "u", "attempt_id": "a", "handler_id": MANDELBROT_HANDLER_ID, "handler_version": MANDELBROT_HANDLER_VERSION, "status": "failed", "duration_ms": 0}).status_code == 401
        # Admin endpoints reject missing/invalid token.
        assert client.get("/api/v1/tasks", headers=h).status_code == 401
        assert (
            client.post(
                "/api/v1/tasks",
                headers=h,
                json={
                    "handler_id": MANDELBROT_HANDLER_ID,
                    "handler_version": MANDELBROT_HANDLER_VERSION,
                    "parameters": _small_params(),
                },
            ).status_code
            == 401
        )
        assert client.post("/api/v1/work/reclaim", headers=h).status_code == 401

        # Cross-node handler update forbidden.
        tok_a = _pair_worker(client, "sec-a")
        _pair_worker(client, "sec-b")
        h_a = {"Authorization": f"Bearer {tok_a}", "Host": "127.0.0.1:18300"}
        assert client.put("/api/v1/nodes/sec-b/handlers", headers=h_a, json={"handlers": HANDLER_REF}).status_code == 403

        # Unsupported major protocol version rejected.
        bad_proto = client.post(
            "/api/v1/work/claim",
            headers=h_a,
            json={"protocol_version": "2.0.0", "supported_handlers": HANDLER_REF},
        )
        assert bad_proto.status_code == 409


def test_windows_worker_invalidates_challenge_cache_on_failure_and_identity_change(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, port=18310, admin_port=18311)
    rt = build_runtime(cfg)
    w_app = create_worker_app(rt, manage_shutdown=False)
    a_app = create_admin_app(rt, manage_shutdown=False)
    w_srv = uvicorn.Server(uvicorn.Config(w_app, host="127.0.0.1", port=18310, log_level="error", server_header=False))
    a_srv = uvicorn.Server(uvicorn.Config(a_app, host="127.0.0.1", port=18311, log_level="error", server_header=False))
    wt = threading.Thread(target=w_srv.run, daemon=True)
    at = threading.Thread(target=a_srv.run, daemon=True)
    wt.start()
    at.start()
    try:
        for _ in range(50):
            try:
                if urllib.request.urlopen("http://127.0.0.1:18310/health", timeout=1).status == 200:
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

        pr = post_json(
            "http://127.0.0.1:18310/api/v1/pair/request",
            {"node": {"node_id": "cache-w", "display_name": "CacheW", "role": "worker", "agent_version": "0.1.0", "protocol_version": "1.0.0"}},
        )
        post_json(
            "http://127.0.0.1:18311/api/v1/pair/confirm",
            {"request_id": pr["request_id"], "node_id": "cache-w", "approve": True, "verification_code": pr["verification_code"]},
            {"X-Coordinator-Token": ADMIN_TOKEN},
        )
        token = post_json(
            "http://127.0.0.1:18310/api/v1/pair/claim",
            {"request_id": pr["request_id"], "node_id": "cache-w", "claim_token": pr["claim_token"]},
        )["access_token"]

        worker = WindowsLocalWorker(
            WorkerClientConfig(
                base_url="http://127.0.0.1:18310",
                node_id="cache-w",
                access_token=token,
                pinned_fingerprint_sha256=rt.identity.fingerprint_sha256,
            )
        )
        worker.verify_coordinator_identity()
        assert worker._last_verified_at is not None

        # Simulate network/HTTP failure on closed port -> cache MUST be invalidated immediately.
        worker_bad_port = WindowsLocalWorker(
            WorkerClientConfig(
                base_url="http://127.0.0.1:18399",
                node_id="cache-w",
                access_token=token,
                pinned_fingerprint_sha256=rt.identity.fingerprint_sha256,
                request_timeout_seconds=1.0,
            )
        )
        worker_bad_port._last_verified_at = time.monotonic()
        with pytest.raises(Exception):
            worker_bad_port._http_json("GET", "/health")
        assert worker_bad_port._last_verified_at is None

        # Simulate coordinator identity rotation -> after cache invalidation (via 401/revoke or disconnect),
        # worker MUST reject the new key.
        rev_req = urllib.request.Request(
            "http://127.0.0.1:18311/api/v1/nodes/cache-w/sessions/revoke",
            headers={"X-Coordinator-Token": ADMIN_TOKEN},
            method="POST",
        )
        urllib.request.urlopen(rev_req, timeout=5).read()
        with pytest.raises(RuntimeError):
            worker.send_heartbeat("available")
        assert worker._last_verified_at is None

        # Rotate coordinator identity key on a restarted worker listener and confirm worker rejects it immediately.
        w_srv.should_exit = True
        wt.join(timeout=5)
        rotated_cfg = CoordinatorConfig(
            database_path=cfg.database_path,
            admin_token=ADMIN_TOKEN,
            host="127.0.0.1",
            port=18310,
            admin_host="127.0.0.1",
            admin_port=18311,
            identity_key_path=tmp_path / "rotated_key.pem",
            usb_auto_monitor=False,
        )
        rt2 = build_runtime(rotated_cfg)
        assert rt2.identity.fingerprint_sha256 != rt.identity.fingerprint_sha256
        w_app2 = create_worker_app(rt2, manage_shutdown=False)
        w_srv = uvicorn.Server(uvicorn.Config(w_app2, host="127.0.0.1", port=18310, log_level="error", server_header=False))
        wt = threading.Thread(target=w_srv.run, daemon=True)
        wt.start()
        for _ in range(50):
            try:
                if urllib.request.urlopen("http://127.0.0.1:18310/health", timeout=1).status == 200:
                    break
            except OSError:
                time.sleep(0.1)
        with pytest.raises(CoordinatorIdentityError):
            worker.verify_coordinator_identity()
    finally:
        w_srv.should_exit = True
        a_srv.should_exit = True
        wt.join(timeout=5)
        at.join(timeout=5)


def test_text_wordcount_golden_fixture_and_tamper_rejection() -> None:
    from services.execution import TextWordCountHandler

    fixture_path = Path(__file__).resolve().parents[1] / "shared" / "protocol" / "fixtures" / "text_wordcount_golden_v1.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    handler = TextWordCountHandler()
    for case in fixture["cases"]:
        params = case["parameters"]
        units = handler.partition(params)
        assert len(units) == len(case["chunks"])
        verified = []
        for unit, expected in zip(units, case["chunks"]):
            assert unit.input_sha256 == expected["input_sha256"]
            out, digest = handler.execute_unit(unit.payload)
            assert digest == expected["output"]["output_sha256"]
            assert out == expected["output"]
            verified.append((unit.unit_index, out, "py-ref"))
            # Tampered output hash must be rejected.
            with pytest.raises(HandlerValidationError):
                handler.validate_result(unit.payload, out, "sha256:" + "0" * 64)
            # Tampered count must be rejected.
            bad_out = dict(out, token_count=out["token_count"] + 1)
            with pytest.raises(HandlerValidationError):
                handler.validate_result(unit.payload, bad_out, bad_out["output_sha256"])
        summary, raw_bytes = handler.aggregate("golden", params, verified)
        assert summary.result_sha256 == case["expected_result_sha256"]
        assert summary.reconstructed_sha256 == params["dataset_sha256"]
        assert sha256_prefixed(raw_bytes) == params["dataset_sha256"]
        assert summary.byte_count == case["expected_byte_count"]
        assert summary.line_count == case["expected_line_count"]
        assert summary.token_count == case["expected_token_count"]
        assert summary.unique_token_count == case["expected_unique_token_count"]
        assert summary.token_sum_lengths == case["expected_token_sum_lengths"]
