"""Stage 5.1 regression tests for bounded, privacy-safe execution pipeline observability."""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from services.coordinator.app import create_app
from services.coordinator.db import Database
from services.execution import TextWordCountHandler
from shared.protocol.workloads import TEXT_WORDCOUNT_HANDLER_ID, TEXT_WORDCOUNT_HANDLER_VERSION

ADMIN_TOKEN = "stage51-admin-token-0123456789abcdef"


def _pair_worker(client: TestClient, node_id: str) -> str:
    pr = client.post(
        "/api/v1/pair/request",
        json={
            "node": {
                "node_id": node_id,
                "display_name": f"Worker {node_id}",
                "role": "worker",
                "agent_version": "0.1.0",
                "protocol_version": "1.0.0",
            },
        },
    )
    assert pr.status_code == 201, pr.text
    pdata = pr.json()
    confirm = client.post(
        "/api/v1/pair/confirm",
        json={
            "request_id": pdata["request_id"],
            "node_id": node_id,
            "approve": True,
            "verification_code": pdata["verification_code"],
        },
        headers={"X-Coordinator-Token": ADMIN_TOKEN},
    )
    assert confirm.status_code == 200, confirm.text
    cl = client.post(
        "/api/v1/pair/claim",
        json={
            "request_id": pdata["request_id"],
            "claim_token": pdata["claim_token"],
            "node_id": node_id,
        },
    )
    assert cl.status_code == 200, cl.text
    return str(cl.json()["access_token"])


def _wordcount_params(text: str, name: str = "sample.txt") -> dict[str, Any]:
    raw = text.encode("utf-8")
    return {
        "dataset_name": name,
        "dataset_sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "chunk_max_bytes": 1024,
        "text": text,
    }


