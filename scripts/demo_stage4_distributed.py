"""Run the Stage 4 distributed Q28 Mandelbrot demo across Windows and Android."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import secrets
import sys
import time
from pathlib import Path

from services.execution import MandelbrotFixedPointHandler
from services.worker import WindowsLocalWorker, WorkerClientConfig
from shared.protocol.workloads import MANDELBROT_HANDLER_ID, MANDELBROT_HANDLER_VERSION


def _api(port: int, method: str, path: str, body: dict | None = None, headers: dict[str, str] | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 4 Windows + Android distributed Mandelbrot demo")
    parser.add_argument("--worker-port", type=int, default=8000)
    parser.add_argument("--admin-port", type=int, default=8001)
    parser.add_argument("--android-node-id", required=True)
    parser.add_argument("--admin-token-file", required=True)
    parser.add_argument("--windows-node-id", default="windows-demo-worker")
    args = parser.parse_args()

    admin_token = Path(args.admin_token_file).read_text(encoding="utf-8").strip()
    admin_headers = {"X-Coordinator-Token": admin_token}

    status, hs = _api(args.worker_port, "GET", "/api/v1/handshake")
    if status != 200:
        raise RuntimeError(f"Worker handshake failed: HTTP {status}")
    fp = hs["coordinator_fingerprint_sha256"]

    # Confirm Android node is connected and authenticated.
    status, nodes_resp = _api(args.admin_port, "GET", "/api/v1/nodes", headers=admin_headers)
    if status != 200:
        raise RuntimeError(f"Admin node list failed: HTTP {status}")
    android_node = next((n for n in nodes_resp["nodes"] if n["node_id"] == args.android_node_id), None)
    if not android_node or not android_node["connected"] or not android_node["session_active"]:
        raise RuntimeError(f"Android node {args.android_node_id} is not connected and authenticated")

    # Pair temporary Windows local worker (SAS verified).
    _api(args.admin_port, "DELETE", f"/api/v1/nodes/{args.windows_node_id}", headers=admin_headers)
    s, pr = _api(
        args.worker_port,
        "POST",
        "/api/v1/pair/request",
        body={
            "node": {
                "node_id": args.windows_node_id,
                "display_name": "Windows Demo Worker",
                "role": "worker",
                "agent_version": "0.1.0",
                "protocol_version": "1.0.0",
            }
        },
    )
    if s != 201:
        raise RuntimeError(f"Windows pair request failed: HTTP {s} {pr}")
    s, cf = _api(
        args.admin_port,
        "POST",
        "/api/v1/pair/confirm",
        headers=admin_headers,
        body={
            "request_id": pr["request_id"],
            "node_id": args.windows_node_id,
            "approve": True,
            "verification_code": pr["verification_code"],
        },
    )
    if s != 200:
        raise RuntimeError(f"Windows pair confirm failed: HTTP {s} {cf}")
    s, cl = _api(
        args.worker_port,
        "POST",
        "/api/v1/pair/claim",
        body={
            "request_id": pr["request_id"],
            "node_id": args.windows_node_id,
            "claim_token": pr["claim_token"],
        },
    )
    if s != 200:
        raise RuntimeError(f"Windows pair claim failed: HTTP {s} {cl}")
    win_token = cl["access_token"]

    try:
        # 128x128 Q28 Mandelbrot split into 16 32x32 tiles (8 Windows + 8 Android).
        params = {
            "width": 128,
            "height": 128,
            "center_x_q28": -134_217_728,  # -0.5
            "center_y_q28": 0,
            "pixel_step_q28": 6_291_456,   # 3.0 / 128
            "max_iterations": 256,
            "tile_width": 32,
            "tile_height": 32,
        }
        roles = ["windows" if i % 2 == 0 else "android" for i in range(16)]
        t0 = time.monotonic()
        s, task_resp = _api(
            args.admin_port,
            "POST",
            "/api/v1/tasks",
            headers=admin_headers,
            body={
                "handler_id": MANDELBROT_HANDLER_ID,
                "handler_version": MANDELBROT_HANDLER_VERSION,
                "parameters": params,
                "idempotency_key": f"stage4-demo-{secrets.token_hex(6)}",
                "constraints": {"timeout_seconds": 120, "lease_seconds": 30, "max_attempts": 3},
                "unit_target_roles": roles,
            },
        )
        if s != 201:
            raise RuntimeError(f"Task creation failed: HTTP {s} {task_resp}")
        task_id = task_resp["task"]["task_id"]
        print(f"Created task: {task_id} (16 tiles: 8 windows, 8 android)")

        # Run Windows local worker until all assigned tiles finish.
        win_worker = WindowsLocalWorker(
            WorkerClientConfig(
                base_url=f"http://127.0.0.1:{args.worker_port}",
                node_id=args.windows_node_id,
                access_token=win_token,
                pinned_fingerprint_sha256=fp,
            )
        )
        detail = None
        win_count = 0
        for _ in range(60):
            s, detail = _api(args.admin_port, "GET", f"/api/v1/tasks/{task_id}", headers=admin_headers)
            if s == 429:
                time.sleep(3.0)
                continue
            if s != 200:
                raise RuntimeError(f"Task status poll failed: HTTP {s}")
            if detail["task"]["status"] in ("COMPLETED", "FAILED", "CANCELLED", "EXPIRED"):
                break
            win_res = win_worker.run_once()
            if win_res is not None:
                win_count += 1
            else:
                time.sleep(2.0)
        print(f"Windows local worker submitted {win_count} tile(s)")
        elapsed_ms = int((time.monotonic() - t0) * 1000)

        assert detail is not None
        task = detail["task"]
        print(f"Final status: {task['status']} (completed={task['completed_units']}/{task['total_units']}, failed={task['failed_units']}, elapsed_ms={elapsed_ms})")
        if task["status"] != "COMPLETED":
            print("Task error:", task.get("error"))
            return 1

        agg = detail["aggregated_result"]
        print("Executed by nodes:", agg["executed_by_nodes"])
        print("Aggregated SHA-256:", agg["result_sha256"])
        print("Aggregated min/max/sum:", agg["min_iterations"], agg["max_iterations_observed"], agg["checksum_sum_u64"])

        # Independent single-device Python reference check.
        ref_handler = MandelbrotFixedPointHandler()
        ref_inputs = []
        for unit in ref_handler.partition(params):
            out, _ = ref_handler.execute_unit(unit.payload)
            ref_inputs.append((unit.unit_index, out, "single-device-ref"))
        ref_agg, _ = ref_handler.aggregate("ref-check", params, ref_inputs)
        print("Reference  SHA-256:", ref_agg.result_sha256)
        print("Reference  min/max/sum:", ref_agg.min_iterations, ref_agg.max_iterations_observed, ref_agg.checksum_sum_u64)

        assert agg["result_sha256"] == ref_agg.result_sha256
        assert agg["checksum_sum_u64"] == ref_agg.checksum_sum_u64
        assert agg["min_iterations"] == ref_agg.min_iterations
        assert agg["max_iterations_observed"] == ref_agg.max_iterations_observed
        assert agg["tile_hashes"] == ref_agg.tile_hashes
        assert agg["executed_by_nodes"].get(args.windows_node_id) == 8
        assert agg["executed_by_nodes"].get(args.android_node_id) == 8
        print("EXACT_CROSS_PLATFORM_EQUALITY=TRUE")
        return 0
    finally:
        # Remove only the temporary Windows demo worker; preserve the real Android worker!
        _api(args.admin_port, "DELETE", f"/api/v1/nodes/{args.windows_node_id}", headers=admin_headers)
        print(f"Cleaned up temporary worker node: {args.windows_node_id}")


if __name__ == "__main__":
    raise SystemExit(main())
