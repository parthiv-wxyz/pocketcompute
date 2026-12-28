"""Tests for the Stage 4.1 benchmark runner and temporary DEMO/LIVE dashboard."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from scripts.benchmark_stage4 import (
    DEFAULT_PARAMS,
    build_unit_target_roles,
    compute_comparison_metrics,
    compute_reference_mandelbrot,
    summarize_mode_runs,
    validate_benchmark_config,
)
from tools.dashboard.server import DashboardConfig, build_live_payload, create_dashboard_server


def test_benchmark_config_roles_and_comparison_metrics() -> None:
    validate_benchmark_config(DEFAULT_PARAMS, ["windows", "android", "distributed"], reps=3, warmup=1)
    with pytest.raises(ValueError):
        validate_benchmark_config(DEFAULT_PARAMS, ["invalid"], reps=3, warmup=1)
    with pytest.raises(ValueError):
        validate_benchmark_config(DEFAULT_PARAMS, ["windows"], reps=0, warmup=0)

    assert build_unit_target_roles("windows", 4) == ["windows", "windows", "windows", "windows"]
    assert build_unit_target_roles("android", 4) == ["android", "android", "android", "android"]
    assert build_unit_target_roles("distributed", 4) == ["any", "any", "any", "any"]

    runs = [
        {"mode": "windows", "is_warmup": True, "status": "COMPLETED", "validation_status": "VALID", "total_elapsed_ms": 9999.0, "windows_tile_count": 16, "android_tile_count": 0},
        {"mode": "windows", "is_warmup": False, "status": "COMPLETED", "validation_status": "VALID", "total_elapsed_ms": 100.0, "windows_tile_count": 16, "android_tile_count": 0},
        {"mode": "windows", "is_warmup": False, "status": "COMPLETED", "validation_status": "VALID", "total_elapsed_ms": 120.0, "windows_tile_count": 16, "android_tile_count": 0},
        {"mode": "android", "is_warmup": False, "status": "COMPLETED", "validation_status": "VALID", "total_elapsed_ms": 200.0, "windows_tile_count": 0, "android_tile_count": 16},
        {"mode": "distributed", "is_warmup": False, "status": "COMPLETED", "validation_status": "VALID", "total_elapsed_ms": 150.0, "windows_tile_count": 10, "android_tile_count": 6},
    ]
    summaries = {m: summarize_mode_runs(runs, m) for m in ("windows", "android", "distributed")}
    # Warm-up run must be excluded from median.
    assert summaries["windows"]["measured_runs"] == 2
    assert summaries["windows"]["warmup_runs"] == 1
    assert summaries["windows"]["median_elapsed_ms"] == 110.0

    cmp = compute_comparison_metrics(summaries)
    assert cmp["all_three_modes_valid"] is True
    assert cmp["fastest_valid_mode"] == "windows"
    assert cmp["speedup_distributed_vs_windows"] == pytest.approx(110.0 / 150.0, rel=1e-3)
    assert cmp["speedup_distributed_vs_android"] == pytest.approx(200.0 / 150.0, rel=1e-3)
    assert cmp["distributed_improved_over_windows"] is False
    assert cmp["distributed_improved_over_android"] is True

    # Invalid hash run must prevent declaring a winner.
    bad_runs = list(runs) + [
        {"mode": "distributed", "is_warmup": False, "status": "COMPLETED", "validation_status": "INVALID", "total_elapsed_ms": 5.0, "windows_tile_count": 10, "android_tile_count": 6}
    ]
    bad_summaries = {m: summarize_mode_runs(bad_runs, m) for m in ("windows", "android", "distributed")}
    bad_cmp = compute_comparison_metrics(bad_summaries)
    assert bad_cmp["all_three_modes_valid"] is False
    assert bad_cmp["fastest_valid_mode"] is None


def test_benchmark_reference_deterministic() -> None:
    params = dict(DEFAULT_PARAMS, width=32, height=32, tile_width=16, tile_height=16, max_iterations=64)
    r1 = compute_reference_mandelbrot(params)
    r2 = compute_reference_mandelbrot(params)
    assert r1["result_sha256"] == r2["result_sha256"]
    assert r1["tile_count"] == 4


def test_dashboard_rejects_non_loopback_bind() -> None:
    with pytest.raises(ValueError):
        DashboardConfig(host="0.0.0.0")
    with pytest.raises(ValueError):
        DashboardConfig(coordinator_admin_host="192.168.1.50")


def test_dashboard_demo_live_isolation_headers_and_no_token_leak(tmp_path: Path) -> None:
    secret_token = "SUPER-SECRET-ADMIN-TOKEN-9999999999"
    cfg = DashboardConfig(
        host="127.0.0.1",
        port=18590,
        initial_mode="DEMO",
        coordinator_admin_host="127.0.0.1",
        coordinator_admin_port=18599,  # nothing listening here
        admin_token=secret_token,
        benchmark_file=tmp_path / "missing_bench.json",
    )
    server = create_dashboard_server(cfg)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. HTML renders with strict CSP nonce and never leaks admin token.
        with urllib.request.urlopen("http://127.0.0.1:18590/", timeout=5) as r:
            assert r.status == 200
            html_text = r.read().decode("utf-8")
            assert secret_token not in html_text
            assert "X-Coordinator-Token" not in html_text
            assert "localStorage" not in html_text
            assert "Content-Security-Policy" in r.headers
            assert r.headers.get("X-Frame-Options") == "DENY"
            assert r.headers.get("X-Content-Type-Options") == "nosniff"
            assert r.headers.get("Cache-Control") == "no-store"

        # 2. DEMO mode works standalone without coordinator and marks itself simulated.
        with urllib.request.urlopen("http://127.0.0.1:18590/api/dashboard/demo", timeout=5) as r:
            demo = json.loads(r.read().decode("utf-8"))
            assert demo["data_mode"] == "DEMO"
            assert demo["simulated"] is True
            assert "SIMULATED" in demo["banner"]
            assert any(x["status"] == "COMPLETED" for x in demo["runs"])
            assert any(x["status"] == "RUNNING" for x in demo["runs"])
            assert any(x["status"] in ("FAILED", "CANCELLED") for x in demo["runs"])
            assert secret_token not in json.dumps(demo)

        # 3. LIVE mode reports unavailable and NEVER substitutes demo values.
        with urllib.request.urlopen("http://127.0.0.1:18590/api/dashboard/live", timeout=5) as r:
            live = json.loads(r.read().decode("utf-8"))
            assert live["data_mode"] == "LIVE"
            assert live["simulated"] is False
            assert live["coordinator_connected"] is False
            assert live["runs"] == []
            assert live["devices"]["windows"] is None
            assert live["devices"]["android"] is None
            assert live["comparison"] == {}
            assert secret_token not in json.dumps(live)

        # 4. Bad Host and cross-origin rejected with 403.
        bad_host = urllib.request.Request("http://127.0.0.1:18590/api/dashboard/demo", headers={"Host": "evil.example"})
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_host, timeout=5)
        assert exc_info.value.code == 403

        bad_origin = urllib.request.Request("http://127.0.0.1:18590/api/dashboard/demo", headers={"Origin": "http://evil.example"})
        with pytest.raises(urllib.error.HTTPError) as exc_info2:
            urllib.request.urlopen(bad_origin, timeout=5)
        assert exc_info2.value.code == 403

        # 5. Live mode with no token configured reports unavailable explicitly.
        no_tok_payload = build_live_payload(
            DashboardConfig(host="127.0.0.1", port=18591, admin_token=None, benchmark_file=tmp_path / "none.json")
        )
        assert no_tok_payload["coordinator_connected"] is False
        assert "No server-side admin token" in (no_tok_payload["unavailable_reason"] or "")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
