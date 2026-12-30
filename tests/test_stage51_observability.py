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

        # Trace endpoint enforces authentication and 404.
        assert client.get(f"/api/v1/tasks/{task_id}/trace").status_code == 401
        assert client.get(f"/api/v1/tasks/{task_id}/trace", headers={"X-Coordinator-Token": "wrong-token"}).status_code == 401
        assert client.get("/api/v1/tasks/task-does-not-exist/trace", headers=a_hdr).status_code == 404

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
        assert s["persist_ms"] is not None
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
        assert u0["commit_ms"] is not None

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