def test_trace_lifecycle_auth_restart_and_consistency(tmp_path: Path) -> None:
    db_path = tmp_path / "obs.sqlite3"
    app = create_app(database_path=db_path, admin_token=ADMIN_TOKEN)
    handler = TextWordCountHandler()
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        tok = _pair_worker(client, "win-obs-1")
        w_hdr = {"Authorization": f"Bearer {tok}"}
        a_hdr = {"X-Coordinator-Token": ADMIN_TOKEN}

        reg = client.put(
            "/api/v1/nodes/win-obs-1/handlers",
            headers=w_hdr,
            json={
                "protocol_version": "1.0.0",
                "handlers": [{"handler_id": TEXT_WORDCOUNT_HANDLER_ID, "handler_version": TEXT_WORDCOUNT_HANDLER_VERSION}],
            },
        )
        assert reg.status_code == 200

        # Create real wordcount task.
        create = client.post(
            "/api/v1/tasks",
            headers=a_hdr,
            json={
                "protocol_version": "1.0.0",
                "handler_id": TEXT_WORDCOUNT_HANDLER_ID,
                "handler_version": TEXT_WORDCOUNT_HANDLER_VERSION,
                "parameters": _wordcount_params("hello world hello stage five\nsecond line\n"),
                "idempotency_key": f"obs-{secrets.token_hex(6)}",
            },
        )
        assert create.status_code == 201
        task_id = create.json()["task"]["task_id"]

        # Trace endpoint enforces authentication, rejects worker Bearer tokens, rejects non-loopback, validates limit, and 404.
        assert client.get(f"/api/v1/tasks/{task_id}/trace").status_code == 401
        assert client.get(f"/api/v1/tasks/{task_id}/trace", headers={"Authorization": f"Bearer {tok}"}).status_code == 401
        assert client.get(f"/api/v1/tasks/{task_id}/trace", headers={"X-Coordinator-Token": "wrong-token"}).status_code == 401
        assert client.get(f"/api/v1/tasks/{task_id}/trace?limit=0", headers=a_hdr).status_code == 422
        assert client.get(f"/api/v1/tasks/{task_id}/trace?limit=5000", headers=a_hdr).status_code == 422
        assert client.get("/api/v1/tasks/task-does-not-exist/trace", headers=a_hdr).status_code == 404

        with TestClient(app, base_url="http://127.0.0.1:8000", client=("192.168.1.50", 50001)) as remote_client:
            assert remote_client.get(f"/api/v1/tasks/{task_id}/trace", headers=a_hdr).status_code == 403

        # Claim -> execute -> submit result.
        cl = client.post(
            "/api/v1/work/claim",
            headers=w_hdr,
            json={
                "protocol_version": "1.0.0",
                "supported_handlers": [{"handler_id": TEXT_WORDCOUNT_HANDLER_ID, "handler_version": TEXT_WORDCOUNT_HANDLER_VERSION}],
                "worker_role_tag": "windows",
            },
        )
        assert cl.status_code == 200
        asgn = cl.json()["assignment"]
        assert asgn is not None
        out, out_sha = handler.execute_unit(asgn["payload"])
        res = client.post(
            "/api/v1/work/result",
            headers=w_hdr,
            json={
                "protocol_version": "1.0.0",
                "task_id": task_id,
                "work_unit_id": asgn["work_unit_id"],
                "attempt_id": asgn["attempt_id"],
                "handler_id": TEXT_WORDCOUNT_HANDLER_ID,
                "handler_version": TEXT_WORDCOUNT_HANDLER_VERSION,
                "status": "completed",
                "output": out,
                "output_sha256": out_sha,
                "duration_ms": 7,
            },
        )
        assert res.status_code == 200
        assert res.json()["task_status"] == "COMPLETED"

        # Fetch trace via authenticated admin endpoint.
        tr = client.get(f"/api/v1/tasks/{task_id}/trace", headers=a_hdr)
        assert tr.status_code == 200
        body = tr.json()
        stages = [row["stage"] for row in body["traces"]]
        for expected in (
            "task.submitted",
            "task.validated",
            "task.persisted",
            "work.assigned",
            "work.result_received",
            "work.result_validated",
            "work.completed",
            "task.aggregation_completed",
            "task.completed",
        ):
            assert expected in stages, f"missing stage {expected} in {stages}"

        s = body["summary"]
        assert s["total_server_ms"] is not None and s["total_server_ms"] >= 0.0
        assert s["validation_ms"] is not None
        assert s["persist_ms"] is None  # task.persisted is emitted in-tx (zero extra transaction)
        assert s["aggregation_ms"] is not None
        assert s["queue_to_claim_avg_ms"] is not None
        assert s["worker_exec_total_ms"] == 7.0
        assert s["attempt_count"] == 1
        assert s["cancelled"] is False
        assert len(body["per_unit"]) == 1
        u0 = body["per_unit"][0]
        assert u0["node_id"] == "win-obs-1"
        assert u0["status"] == "COMPLETED"
        assert u0["worker_duration_ms"] == 7.0
        assert u0["validate_ms"] is not None
        assert u0["commit_ms"] is None  # work.completed is emitted in-tx (zero extra transaction)

        # Never leak secret tokens or dataset text in trace JSON.
        raw_dump = json.dumps(body)
        assert ADMIN_TOKEN not in raw_dump
        assert tok not in raw_dump
        assert "hello world hello stage five" not in raw_dump

    # Reopen DB to verify persistence across coordinator restart.
    reopened = Database(db_path)
    persisted = reopened.build_task_trace_summary(task_id)
    assert persisted["trace_count"] == body["trace_count"]
    assert persisted["summary"]["attempt_count"] == 1


