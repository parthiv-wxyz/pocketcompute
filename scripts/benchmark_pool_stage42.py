"""Stage 4.2 controlled pool & real-dataset benchmark extension.

Adds controlled comparisons on identical inputs across:
  - spawn-once baseline (pool_size=0)
  - reusable worker pool (pool_size=1, 2, 4)

Supports both:
  - ``pocketcompute.text.wordcount@1.0.0`` (real ``sherlock_scandal_excerpt.txt`` / ``iris.csv``)
  - ``pocketcompute.mandelbrot.fixed_point@1.0.0`` (synthetic CPU compute comparison)

Usage (isolated Windows pool comparison, leaves live DB & coordinator untouched):
  .\\.venv\\Scripts\\python.exe -m scripts.benchmark_pool_stage42 \\
      --dataset sherlock_scandal_excerpt.txt --pool-sizes 0,1,2,4 --reps 3 --warmup 1
"""

from __future__ import annotations

import argparse
import json
import secrets
import statistics
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import uvicorn

from scripts.benchmark_stage4 import _api, _pair_temp_windows_worker, sample_windows_telemetry
from services.coordinator.app import build_runtime, create_admin_app, create_worker_app
from services.coordinator.config import CoordinatorConfig
from services.execution import MandelbrotFixedPointHandler, TextWordCountHandler
from services.worker import WindowsLocalWorker, WorkerClientConfig
from shared.protocol.workloads import (
    MANDELBROT_HANDLER_ID,
    MANDELBROT_HANDLER_VERSION,
    TEXT_WORDCOUNT_HANDLER_ID,
    TEXT_WORDCOUNT_HANDLER_VERSION,
    sha256_prefixed,
)

