"""Repeatable Stage 4.1 benchmark runner for Q28 Mandelbrot execution.

Compares three execution modes using identical workload parameters, tile
dimensions, handler version, output representation, and SHA-256 verification:

  1. windows     - all tiles restricted to the Windows local worker
  2. android     - all tiles restricted to the Android worker
  3. distributed - tiles eligible for both workers (target_role='any')

Usage (Windows-only against isolated temp coordinator, leaves live DB untouched):
  .\\.venv\\Scripts\\python.exe -m scripts.benchmark_stage4 --modes windows --isolated --reps 3

Usage (against running dual-listener coordinator with connected Android device):
  .\\.venv\\Scripts\\python.exe -m scripts.benchmark_stage4 \\
      --modes windows,android,distributed \\
      --admin-token-file <path> \\
      --android-node-id <node_id> \\
      --reps 3 --warmup 1
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import secrets
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import uvicorn

from services.coordinator.app import build_runtime, create_admin_app, create_worker_app
from services.coordinator.config import CoordinatorConfig
from services.execution import MandelbrotFixedPointHandler
from services.worker import WindowsLocalWorker, WorkerClientConfig
from shared.protocol.workloads import MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION

VALID_MODES = ("windows", "android", "distributed")
DEFAULT_PARAMS: dict[str, Any] = {
    "width": 128,
    "height": 128,
    "center_x_q28": -134_217_728,  # -0.5 in Q28
    "center_y_q28": 0,
    "pixel_step_q28": 6_291_456,   # 3.0 / 128
    "max_iterations": 256,
    "tile_width": 32,
    "tile_height": 32,
}
DEFAULT_OUTPUT_PATH = Path("data/benchmarks/stage41_latest.json")
BENCHMARK_DISCLAIMER = (
    "Fixed-point Q28 Mandelbrot CPU tile benchmark only; not a general ML or GPU performance benchmark."
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def compute_reference_mandelbrot(params: dict[str, Any]) -> dict[str, Any]:
    handler = MandelbrotFixedPointHandler()
    units = handler.partition(params)
    t0 = time.monotonic()
    verified = []
    for unit in units:
        out, _ = handler.execute_unit(unit.payload)
        verified.append((unit.unit_index, out, "reference"))
    summary, _ = handler.aggregate("benchmark-reference", params, verified)
    elapsed_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
    return {
        "tile_count": summary.tile_count,
        "result_sha256": summary.result_sha256,
        "min_iterations": summary.min_iterations,
        "max_iterations_observed": summary.max_iterations_observed,
        "checksum_sum_u64": summary.checksum_sum_u64,
        "reference_elapsed_ms": round(elapsed_ms, 2),
    }


def validate_benchmark_config(params: dict[str, Any], modes: list[str], reps: int, warmup: int) -> None:
    if not modes:
        raise ValueError("At least one benchmark mode is required")
    for mode in modes:
        if mode not in VALID_MODES:
            raise ValueError(f"Unsupported benchmark mode: {mode!r} (expected one of {VALID_MODES})")
    if reps < 1 or reps > 20:
        raise ValueError("reps must be between 1 and 20")
    if warmup < 0 or warmup > 5:
        raise ValueError("warmup must be between 0 and 5")
    MandelbrotFixedPointHandler().validate_parameters(params)


def build_unit_target_roles(mode: str, tile_count: int) -> list[str]:
    if tile_count < 1:
        raise ValueError("tile_count must be positive")
    if mode == "windows":
        return ["windows"] * tile_count
    if mode == "android":
        return ["android"] * tile_count
    if mode == "distributed":
        # Benchmark-only neutral assignment: mark every tile eligible for either worker
        # without changing production coordinator assignment semantics.
        return ["any"] * tile_count
    raise ValueError(f"Unsupported mode: {mode!r}")


def sample_windows_telemetry() -> dict[str, float | None]:
    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        return {
            "windows_cpu_percent": round(float(psutil.cpu_percent(interval=0.05)), 2),
            "windows_memory_used_mb": round(float(vm.used) / (1024 * 1024), 2),
            "windows_memory_percent": round(float(vm.percent), 2),
        }
    except Exception:
        return {
            "windows_cpu_percent": None,
            "windows_memory_used_mb": None,
            "windows_memory_percent": None,
        }


def sample_android_telemetry(serial: str | None = None) -> dict[str, float | int | None]:
    cmd = ["adb"]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(["shell", "dumpsys", "battery"])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
        if res.returncode != 0:
            return {"android_battery_percent": None, "android_temp_c": None}
        level_match = re.search(r"^\s*level:\s*(\d+)", res.stdout, re.MULTILINE)
        temp_match = re.search(r"^\s*temperature:\s*(-?\d+)", res.stdout, re.MULTILINE)
        return {
            "android_battery_percent": int(level_match.group(1)) if level_match else None,
            "android_temp_c": round(int(temp_match.group(1)) / 10.0, 1) if temp_match else None,
        }
    except Exception:
        return {"android_battery_percent": None, "android_temp_c": None}


def summarize_mode_runs(runs: list[dict[str, Any]], mode: str) -> dict[str, Any]:
    measured = [r for r in runs if r.get("mode") == mode and not r.get("is_warmup")]
    valid = [r for r in measured if r.get("validation_status") == "VALID" and r.get("status") == "COMPLETED"]
    elapsed_vals = [float(r["total_elapsed_ms"]) for r in valid if r.get("total_elapsed_ms") is not None]
    win_tiles = [int(r.get("windows_tile_count", 0)) for r in valid]
    and_tiles = [int(r.get("android_tile_count", 0)) for r in valid]

    summary: dict[str, Any] = {
        "mode": mode,
        "measured_runs": len(measured),
        "valid_runs": len(valid),
        "failed_runs": len(measured) - len(valid),
        "warmup_runs": sum(1 for r in runs if r.get("mode") == mode and r.get("is_warmup")),
        "median_elapsed_ms": round(statistics.median(elapsed_vals), 2) if elapsed_vals else None,
        "min_elapsed_ms": round(min(elapsed_vals), 2) if elapsed_vals else None,
        "max_elapsed_ms": round(max(elapsed_vals), 2) if elapsed_vals else None,
        "stddev_elapsed_ms": round(statistics.stdev(elapsed_vals), 2) if len(elapsed_vals) >= 2 else None,
        "mean_windows_tiles": round(statistics.mean(win_tiles), 2) if win_tiles else 0.0,
        "mean_android_tiles": round(statistics.mean(and_tiles), 2) if and_tiles else 0.0,
        "all_hashes_valid": bool(valid) and len(valid) == len(measured),
    }
    return summary


def compute_comparison_metrics(mode_summaries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    win_med = mode_summaries.get("windows", {}).get("median_elapsed_ms")
    and_med = mode_summaries.get("android", {}).get("median_elapsed_ms")
    dist_med = mode_summaries.get("distributed", {}).get("median_elapsed_ms")

    def _safe_ratio(numerator: float | None, denominator: float | None) -> float | None:
        if numerator is None or denominator is None or denominator <= 0:
            return None
        return round(numerator / denominator, 4)

    def _rel_diff_pct(baseline: float | None, candidate: float | None) -> float | None:
        if baseline is None or candidate is None or baseline <= 0:
            return None
        return round(((candidate - baseline) / baseline) * 100.0, 2)

    valid_candidates = {
        mode: s["median_elapsed_ms"]
        for mode, s in mode_summaries.items()
        if s.get("valid_runs", 0) > 0 and s.get("all_hashes_valid") and s.get("median_elapsed_ms") is not None
    }
    fastest_mode = min(valid_candidates, key=lambda m: valid_candidates[m]) if len(valid_candidates) >= 2 else None
    all_three_valid = all(
        mode_summaries.get(m, {}).get("valid_runs", 0) > 0 and mode_summaries.get(m, {}).get("all_hashes_valid")
        for m in VALID_MODES
    )

    return {
        "speedup_distributed_vs_windows": _safe_ratio(win_med, dist_med),
        "speedup_distributed_vs_android": _safe_ratio(and_med, dist_med),
        "relative_diff_distributed_vs_windows_pct": _rel_diff_pct(win_med, dist_med),
        "relative_diff_distributed_vs_android_pct": _rel_diff_pct(and_med, dist_med),
        "fastest_valid_mode": fastest_mode if all_three_valid else None,
        "all_three_modes_valid": all_three_valid,
        "distributed_improved_over_windows": (
            (dist_med < win_med) if (dist_med is not None and win_med is not None and all_three_valid) else None
        ),
        "distributed_improved_over_android": (
            (dist_med < and_med) if (dist_med is not None and and_med is not None and all_three_valid) else None
        ),
    }


def _api(
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Host": f"127.0.0.1:{port}", "Accept": "application/json"}
    if raw is not None:
        hdrs["Content-Type"] = "application/json"
        hdrs["Content-Length"] = str(len(raw))
    if headers:
        hdrs.update(headers)
    conn.request(method, path, body=raw, headers=hdrs)
    resp = conn.getresponse()
    text = resp.read().decode("utf-8", errors="replace")
    conn.close()
    return resp.status, (json.loads(text) if text else {})


def _pair_temp_windows_worker(worker_port: int, admin_port: int, admin_token: str, node_id: str) -> str:
    admin_hdr = {"X-Coordinator-Token": admin_token}
    _api(admin_port, "DELETE", f"/api/v1/nodes/{node_id}", headers=admin_hdr)
    s, pr = _api(
        worker_port,
        "POST",
        "/api/v1/pair/request",
        body={
            "node": {
                "node_id": node_id,
                "display_name": "Windows Benchmark Worker",
                "role": "worker",
                "agent_version": "0.1.0",
                "protocol_version": "1.0.0",
            }
        },
    )
    if s != 201:
        raise RuntimeError(f"Windows worker pair request failed: HTTP {s} {pr}")
    s, cf = _api(
        admin_port,
        "POST",
        "/api/v1/pair/confirm",
        headers=admin_hdr,
        body={
            "request_id": pr["request_id"],
            "node_id": node_id,
            "approve": True,
            "verification_code": pr["verification_code"],
        },
    )
    if s != 200:
        raise RuntimeError(f"Windows worker pair confirm failed: HTTP {s} {cf}")
    s, cl = _api(
        worker_port,
        "POST",
        "/api/v1/pair/claim",
        body={
            "request_id": pr["request_id"],
            "node_id": node_id,
            "claim_token": pr["claim_token"],
        },
    )
    if s != 200:
        raise RuntimeError(f"Windows worker pair claim failed: HTTP {s} {cl}")
    return str(cl["access_token"])


def _run_single_benchmark(
    *,
    worker_port: int,
    admin_port: int,
    admin_token: str,
    fingerprint: str,
    mode: str,
    rep_index: int,
    is_warmup: bool,
    params: dict[str, Any],
    ref: dict[str, Any],
    windows_node_id: str | None,
    windows_token: str | None,
    android_node_id: str | None,
    adb_serial: str | None,
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    run_id = f"bench-{mode}-{'w' if is_warmup else 'm'}{rep_index}-{secrets.token_hex(4)}"
    started_at = _utc_iso()
    admin_hdr = {"X-Coordinator-Token": admin_token}
    tile_count = int(ref["tile_count"])
    roles = build_unit_target_roles(mode, tile_count)
    win_tel_before = sample_windows_telemetry()
    and_tel_before = sample_android_telemetry(adb_serial) if mode in ("android", "distributed") else {
        "android_battery_percent": None,
        "android_temp_c": None,
    }

    t_total_0 = time.monotonic()
    t_create_0 = t_total_0
    status_code, task_resp = _api(
        admin_port,
        "POST",
        "/api/v1/tasks",
        headers=admin_hdr,
        body={
            "handler_id": MANDELBROT_HANDLER_ID,
            "handler_version": MANDELBROT_HANDLER_VERSION,
            "parameters": params,
            "idempotency_key": run_id,
            "constraints": {"timeout_seconds": timeout_seconds, "lease_seconds": 60, "max_attempts": 3},
            "unit_target_roles": roles,
        },
    )
    task_create_ms = round((time.monotonic() - t_create_0) * 1000.0, 2)
    if status_code != 201:
        return {
            "run_id": run_id,
            "mode": mode,
            "repetition": rep_index,
            "is_warmup": is_warmup,
            "started_at": started_at,
            "ended_at": _utc_iso(),
            "status": "FAILED",
            "validation_status": "INVALID",
            "error": f"Task creation HTTP {status_code}: {task_resp}",
            "total_elapsed_ms": round((time.monotonic() - t_total_0) * 1000.0, 2),
            "task_creation_ms": task_create_ms,
            "total_tiles": tile_count,
            "completed_tiles": 0,
            "failed_tiles": 0,
            "windows_tile_count": 0,
            "android_tile_count": 0,
            "retry_count": 0,
            "cancellation_count": 0,
            "result_sha256": None,
            "reference_sha256": ref["result_sha256"],
        }

    task_id = str(task_resp["task"]["task_id"])
    win_exec_ms = 0.0
    win_worker: WindowsLocalWorker | None = None
    if mode in ("windows", "distributed") and windows_node_id and windows_token:
        win_worker = WindowsLocalWorker(
            WorkerClientConfig(
                base_url=f"http://127.0.0.1:{worker_port}",
                node_id=windows_node_id,
                access_token=windows_token,
                pinned_fingerprint_sha256=fingerprint,
            )
        )
        win_worker.register_handlers()

    detail: dict[str, Any] | None = None
    deadline = time.monotonic() + timeout_seconds + 10
    while time.monotonic() < deadline:
        if win_worker is not None:
            t_w0 = time.monotonic()
            win_res = win_worker.run_once()
            if win_res is not None:
                win_exec_ms += (time.monotonic() - t_w0) * 1000.0
                continue
        s, detail = _api(admin_port, "GET", f"/api/v1/tasks/{task_id}", headers=admin_hdr)
        if s == 429:
            time.sleep(2.0)
            continue
        if s == 200 and detail["task"]["status"] in ("COMPLETED", "FAILED", "CANCELLED", "EXPIRED"):
            break
        time.sleep(0.5 if mode == "windows" else 1.5)

    total_elapsed_ms = round((time.monotonic() - t_total_0) * 1000.0, 2)
    ended_at = _utc_iso()
    win_tel_after = sample_windows_telemetry()
    and_tel_after = sample_android_telemetry(adb_serial) if mode in ("android", "distributed") else {
        "android_battery_percent": None,
        "android_temp_c": None,
    }

    if detail is None:
        s, detail = _api(admin_port, "GET", f"/api/v1/tasks/{task_id}", headers=admin_hdr)
        if s != 200:
            detail = None

    if detail is None:
        return {
            "run_id": run_id,
            "task_id": task_id,
            "mode": mode,
            "repetition": rep_index,
            "is_warmup": is_warmup,
            "started_at": started_at,
            "ended_at": ended_at,
            "status": "FAILED",
            "validation_status": "INVALID",
            "error": "Could not retrieve final task detail",
            "total_elapsed_ms": total_elapsed_ms,
            "task_creation_ms": task_create_ms,
            "total_tiles": tile_count,
            "completed_tiles": 0,
            "failed_tiles": 0,
            "windows_tile_count": 0,
            "android_tile_count": 0,
            "retry_count": 0,
            "cancellation_count": 0,
            "result_sha256": None,
            "reference_sha256": ref["result_sha256"],
        }

    task = detail["task"]
    units = detail.get("units", [])
    agg = detail.get("aggregated_result")
    by_nodes = agg.get("executed_by_nodes", {}) if agg else {}
    win_count = int(by_nodes.get(windows_node_id, 0)) if windows_node_id else 0
    and_count = int(by_nodes.get(android_node_id, 0)) if android_node_id else 0
    retries = sum(max(0, int(u.get("attempt_count", 0)) - 1) for u in units)
    cancellations = sum(1 for u in units if u.get("status") == "CANCELLED")
    result_sha = agg.get("result_sha256") if agg else None
    is_valid = (
        task["status"] == "COMPLETED"
        and result_sha == ref["result_sha256"]
        and agg is not None
        and agg.get("checksum_sum_u64") == ref["checksum_sum_u64"]
        and (mode != "windows" or and_count == 0)
        and (mode != "android" or win_count == 0)
    )
    batt_before = and_tel_before.get("android_battery_percent")
    batt_after = and_tel_after.get("android_battery_percent")
    batt_consumed = (
        (int(batt_before) - int(batt_after))
        if isinstance(batt_before, int) and isinstance(batt_after, int)
        else None
    )

    return {
        "run_id": run_id,
        "task_id": task_id,
        "mode": mode,
        "repetition": rep_index,
        "is_warmup": is_warmup,
        "started_at": started_at,
        "ended_at": ended_at,
        "status": task["status"],
        "validation_status": "VALID" if is_valid else "INVALID",
        "total_elapsed_ms": total_elapsed_ms,
        "task_creation_ms": task_create_ms,
        "queue_wait_ms": None,
        "assignment_overhead_ms": None,
        "worker_execution_ms": round(win_exec_ms, 2) if mode == "windows" else None,
        "result_submission_ms": None,
        "aggregation_ms": None,
        "coordination_overhead_ms": round(max(0.0, total_elapsed_ms - win_exec_ms), 2) if mode == "windows" else None,
        "total_tiles": int(task["total_units"]),
        "completed_tiles": int(task["completed_units"]),
        "failed_tiles": int(task["failed_units"]),
        "windows_tile_count": win_count,
        "android_tile_count": and_count,
        "retry_count": retries,
        "cancellation_count": cancellations,
        "result_sha256": result_sha,
        "reference_sha256": ref["result_sha256"],
        "executed_by_nodes": by_nodes,
        "windows_cpu_percent": win_tel_after["windows_cpu_percent"],
        "windows_memory_used_mb": win_tel_after["windows_memory_used_mb"],
        "android_cpu_percent": None,
        "android_temp_c": and_tel_after["android_temp_c"],
        "android_battery_percent": and_tel_after["android_battery_percent"],
        "android_battery_consumed_pct": batt_consumed,
        "worker_reported_duration_ms": round(win_exec_ms, 2) if mode == "windows" else None,
        "environment": "isolated_temp_coordinator" if windows_node_id == "windows-bench-isolated" else "live_coordinator",
        "windows_cpu_before_percent": win_tel_before["windows_cpu_percent"],
    }


def run_benchmark_suite(args: argparse.Namespace) -> dict[str, Any]:
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    params = dict(DEFAULT_PARAMS)
    if args.width:
        params["width"] = args.width
    if args.height:
        params["height"] = args.height
    if args.max_iterations:
        params["max_iterations"] = args.max_iterations
    if args.tile_size:
        params["tile_width"] = args.tile_size
        params["tile_height"] = args.tile_size
    validate_benchmark_config(params, modes, args.reps, args.warmup)
    ref = compute_reference_mandelbrot(params)

    runs: list[dict[str, Any]] = []
    if args.isolated:
        if any(m != "windows" for m in modes):
            raise ValueError("--isolated only supports --modes windows (Android requires the USB-forwarded coordinator)")
        with tempfile.TemporaryDirectory(prefix="pocketcompute-bench-") as td:
            admin_token = secrets.token_urlsafe(32)
            cfg = CoordinatorConfig(
                database_path=Path(td) / "bench.sqlite3",
                admin_token=admin_token,
                host="127.0.0.1",
                port=args.worker_port,
                admin_host="127.0.0.1",
                admin_port=args.admin_port,
                usb_auto_monitor=False,
                general_rate_limit=2000,
                admin_auth_rate_limit=1000,
            )
            rt = build_runtime(cfg)
            w_app = create_worker_app(rt, manage_shutdown=False)
            a_app = create_admin_app(rt, manage_shutdown=False)
            w_srv = uvicorn.Server(uvicorn.Config(w_app, host="127.0.0.1", port=args.worker_port, log_level="error", server_header=False))
            a_srv = uvicorn.Server(uvicorn.Config(a_app, host="127.0.0.1", port=args.admin_port, log_level="error", server_header=False))
            wt = threading.Thread(target=w_srv.run, daemon=True)
            at = threading.Thread(target=a_srv.run, daemon=True)
            wt.start()
            at.start()
            try:
                worker_ready = False
                admin_ready = False
                for _ in range(100):
                    if not worker_ready:
                        try:
                            s, _ = _api(args.worker_port, "GET", "/health")
                            worker_ready = s == 200
                        except OSError:
                            pass
                    if not admin_ready:
                        try:
                            s, _ = _api(args.admin_port, "GET", "/health")
                            admin_ready = s == 200
                        except OSError:
                            pass
                    if worker_ready and admin_ready:
                        break
                    time.sleep(0.1)
                if not (worker_ready and admin_ready):
                    raise RuntimeError(
                        f"Isolated coordinator did not become ready (worker_ready={worker_ready}, admin_ready={admin_ready})"
                    )
                win_node = "windows-bench-isolated"
                win_token = _pair_temp_windows_worker(args.worker_port, args.admin_port, admin_token, win_node)
                for rep in range(1, args.warmup + 1):
                    runs.append(
                        _run_single_benchmark(
                            worker_port=args.worker_port,
                            admin_port=args.admin_port,
                            admin_token=admin_token,
                            fingerprint=rt.identity.fingerprint_sha256,
                            mode="windows",
                            rep_index=rep,
                            is_warmup=True,
                            params=params,
                            ref=ref,
                            windows_node_id=win_node,
                            windows_token=win_token,
                            android_node_id=None,
                            adb_serial=None,
                        )
                    )
                for rep in range(1, args.reps + 1):
                    runs.append(
                        _run_single_benchmark(
                            worker_port=args.worker_port,
                            admin_port=args.admin_port,
                            admin_token=admin_token,
                            fingerprint=rt.identity.fingerprint_sha256,
                            mode="windows",
                            rep_index=rep,
                            is_warmup=False,
                            params=params,
                            ref=ref,
                            windows_node_id=win_node,
                            windows_token=win_token,
                            android_node_id=None,
                            adb_serial=None,
                        )
                    )
            finally:
                w_srv.should_exit = True
                a_srv.should_exit = True
                wt.join(timeout=5)
                at.join(timeout=5)
    else:
        admin_token = ""
        if args.admin_token_file:
            admin_token = Path(args.admin_token_file).read_text(encoding="utf-8").strip()
        elif os.getenv("POCKETCOMPUTE_ADMIN_TOKEN"):
            admin_token = os.getenv("POCKETCOMPUTE_ADMIN_TOKEN", "").strip()
        if not admin_token:
            raise ValueError("Provide --admin-token-file or POCKETCOMPUTE_ADMIN_TOKEN when not using --isolated")
        s, hs = _api(args.worker_port, "GET", "/api/v1/handshake")
        if s != 200:
            raise RuntimeError(f"Worker handshake failed: HTTP {s}")
        fp = str(hs["coordinator_fingerprint_sha256"])

        win_node = args.windows_node_id if any(m in ("windows", "distributed") for m in modes) else None
        win_token: str | None = None
        if win_node:
            win_token = _pair_temp_windows_worker(args.worker_port, args.admin_port, admin_token, win_node)
        try:
            for mode in modes:
                if mode in ("android", "distributed") and not args.android_node_id:
                    raise ValueError(f"--android-node-id is required for mode '{mode}'")
                for rep in range(1, args.warmup + 1):
                    runs.append(
                        _run_single_benchmark(
                            worker_port=args.worker_port,
                            admin_port=args.admin_port,
                            admin_token=admin_token,
                            fingerprint=fp,
                            mode=mode,
                            rep_index=rep,
                            is_warmup=True,
                            params=params,
                            ref=ref,
                            windows_node_id=win_node,
                            windows_token=win_token,
                            android_node_id=args.android_node_id,
                            adb_serial=args.adb_serial,
                        )
                    )
                for rep in range(1, args.reps + 1):
                    runs.append(
                        _run_single_benchmark(
                            worker_port=args.worker_port,
                            admin_port=args.admin_port,
                            admin_token=admin_token,
                            fingerprint=fp,
                            mode=mode,
                            rep_index=rep,
                            is_warmup=False,
                            params=params,
                            ref=ref,
                            windows_node_id=win_node,
                            windows_token=win_token,
                            android_node_id=args.android_node_id,
                            adb_serial=args.adb_serial,
                        )
                    )
        finally:
            if win_node:
                _api(
                    args.admin_port,
                    "DELETE",
                    f"/api/v1/nodes/{win_node}",
                    headers={"X-Coordinator-Token": admin_token},
                )

    mode_summaries = {mode: summarize_mode_runs(runs, mode) for mode in VALID_MODES}
    comparison = compute_comparison_metrics(mode_summaries)
    report = {
        "schema_version": "1.0.0",
        "generated_at": _utc_iso(),
        "data_source": "LIVE_MEASURED",
        "disclaimer": BENCHMARK_DISCLAIMER,
        "handler_id": MANDELBROT_HANDLER_ID,
        "handler_version": MANDELBROT_HANDLER_VERSION,
        "parameters": params,
        "reference": ref,
        "config": {
            "modes_requested": modes,
            "repetitions": args.reps,
            "warmup_runs": args.warmup,
            "isolated": bool(args.isolated),
        },
        "summaries": mode_summaries,
        "comparison": comparison,
        "runs": runs,
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 4.1 Mandelbrot execution benchmark runner")
    parser.add_argument("--modes", default="windows,android,distributed", help="Comma-separated: windows,android,distributed")
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--width", type=int, default=None)
    parser.add_argument("--height", type=int, default=None)
    parser.add_argument("--tile-size", type=int, default=None)
    parser.add_argument("--max-iterations", type=int, default=None)
    parser.add_argument("--isolated", action="store_true", help="Run Windows-only mode on a temp coordinator & DB")
    parser.add_argument("--worker-port", type=int, default=8000)
    parser.add_argument("--admin-port", type=int, default=8001)
    parser.add_argument("--admin-token-file", default=None)
    parser.add_argument("--android-node-id", default=None)
    parser.add_argument("--windows-node-id", default="windows-bench-worker")
    parser.add_argument("--adb-serial", default=None)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH))
    args = parser.parse_args()

    if args.isolated and args.worker_port == 8000 and args.admin_port == 8001:
        args.worker_port = 18400
        args.admin_port = 18401

    report = run_benchmark_suite(args)
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Benchmark report written to {out_path}")
    for mode in VALID_MODES:
        s = report["summaries"][mode]
        if s["measured_runs"] > 0:
            print(
                f"  [{mode}] valid={s['valid_runs']}/{s['measured_runs']} "
                f"median_ms={s['median_elapsed_ms']} min={s['min_elapsed_ms']} max={s['max_elapsed_ms']} "
                f"stddev={s['stddev_elapsed_ms']} tiles(W/A)={s['mean_windows_tiles']}/{s['mean_android_tiles']}"
            )
    print(f"  reference_sha256={report['reference']['result_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