def test_trace_cancellation_missing_stages_privacy_and_retention(tmp_path: Path) -> None:
    db_path = tmp_path / "obs_bounds.sqlite3"
    db = Database(db_path)
    now = datetime.now(timezone.utc)
    db.create_task_with_units(
        task_id="task-obs-cancel",
        idempotency_key=None,
        handler_id=TEXT_WORDCOUNT_HANDLER_ID,
        handler_version=TEXT_WORDCOUNT_HANDLER_VERSION,
        parameters_json="{}",
        deadline_at=now + timedelta(seconds=60),
        lease_seconds=60,
        max_attempts=3,
        units=[
            {
                "work_unit_id": "task-obs-cancel-u0000",
                "unit_index": 0,
                "payload_json": "{}",
                "input_sha256": "sha256:" + "0" * 64,
                "target_role": "any",
            }
        ],
        now=now,
    )

    # Privacy filter drops arbitrary sensitive keys.
    db.record_execution_trace(
        task_id="task-obs-cancel",
        stage="task.submitted",
        occurred_at=now,
        metadata={
            "total_units": 1,
            "access_token": "should-never-persist",
            "authorization": "Bearer secret",
            "text": "private dataset content",
        },
    )
    db.record_execution_trace(
        task_id="task-obs-cancel",
        stage="task.cancelled",
        occurred_at=now + timedelta(milliseconds=120),
    )
    summary = db.build_task_trace_summary("task-obs-cancel")
    assert summary["summary"]["cancelled"] is True
    assert summary["summary"]["total_server_ms"] == pytest.approx(120.0, abs=0.5)
    # Missing stages stay None (never fabricated as 0).
    assert summary["summary"]["aggregation_ms"] is None
    assert summary["summary"]["queue_to_claim_avg_ms"] is None
    assert summary["summary"]["worker_exec_total_ms"] is None
    dumped = json.dumps(summary)
    assert "should-never-persist" not in dumped
    assert "Bearer secret" not in dumped
    assert "private dataset content" not in dumped

    # Bounded retention prunes oldest rows when max_rows exceeded.
    for i in range(150):
        db.record_execution_trace(
            task_id="task-obs-cancel",
            stage="work.progress",
            occurred_at=now + timedelta(milliseconds=200 + i),
            metadata={"progress_percent": i % 100},
            max_rows=100,
        )
    with db.connection() as conn:
        cnt = int(conn.execute("SELECT COUNT(*) AS cnt FROM execution_traces").fetchone()["cnt"])
    assert cnt <= 199  # pruned on every 100th row insert


def test_trace_non_finite_nested_metadata_v3_upgrade_and_active_retention(tmp_path: Path) -> None:
    import math
    import sqlite3

    # 1. Non-finite floats, negative durations, and nested structures are safely rejected/clamped.
    db_path = tmp_path / "obs_sec.sqlite3"
    db = Database(db_path)
    now = datetime.now(timezone.utc)
    db.create_task_with_units(
        task_id="task-active-1",
        idempotency_key=None,
        handler_id=TEXT_WORDCOUNT_HANDLER_ID,
        handler_version=TEXT_WORDCOUNT_HANDLER_VERSION,
        parameters_json="{}",
        deadline_at=now + timedelta(seconds=60),
        lease_seconds=60,
        max_attempts=3,
        units=[{"work_unit_id": "task-active-1-u0000", "unit_index": 0, "payload_json": "{}", "input_sha256": "sha256:" + "0" * 64, "target_role": "any"}],
        now=now,
        emit_traces=False,
    )
    db.record_execution_trace(
        task_id="task-active-1",
        stage="task.validated",
        duration_ms=-5.0,
        occurred_at=now,
        metadata={
            "total_units": 1,
            "worker_duration_ms": float("nan"),
            "progress_percent": float("inf"),
            "reason": {"nested": "should-be-dropped"},
        },
    )
    db.record_execution_trace(
        task_id="task-active-1",
        stage="task.persisted",
        duration_ms=float("inf"),
        occurred_at=now,
        metadata={"unit_count": float("-inf")},
    )
    rows = db.get_task_traces("task-active-1")
    assert rows[0]["duration_ms"] == 0.0
    assert rows[0]["metadata"] == {"total_units": 1}
    assert rows[1]["duration_ms"] is None
    assert rows[1]["metadata"] is None
    # Strict RFC 8259 JSON round-trip (allow_nan=False).
    json.dumps(rows, allow_nan=False)

    # 2. Failed trace insert does NOT corrupt existing task state.
    assert db.record_execution_trace(task_id="non-existent-fk-task", stage="task.submitted") is None
    assert db.get_task("task-active-1") is not None

    # 3. Existing v3 DB missing execution_traces auto-creates table non-destructively.
    with sqlite3.connect(db_path) as raw:
        raw.execute("DROP TABLE execution_traces")
        raw.execute("PRAGMA user_version = 3")
        raw.commit()
    reopened = Database(db_path)
    assert reopened.get_schema_version() == 3
    assert reopened.get_task("task-active-1") is not None
    assert reopened.get_task_traces("task-active-1") == []

    # 4. Retention pruning prefers terminal tasks over active tasks.
    reopened.create_task_with_units(
        task_id="task-term-1",
        idempotency_key=None,
        handler_id=TEXT_WORDCOUNT_HANDLER_ID,
        handler_version=TEXT_WORDCOUNT_HANDLER_VERSION,
        parameters_json="{}",
        deadline_at=now + timedelta(seconds=60),
        lease_seconds=60,
        max_attempts=3,
        units=[{"work_unit_id": "task-term-1-u0000", "unit_index": 0, "payload_json": "{}", "input_sha256": "sha256:" + "0" * 64, "target_role": "any"}],
        now=now,
    )
    reopened.finalize_task_completed(task_id="task-term-1", result_sha256="sha256:" + "a" * 64, summary_json="{}", now=now)
    reopened.record_execution_trace(task_id="task-active-1", stage="task.submitted", occurred_at=now)
    for i in range(110):
        reopened.record_execution_trace(task_id="task-term-1", stage="work.progress", occurred_at=now + timedelta(milliseconds=i), max_rows=100)
    assert reopened.get_task_traces("task-active-1") != []


