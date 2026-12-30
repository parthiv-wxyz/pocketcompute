"""Tests for the real dataset execution dashboard (no mock/DEMO data).

Note: Automated tests that simulate an Android peer use an isolated temporary
SQLite database and loopback coordinator. They are NOT reported as physical
Android hardware execution.
"""

from __future__ import annotations

import base64
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import uvicorn

from services.coordinator.app import build_runtime, create_admin_app, create_worker_app
from services.coordinator.config import CoordinatorConfig
from services.execution import TextWordCountHandler
from shared.protocol.workloads import (
    MAX_TEXT_DATASET_BYTES,
    TEXT_WORDCOUNT_HANDLER_ID,
    TEXT_WORDCOUNT_HANDLER_VERSION,
)
from tools.dashboard.datasets import DatasetManager, DatasetValidationError
from tools.dashboard.server import DashboardConfig, create_dashboard_server


def _req(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Accept": "application/json", **(headers or {})}
    if raw is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=raw, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        data = exc.read().decode("utf-8", errors="replace")
        return exc.code, (json.loads(data) if data else {})


def _pick_free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_health(port: int) -> None:
    for _ in range(160):
        try:
            code, _ = _req(f"http://127.0.0.1:{port}/health")
            if code == 200:
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"Service on port {port} did not become ready")


def test_dashboard_rejects_non_loopback_bind() -> None:
    with pytest.raises(ValueError):
        DashboardConfig(host="0.0.0.0")
    with pytest.raises(ValueError):
        DashboardConfig(coordinator_host="192.168.1.10")


