"""Loopback-only real dataset execution & monitoring dashboard (no mock/DEMO data).

Every status, device, task, work unit, event, hash, and benchmark metric is
read from real sources (the PocketCompute coordinator listeners, real dataset
files, and actual worker executions). No fictional data or simulated DEMO mode
exists.

Admin credentials stay strictly server-side in memory (entered via the
dashboard Coordinator card, or optionally preloaded from ``--admin-token-file``
or ``POCKETCOMPUTE_ADMIN_TOKEN``) and are never exposed to browser HTML, JS,
cookies, localStorage, sessionStorage, or JSON responses.

Usage:
  .\\.venv\\Scripts\\python.exe -m tools.dashboard.server \\
      --worker-port 8000 \\
      --admin-port 8001
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import math
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from services.coordinator.config import validate_loopback_host
from services.execution import TextWordCountHandler, build_default_registry
from services.worker import WindowsLocalWorker, WorkerClientConfig
from shared.protocol.workloads import (
    MAX_TEXT_DATASET_BYTES,
    TEXT_WORDCOUNT_HANDLER_ID,
    TEXT_WORDCOUNT_HANDLER_VERSION,
)
from tools.dashboard.datasets import DatasetManager, DatasetValidationError
from tools.dashboard.ui import dashboard_csp, render_dashboard_html

_MAX_UPLOAD_REQUEST_BYTES = 128 * 1024
_MAX_CONCURRENT_REQUESTS = 16
_TERMINAL_TASK_STATES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "EXPIRED"})
_STATE_CACHE_TTL_SECONDS = 4.0
_ACTIVE_TASK_CACHE_TTL_SECONDS = 2.0
_SUBMIT_DEDUPE_WINDOW_SECONDS = 5.0
_ADMIN_TOKEN_FAIL_WINDOW_SECONDS = 60.0
_ADMIN_TOKEN_MAX_FAILS_PER_WINDOW = 5
_FORBIDDEN_RESPONSE_KEYS = frozenset(
    {
        "token",
        "access_token",
        "claim_token",
        "x-coordinator-token",
        "authorization",
        "secret",
        "private_key",
        "admin_token",
    }
)
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_VALID_MODES = ("windows", "android", "distributed")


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
    coordinator_host: str = "127.0.0.1"
    coordinator_worker_port: int = 8000
    coordinator_admin_port: int = 8001
    admin_token: str | None = None
    windows_node_id: str = "windows-dashboard-local"
    benchmark_file: Path | None = None

    def __post_init__(self) -> None:
        self.host = validate_loopback_host(self.host, field_name="host")
        self.coordinator_host = validate_loopback_host(
            self.coordinator_host, field_name="coordinator_host"
        )
        for name, val in (
            ("port", self.port),
            ("coordinator_worker_port", self.coordinator_worker_port),
            ("coordinator_admin_port", self.coordinator_admin_port),
        ):
            if not 1 <= val <= 65535:
                raise ValueError(f"{name} must be between 1 and 65535")


def _http_call(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Host": f"{host}:{port}", "Accept": "application/json"}
        if raw is not None:
            hdrs["Content-Type"] = "application/json"
            hdrs["Content-Length"] = str(len(raw))
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read(512 * 1024)
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        parsed = json.loads(data.decode("utf-8")) if data else {}
        return resp.status, (parsed if isinstance(parsed, dict) else {"items": parsed}), resp_headers
    finally:
        conn.close()


def _parse_retry_after(resp_headers: dict[str, str] | None, default_seconds: int = 5) -> int:
    if not resp_headers:
        return default_seconds
    raw = resp_headers.get("retry-after")
    if not raw:
        return default_seconds
    try:
        val = int(math.ceil(float(raw.strip())))
        return max(1, min(val, 60))
    except ValueError:
        return default_seconds


class LocalWindowsWorkerController:
    """Explicitly controlled, real subprocess-isolated Windows worker paired via SAS."""

    def __init__(self, config: DashboardConfig) -> None:
        self._config = config
        self._lock = threading.RLock()
        self._worker: WindowsLocalWorker | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._paired = False
        self._processed_units = 0
        self._last_error: str | None = None
        self._last_heartbeat: str | None = None
        self._started_at: str | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            pool_info = self._worker.pool_status() if self._worker is not None else None
            return {
                "managed": True,
                "running": self._running,
                "paired": self._paired,
                "node_id": self._config.windows_node_id,
                "supported_handlers": [
                    f"{r.handler_id}@{r.handler_version}" for r in build_default_registry().refs()
                ],
                "processed_units": self._processed_units,
                "last_error": self._last_error,
                "last_heartbeat": self._last_heartbeat,
                "started_at": self._started_at,
                "pool": pool_info,
            }

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return self.status()
            if not self._config.admin_token:
                raise RuntimeError(
                    "Cannot start local Windows worker without server-side admin token (--admin-token-file)"
                )
            host = self._config.coordinator_host
            w_port = self._config.coordinator_worker_port
            a_port = self._config.coordinator_admin_port
            admin_hdr = {"X-Coordinator-Token": self._config.admin_token}

            s_hs, hs, _ = _http_call(host, w_port, "GET", "/api/v1/handshake")
            if s_hs != 200:
                raise RuntimeError(f"Worker listener handshake failed: HTTP {s_hs}")
            fp = str(hs["coordinator_fingerprint_sha256"])

            node_id = self._config.windows_node_id
            _http_call(host, a_port, "DELETE", f"/api/v1/nodes/{node_id}", headers=admin_hdr)

            s_pr, pr, _ = _http_call(
                host,
                w_port,
                "POST",
                "/api/v1/pair/request",
                body={
                    "node": {
                        "node_id": node_id,
                        "display_name": "Windows Local CPU Worker",
                        "role": "worker",
                        "agent_version": "0.1.0",
                        "protocol_version": "1.0.0",
                    }
                },
            )
            if s_pr != 201:
                raise RuntimeError(f"Windows worker pair request failed: HTTP {s_pr}")
            s_cf, _, _ = _http_call(
                host,
                a_port,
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
            if s_cf != 200:
                raise RuntimeError(f"Windows worker pair confirm failed: HTTP {s_cf}")
            s_cl, cl, _ = _http_call(
                host,
                w_port,
                "POST",
                "/api/v1/pair/claim",
                body={
                    "request_id": pr["request_id"],
                    "node_id": node_id,
                    "claim_token": pr["claim_token"],
                },
            )
            if s_cl != 200:
                raise RuntimeError(f"Windows worker pair claim failed: HTTP {s_cl}")
            access_token = str(cl["access_token"])

            worker = WindowsLocalWorker(
                WorkerClientConfig(
                    base_url=f"http://{host}:{w_port}",
                    node_id=node_id,
                    access_token=access_token,
                    pinned_fingerprint_sha256=fp,
                    poll_interval_seconds=2.0,
                )
            )
            self._worker = worker
            self._paired = True
            self._running = True
            self._processed_units = 0
            self._last_error = None
            self._started_at = _utc_iso()
            self._thread = threading.Thread(target=self._run_loop, args=(worker,), daemon=True)
            self._thread.start()
            return self.status()

    def _run_loop(self, worker: WindowsLocalWorker) -> None:
        last_hb_mono = 0.0
        try:
            worker.send_heartbeat("available")
            worker.register_handlers()
            with self._lock:
                self._last_heartbeat = _utc_iso()
            last_hb_mono = time.monotonic()
            while not worker.stop_event.is_set():
                now_mono = time.monotonic()
                if now_mono - last_hb_mono >= 15.0:
                    try:
                        hb_ok = worker.send_heartbeat("available")
                        if hb_ok:
                            with self._lock:
                                self._last_heartbeat = _utc_iso()
                            last_hb_mono = now_mono
                    except Exception as exc:
                        with self._lock:
                            self._last_error = f"Heartbeat error: {type(exc).__name__}"
                try:
                    res = worker.run_once()
                    if res is not None:
                        with self._lock:
                            self._processed_units += 1
                            self._last_error = None
                            self._last_heartbeat = _utc_iso()
                        # Pace back-to-back unit claims slightly so fast Windows units don't burst the shared limiter.
                        worker.stop_event.wait(max(0.1, worker.pending_backoff_seconds()))
                        continue
                except Exception as exc:
                    with self._lock:
                        self._last_error = str(exc)[:180]
                    worker.stop_event.wait(max(1.5, worker.recommended_wait_seconds()))
                    continue
                worker.stop_event.wait(worker.recommended_wait_seconds())
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)[:180]
        finally:
            worker.close()
            with self._lock:
                self._running = False

    def stop(self) -> dict[str, Any]:
        with self._lock:
            worker = self._worker
            thread = self._thread
            was_paired = self._paired
            self._worker = None
            self._thread = None
            self._running = False
            self._paired = False
        if worker is not None:
            worker.stop_event.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=8.0)
        if worker is not None:
            worker.close()
        if was_paired and self._config.admin_token:
            try:
                _http_call(
                    self._config.coordinator_host,
                    self._config.coordinator_admin_port,
                    "DELETE",
                    f"/api/v1/nodes/{self._config.windows_node_id}",
                    headers={"X-Coordinator-Token": self._config.admin_token},
                    timeout=3.0,
                )
            except Exception:
                pass
        return self.status()


class DashboardAppState:
    """Authoritative server-side state for the real dataset console."""

    def __init__(self, config: DashboardConfig, sample_dir: Path | None = None) -> None:
        self.config = config
        self.datasets = DatasetManager(sample_dir=sample_dir)
        self.windows_worker = LocalWindowsWorkerController(config)
        self._lock = threading.RLock()
        self._submitted_tasks: dict[str, dict[str, Any]] = {}
        self._recorded_runs: list[dict[str, Any]] = []
        self._text_handler = TextWordCountHandler()
        # Coalescing caches & coordinator 429 backoff (prevents admin rate-limit exhaustion).
        self._state_cache: tuple[float, dict[str, Any]] | None = None
        self._state_fetch_lock = threading.Lock()
        self._task_cache: dict[str, tuple[float, bool, dict[str, Any]]] = {}
        self._trace_cache: dict[str, tuple[float, bool, int, dict[str, Any]]] = {}
        self._admin_backoff_until: float = 0.0
        self._admin_token_verified: bool | None = None
        self._admin_token_fail_times: list[float] = []
        self._recent_submissions: dict[str, tuple[float, int, dict[str, Any]]] = {}
        if config.benchmark_file is not None and config.benchmark_file.is_file():
            try:
                loaded = json.loads(config.benchmark_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("runs"), list):
                    for r in loaded["runs"]:
                        if isinstance(r, dict) and not r.get("is_warmup"):
                            self._recorded_runs.append(r)
            except Exception:
                pass

    def shutdown(self) -> None:
        self.windows_worker.stop()
        self.datasets.cleanup()

    def _admin_headers(self) -> dict[str, str]:
        with self._lock:
            tok = self.config.admin_token
        if not tok:
            raise RuntimeError("No server-side admin token configured")
        return {"X-Coordinator-Token": tok}

    def _remaining_admin_token_throttle(self) -> int:
        now = time.monotonic()
        cutoff = now - _ADMIN_TOKEN_FAIL_WINDOW_SECONDS
        with self._lock:
            self._admin_token_fail_times = [t for t in self._admin_token_fail_times if t > cutoff]
            if len(self._admin_token_fail_times) < _ADMIN_TOKEN_MAX_FAILS_PER_WINDOW:
                return 0
            oldest = self._admin_token_fail_times[0]
            rem = (oldest + _ADMIN_TOKEN_FAIL_WINDOW_SECONDS) - now
        return max(1, int(math.ceil(rem)))

    def _record_admin_token_failure(self) -> None:
        now = time.monotonic()
        cutoff = now - _ADMIN_TOKEN_FAIL_WINDOW_SECONDS
        with self._lock:
            self._admin_token_fail_times = [t for t in self._admin_token_fail_times if t > cutoff]
            self._admin_token_fail_times.append(now)

    def _clear_admin_token_failures(self) -> None:
        with self._lock:
            self._admin_token_fail_times.clear()

    def set_admin_token(self, raw_token: Any) -> tuple[int, dict[str, Any]]:
        """Validate and store the coordinator admin token in server memory only."""
        if (throttle_rem := self._remaining_admin_token_throttle()) > 0:
            return 429, {
                "error": f"Too many invalid admin token attempts; retry after {throttle_rem}s",
                "retry_after_seconds": throttle_rem,
                "configured": bool(self.config.admin_token),
                "verified": False,
            }
        if not isinstance(raw_token, str):
            return 400, {"error": "Admin token must be a string"}
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_token):
            return 400, {"error": "Admin token contains invalid control characters"}
        candidate = raw_token.strip()
        if len(candidate) < 16 or len(candidate) > 512:
            return 400, {"error": "Admin token must be between 16 and 512 characters"}
        if (rem := self._remaining_admin_backoff()) > 0:
            return 429, {
                "error": f"Coordinator admin rate limit active; retry after {rem}s",
                "retry_after_seconds": rem,
                "configured": bool(self.config.admin_token),
                "verified": False,
            }
        try:
            s_snap, snap, hdr_snap = _http_call(
                self.config.coordinator_host,
                self.config.coordinator_admin_port,
                "GET",
                "/api/v1/admin/snapshot",
                headers={"X-Coordinator-Token": candidate},
                timeout=3.0,
            )
        except Exception as exc:
            with self._lock:
                has_existing = bool(self.config.admin_token)
                if not has_existing:
                    self.config.admin_token = candidate
                    self._admin_token_verified = False
                    self._state_cache = None
                    self._task_cache.clear()
            if has_existing:
                return 503, {
                    "error": f"Admin listener unreachable ({type(exc).__name__}); existing admin token preserved.",
                    "configured": True,
                    "verified": False,
                    "preserved_existing": True,
                }
            return 200, {
                "configured": True,
                "verified": False,
                "warning": f"Admin listener unreachable ({type(exc).__name__}); token kept in memory for retry.",
            }
        if s_snap == 200:
            with self._lock:
                self.config.admin_token = candidate
                self._admin_token_verified = True
                self._admin_backoff_until = 0.0
                self._state_cache = None
                self._task_cache.clear()
            self._clear_admin_token_failures()
            return 200, {
                "configured": True,
                "verified": True,
                "coordinator_id": snap.get("coordinator_id"),
                "instance_id": snap.get("instance_id"),
            }
        if s_snap == 429:
            retry_after = self._note_admin_429(hdr_snap)
            return 429, {
                "error": f"Coordinator admin rate limit active; retry after {retry_after}s",
                "retry_after_seconds": retry_after,
                "configured": bool(self.config.admin_token),
                "verified": False,
            }
        if s_snap in (401, 403):
            self._record_admin_token_failure()
            return 401, {
                "error": "Admin token rejected by coordinator",
                "configured": bool(self.config.admin_token),
                "verified": False,
            }
        return s_snap, {
            "error": f"Admin listener returned HTTP {s_snap}",
            "configured": bool(self.config.admin_token),
            "verified": False,
        }

    def clear_admin_token(self) -> dict[str, Any]:
        """Remove any in-memory admin token and invalidate cached coordinator state."""
        with self._lock:
            self.config.admin_token = None
            self._admin_token_verified = None
            self._admin_backoff_until = 0.0
            self._state_cache = None
            self._task_cache.clear()
            self._trace_cache.clear()
        return {"configured": False, "verified": False}

    def _note_admin_429(self, resp_headers: dict[str, str] | None) -> int:
        retry_after = _parse_retry_after(resp_headers, default_seconds=5)
        with self._lock:
            self._admin_backoff_until = max(self._admin_backoff_until, time.monotonic() + retry_after)
        return retry_after

    def _remaining_admin_backoff(self) -> int:
        with self._lock:
            rem = self._admin_backoff_until - time.monotonic()
        return max(0, int(math.ceil(rem))) if rem > 0 else 0

    def _invalidate_state_cache(self) -> None:
        with self._lock:
            self._state_cache = None

    def fetch_coordinator_state(self, *, force: bool = False) -> dict[str, Any]:
        # Coalesce concurrent/rapid polls so the dashboard stays well under the
        # coordinator's 60 req/60s admin rate limit even with multiple open tabs.
        if not force:
            with self._lock:
                if self._state_cache is not None and (time.monotonic() - self._state_cache[0]) < _STATE_CACHE_TTL_SECONDS:
                    return self._state_cache[1]
        with self._state_fetch_lock:
            if not force:
                with self._lock:
                    if self._state_cache is not None and (time.monotonic() - self._state_cache[0]) < _STATE_CACHE_TTL_SECONDS:
                        return self._state_cache[1]
            result = self._fetch_coordinator_state_uncached()
            with self._lock:
                self._state_cache = (time.monotonic(), result)
            return result

    def _fetch_coordinator_state_uncached(self) -> dict[str, Any]:
        worker_listener_ok = False
        admin_listener_ok = False
        coordinator_id: str | None = None
        instance_id: str | None = None
        unavailable_reason: str | None = None
        admin_retry_after: int = 0
        nodes: list[dict[str, Any]] = []
        tasks: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        handlers: list[dict[str, Any]] = []

        # Probe worker listener health/handshake (unauthenticated public loopback endpoints).
        try:
            s_w, hs, _ = _http_call(self.config.coordinator_host, self.config.coordinator_worker_port, "GET", "/api/v1/handshake", timeout=2.0)
            if s_w == 200:
                worker_listener_ok = True
                coordinator_id = hs.get("coordinator_id")
        except Exception:
            worker_listener_ok = False

        try:
            s_h, h_resp, _ = _http_call(self.config.coordinator_host, self.config.coordinator_worker_port, "GET", "/api/v1/handlers", timeout=2.0)
            if s_h == 200 and isinstance(h_resp.get("items"), list):
                handlers = h_resp["items"]
        except Exception:
            pass

        if not self.config.admin_token:
            unavailable_reason = "No server-side admin token configured — enter it in the Coordinator card below (or pass --admin-token-file / POCKETCOMPUTE_ADMIN_TOKEN)."
        elif (rem := self._remaining_admin_backoff()) > 0:
            admin_retry_after = rem
            unavailable_reason = f"Coordinator admin rate limit active; retrying in {rem}s"
        else:
            try:
                s_snap, snap, hdr_snap = _http_call(
                    self.config.coordinator_host,
                    self.config.coordinator_admin_port,
                    "GET",
                    "/api/v1/admin/snapshot",
                    headers=self._admin_headers(),
                    timeout=3.0,
                )
                if s_snap == 200:
                    admin_listener_ok = True
                    with self._lock:
                        self._admin_token_verified = True
                    coordinator_id = snap.get("coordinator_id") or coordinator_id
                    instance_id = snap.get("instance_id")
                    nodes = snap.get("nodes", [])
                elif s_snap == 429:
                    admin_retry_after = self._note_admin_429(hdr_snap)
                    unavailable_reason = f"Admin listener returned HTTP 429; retry after {admin_retry_after}s"
                else:
                    if s_snap in (401, 403):
                        with self._lock:
                            self._admin_token_verified = False
                    unavailable_reason = f"Admin listener returned HTTP {s_snap}"
            except Exception as exc:
                unavailable_reason = f"Admin listener unreachable: {type(exc).__name__}"

            if admin_listener_ok and self._remaining_admin_backoff() == 0:
                try:
                    s_t, t_resp, hdr_t = _http_call(
                        self.config.coordinator_host,
                        self.config.coordinator_admin_port,
                        "GET",
                        "/api/v1/tasks?limit=25",
                        headers=self._admin_headers(),
                        timeout=3.0,
                    )
                    if s_t == 200:
                        tasks = t_resp.get("tasks", [])
                    elif s_t == 429:
                        admin_retry_after = self._note_admin_429(hdr_t)
                except Exception:
                    pass
            if admin_listener_ok and self._remaining_admin_backoff() == 0:
                try:
                    s_e, e_resp, hdr_e = _http_call(
                        self.config.coordinator_host,
                        self.config.coordinator_admin_port,
                        "GET",
                        "/api/v1/events/recent?limit=50",
                        headers=self._admin_headers(),
                        timeout=3.0,
                    )
                    if s_e == 200:
                        events = e_resp.get("events", [])
                    elif s_e == 429:
                        admin_retry_after = self._note_admin_429(hdr_e)
                except Exception:
                    pass

        win_ctrl = self.windows_worker.status()
        win_node = next(
            (n for n in nodes if n.get("node_id") == self.config.windows_node_id or "win" in str(n.get("node_id", "")).lower()),
            None,
        )
        and_node = next(
            (n for n in nodes if "android" in str(n.get("node_id", "")).lower()),
            None,
        )

        # Distinguish genuine availability for each execution mode.
        win_ready = bool(
            win_ctrl["running"]
            or (win_node is not None and win_node.get("session_active") and win_node.get("status") in ("available", "busy"))
        )
        and_ready = bool(and_node is not None and and_node.get("connected") and and_node.get("session_active"))

        return {
            "timestamp_utc": _utc_iso(),
            "coordinator": {
                "worker_listener_url": f"http://{self.config.coordinator_host}:{self.config.coordinator_worker_port}",
                "admin_listener_url": f"http://{self.config.coordinator_host}:{self.config.coordinator_admin_port}",
                "worker_listener_ok": worker_listener_ok,
                "admin_listener_ok": admin_listener_ok,
                "admin_token_configured": bool(self.config.admin_token),
                "admin_token_verified": (
                    self._admin_token_verified
                    if self.config.admin_token
                    else None
                ),
                "coordinator_id": coordinator_id,
                "instance_id": instance_id,
                "task_count": len(tasks) if admin_listener_ok else None,
                "unavailable_reason": unavailable_reason,
                "retry_after_seconds": admin_retry_after if admin_retry_after > 0 else None,
            },
            "handlers": handlers,
            "windows_worker": {
                "node": win_node,
                "local_controller": win_ctrl,
                "ready_for_execution": win_ready,
            },
            "android_worker": {
                "node": and_node,
                "ready_for_execution": and_ready,
            },
            "tasks": tasks,
            "events": events,
            "active_dataset": self.datasets.active.metadata() if self.datasets.active else None,
            "sample_datasets": self.datasets.list_samples(),
            "benchmarks": self.build_benchmark_summary(),
        }

    def submit_dataset_task(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        mode = str(body.get("mode", "")).strip().lower()
        if mode not in _VALID_MODES:
            return 400, {"error": f"Invalid mode {mode!r}; expected one of {_VALID_MODES}"}
        handler_id = str(body.get("handler_id", TEXT_WORDCOUNT_HANDLER_ID)).strip()
        handler_version = str(body.get("handler_version", TEXT_WORDCOUNT_HANDLER_VERSION)).strip()
        if handler_id != TEXT_WORDCOUNT_HANDLER_ID or handler_version != TEXT_WORDCOUNT_HANDLER_VERSION:
            return 400, {"error": f"Unsupported dataset handler {handler_id}@{handler_version}"}
        chunk_max_bytes = body.get("chunk_max_bytes", 4096)
        if not isinstance(chunk_max_bytes, int) or isinstance(chunk_max_bytes, bool):
            return 400, {"error": "chunk_max_bytes must be an integer"}
        if self.datasets.active is None:
            return 400, {"error": "Load or upload a real dataset before submitting a task"}
        if not self.config.admin_token:
            return 503, {"error": "No server-side admin token configured; cannot submit to coordinator"}

        try:
            plan = self.datasets.preview_partition(chunk_max_bytes)
        except DatasetValidationError as exc:
            return 400, {"error": str(exc)}
        if not plan["integrity_ok"]:
            return 400, {"error": "Partition integrity check failed"}

        # Prevent duplicate submissions when client retries with same idempotency_key.
        raw_idem = body.get("idempotency_key")
        if isinstance(raw_idem, str) and raw_idem.strip():
            idem_key = raw_idem.strip()[:128]
            with self._lock:
                prev = self._recent_submissions.get(idem_key)
                if prev is not None and (time.monotonic() - prev[0]) < _SUBMIT_DEDUPE_WINDOW_SECONDS:
                    return prev[1], prev[2]
        else:
            idem_key = f"dash-{mode}-{secrets.token_hex(6)}"

        # Check coordinator backoff before sending extra admin requests.
        if (rem := self._remaining_admin_backoff()) > 0:
            return 429, {"error": f"Coordinator rate limit active; retry after {rem}s", "retry_after_seconds": rem}

        # Reuse cached coordinator state to avoid multiplying admin requests on submit.
        state = self.fetch_coordinator_state()
        if not state["coordinator"]["admin_listener_ok"]:
            retry_s = state["coordinator"].get("retry_after_seconds")
            if retry_s:
                return 429, {"error": state["coordinator"]["unavailable_reason"], "retry_after_seconds": retry_s}
            return 503, {"error": state["coordinator"]["unavailable_reason"] or "Coordinator admin listener unavailable"}
        supported_keys = {f"{h.get('handler_id')}@{h.get('handler_version')}" for h in state["handlers"]}
        if f"{handler_id}@{handler_version}" not in supported_keys:
            return 409, {
                "error": (
                    f"Running coordinator does not register {handler_id}@{handler_version}. "
                    "Restart the coordinator after updating code."
                )
            }

        # Enforce real worker availability (never simulate missing workers!).
        win_ready = state["windows_worker"]["ready_for_execution"]
        and_ready = state["android_worker"]["ready_for_execution"]
        if mode == "windows" and not win_ready:
            return 409, {"error": "Windows worker is unavailable. Click 'Start Local Windows Worker' first."}
        if mode == "android" and not and_ready:
            return 409, {"error": "Authenticated Android worker is disconnected or unavailable."}
        if mode == "distributed" and not (win_ready and and_ready):
            missing = []
            if not win_ready:
                missing.append("Windows worker")
            if not and_ready:
                missing.append("Android worker")
            return 409, {"error": f"Distributed mode requires both real workers. Unavailable: {', '.join(missing)}."}

        ds = self.datasets.active
        unit_count = int(plan["total_units"])
        if mode == "windows":
            roles = ["windows"] * unit_count
        elif mode == "android":
            roles = ["android"] * unit_count
        else:
            roles = ["any"] * unit_count

        idempotency_key = idem_key
        params = {
            "dataset_name": ds.dataset_name,
            "dataset_sha256": ds.sha256,
            "text": ds.text,
            "chunk_max_bytes": chunk_max_bytes,
        }
        # Compute independent local reference hash so UI can verify worker results strictly.
        ref_units = self._text_handler.partition(params)
        ref_results = []
        for u in ref_units:
            out, _ = self._text_handler.execute_unit(u.payload)
            ref_results.append((u.unit_index, out, "local-reference"))
        ref_summary, _ = self._text_handler.aggregate("ref-check", params, ref_results)

        t_submit_0 = time.monotonic()
        status_code, resp, resp_hdrs = _http_call(
            self.config.coordinator_host,
            self.config.coordinator_admin_port,
            "POST",
            "/api/v1/tasks",
            headers=self._admin_headers(),
            body={
                "handler_id": handler_id,
                "handler_version": handler_version,
                "parameters": params,
                "idempotency_key": idempotency_key,
                "constraints": {"timeout_seconds": 180, "lease_seconds": 60, "max_attempts": 3},
                "unit_target_roles": roles,
            },
            timeout=10.0,
        )
        if status_code == 429:
            retry_s = self._note_admin_429(resp_hdrs)
            return 429, {"error": f"Coordinator rate limit exceeded; retry after {retry_s}s", "retry_after_seconds": retry_s, "detail": resp}
        if status_code not in (200, 201):
            return status_code, {"error": f"Coordinator rejected task (HTTP {status_code})", "detail": resp}

        task_id = str(resp["task"]["task_id"])
        result_payload = {
            "task": resp["task"],
            "units": resp["units"],
            "mode": mode,
            "dataset_name": ds.dataset_name,
            "dataset_sha256": ds.sha256,
            "reference_sha256": ref_summary.result_sha256,
        }
        with self._lock:
            self._submitted_tasks[task_id] = {
                "task_id": task_id,
                "mode": mode,
                "dataset_name": ds.dataset_name,
                "dataset_sha256": ds.sha256,
                "chunk_max_bytes": chunk_max_bytes,
                "total_units": unit_count,
                "reference_sha256": ref_summary.result_sha256,
                "reference_token_count": ref_summary.token_count,
                "submitted_monotonic": t_submit_0,
                "submitted_at": _utc_iso(),
                "recorded": False,
            }
            self._recent_submissions[idempotency_key] = (time.monotonic(), status_code, result_payload)
            # Prune expired submission keys to keep memory strictly bounded.
            cutoff = time.monotonic() - 60.0
            for k in [k for k, (ts, _, _) in self._recent_submissions.items() if ts < cutoff]:
                del self._recent_submissions[k]
            self._state_cache = None
        return status_code, result_payload

    def fetch_task_trace(self, task_id: str) -> tuple[int, dict[str, Any]]:
        if not _TASK_ID_RE.match(task_id):
            return 400, {"error": "Invalid task_id"}
        if not self.config.admin_token:
            return 503, {"error": "No server-side admin token configured"}
        now = time.monotonic()
        with self._lock:
            cached = self._trace_cache.get(task_id)
            if cached is not None:
                c_at, c_term, c_code, c_payload = cached
                if c_term or (now - c_at) < _ACTIVE_TASK_CACHE_TTL_SECONDS:
                    return c_code, c_payload
        if (rem := self._remaining_admin_backoff()) > 0:
            return 429, {
                "error": f"Coordinator admin rate limit active; retry after {rem}s",
                "retry_after_seconds": rem,
            }
        try:
            code, resp, hdr = _http_call(
                self.config.coordinator_host,
                self.config.coordinator_admin_port,
                "GET",
                f"/api/v1/tasks/{task_id}/trace?limit=200",
                headers=self._admin_headers(),
                timeout=5.0,
            )
        except Exception as exc:
            return 503, {"error": f"Coordinator admin listener unreachable: {type(exc).__name__}"}
        if code == 429:
            retry_after = self._note_admin_429(hdr)
            return 429, {
                "error": f"Coordinator admin rate limit active; retry after {retry_after}s",
                "retry_after_seconds": retry_after,
            }
        clean = sanitize_output(resp)
        if code == 200:
            summary = clean.get("summary") if isinstance(clean.get("summary"), dict) else {}
            is_terminal = bool(summary.get("cancelled")) or any(
                isinstance(r, dict) and r.get("stage") in ("task.completed", "task.cancelled")
                for r in (clean.get("traces") or [])
            )
            with self._lock:
                if len(self._trace_cache) > 64:
                    self._trace_cache.pop(next(iter(self._trace_cache)))
                self._trace_cache[task_id] = (time.monotonic(), is_terminal, code, clean)
        return code, clean

    def fetch_task_detail(self, task_id: str) -> tuple[int, dict[str, Any]]:
        if not _TASK_ID_RE.fullmatch(task_id):
            return 400, {"error": "Invalid task_id"}
        if not self.config.admin_token:
            return 503, {"error": "No server-side admin token configured"}
        # Serve cached immutable terminal task detail or short-TTL active detail
        # to prevent redundant admin API calls.
        with self._lock:
            cached = self._task_cache.get(task_id)
            if cached is not None:
                cached_at, is_terminal, cached_payload = cached
                if is_terminal or (time.monotonic() - cached_at) < _ACTIVE_TASK_CACHE_TTL_SECONDS:
                    return 200, cached_payload
        if (rem := self._remaining_admin_backoff()) > 0:
            return 429, {"error": f"Coordinator rate limit active; retry after {rem}s", "retry_after_seconds": rem}
        s, detail, resp_hdrs = _http_call(
            self.config.coordinator_host,
            self.config.coordinator_admin_port,
            "GET",
            f"/api/v1/tasks/{task_id}",
            headers=self._admin_headers(),
            timeout=5.0,
        )
        if s == 429:
            retry_s = self._note_admin_429(resp_hdrs)
            return 429, {"error": f"Coordinator rate limit exceeded; retry after {retry_s}s", "retry_after_seconds": retry_s, "detail": detail}
        if s != 200:
            return s, {"error": f"Coordinator returned HTTP {s}", "detail": detail}

        task = detail.get("task", {})
        units = detail.get("units", [])
        agg = detail.get("aggregated_result")
        with self._lock:
            meta = self._submitted_tasks.get(task_id)
        ref_sha = meta["reference_sha256"] if meta else None
        actual_sha = agg.get("result_sha256") if isinstance(agg, dict) else None
        verified: bool | None = None
        if ref_sha is not None and actual_sha is not None:
            verified = actual_sha == ref_sha

        counts = {
            "queued": sum(1 for u in units if u.get("status") == "QUEUED"),
            "assigned": sum(1 for u in units if u.get("status") == "ASSIGNED"),
            "running": sum(1 for u in units if u.get("status") == "RUNNING"),
            "completed": sum(1 for u in units if u.get("status") == "COMPLETED"),
            "failed": sum(1 for u in units if u.get("status") == "FAILED"),
            "cancelled": sum(1 for u in units if u.get("status") == "CANCELLED"),
            "expired": sum(1 for u in units if u.get("status") == "EXPIRED"),
        }
        retries = sum(max(0, int(u.get("attempt_count", 0)) - 1) for u in units)

        # Record completed/terminal runs once into benchmark history using REAL timestamps only.
        if meta is not None and not meta["recorded"] and task.get("status") in ("COMPLETED", "FAILED", "CANCELLED", "EXPIRED"):
            created_s = task.get("created_at")
            done_s = task.get("completed_at")
            elapsed_ms: float | None = None
            if created_s and done_s:
                try:
                    t0 = datetime.fromisoformat(str(created_s).replace("Z", "+00:00"))
                    t1 = datetime.fromisoformat(str(done_s).replace("Z", "+00:00"))
                    elapsed_ms = round(max(0.0, (t1 - t0).total_seconds() * 1000.0), 2)
                except ValueError:
                    elapsed_ms = None
            by_nodes = agg.get("executed_by_nodes", {}) if isinstance(agg, dict) else {}
            win_tiles = sum(int(v) for k, v in by_nodes.items() if "win" in k.lower())
            and_tiles = sum(int(v) for k, v in by_nodes.items() if "android" in k.lower())
            run_entry = {
                "task_id": task_id,
                "mode": meta["mode"],
                "dataset_name": meta["dataset_name"],
                "dataset_sha256": meta["dataset_sha256"],
                "status": task.get("status"),
                "validation_status": "VALID" if verified is True else ("INVALID" if verified is False else "Unavailable"),
                "total_elapsed_ms": elapsed_ms,
                "total_tiles": task.get("total_units"),
                "completed_tiles": counts["completed"],
                "failed_tiles": counts["failed"],
                "windows_tile_count": win_tiles,
                "android_tile_count": and_tiles,
                "executed_by_nodes": by_nodes,
                "retry_count": retries,
                "result_sha256": actual_sha,
                "reference_sha256": ref_sha,
                "completed_at": done_s,
            }
            with self._lock:
                meta["recorded"] = True
                self._recorded_runs.append(run_entry)

        result_obj = {
            "task": task,
            "units": units,
            "unit_counts": counts,
            "retry_count": retries,
            "aggregated_result": agg,
            "meta": {k: v for k, v in meta.items() if k != "submitted_monotonic"} if meta else None,
            "reference_sha256": ref_sha,
            "verified": verified,
        }
        is_terminal = str(task.get("status", "")) in _TERMINAL_TASK_STATES
        with self._lock:
            if len(self._task_cache) >= 128:
                oldest_key = next(iter(self._task_cache))
                del self._task_cache[oldest_key]
            self._task_cache[task_id] = (time.monotonic(), is_terminal, result_obj)
        return 200, result_obj

    def cancel_task(self, task_id: str) -> tuple[int, dict[str, Any]]:
        if not _TASK_ID_RE.fullmatch(task_id):
            return 400, {"error": "Invalid task_id"}
        if not self.config.admin_token:
            return 503, {"error": "No server-side admin token configured"}
        code, resp, hdrs = _http_call(
            self.config.coordinator_host,
            self.config.coordinator_admin_port,
            "POST",
            f"/api/v1/tasks/{task_id}/cancel",
            headers=self._admin_headers(),
            timeout=5.0,
        )
        if code == 429:
            retry_s = self._note_admin_429(hdrs)
            return 429, {"error": f"Coordinator rate limit exceeded; retry after {retry_s}s", "retry_after_seconds": retry_s, "detail": resp}
        with self._lock:
            self._task_cache.pop(task_id, None)
            self._state_cache = None
        return code, resp

    def build_benchmark_summary(self) -> dict[str, Any]:
        with self._lock:
            runs = list(self._recorded_runs)
        by_mode: dict[str, dict[str, Any]] = {}
        for mode in _VALID_MODES:
            m_runs = [r for r in runs if r.get("mode") == mode]
            valid = [r for r in m_runs if r.get("status") == "COMPLETED" and r.get("validation_status") == "VALID" and r.get("total_elapsed_ms") is not None]
            vals = sorted(float(r["total_elapsed_ms"]) for r in valid)
            median = None
            if vals:
                mid = len(vals) // 2
                median = round(vals[mid] if len(vals) % 2 == 1 else (vals[mid - 1] + vals[mid]) / 2.0, 2)
            by_mode[mode] = {
                "mode": mode,
                "status": "measured" if valid else ("failed" if m_runs else "not_run"),
                "run_count": len(m_runs),
                "valid_count": len(valid),
                "median_elapsed_ms": median,
                "min_elapsed_ms": round(min(vals), 2) if vals else None,
                "max_elapsed_ms": round(max(vals), 2) if vals else None,
                "latest_run": m_runs[-1] if m_runs else None,
            }
        all_valid = all(by_mode[m]["valid_count"] > 0 and by_mode[m]["median_elapsed_ms"] is not None for m in _VALID_MODES)
        fastest = min(_VALID_MODES, key=lambda m: float(by_mode[m]["median_elapsed_ms"])) if all_valid else None
        return {
            "modes": by_mode,
            "all_three_valid": all_valid,
            "fastest_mode": fastest,
            "runs": runs,
        }


def create_dashboard_server(
    config: DashboardConfig,
    *,
    sample_dir: Path | None = None,
) -> tuple[ThreadingHTTPServer, DashboardAppState]:
    state = DashboardAppState(config, sample_dir=sample_dir)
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

    concurrency_sem = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)

    class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True
        request_queue_size = _MAX_CONCURRENT_REQUESTS

        def handle_error(self, request: Any, client_address: Any) -> None:
            # Prevent client disconnect resets from dumping noisy tracebacks or destabilizing the server.
            return

    class _Handler(BaseHTTPRequestHandler):
        timeout = 10.0

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _security_headers(self, extra: dict[str, str] | None = None) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)

        def _drain_body_bounded(self, *, max_seconds: float = 1.0) -> None:
            """Drain small unread POST bodies under a strict overall deadline to avoid TCP RST."""
            if self.command != "POST":
                return
            if (self.headers.get("Transfer-Encoding") or "").strip():
                self.close_connection = True
                return
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            try:
                length = int(raw_len)
            except ValueError:
                self.close_connection = True
                return
            if length <= 0 or length > _MAX_UPLOAD_REQUEST_BYTES:
                if length > _MAX_UPLOAD_REQUEST_BYTES:
                    self.close_connection = True
                return
            deadline = time.monotonic() + max_seconds
            remaining = length
            prev_timeout = self.connection.gettimeout()
            try:
                while remaining > 0:
                    time_left = deadline - time.monotonic()
                    if time_left <= 0.0:
                        self.close_connection = True
                        break
                    self.connection.settimeout(min(time_left, 0.5))
                    chunk = self.rfile.read(min(remaining, 8192))
                    if not chunk:
                        self.close_connection = True
                        break
                    remaining -= len(chunk)
            except OSError:
                self.close_connection = True
            finally:
                try:
                    self.connection.settimeout(prev_timeout)
                except OSError:
                    pass

        def _check_boundary(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in allowed_hosts:
                self._drain_body_bounded()
                self._send_json(403, {"error": "invalid_host"})
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin and origin not in allowed_origins:
                self._drain_body_bounded()
                self._send_json(403, {"error": "invalid_origin"})
                return False
            fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if fetch_site and fetch_site not in {"same-origin", "none"}:
                self._drain_body_bounded()
                self._send_json(403, {"error": "invalid_fetch_site"})
                return False
            return True

        def _is_json_content_type(self) -> bool:
            raw_ct = (self.headers.get("Content-Type") or "").strip()
            if not raw_ct:
                return False
            media_type = raw_ct.split(";", 1)[0].strip().lower()
            return media_type == "application/json"

        def _send_json(
            self,
            code: int,
            payload: dict[str, Any],
            *,
            attachment_name: str | None = None,
            retry_after: int | None = None,
        ) -> None:
            body = json.dumps(
                sanitize_output(payload),
                indent=2 if attachment_name else None,
                separators=None if attachment_name else (",", ":"),
            ).encode("utf-8")
            self.send_response(code)
            extra = {"Content-Type": "application/json; charset=utf-8", "Content-Length": str(len(body))}
            if self.close_connection:
                extra["Connection"] = "close"
            if attachment_name:
                extra["Content-Disposition"] = f'attachment; filename="{attachment_name}"'
            if retry_after is not None and retry_after > 0:
                extra["Retry-After"] = str(int(retry_after))
            self._security_headers(extra)
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            if (self.headers.get("Transfer-Encoding") or "").strip():
                self.close_connection = True
                raise ValueError("Transfer-Encoding is not supported; send Content-Length")
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len.strip())
            except ValueError as exc:
                self.close_connection = True
                raise ValueError("Invalid Content-Length") from exc
            if length < 0 or length > _MAX_UPLOAD_REQUEST_BYTES:
                self.close_connection = True
                raise ValueError(f"Request body exceeds limit ({_MAX_UPLOAD_REQUEST_BYTES} bytes)")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _handle_get_inner(self) -> None:
            if not self._check_boundary():
                return
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                nonce = secrets.token_urlsafe(16)
                html_body = render_dashboard_html(nonce).encode("utf-8")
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
            if path == "/health":
                self._send_json(200, {"status": "ok", "service": "pocketcompute-real-dataset-dashboard"})
                return
            if path == "/api/dashboard/state":
                self._send_json(200, state.fetch_coordinator_state())
                return
            if path == "/api/dashboard/datasets":
                self._send_json(
                    200,
                    {
                        "max_dataset_bytes": MAX_TEXT_DATASET_BYTES,
                        "samples": state.datasets.list_samples(),
                        "active": state.datasets.active.metadata() if state.datasets.active else None,
                    },
                )
                return
            if path == "/api/dashboard/benchmarks":
                self._send_json(200, state.build_benchmark_summary())
                return
            if path.startswith("/api/dashboard/tasks/") and path.endswith("/result/download"):
                tid = path[len("/api/dashboard/tasks/") : -len("/result/download")]
                code, detail = state.fetch_task_detail(tid)
                if code != 200:
                    self._send_json(code, detail, retry_after=detail.get("retry_after_seconds"))
                    return
                if not detail.get("aggregated_result"):
                    self._send_json(409, {"error": "Task has no aggregated result yet"})
                    return
                safe_file = f"{re.sub(r'[^A-Za-z0-9._-]', '_', tid)}_result.json"
                self._send_json(200, detail, attachment_name=safe_file)
                return
            if path.startswith("/api/dashboard/tasks/") and path.endswith("/trace"):
                tid = path[len("/api/dashboard/tasks/") : -len("/trace")]
                code, trace_data = state.fetch_task_trace(tid)
                self._send_json(code, trace_data, retry_after=trace_data.get("retry_after_seconds"))
                return
            if path.startswith("/api/dashboard/tasks/"):
                tid = path[len("/api/dashboard/tasks/") :]
                code, detail = state.fetch_task_detail(tid)
                self._send_json(code, detail, retry_after=detail.get("retry_after_seconds"))
                return
            self._send_json(404, {"error": "not_found"})

        def do_GET(self) -> None:  # noqa: N802
            if not concurrency_sem.acquire(blocking=False):
                try:
                    self._send_json(503, {"error": "dashboard_busy"}, retry_after=1)
                except OSError:
                    pass
                return
            try:
                self._handle_get_inner()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                return
            except Exception:
                try:
                    self._send_json(500, {"error": "internal_dashboard_error"})
                except OSError:
                    pass
            finally:
                concurrency_sem.release()

        def _handle_post_inner(self) -> None:
            if not self._check_boundary():
                return
            path = urlparse(self.path).path
            if path in ("/api/dashboard/admin-token", "/api/dashboard/admin-token/clear"):
                if not self._is_json_content_type():
                    self._drain_body_bounded()
                    self._send_json(415, {"error": "Content-Type must be application/json"})
                    return
            else:
                raw_len = (self.headers.get("Content-Length") or "0").strip()
                if raw_len not in ("", "0") and (self.headers.get("Content-Type") or "").strip():
                    if not self._is_json_content_type():
                        self._drain_body_bounded()
                        self._send_json(415, {"error": "Content-Type must be application/json"})
                        return
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/dashboard/admin-token":
                code, resp = state.set_admin_token(body.get("token"))
                self._send_json(code, resp, retry_after=resp.get("retry_after_seconds"))
                return
            if path == "/api/dashboard/admin-token/clear":
                resp = state.clear_admin_token()
                self._send_json(200, resp)
                return
            if path == "/api/dashboard/datasets/select":
                try:
                    loaded = state.datasets.select_sample(str(body.get("dataset_name", "")))
                except DatasetValidationError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, {"active": loaded.metadata()})
                return
            if path == "/api/dashboard/datasets/upload":
                filename = str(body.get("filename", ""))
                b64 = body.get("content_b64")
                if not isinstance(b64, str) or not b64:
                    self._send_json(400, {"error": "Missing content_b64 upload data"})
                    return
                try:
                    raw = base64.b64decode(b64.encode("ascii"), validate=True)
                    loaded = state.datasets.stage_upload(filename, raw)
                except (ValueError, DatasetValidationError) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, {"active": loaded.metadata()})
                return
            if path == "/api/dashboard/datasets/partition":
                chunk_max = body.get("chunk_max_bytes", 4096)
                try:
                    plan = state.datasets.preview_partition(chunk_max)
                except DatasetValidationError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, plan)
                return
            if path == "/api/dashboard/worker/start":
                try:
                    st = state.windows_worker.start()
                    state._invalidate_state_cache()
                except Exception as exc:
                    self._send_json(503, {"error": str(exc)})
                    return
                self._send_json(200, st)
                return
            if path == "/api/dashboard/worker/stop":
                st = state.windows_worker.stop()
                state._invalidate_state_cache()
                self._send_json(200, st)
                return
            if path == "/api/dashboard/tasks/submit":
                code, resp = state.submit_dataset_task(body)
                self._send_json(code, resp, retry_after=resp.get("retry_after_seconds"))
                return
            if path.startswith("/api/dashboard/tasks/") and path.endswith("/cancel"):
                tid = path[len("/api/dashboard/tasks/") : -len("/cancel")]
                code, resp = state.cancel_task(tid)
                self._send_json(code, resp, retry_after=resp.get("retry_after_seconds"))
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if not concurrency_sem.acquire(blocking=False):
                try:
                    self._send_json(503, {"error": "dashboard_busy"}, retry_after=1)
                except OSError:
                    pass
                return
            try:
                self._handle_post_inner()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                return
            except Exception:
                try:
                    self._send_json(500, {"error": "internal_dashboard_error"})
                except OSError:
                    pass
            finally:
                concurrency_sem.release()

    return _BoundedThreadingHTTPServer((config.host, config.port), _Handler), state


def main() -> int:
    parser = argparse.ArgumentParser(description="PocketCompute real dataset execution dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--coordinator-host", default="127.0.0.1")
    parser.add_argument("--worker-port", type=int, default=8000)
    parser.add_argument("--admin-port", type=int, default=8001)
    parser.add_argument("--admin-token-file", default=None)
    parser.add_argument("--benchmark-file", default=None)
    args = parser.parse_args()

    token = None
    if args.admin_token_file:
        token = Path(args.admin_token_file).read_text(encoding="utf-8").strip()
    elif os.getenv("POCKETCOMPUTE_ADMIN_TOKEN"):
        token = os.getenv("POCKETCOMPUTE_ADMIN_TOKEN", "").strip()

    cfg = DashboardConfig(
        host=args.host,
        port=args.port,
        coordinator_host=args.coordinator_host,
        coordinator_worker_port=args.worker_port,
        coordinator_admin_port=args.admin_port,
        admin_token=token,
        benchmark_file=Path(args.benchmark_file) if args.benchmark_file else None,
    )
    server, state = create_dashboard_server(cfg)
    print(f"PocketCompute Real Dataset Execution Console: http://{cfg.host}:{cfg.port}/")
    print("Loopback-only | Zero fictional data | Admin credentials stay server-side only")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        state.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