DATASETS_DIR = Path(__file__).resolve().parents[1] / "tools" / "dashboard" / "datasets"
DEFAULT_MANDELBROT_PARAMS: dict[str, Any] = {
    "width": 128,
    "height": 128,
    "center_x_q28": -134_217_728,
    "center_y_q28": 0,
    "pixel_step_q28": 6_291_456,
    "max_iterations": 256,
    "tile_width": 32,
    "tile_height": 32,
}


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def load_workload_fixture(dataset: str | None, chunk_max_bytes: int) -> tuple[str, str, str, dict[str, Any], dict[str, Any]]:
    """Return ``(label, handler_id, handler_version, parameters, reference)``."""
    if dataset is None or dataset == "mandelbrot":
        h = MandelbrotFixedPointHandler()
        params = dict(DEFAULT_MANDELBROT_PARAMS)
        units = h.partition(params)
        t0 = time.monotonic()
        verified = [(u.unit_index, h.execute_unit(u.payload)[0], "ref") for u in units]
        summary, _ = h.aggregate("ref-mandelbrot", params, verified)
        ref = {
            "unit_count": summary.tile_count,
            "result_sha256": summary.result_sha256,
            "dataset_sha256": None,
            "in_process_ref_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }
        return "mandelbrot_128x128_16tiles", MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION, params, ref

    path = (DATASETS_DIR / dataset).resolve()
    path.relative_to(DATASETS_DIR.resolve())
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    ds_sha = sha256_prefixed(raw)
    params = {
        "dataset_name": dataset,
        "dataset_sha256": ds_sha,
        "text": text,
        "chunk_max_bytes": chunk_max_bytes,
    }
    h = TextWordCountHandler()
    units = h.partition(params)
    t0 = time.monotonic()
    verified = [(u.unit_index, h.execute_unit(u.payload)[0], "ref") for u in units]
    summary, _ = h.aggregate("ref-text", params, verified)
    ref = {
        "unit_count": summary.chunk_count,
        "result_sha256": summary.result_sha256,
        "dataset_sha256": ds_sha,
        "line_count": summary.line_count,
        "token_count": summary.token_count,
        "unique_token_count": summary.unique_token_count,
        "in_process_ref_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }
    return dataset, TEXT_WORDCOUNT_HANDLER_ID, TEXT_WORDCOUNT_HANDLER_VERSION, params, ref


def _run_pool_config(
    *,
    worker_port: int,
    admin_port: int,
    admin_token: str,
    fingerprint: str,
    node_id: str,
    access_token: str,
    handler_id: str,
    handler_version: str,
    params: dict[str, Any],
    ref: dict[str, Any],
    pool_size: int,
    reps: int,
    warmup: int,
) -> dict[str, Any]:
    use_spawn_once = pool_size == 0
    worker = WindowsLocalWorker(
        WorkerClientConfig(
            base_url=f"http://127.0.0.1:{worker_port}",
            node_id=node_id,
            access_token=access_token,
            pinned_fingerprint_sha256=fingerprint,
            pool_size=max(1, pool_size),
            use_spawn_once_baseline=use_spawn_once,
        )
    )
    pool_init_ms = 0.0
    if not use_spawn_once:
        t_init = time.monotonic()
        worker.start_pool()
        pool_init_ms = round((time.monotonic() - t_init) * 1000.0, 2)
    worker.register_handlers()

    admin_hdr = {"X-Coordinator-Token": admin_token}
    unit_count = int(ref["unit_count"])
    runs: list[dict[str, Any]] = []
    try:
        total_iters = warmup + reps
        for idx in range(total_iters):
            is_warmup = idx < warmup
            rep_num = (idx + 1) if is_warmup else (idx - warmup + 1)
            run_id = f"pool{pool_size}-{'w' if is_warmup else 'm'}{rep_num}-{secrets.token_hex(4)}"
            pool_before = worker.pool_status()
            started_at = _utc_iso()
            t0 = time.monotonic()
            sc, task_resp = _api(
                admin_port,
                "POST",
                "/api/v1/tasks",
                headers=admin_hdr,
                body={
                    "handler_id": handler_id,
                    "handler_version": handler_version,
                    "parameters": params,
                    "idempotency_key": run_id,
                    "constraints": {"timeout_seconds": 180, "lease_seconds": 60, "max_attempts": 3},
                    "unit_target_roles": ["windows"] * unit_count,
                },
            )
            if sc != 201:
                runs.append(
                    {
                        "run_id": run_id,
                        "pool_size": pool_size,
                        "is_warmup": is_warmup,
                        "status": "FAILED",
                        "validation_status": "INVALID",
                        "error": f"HTTP {sc}",
                        "total_elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                    }
                )
                continue
            tid = str(task_resp["task"]["task_id"])
            detail: dict[str, Any] | None = None
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                res = worker.run_once()
                if res is not None:
                    continue
                s, detail = _api(admin_port, "GET", f"/api/v1/tasks/{tid}", headers=admin_hdr)
                if s == 200 and detail["task"]["status"] in ("COMPLETED", "FAILED", "CANCELLED", "EXPIRED"):
                    break
                time.sleep(0.05)
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            ended_at = _utc_iso()
            pool_after = worker.pool_status()
            tel = sample_windows_telemetry()

            agg = detail.get("aggregated_result") if detail else None
            actual_sha = agg.get("result_sha256") if isinstance(agg, dict) else None
            valid = bool(detail and detail["task"]["status"] == "COMPLETED" and actual_sha == ref["result_sha256"])
            run_exec_ms = (
                (pool_after["total_exec_ms"] - pool_before["total_exec_ms"])
                if (pool_before and pool_after)
                else None
            )
            run_q_ms = (
                round(pool_after["total_queue_wait_ms"] - pool_before["total_queue_wait_ms"], 2)
                if (pool_before and pool_after)
                else None
            )
            runs.append(
                {
                    "run_id": run_id,
                    "task_id": tid,
                    "pool_size": pool_size,
                    "mode": "spawn_once" if use_spawn_once else f"reusable_pool_{pool_size}",
                    "is_warmup": is_warmup,
                    "started_at": started_at,
                    "ended_at": ended_at,
                    "status": detail["task"]["status"] if detail else "FAILED",
                    "validation_status": "VALID" if valid else "INVALID",
                    "total_elapsed_ms": elapsed_ms,
                    "worker_exec_ms": run_exec_ms,
                    "queue_wait_ms": run_q_ms,
                    "unit_count": unit_count,
                    "completed_units": detail["task"]["completed_units"] if detail else 0,
                    "failed_units": detail["task"]["failed_units"] if detail else 0,
                    "windows_units": int((agg or {}).get("executed_by_nodes", {}).get(node_id, 0)),
                    "android_units": 0,
                    "result_sha256": actual_sha,
                    "reference_sha256": ref["result_sha256"],
                    "unique_pids_seen": pool_after["unique_pids_seen"] if pool_after else unit_count,
                    "restarts": pool_after["total_restarts"] if pool_after else 0,
                    "windows_cpu_percent": tel["windows_cpu_percent"],
                    "windows_memory_used_mb": tel["windows_memory_used_mb"],
                }
            )
    finally:
        worker.close()

    measured = [r for r in runs if not r.get("is_warmup") and r.get("validation_status") == "VALID"]
    vals = [float(r["total_elapsed_ms"]) for r in measured]
    return {
        "pool_size": pool_size,
        "label": "spawn_once_baseline" if use_spawn_once else f"reusable_pool_{pool_size}",
        "pool_init_ms": pool_init_ms,
        "measured_runs": len([r for r in runs if not r.get("is_warmup")]),
        "valid_runs": len(measured),
        "median_elapsed_ms": round(statistics.median(vals), 2) if vals else None,
        "min_elapsed_ms": round(min(vals), 2) if vals else None,
        "max_elapsed_ms": round(max(vals), 2) if vals else None,
        "stddev_elapsed_ms": round(statistics.stdev(vals), 2) if len(vals) >= 2 else None,
        "unique_pids_seen": runs[-1].get("unique_pids_seen") if runs else None,
        "all_hashes_valid": bool(measured) and len(measured) == len([r for r in runs if not r.get("is_warmup")]),
        "runs": runs,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 4.2 Windows reusable pool benchmark")
    parser.add_argument("--dataset", default="sherlock_scandal_excerpt.txt", help="sherlock_scandal_excerpt.txt, iris.csv, or mandelbrot")
    parser.add_argument("--chunk-max-bytes", type=int, default=4096)
    parser.add_argument("--pool-sizes", default="0,1,2,4", help="Comma-separated (0 = spawn-once baseline)")
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--worker-port", type=int, default=18800)
    parser.add_argument("--admin-port", type=int, default=18801)
    parser.add_argument("--output", default=None)
    args = parser.parse_args()

    pool_sizes = [int(x.strip()) for x in args.pool_sizes.split(",") if x.strip()]
    label, h_id, h_ver, params, ref = load_workload_fixture(args.dataset, args.chunk_max_bytes)

    with tempfile.TemporaryDirectory(prefix="pc-stage42-bench-") as td:
        admin_token = secrets.token_urlsafe(32)
        cfg = CoordinatorConfig(
            database_path=Path(td) / "bench42.sqlite3",
            admin_token=admin_token,
            host="127.0.0.1",
            port=args.worker_port,
            admin_host="127.0.0.1",
            admin_port=args.admin_port,
            usb_auto_monitor=False,
            general_rate_limit=5000,
            admin_auth_rate_limit=2000,
        )
        rt = build_runtime(cfg)
        ws = uvicorn.Server(uvicorn.Config(create_worker_app(rt, manage_shutdown=False), host="127.0.0.1", port=args.worker_port, log_level="error", server_header=False))
        as_ = uvicorn.Server(uvicorn.Config(create_admin_app(rt, manage_shutdown=False), host="127.0.0.1", port=args.admin_port, log_level="error", server_header=False))
        wt = threading.Thread(target=ws.run, daemon=True)
        at = threading.Thread(target=as_.run, daemon=True)
        wt.start(); at.start()
        try:
            w_ok = a_ok = False
            for _ in range(100):
                if not w_ok:
                    try:
                        w_ok = _api(args.worker_port, "GET", "/health")[0] == 200
                    except OSError:
                        pass
                if not a_ok:
                    try:
                        a_ok = _api(args.admin_port, "GET", "/health")[0] == 200
                    except OSError:
                        pass
                if w_ok and a_ok:
                    break
                time.sleep(0.05)
            if not (w_ok and a_ok):
                raise RuntimeError("Isolated benchmark coordinator failed to start")

            node_id = "windows-bench-pool"
            token = _pair_temp_windows_worker(args.worker_port, args.admin_port, admin_token, node_id)
            results = []
            for ps in pool_sizes:
                res = _run_pool_config(
                    worker_port=args.worker_port,
                    admin_port=args.admin_port,
                    admin_token=admin_token,
                    fingerprint=rt.identity.fingerprint_sha256,
                    node_id=node_id,
                    access_token=token,
                    handler_id=h_id,
                    handler_version=h_ver,
                    params=params,
                    ref=ref,
                    pool_size=ps,
                    reps=args.reps,
                    warmup=args.warmup,
                )
                results.append(res)
                print(
                    f"[{label}] {res['label']}: valid={res['valid_runs']}/{res['measured_runs']} "
                    f"init_ms={res['pool_init_ms']} median_ms={res['median_elapsed_ms']} "
                    f"min={res['min_elapsed_ms']} max={res['max_elapsed_ms']} pids={res['unique_pids_seen']}"
                )
        finally:
            ws.should_exit = True
            as_.should_exit = True
            wt.join(timeout=5)
            at.join(timeout=5)

    baseline = next((r["median_elapsed_ms"] for r in results if r["pool_size"] == 0 and r["all_hashes_valid"]), None)
    for r in results:
        if baseline and r["median_elapsed_ms"] and r["all_hashes_valid"]:
            r["speedup_vs_spawn_once"] = round(baseline / r["median_elapsed_ms"], 3)
        else:
            r["speedup_vs_spawn_once"] = None

    report = {
        "schema_version": "1.0.0",
        "generated_at": _utc_iso(),
        "dataset": label,
        "handler_id": h_id,
        "handler_version": h_ver,
        "chunk_max_bytes": args.chunk_max_bytes if args.dataset != "mandelbrot" else None,
        "reference": ref,
        "results": results,
    }
    out_path = Path(args.output) if args.output else Path(f"data/benchmarks/stage42_pool_{label}.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Report written to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