def test_dataset_manager_real_samples_upload_validation_and_partition() -> None:
    mgr = DatasetManager()
    try:
        samples = mgr.list_samples()
        names = {s["dataset_name"] for s in samples}
        assert "iris.csv" in names
        assert "sherlock_scandal_excerpt.txt" in names

        # Select real Sherlock excerpt and verify lossless partitioning.
        loaded = mgr.select_sample("sherlock_scandal_excerpt.txt")
        assert loaded.size_bytes == 19_972
        assert loaded.sha256 == "sha256:31d67d8d279909e4bb78e91baeff2c070f8aa17f4ca11717f2cef362ede4d680"
        plan = mgr.preview_partition(4096)
        assert plan["integrity_ok"] is True
        assert plan["has_gap"] is False
        assert plan["has_overlap"] is False
        assert plan["reconstructed_sha256"] == loaded.sha256
        assert plan["total_units"] >= 5

        # Valid upload.
        up_bytes = b"alpha beta gamma\nbeta delta\n"
        up = mgr.stage_upload("real_note.txt", up_bytes)
        assert up.origin == "uploaded"
        assert up.size_bytes == len(up_bytes)
        assert up.token_count_preview == 5

        # Reject invalid uploads.
        for bad_name, bad_data in (
            ("../escape.txt", b"hello\n"),
            ("evil.exe", b"hello\n"),
            ("empty.txt", b""),
            ("binary.txt", b"abc\x00def"),
            ("bad_utf8.txt", b"\xff\xfe\xfd"),
            ("too_big.txt", b"a\n" * (MAX_TEXT_DATASET_BYTES // 2 + 10)),
        ):
            with pytest.raises(DatasetValidationError):
                mgr.stage_upload(bad_name, bad_data)
    finally:
        mgr.cleanup()


def test_dashboard_without_coordinator_shows_unavailable_and_no_mock_data() -> None:
    secret = "NEVER-EXPOSE-ADMIN-TOKEN-123456789"
    cfg = DashboardConfig(
        host="127.0.0.1",
        port=18690,
        coordinator_worker_port=18698,
        coordinator_admin_port=18699,
        admin_token=secret,
    )
    server, state = create_dashboard_server(cfg)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen("http://127.0.0.1:18690/", timeout=5) as r:
            html_text = r.read().decode("utf-8")
            assert secret not in html_text
            assert "DEMO DATA" not in html_text
            assert "X-Coordinator-Token" not in html_text
            assert "localStorage" not in html_text
            assert r.headers.get("X-Frame-Options") == "DENY"
            assert r.headers.get("Content-Security-Policy")

        # No demo endpoint exists anymore.
        c_demo, _ = _req("http://127.0.0.1:18690/api/dashboard/demo")
        assert c_demo == 404

        code, st = _req("http://127.0.0.1:18690/api/dashboard/state")
        assert code == 200
        assert st["coordinator"]["worker_listener_ok"] is False
        assert st["coordinator"]["admin_listener_ok"] is False
        assert st["tasks"] == []
        assert st["events"] == []
        assert st["android_worker"]["node"] is None
        assert st["benchmarks"]["modes"]["windows"]["status"] == "not_run"
        assert secret not in json.dumps(st)

        # Bad Host & Origin rejected.
        c_host, _ = _req("http://127.0.0.1:18690/api/dashboard/state", headers={"Host": "evil.example"})
        assert c_host == 403
        c_orig, _ = _req("http://127.0.0.1:18690/api/dashboard/state", headers={"Origin": "http://evil.example"})
        assert c_orig == 403
    finally:
        state.shutdown()
        server.shutdown()
        server.server_close()
        t.join(timeout=5)


def test_dashboard_end_to_end_real_windows_fixture_android_cancel_and_validation(tmp_path: Path) -> None:
    admin_token = "dash-e2e-admin-token-0123456789abcdef"
    w_port = _pick_free_port()
    a_port = _pick_free_port()
    d_port = _pick_free_port()
    cfg = CoordinatorConfig(
        database_path=tmp_path / "dash_e2e.sqlite3",
        admin_token=admin_token,
        host="127.0.0.1",
        port=w_port,
        admin_host="127.0.0.1",
        admin_port=a_port,
        usb_auto_monitor=False,
        general_rate_limit=2000,
        admin_auth_rate_limit=1000,
    )
    rt = build_runtime(cfg)
    w_app = create_worker_app(rt, manage_shutdown=False)
    a_app = create_admin_app(rt, manage_shutdown=False)
    w_srv = uvicorn.Server(uvicorn.Config(w_app, host="127.0.0.1", port=w_port, log_level="error", server_header=False))
    a_srv = uvicorn.Server(uvicorn.Config(a_app, host="127.0.0.1", port=a_port, log_level="error", server_header=False))
    wt = threading.Thread(target=w_srv.run, daemon=True)
    at = threading.Thread(target=a_srv.run, daemon=True)
    wt.start()
    at.start()

    d_cfg = DashboardConfig(
        host="127.0.0.1",
        port=d_port,
        coordinator_worker_port=w_port,
        coordinator_admin_port=a_port,
        admin_token=admin_token,
    )
    d_srv, d_state = create_dashboard_server(d_cfg)
    dt = threading.Thread(target=d_srv.serve_forever, daemon=True)
    dt.start()

    try:
        _wait_health(w_port)
        _wait_health(a_port)
        _wait_health(d_port)

        base = f"http://127.0.0.1:{d_port}"
        # 1. Load real Iris CSV dataset via dashboard API.
        c, sel = _req(f"{base}/api/dashboard/datasets/select", "POST", {"dataset_name": "iris.csv"})
        assert c == 200 and sel["active"]["size_bytes"] == 4551

        # 2. Reject unsupported handler & bad uploads.
        c_bad_h, _ = _req(f"{base}/api/dashboard/tasks/submit", "POST", {"mode": "windows", "handler_id": "evil.exec", "handler_version": "1.0.0"})
        assert c_bad_h == 400
        c_bad_up, _ = _req(
            f"{base}/api/dashboard/datasets/upload",
            "POST",
            {"filename": "bad.sh", "content_b64": base64.b64encode(b"echo hi").decode("ascii")},
        )
        assert c_bad_up == 400

        # 3. With NO workers connected, all three modes MUST be blocked.
        for mode in ("windows", "android", "distributed"):
            c_blk, blk = _req(f"{base}/api/dashboard/tasks/submit", "POST", {"mode": mode, "chunk_max_bytes": 1024})
            assert c_blk == 409, f"Expected 409 for {mode} without workers, got {c_blk}: {blk}"

        # 4. Start real local Windows subprocess worker & execute real Iris CSV task (Windows-only).
        c_ws, _ = _req(f"{base}/api/dashboard/worker/start", "POST")
        assert c_ws == 200
        c_sub, sub = _req(f"{base}/api/dashboard/tasks/submit", "POST", {"mode": "windows", "chunk_max_bytes": 1200})
        assert c_sub == 201, sub
        tid_win = sub["task"]["task_id"]
        assert admin_token not in json.dumps(sub)

        detail = None
        for _ in range(120):
            _, detail = _req(f"{base}/api/dashboard/tasks/{tid_win}")
            if detail["task"]["status"] in ("COMPLETED", "FAILED", "CANCELLED", "EXPIRED"):
                break
            time.sleep(0.25)
        assert detail is not None and detail["task"]["status"] == "COMPLETED", detail
        assert detail["verified"] is True
        assert detail["aggregated_result"]["reconstructed_sha256"] == sel["active"]["sha256"]
        assert detail["aggregated_result"]["line_count"] == 151

        # Verify download endpoint returns real attachment JSON.
        with urllib.request.urlopen(f"{base}/api/dashboard/tasks/{tid_win}/result/download", timeout=5) as r:
            assert r.status == 200
            assert "attachment;" in (r.headers.get("Content-Disposition") or "")
            dl = json.loads(r.read().decode("utf-8"))
            assert dl["verified"] is True

        # 5. Cancellation flow on a second task.
        _, sub2 = _req(f"{base}/api/dashboard/tasks/submit", "POST", {"mode": "windows", "chunk_max_bytes": 1024})
        tid_cancel = sub2["task"]["task_id"]
        c_can, can = _req(f"{base}/api/dashboard/tasks/{tid_cancel}/cancel", "POST")
        assert c_can == 200 and can["task"]["status"] in ("CANCELLED", "COMPLETED")

        # 6. Automated test fixture Android peer (NOT physical device) verifies distributed mode check.
        # Pair fixture Android node and confirm state sees android_worker.node.
        _, pr = _req(
            f"http://127.0.0.1:{w_port}/api/v1/pair/request",
            "POST",
            {"node": {"node_id": "android-fixture-test", "display_name": "Fixture", "role": "worker", "agent_version": "0.1.0", "protocol_version": "1.0.0"}},
        )
        _req(
            f"http://127.0.0.1:{a_port}/api/v1/pair/confirm",
            "POST",
            {"request_id": pr["request_id"], "node_id": "android-fixture-test", "approve": True, "verification_code": pr["verification_code"]},
            {"X-Coordinator-Token": admin_token},
        )
        _, cl = _req(
            f"http://127.0.0.1:{w_port}/api/v1/pair/claim",
            "POST",
            {"request_id": pr["request_id"], "node_id": "android-fixture-test", "claim_token": pr["claim_token"]},
        )
        and_tok = cl["access_token"]
        # Submit an android-only task directly via coordinator and execute with TextWordCountHandler (fixture test).
        c_and_task, and_task = _req(
            f"http://127.0.0.1:{a_port}/api/v1/tasks",
            "POST",
            {
                "handler_id": TEXT_WORDCOUNT_HANDLER_ID,
                "handler_version": TEXT_WORDCOUNT_HANDLER_VERSION,
                "parameters": {
                    "dataset_name": "iris.csv",
                    "dataset_sha256": sel["active"]["sha256"],
                    "text": Path("tools/dashboard/datasets/iris.csv").read_text(encoding="utf-8"),
                    "chunk_max_bytes": 1500,
                },
                "unit_target_roles": ["android"] * len(
                    TextWordCountHandler().partition(
                        {
                            "dataset_name": "iris.csv",
                            "dataset_sha256": sel["active"]["sha256"],
                            "text": Path("tools/dashboard/datasets/iris.csv").read_text(encoding="utf-8"),
                            "chunk_max_bytes": 1500,
                        }
                    )
                ),
            },
            {"X-Coordinator-Token": admin_token},
        )
        assert c_and_task == 201
        handler = TextWordCountHandler()
        while True:
            _, claim = _req(
                f"http://127.0.0.1:{w_port}/api/v1/work/claim",
                "POST",
                {
                    "supported_handlers": [{"handler_id": TEXT_WORDCOUNT_HANDLER_ID, "handler_version": TEXT_WORDCOUNT_HANDLER_VERSION}],
                    "worker_role_tag": "android",
                },
                {"Authorization": f"Bearer {and_tok}"},
            )
            a = claim.get("assignment")
            if a is None:
                break
            out, sha = handler.execute_unit(a["payload"])
            _req(
                f"http://127.0.0.1:{w_port}/api/v1/work/result",
                "POST",
                {
                    "task_id": a["task_id"],
                    "work_unit_id": a["work_unit_id"],
                    "attempt_id": a["attempt_id"],
                    "handler_id": TEXT_WORDCOUNT_HANDLER_ID,
                    "handler_version": TEXT_WORDCOUNT_HANDLER_VERSION,
                    "status": "completed",
                    "output": out,
                    "output_sha256": sha,
                    "duration_ms": 1,
                },
                {"Authorization": f"Bearer {and_tok}"},
            )
        _, and_detail = _req(f"{base}/api/dashboard/tasks/{and_task['task']['task_id']}")
        assert and_detail["task"]["status"] == "COMPLETED"
        assert and_detail["aggregated_result"]["result_sha256"] == detail["aggregated_result"]["result_sha256"]

        # Verify benchmark summary records only real measured windows run (android/distributed still not_run via dashboard submit).
        _, b_sum = _req(f"{base}/api/dashboard/benchmarks")
        assert b_sum["modes"]["windows"]["valid_count"] >= 1
        assert b_sum["all_three_valid"] is False
        assert b_sum["fastest_mode"] is None
    finally:
        d_state.shutdown()
        d_srv.shutdown()
        d_srv.server_close()
        w_srv.should_exit = True
        a_srv.should_exit = True
        dt.join(timeout=5)
        wt.join(timeout=5)
        at.join(timeout=5)


def test_dashboard_state_coalescing_terminal_cache_429_backoff_and_dedupe() -> None:
    """Verify dashboard never amplifies coordinator 429s and survives handler errors."""
    from unittest.mock import patch
    from tools.dashboard.server import DashboardAppState

    calls: list[str] = []
    mode = {"status": 200}

    def _fake_http(host, port, method, path, **kwargs):
        calls.append(f"{method} {path}")
        if port == 18798:
            if path == "/api/v1/handshake":
                return 200, {"coordinator_id": "test-coord"}, {}
            if path == "/api/v1/handlers":
                return 200, {"items": [{"handler_id": TEXT_WORDCOUNT_HANDLER_ID, "handler_version": TEXT_WORDCOUNT_HANDLER_VERSION}]}, {}
        if mode["status"] == 429:
            return 429, {"error": {"code": "rate_limit_exceeded", "message": "slow down"}}, {"retry-after": "7"}
        if path == "/api/v1/admin/snapshot":
            return 200, {"coordinator_id": "test-coord", "instance_id": "inst-1", "nodes": [{"node_id": "win-1", "connected": True, "session_active": True, "status": "available"}]}, {}
        if path.startswith("/api/v1/tasks?"):
            return 200, {"tasks": [{"task_id": "t-done", "status": "COMPLETED", "total_units": 1, "completed_units": 1, "failed_units": 0}]}, {}
        if path.startswith("/api/v1/events/recent"):
            return 200, {"events": []}, {}
        if path == "/api/v1/tasks/t-done":
            return 200, {"task": {"task_id": "t-done", "status": "COMPLETED", "total_units": 1, "completed_units": 1, "failed_units": 0}, "units": [{"status": "COMPLETED", "attempt_count": 1}], "aggregated_result": {"result_sha256": "sha256:" + "a" * 64}}, {}
        if path == "/api/v1/tasks" and method == "POST":
            return 201, {"task": {"task_id": "t-new", "status": "QUEUED", "total_units": 1, "completed_units": 0, "failed_units": 0}, "units": [{"work_unit_id": "u0", "status": "QUEUED"}]}, {}
        return 404, {}, {}

    cfg = DashboardConfig(
        host="127.0.0.1",
        port=18795,
        coordinator_worker_port=18798,
        coordinator_admin_port=18799,
        admin_token="test-admin-token-0123456789",
    )
    app_state = DashboardAppState(cfg)
    with patch("tools.dashboard.server._http_call", side_effect=_fake_http):
        # 1. Coalescing: 5 rapid state fetches hit admin endpoints ONCE each (not 5x).
        for _ in range(5):
            st = app_state.fetch_coordinator_state()
            assert st["coordinator"]["admin_listener_ok"] is True
        admin_hits = [c for c in calls if "admin/snapshot" in c]
        assert len(admin_hits) == 1

        # 2. Terminal task cache: 5 repeated fetches of COMPLETED task hit coordinator ONCE.
        for _ in range(5):
            code, d = app_state.fetch_task_detail("t-done")
            assert code == 200 and d["task"]["status"] == "COMPLETED"
        assert sum(1 for c in calls if c == "GET /api/v1/tasks/t-done") == 1

        # 3. Duplicate submission prevention with idempotency_key.
        app_state.datasets.select_sample("iris.csv")
        c1, r1 = app_state.submit_dataset_task({"mode": "windows", "chunk_max_bytes": 8192, "idempotency_key": "idem-ui-1234"})
        c2, r2 = app_state.submit_dataset_task({"mode": "windows", "chunk_max_bytes": 8192, "idempotency_key": "idem-ui-1234"})
        assert c1 == 201 and c2 == 201 and r1["task"]["task_id"] == r2["task"]["task_id"]
        assert sum(1 for c in calls if c == "POST /api/v1/tasks") == 1

        # 4. Coordinator 429 triggers Retry-After backoff so repeated calls do NOT hit coordinator.
        mode["status"] = 429
        calls.clear()
        code_429, err_429 = app_state.fetch_task_detail("t-active-429")
        assert code_429 == 429 and err_429["retry_after_seconds"] == 7
        hits_after_first = len(calls)
        code_429_2, err_429_2 = app_state.fetch_task_detail("t-active-429")
        assert code_429_2 == 429 and err_429_2["retry_after_seconds"] >= 1
        assert len(calls) == hits_after_first  # Zero extra coordinator hits during backoff!
    app_state.shutdown()


def test_dashboard_survives_handler_exception_and_js_polling_guards() -> None:
    from unittest.mock import patch

    cfg = DashboardConfig(
        host="127.0.0.1",
        port=18796,
        coordinator_worker_port=18798,
        coordinator_admin_port=18799,
        admin_token=None,
    )
    server, state = create_dashboard_server(cfg)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # 1. Unexpected exception inside state handler returns 500 JSON without killing server.
        with patch.object(state, "fetch_coordinator_state", side_effect=RuntimeError("boom")):
            code, err = _req("http://127.0.0.1:18796/api/dashboard/state")
            assert code == 500 and err["error"] == "internal_dashboard_error"
        h_code, _ = _req("http://127.0.0.1:18796/health")
        assert h_code == 200

        # 2. Verify UI JS uses non-overlapping polling, Retry-After, and unload cleanup.
        with urllib.request.urlopen("http://127.0.0.1:18796/", timeout=5) as r:
            html_text = r.read().decode("utf-8")
        assert "setInterval(" not in html_text
        assert "Retry-After" in html_text
        assert "beforeunload" in html_text
        assert "pagehide" in html_text
        assert "visibilitychange" in html_text
        assert "submitInFlight" in html_text
        assert "TERMINAL_STATES" in html_text
    finally:
        state.shutdown()
        server.shutdown()
        server.server_close()
        t.join(timeout=5)


def test_dashboard_admin_token_can_be_set_and_cleared_in_page_without_leaking(tmp_path: Path) -> None:
    valid_token = "in-page-valid-admin-token-0123456789"
    bad_token = "in-page-wrong-admin-token-0123456789"

    # Spin up an isolated temp coordinator with valid_token.
    coord_w = _pick_free_port()
    coord_a = _pick_free_port()
    dash_p = _pick_free_port()
    coord_cfg = CoordinatorConfig(
        database_path=tmp_path / "coord.sqlite3",
        admin_token=valid_token,
        host="127.0.0.1",
        port=coord_w,
        admin_host="127.0.0.1",
        admin_port=coord_a,
        usb_auto_monitor=False,
    )
    runtime = build_runtime(coord_cfg)
    w_server = uvicorn.Server(uvicorn.Config(create_worker_app(runtime, manage_shutdown=False), host="127.0.0.1", port=coord_w, log_level="error"))
    a_server = uvicorn.Server(uvicorn.Config(create_admin_app(runtime, manage_shutdown=False), host="127.0.0.1", port=coord_a, log_level="error"))
    wt = threading.Thread(target=w_server.run, daemon=True)
    at = threading.Thread(target=a_server.run, daemon=True)
    wt.start()
    at.start()

    dash_cfg = DashboardConfig(
        host="127.0.0.1",
        port=dash_p,
        coordinator_worker_port=coord_w,
        coordinator_admin_port=coord_a,
        admin_token=None,  # Start with NO CLI token!
    )
    server, _state = create_dashboard_server(dash_cfg)
    dt = threading.Thread(target=server.serve_forever, daemon=True)
    dt.start()
    try:
        _wait_health(coord_w)
        _wait_health(coord_a)
        _wait_health(dash_p)

        # 1. Initially unconfigured; HTML has password input and no localStorage usage.
        with urllib.request.urlopen(f"http://127.0.0.1:{dash_p}/", timeout=5) as r:
            html_text = r.read().decode("utf-8")
        assert 'id="admin-token-input"' in html_text
        assert 'type="password"' in html_text
        assert "localStorage" not in html_text
        assert "sessionStorage" not in html_text

        s_code, st0 = _req(f"http://127.0.0.1:{dash_p}/api/dashboard/state")
        assert s_code == 200
        assert st0["coordinator"]["admin_token_configured"] is False
        assert st0["coordinator"]["admin_listener_ok"] is False

        # 2. Invalid format (empty / too short / control char) rejected with 400.
        for invalid in ("", "   ", "short", "bad\ntoken-0123456789"):
            c, _ = _req(f"http://127.0.0.1:{dash_p}/api/dashboard/admin-token", method="POST", body={"token": invalid})
            assert c == 400

        # 3. Wrong token rejected with 401 and never echoed back.
        c_bad, r_bad = _req(f"http://127.0.0.1:{dash_p}/api/dashboard/admin-token", method="POST", body={"token": bad_token})
        assert c_bad == 401
        assert r_bad["configured"] is False
        assert r_bad["verified"] is False
        assert bad_token not in json.dumps(r_bad)

        # 4. Valid token accepted, verified, never echoed in POST or GET state/HTML.
        c_ok, r_ok = _req(f"http://127.0.0.1:{dash_p}/api/dashboard/admin-token", method="POST", body={"token": valid_token})
        assert c_ok == 200
        assert r_ok["configured"] is True
        assert r_ok["verified"] is True
        assert valid_token not in json.dumps(r_ok)

        s_code2, st1 = _req(f"http://127.0.0.1:{dash_p}/api/dashboard/state")
        assert s_code2 == 200
        assert st1["coordinator"]["admin_token_configured"] is True
        assert st1["coordinator"]["admin_listener_ok"] is True
        assert valid_token not in json.dumps(st1)

        # 5. A wrong token submitted later does NOT overwrite the working token.
        c_bad2, r_bad2 = _req(f"http://127.0.0.1:{dash_p}/api/dashboard/admin-token", method="POST", body={"token": bad_token})
        assert c_bad2 == 401
        assert r_bad2["configured"] is True
        assert r_bad2["verified"] is False

        # 6. Clear removes token from server memory.
        c_clr, r_clr = _req(f"http://127.0.0.1:{dash_p}/api/dashboard/admin-token/clear", method="POST", body={})
        assert c_clr == 200
        assert r_clr["configured"] is False
        s_code3, st2 = _req(f"http://127.0.0.1:{dash_p}/api/dashboard/state")
        assert s_code3 == 200
        assert st2["coordinator"]["admin_token_configured"] is False
        assert st2["coordinator"]["admin_listener_ok"] is False
    finally:
        _state.shutdown()
        server.shutdown()
        server.server_close()
        w_server.should_exit = True
        a_server.should_exit = True
        wt.join(timeout=5)
        at.join(timeout=5)
        dt.join(timeout=5)


def test_dashboard_admin_token_preservation_csrf_content_type_and_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client
    import tools.dashboard.server as dash_srv

    existing_token = "existing-valid-admin-token-0123456789"
    new_candidate = "unreachable-candidate-token-0123456789"
    replacement_token = "replacement-valid-token-0123456789"

    dash_cfg = DashboardConfig(
        host="127.0.0.1",
        port=18839,
        coordinator_worker_port=18830,
        coordinator_admin_port=18831,
        admin_token=None,
    )
    server, state = create_dashboard_server(dash_cfg)
    dt = threading.Thread(target=server.serve_forever, daemon=True)
    dt.start()

    def _raw_post(path: str, body_bytes: bytes, headers: dict[str, str]) -> tuple[int, dict[str, Any], dict[str, str]]:
        conn = http.client.HTTPConnection("127.0.0.1", 18839, timeout=5)
        try:
            conn.request("POST", path, body=body_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, (json.loads(raw) if raw else {}), hdrs
        finally:
            conn.close()

    try:
        _wait_health(18839)

        # 1. Missing Content-Type & wrong Content-Type rejected with 415 on set and clear.
        for path in ("/api/dashboard/admin-token", "/api/dashboard/admin-token/clear"):
            code_miss, _, _ = _raw_post(path, b"{}", {"Host": "127.0.0.1:18839"})
            assert code_miss == 415
            code_wrong, _, _ = _raw_post(
                path, b"token=abc", {"Host": "127.0.0.1:18839", "Content-Type": "text/plain"}
            )
            assert code_wrong == 415

        # 2. Malformed JSON rejected with 400.
        code_bad_json, _, _ = _raw_post(
            "/api/dashboard/admin-token",
            b"{not-json",
            {"Host": "127.0.0.1:18839", "Content-Type": "application/json"},
        )
        assert code_bad_json == 400

        # 3. Host, Origin, Origin: null, and Sec-Fetch-Site checks (repeated to guard against WinError 10053 RST).
        for _ in range(5):
            for hdrs in (
                {"Host": "evil.example:18839", "Content-Type": "application/json"},
                {"Host": "127.0.0.1:18839", "Origin": "https://evil.example", "Content-Type": "application/json"},
                {"Host": "127.0.0.1:18839", "Origin": "null", "Content-Type": "application/json"},
                {"Host": "127.0.0.1:18839", "Sec-Fetch-Site": "cross-site", "Content-Type": "application/json"},
                {"Host": "127.0.0.1:18839", "Sec-Fetch-Site": "same-site", "Content-Type": "application/json"},
            ):
                c, _, _ = _raw_post("/api/dashboard/admin-token/clear", b"{}", hdrs)
                assert c == 403

        # same-origin & none allowed on clear.
        for sfs in ("same-origin", "none"):
            c, _, _ = _raw_post(
                "/api/dashboard/admin-token/clear",
                b"{}",
                {"Host": "127.0.0.1:18839", "Sec-Fetch-Site": sfs, "Content-Type": "application/json; charset=utf-8"},
            )
            assert c == 200

        # 4. No configured token + unreachable listener stores candidate unverified (200).
        def _unreachable(*_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionRefusedError("listener down")

        monkeypatch.setattr(dash_srv, "_http_call", _unreachable)
        c0, r0, _ = _raw_post(
            "/api/dashboard/admin-token",
            json.dumps({"token": existing_token}).encode("utf-8"),
            {"Host": "127.0.0.1:18839", "Content-Type": "application/json"},
        )
        assert c0 == 200
        assert r0["configured"] is True
        assert r0["verified"] is False
        assert state.config.admin_token == existing_token
        assert state._admin_token_verified is False
        assert existing_token not in json.dumps(r0)
        s0, st_unv = _req("http://127.0.0.1:18839/api/dashboard/state")
        assert s0 == 200
        assert st_unv["coordinator"]["admin_token_configured"] is True
        assert st_unv["coordinator"]["admin_token_verified"] is False

        # 5. Existing token + unreachable listener MUST preserve existing token (503).
        c1, r1, _ = _raw_post(
            "/api/dashboard/admin-token",
            json.dumps({"token": new_candidate}).encode("utf-8"),
            {"Host": "127.0.0.1:18839", "Content-Type": "application/json"},
        )
        assert c1 == 503
        assert r1["configured"] is True
        assert r1["verified"] is False
        assert r1["preserved_existing"] is True
        assert state.config.admin_token == existing_token
        assert new_candidate not in json.dumps(r1)
        assert existing_token not in json.dumps(r1)

        # 6. Existing token + valid replacement succeeds and updates in-memory token.
        monkeypatch.setattr(
            dash_srv,
            "_http_call",
            lambda *_a, **_kw: (200, {"coordinator_id": "windows-coordinator", "instance_id": "inst-1"}, {}),
        )
        c2, r2, _ = _raw_post(
            "/api/dashboard/admin-token",
            json.dumps({"token": replacement_token}).encode("utf-8"),
            {"Host": "127.0.0.1:18839", "Content-Type": "application/json; charset=utf-8"},
        )
        assert c2 == 200
        assert r2["configured"] is True
        assert r2["verified"] is True
        assert state.config.admin_token == replacement_token
        assert state._admin_token_verified is True
        assert replacement_token not in json.dumps(r2)

        # 7. Repeated invalid token submissions trigger local 429 throttle with Retry-After.
        monkeypatch.setattr(dash_srv, "_http_call", lambda *_a, **_kw: (401, {}, {}))
        for _ in range(5):
            ci, ri, _ = _raw_post(
                "/api/dashboard/admin-token",
                json.dumps({"token": "wrong-candidate-token-0123456789"}).encode("utf-8"),
                {"Host": "127.0.0.1:18839", "Content-Type": "application/json"},
            )
            assert ci == 401
            assert state.config.admin_token == replacement_token
            assert "wrong-candidate-token-0123456789" not in json.dumps(ri)
        cth, rth, hth = _raw_post(
            "/api/dashboard/admin-token",
            json.dumps({"token": replacement_token}).encode("utf-8"),
            {"Host": "127.0.0.1:18839", "Content-Type": "application/json"},
        )
        assert cth == 429
        assert rth["retry_after_seconds"] >= 1
        assert int(hth["retry-after"]) >= 1

        # 8. Finding #7: Chunked Transfer-Encoding, negative Content-Length, and oversized Content-Length rejected cleanly.
        conn_ch = http.client.HTTPConnection("127.0.0.1", 18839, timeout=5)
        try:
            payload = b'{"token":"abcdef0123456789"}'
            chunked = f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n0\r\n\r\n"
            conn_ch.request(
                "POST",
                "/api/dashboard/admin-token",
                body=chunked,
                headers={"Host": "127.0.0.1:18839", "Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            )
            rch = conn_ch.getresponse()
            bch = rch.read().decode("utf-8")
            assert rch.status == 400
            assert "Transfer-Encoding" in bch
        finally:
            conn_ch.close()

        c_neg, _, _ = _raw_post(
            "/api/dashboard/admin-token",
            b"",
            {"Host": "127.0.0.1:18839", "Content-Type": "application/json", "Content-Length": "-5"},
        )
        assert c_neg == 400

        c_big, _, h_big = _raw_post(
            "/api/dashboard/admin-token",
            b"",
            {"Host": "127.0.0.1:18839", "Content-Type": "application/json", "Content-Length": "9999999"},
        )
        assert c_big == 400
        assert h_big.get("connection") == "close"

        # 9. Finding #8: Terminal task trace response is cached in DashboardAppState.
        trace_calls = {"n": 0}

        def _fake_trace(*_args: Any, **_kwargs: Any) -> Any:
            trace_calls["n"] += 1
            return (
                200,
                {
                    "task_id": "task-cached-1",
                    "trace_count": 1,
                    "total_trace_count": 1,
                    "truncated": False,
                    "summary": {"cancelled": False},
                    "per_unit": [],
                    "traces": [{"stage": "task.completed"}],
                },
                {},
            )

        monkeypatch.setattr(dash_srv, "_http_call", _fake_trace)
        state._admin_backoff_until = 0.0
        state.config.admin_token = replacement_token
        t1_c, _ = state.fetch_task_trace("task-cached-1")
        t2_c, _ = state.fetch_task_trace("task-cached-1")
        assert t1_c == 200 and t2_c == 200
        assert trace_calls["n"] == 1
    finally:
        state.shutdown()
        server.shutdown()
        server.server_close()
        dt.join(timeout=5)
