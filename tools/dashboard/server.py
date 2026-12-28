"""Loopback-only temporary development dashboard server (Python stdlib only).

Admin credentials are read ONLY server-side from environment or a file path.
No admin token, bearer token, or secret is ever embedded in HTML, JavaScript,
localStorage, cookies, or browser-visible JSON responses.

Usage (DEMO mode, no coordinator required):
  .\\.venv\\Scripts\\python.exe -m tools.dashboard.server

Usage (LIVE mode with server-side admin token file):
  .\\.venv\\Scripts\\python.exe -m tools.dashboard.server \\
      --mode LIVE \\
      --admin-port 8001 \\
      --admin-token-file <path> \\
      --benchmark-file data/benchmarks/stage41_latest.json
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from services.coordinator.config import validate_loopback_host
from tools.dashboard.demo_data import build_demo_payload
from tools.dashboard.ui import dashboard_csp, render_dashboard_html

_DEFAULT_BENCHMARK_FILE = Path("data/benchmarks/stage41_latest.json")
_FORBIDDEN_RESPONSE_KEYS = frozenset({"token", "access_token", "claim_token", "x-coordinator-token", "authorization", "secret", "private_key"})


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sanitize_output(value: Any) -> Any:
    """Recursively strip any secret-bearing keys before returning JSON to the browser."""
    if isinstance(value, dict):
        return {
            str(k): sanitize_output(v)
            for k, v in value.items()
            if str(k).lower() not in _FORBIDDEN_RESPONSE_KEYS
        }
    if isinstance(value, list):
        return [sanitize_output(item) for item in value]
    return value


@dataclass
class DashboardConfig:
    host: str = "127.0.0.1"
    port: int = 8090
    initial_mode: str = "DEMO"
    coordinator_admin_host: str = "127.0.0.1"
    coordinator_admin_port: int = 8001
    admin_token: str | None = None
    benchmark_file: Path = _DEFAULT_BENCHMARK_FILE
    verification_file: Path | None = None

    def __post_init__(self) -> None:
        self.host = validate_loopback_host(self.host, field_name="host")
        self.coordinator_admin_host = validate_loopback_host(
            self.coordinator_admin_host, field_name="coordinator_admin_host"
        )
        if not 1 <= self.port <= 65535:
            raise ValueError("port must be between 1 and 65535")
        if not 1 <= self.coordinator_admin_port <= 65535:
            raise ValueError("coordinator_admin_port must be between 1 and 65535")
        self.initial_mode = "LIVE" if self.initial_mode.upper() == "LIVE" else "DEMO"


def _coordinator_get(config: DashboardConfig, path: str) -> tuple[int, dict[str, Any]]:
    if not config.admin_token:
        raise RuntimeError("No server-side admin token configured")
    conn = http.client.HTTPConnection(config.coordinator_admin_host, config.coordinator_admin_port, timeout=3)
    try:
        conn.request(
            "GET",
            path,
            headers={
                "Host": f"{config.coordinator_admin_host}:{config.coordinator_admin_port}",
                "Accept": "application/json",
                "X-Coordinator-Token": config.admin_token,
            },
        )
        resp = conn.getresponse()
        raw = resp.read(256 * 1024)
        return resp.status, (json.loads(raw.decode("utf-8")) if raw else {})
    finally:
        conn.close()


def _load_json_if_present(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _node_to_device_card(node: dict[str, Any] | None, current_task: dict[str, Any] | None) -> dict[str, Any] | None:
    if node is None:
        return None
    return {
        "connected": bool(node.get("connected")),
        "simulated": False,
        "worker_id": node.get("node_id"),
        "device_model": node.get("display_name") or "unavailable",
        "os_version": "unavailable",
        "supported_handlers": [],
        "current_task": current_task.get("task_id") if current_task else None,
        "active_work_unit": None,
        "execution_status": node.get("status") or "unavailable",
        "last_heartbeat": node.get("last_seen_at"),
    }


def build_live_payload(config: DashboardConfig) -> dict[str, Any]:
    """Assemble live data from the coordinator admin API + benchmark JSON.

    Never falls back to demo data when the coordinator or benchmark file is missing.
    """
    bench = _load_json_if_present(config.benchmark_file)
    ver_file = _load_json_if_present(config.verification_file)
    runs = bench.get("runs", []) if bench else []
    summaries = bench.get("summaries", {}) if bench else {}
    comparison = bench.get("comparison", {}) if bench else {}
    disclaimer = bench.get("disclaimer") if bench else "No live benchmark report loaded yet."

    verification = ver_file if ver_file is not None else {
        "python_tests": {"status": "not_run", "detail": "Provide --verification-file for recorded suite results"},
        "android_tests": {"status": "not_run", "detail": "Provide --verification-file for recorded suite results"},
        "android_build": {"status": "not_run", "detail": "Provide --verification-file for recorded suite results"},
        "benchmark_validity": {
            "status": "VALID" if comparison.get("all_three_modes_valid") else ("unavailable" if not bench else "PARTIAL"),
            "detail": f"Loaded {len(runs)} run(s) from {config.benchmark_file}" if bench else "No benchmark report found",
        },
        "cross_platform_hash": {
            "status": "VALID" if comparison.get("all_three_modes_valid") else "unavailable",
            "detail": (bench.get("reference", {}).get("result_sha256") if bench else "No reference hash loaded"),
        },
        "remote_ci": {"status": "unverified", "detail": "Not pushed (owner authorization required)"},
    }

    coordinator_connected = False
    unavailable_reason: str | None = None
    devices: dict[str, Any] = {"windows": None, "android": None}
    current_task: dict[str, Any] | None = None
    events: list[dict[str, Any]] = []

    if not config.admin_token:
        unavailable_reason = "No server-side admin token configured (pass --admin-token-file or POCKETCOMPUTE_ADMIN_TOKEN)."
    else:
        try:
            snap_code, snap = _coordinator_get(config, "/api/v1/admin/snapshot")
            if snap_code != 200:
                unavailable_reason = f"Coordinator admin API returned HTTP {snap_code}"
            else:
                coordinator_connected = True
                nodes = snap.get("nodes", [])
                win_node = next((n for n in nodes if "win" in str(n.get("node_id", "")).lower()), None)
                and_node = next((n for n in nodes if "android" in str(n.get("node_id", "")).lower()), None)

                t_code, t_resp = _coordinator_get(config, "/api/v1/tasks?limit=10")
                if t_code == 200:
                    tasks = t_resp.get("tasks", [])
                    if tasks:
                        t0 = tasks[0]
                        current_task = {
                            "task_id": t0.get("task_id"),
                            "mode": "live",
                            "status": t0.get("status"),
                            "total_tiles": t0.get("total_units"),
                            "completed_tiles": t0.get("completed_units"),
                            "failed_tiles": t0.get("failed_units"),
                            "cancelled_tiles": None,
                            "assigned_tiles": None,
                            "retry_count": None,
                            "total_elapsed_ms": None,
                            "validation_status": "VALID" if t0.get("status") == "COMPLETED" and t0.get("result_sha256") else "unavailable",
                            "result_sha256": t0.get("result_sha256"),
                        }

                devices["windows"] = _node_to_device_card(win_node, current_task)
                devices["android"] = _node_to_device_card(and_node, current_task)

                ev_code, ev_resp = _coordinator_get(config, "/api/v1/events/recent?limit=40")
                if ev_code == 200:
                    for ev in ev_resp.get("events", []):
                        etype = str(ev.get("event_type", "event"))
                        sev = "error" if "failed" in etype else ("warning" if ("disconnect" in etype or "cancel" in etype or "revoke" in etype) else "info")
                        events.append(
                            {
                                "timestamp": ev.get("occurred_at"),
                                "severity": sev,
                                "event_type": etype,
                                "message": json.dumps(ev.get("payload", {}), separators=(",", ":"))[:200],
                            }
                        )
        except Exception as exc:
            unavailable_reason = f"Could not reach coordinator admin listener: {type(exc).__name__}"

    return sanitize_output(
        {
            "data_mode": "LIVE",
            "simulated": False,
            "coordinator_connected": coordinator_connected,
            "unavailable_reason": unavailable_reason,
            "generated_at": _utc_iso(),
            "benchmark_disclaimer": disclaimer,
            "devices": devices,
            "current_task": current_task,
            "summaries": summaries,
            "comparison": comparison,
            "runs": runs,
            "events": events,
            "verification": verification,
        }
    )


def create_dashboard_server(config: DashboardConfig) -> ThreadingHTTPServer:
    allowed_hosts = {
        "127.0.0.1",
        f"127.0.0.1:{config.port}",
        "localhost",
        f"localhost:{config.port}",
        "[::1]",
        f"[::1]:{config.port}",
    }
    allowed_origins = {
        f"http://127.0.0.1:{config.port}",
        f"http://localhost:{config.port}",
        f"http://[::1]:{config.port}",
    }

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Suppress noisy request logs and never risk logging sensitive headers.
            return

        def _security_headers(self, extra: dict[str, str] | None = None) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)

        def _check_boundary(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in allowed_hosts:
                self._send_json(403, {"error": "invalid_host"})
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin and origin not in allowed_origins:
                self._send_json(403, {"error": "invalid_origin"})
                return False
            return True

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(sanitize_output(payload), separators=(",", ":")).encode("utf-8")
            self.send_response(code)
            self._security_headers({"Content-Type": "application/json; charset=utf-8", "Content-Length": str(len(body))})
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_boundary():
                return
            path = urlparse(self.path).path
            if path == "/" or path == "/index.html":
                nonce = secrets.token_urlsafe(16)
                html_body = render_dashboard_html(nonce, initial_mode=config.initial_mode).encode("utf-8")
                self.send_response(200)
                self._security_headers(
                    {
                        "Content-Type": "text/html; charset=utf-8",
                        "Content-Length": str(len(html_body)),
                        "Content-Security-Policy": dashboard_csp(nonce),
                    }
                )
                self.end_headers()
                self.wfile.write(html_body)
                return
            if path == "/api/dashboard/demo":
                self._send_json(200, build_demo_payload())
                return
            if path == "/api/dashboard/live":
                self._send_json(200, build_live_payload(config))
                return
            if path == "/health":
                self._send_json(200, {"status": "ok", "service": "stage41-temp-dashboard"})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_boundary():
                return
            path = urlparse(self.path).path
            if path == "/api/dashboard/demo/reset":
                self._send_json(200, build_demo_payload())
                return
            self._send_json(404, {"error": "not_found"})

    return ThreadingHTTPServer((config.host, config.port), _Handler)


def main() -> int:
    parser = argparse.ArgumentParser(description="PocketCompute Stage 4.1 temporary local dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--mode", default="DEMO", choices=["DEMO", "LIVE", "demo", "live"])
    parser.add_argument("--admin-host", default="127.0.0.1")
    parser.add_argument("--admin-port", type=int, default=8001)
    parser.add_argument("--admin-token-file", default=None)
    parser.add_argument("--benchmark-file", default=str(_DEFAULT_BENCHMARK_FILE))
    parser.add_argument("--verification-file", default=None)
    args = parser.parse_args()

    token = None
    if args.admin_token_file:
        token = Path(args.admin_token_file).read_text(encoding="utf-8").strip()
    elif os.getenv("POCKETCOMPUTE_ADMIN_TOKEN"):
        token = os.getenv("POCKETCOMPUTE_ADMIN_TOKEN", "").strip()

    cfg = DashboardConfig(
        host=args.host,
        port=args.port,
        initial_mode=args.mode,
        coordinator_admin_host=args.admin_host,
        coordinator_admin_port=args.admin_port,
        admin_token=token,
        benchmark_file=Path(args.benchmark_file),
        verification_file=Path(args.verification_file) if args.verification_file else None,
    )
    server = create_dashboard_server(cfg)
    print(f"PocketCompute Stage 4.1 temporary dashboard: http://{cfg.host}:{cfg.port}/ (initial_mode={cfg.initial_mode})")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