def test_trace_retry_isolation_truncation_reclaim_slug_filter_and_strict_bound(tmp_path: Path) -> None:
    db = Database(tmp_path / "obs_deep.sqlite3")
    now = datetime.now(timezone.utc)
    db.create_task_with_units(
        task_id="t-retry",
        idempotency_key=None,
        handler_id=TEXT_WORDCOUNT_HANDLER_ID,
        handler_version=TEXT_WORDCOUNT_HANDLER_VERSION,
        parameters_json="{}",
        deadline_at=now + timedelta(seconds=120),
        lease_seconds=60,
        max_attempts=3,
        units=[{"work_unit_id": "t-retry-u0", "unit_index": 0, "payload_json": "{}", "input_sha256": "sha256:" + "0" * 64, "target_role": "any"}],
        now=now,
    )
    # Finding #1: Retry does NOT contaminate assign_to_result_ms or mix failed/completed exec totals.
    db.record_execution_trace(task_id="t-retry", work_unit_id="t-retry-u0", attempt_id="a1", node_id="w1", stage="work.assigned", occurred_at=now + timedelta(milliseconds=100))
    db.record_execution_trace(task_id="t-retry", work_unit_id="t-retry-u0", attempt_id="a1", node_id="w1", stage="work.failed", occurred_at=now + timedelta(milliseconds=5000), metadata={"worker_duration_ms": 500, "error_code": "worker_timeout"})
    db.record_execution_trace(task_id="t-retry", work_unit_id="t-retry-u0", attempt_id="a2", node_id="w2", stage="work.assigned", occurred_at=now + timedelta(milliseconds=10000))
    db.record_execution_trace(task_id="t-retry", work_unit_id="t-retry-u0", attempt_id="a2", node_id="w2", stage="work.result_received", occurred_at=now + timedelta(milliseconds=10200))
    db.record_execution_trace(task_id="t-retry", work_unit_id="t-retry-u0", attempt_id="a2", node_id="w2", stage="work.completed", occurred_at=now + timedelta(milliseconds=10210), metadata={"worker_duration_ms": 20})
    sr = db.build_task_trace_summary("t-retry")
    u0 = sr["per_unit"][0]
    assert u0["attempt_id"] == "a2"
    assert u0["attempt_count"] == 2
    assert u0["assign_to_result_ms"] == pytest.approx(200.0, abs=0.5)
    assert u0["worker_duration_ms"] == 20.0
    assert sr["summary"]["worker_exec_total_ms"] == 20.0
    assert sr["summary"]["failed_worker_exec_total_ms"] == 500.0
    assert len(u0["attempts"]) == 2

    # Finding #2: >200 progress rows still preserve task.completed and aggregation_ms in summary + truncated=True.
    for i in range(250):
        db.record_execution_trace(task_id="t-retry", work_unit_id="t-retry-u0", attempt_id="a2", stage="work.progress", occurred_at=now + timedelta(milliseconds=i), metadata={"progress_percent": i % 100})
    db.record_execution_trace(task_id="t-retry", stage="task.aggregation_completed", duration_ms=12.5, occurred_at=now + timedelta(milliseconds=10500))
    db.record_execution_trace(task_id="t-retry", stage="task.completed", occurred_at=now + timedelta(milliseconds=10510))
    trunc = db.build_task_trace_summary("t-retry", limit=200)
    assert trunc["truncated"] is True
    assert trunc["trace_count"] == 200
    assert trunc["total_trace_count"] > 200
    assert trunc["summary"]["aggregation_ms"] == 12.5
    assert trunc["summary"]["total_server_ms"] is not None

    # Finding #5: Bearer/secret text in reason or error_code is dropped by strict slug regex.
    db.record_execution_trace(task_id="t-retry", stage="work.failed", metadata={"reason": "Bearer secret-token-value", "error_code": "bad code with spaces"})
    last = db.get_task_traces("t-retry", limit=1000)[-1]
    assert last["metadata"] is None

    # Finding #10: Custom max_rows=100 is strictly enforced at 199 inserts.
    db_strict = Database(tmp_path / "obs_strict.sqlite3")
    db_strict.create_task_with_units(
        task_id="t-strict",
        idempotency_key=None,
        handler_id=TEXT_WORDCOUNT_HANDLER_ID,
        handler_version=TEXT_WORDCOUNT_HANDLER_VERSION,
        parameters_json="{}",
        deadline_at=now + timedelta(seconds=60),
        lease_seconds=60,
        max_attempts=3,
        units=[{"work_unit_id": "t-strict-u0", "unit_index": 0, "payload_json": "{}", "input_sha256": "sha256:" + "0" * 64, "target_role": "any"}],
        now=now,
    )
    for i in range(199):
        db_strict.record_execution_trace(task_id="t-strict", stage="work.progress", max_rows=100, occurred_at=now + timedelta(milliseconds=i))
    with db_strict.connection() as conn:
        cnt = int(conn.execute("SELECT COUNT(*) AS cnt FROM execution_traces").fetchone()["cnt"])
    assert cnt <= 100


def test_reclaim_emits_trace_and_rejected_result_does_not_pollute_traces(tmp_path: Path) -> None:
    db = Database(tmp_path / "obs_reclaim.sqlite3")
    now = datetime.now(timezone.utc)
    db.create_task_with_units(
        task_id="t-rec",
        idempotency_key=None,
        handler_id=TEXT_WORDCOUNT_HANDLER_ID,
        handler_version=TEXT_WORDCOUNT_HANDLER_VERSION,
        parameters_json="{}",
        deadline_at=now + timedelta(seconds=120),
        lease_seconds=5,
        max_attempts=3,
        units=[{"work_unit_id": "t-rec-u0", "unit_index": 0, "payload_json": "{}", "input_sha256": "sha256:" + "0" * 64, "target_role": "any"}],
        now=now,
    )
    db.create_node(
        {
            "node_id": "w1",
            "display_name": "Worker 1",
            "role": "worker",
            "agent_version": "0.1.0",
            "protocol_version": "1.0.0",
        },
        now,
    )
    db.set_node_handlers("w1", [(TEXT_WORDCOUNT_HANDLER_ID, TEXT_WORDCOUNT_HANDLER_VERSION)], now=now)
    claimed = db.claim_next_work_unit(
        node_id="w1",
        supported_handlers=[(TEXT_WORDCOUNT_HANDLER_ID, TEXT_WORDCOUNT_HANDLER_VERSION)],
        worker_role_tag="windows",
        attempt_id="att-rec-1",
        now=now,
    )
    assert claimed is not None

    # Finding #6: Wrong-worker result submission is rejected and writes NO work.result_received trace.
    bad = db.commit_work_result(
        task_id="t-rec",
        work_unit_id="t-rec-u0",
        attempt_id="att-rec-1",
        node_id="wrong-worker",
        succeeded=True,
        result_json="{}",
        result_sha256="sha256:" + "a" * 64,
        error_code=None,
        error_message=None,
        duration_ms=999,
        now=now + timedelta(seconds=1),
    )
    assert bad["accepted"] is False
    stages_before = [r["stage"] for r in db.get_task_traces("t-rec")]
    assert "work.result_received" not in stages_before

    # Finding #4: Lease expiry reclaim emits work.reclaimed and increments reclaim_count.
    reclaimed = db.reclaim_expired_work(now + timedelta(seconds=10))
    assert reclaimed["requeued_units"] == ["t-rec-u0"]
    summary = db.build_task_trace_summary("t-rec")
    assert summary["summary"]["reclaim_count"] == 1
    assert any(r["stage"] == "work.reclaimed" and r["attempt_id"] == "att-rec-1" for r in summary["traces"])
