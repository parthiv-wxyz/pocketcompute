"""FastAPI coordinator application with separated worker and admin listeners."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import math
import re
import secrets
import sqlite3
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError

from shared.protocol.connectivity import ConnectivityAnnouncement, ConnectivityResponse
from shared.protocol.events import (
    AdminSnapshotResponse,
    RecentEventsResponse,
    TransportSnapshot,
    WorkerStateEventMessage,
)
from shared.protocol.models import (
    APIError,
    CapabilityProfile,
    ConnectionReadyMessage,
    CoordinatorChallengeRequest,
    CoordinatorChallengeResponse,
    ErrorResponse,
    HandshakeResponse,
    HeartbeatAckMessage,
    HeartbeatMessage,
    HealthResponse,
    NodeListResponse,
    NodeProfileResponse,
    NodeSummary,
    PairClaimRequest,
    PairClaimResponse,
    PairConfirmRequest,
    PairConfirmResponse,
    PairingListResponse,
    PairRequestCreate,
    PairRequestResponse,
    PairStatusRequest,
    PairStatusResponse,
    PendingPairingSummary,
    SessionInfo,
    SessionRenewResponse,
    SessionRevocationResponse,
    SessionStatusResponse,
    UnpairResponse,
    WebSocketErrorMessage,
)
from shared.protocol.workloads import (
    CreateTaskRequest,
    HandlerDescriptor,
    HandlerRegistrationRef,
    TEXT_WORDCOUNT_HANDLER_ID,
    TaskDetailResponse,
    TaskErrorInfo,
    TaskListResponse,
    TaskResultSummary,
    TaskSummary,
    TextWordCountResultSummary,
    WorkAssignment,
    WorkClaimRequest,
    WorkClaimResponse,
    WorkerHandlersUpdateRequest,
    WorkerHandlersUpdateResponse,
    WorkProgressRequest,
    WorkProgressResponse,
    WorkResultRequest,
    WorkResultResponse,
    WorkUnitSummary,
    canonical_json,
)
from services.execution import HandlerValidationError, UnknownHandlerError, build_default_registry

from .adb import (
    AdbClient,
    AdbConfigurationError,
    AdbDiscoveryResult,
    AdbError,
    UsbDeviceMonitor,
    UsbTransportManager,
    discover_adb_config,
)
from .admin_ui import admin_csp, render_admin_html
from .config import CoordinatorConfig, default_database_path
from .connections import ActiveConnection, ConnectionRegistry, close_websocket
from .db import Database, decode_time, encode_time, utc_now
from .events import CoordinatorEventHub
from .identity import SIGNATURE_ALGORITHM, CoordinatorIdentity
from .security import (
    PairingRateLimiter,
    SessionCleanupGate,
    admin_tokens_match,
    derive_pairing_verification_code,
    new_token,
    parse_bearer_token,
    token_hash,
    tokens_match,
    validate_idempotency_key,
    validate_request_id,
)

logger = logging.getLogger(__name__)

bearer = HTTPBearer(auto_error=False)
_FORBIDDEN_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "authorization",
        "auth",
        "bearer",
        "coordinator_token",
        "x-coordinator-token",
        "api_key",
        "secret",
    }
)
_MAX_WS_DEDUPE_IDS = 128
_SSE_KEEPALIVE_SECONDS = 15.0
_ADMIN_EXACT_PATHS = frozenset(
    {
        "/admin",
        "/api/v1/admin/snapshot",
        "/api/v1/events/recent",
        "/api/v1/events/stream",
        "/api/v1/pair/requests",
        "/api/v1/pair/confirm",
        "/api/v1/nodes",
        "/api/v1/tasks",
        "/api/v1/work/reclaim",
    }
)
_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"cache-control", b"no-store"),
    (b"referrer-policy", b"no-referrer"),
)
_WORKER_SUPPORTED_ENDPOINTS: list[str] = [
    "GET /health",
    "GET /api/v1/handshake",
    "POST /api/v1/auth/challenge",
    "POST /api/v1/connectivity/announce",
    "POST /api/v1/pair/request",
    "POST /api/v1/pair/status",
    "POST /api/v1/pair/claim",
    "GET /api/v1/sessions/me",
    "POST /api/v1/sessions/renew",
    "PUT /api/v1/nodes/{node_id}/profile",
    "POST /api/v1/nodes/{node_id}/heartbeat",
    "GET /api/v1/handlers",
    "PUT /api/v1/nodes/{node_id}/handlers",
    "POST /api/v1/work/claim",
    "POST /api/v1/work/progress",
    "POST /api/v1/work/result",
    "WS /api/v1/ws/worker/{node_id}",
]


class _BodyTooLargeError(Exception):
    """Raised internally when a streamed HTTP request body exceeds configured limits."""


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    session_id: str
    expires_at: datetime
    node: object


class CoordinatorRuntime:
    """Shared coordinator state mounted by separated worker and admin FastAPI apps."""

    def __init__(
        self,
        config: CoordinatorConfig,
        *,
        database: Database,
        identity: CoordinatorIdentity,
        usb_monitor: UsbDeviceMonitor | None = None,
        adb_config_resolver: Callable = discover_adb_config,
    ) -> None:
        self.config = config
        self.database = database
        self.identity = identity
        self.events = CoordinatorEventHub()
        self.connections = ConnectionRegistry()
        self.handler_registry = build_default_registry()
        self.session_cleanup = SessionCleanupGate()
        self.retention_cleanup = SessionCleanupGate(interval_seconds=3600.0)
        self.pair_request_ip_limiter = PairingRateLimiter(
            max_requests=config.pair_request_rate_limit,
            window_seconds=config.pair_rate_window_seconds,
        )
        self.pair_request_node_limiter = PairingRateLimiter(
            max_requests=config.pair_request_rate_limit,
            window_seconds=config.pair_rate_window_seconds,
        )
        self.pair_poll_ip_limiter = PairingRateLimiter(
            max_requests=config.pair_poll_rate_limit,
            window_seconds=config.pair_rate_window_seconds,
        )
        self.pair_poll_node_limiter = PairingRateLimiter(
            max_requests=config.pair_poll_rate_limit,
            window_seconds=config.pair_rate_window_seconds,
        )
        self.admin_auth_limiter = PairingRateLimiter(
            max_requests=config.admin_auth_rate_limit,
            window_seconds=60.0,
        )
        self.general_limiter = PairingRateLimiter(
            max_requests=config.general_rate_limit,
            window_seconds=60.0,
        )
        self.adb_config_resolver = adb_config_resolver
        self.initial_usb_monitor = usb_monitor
        self.usb_monitor: UsbDeviceMonitor | None = usb_monitor
        self.usb_transport: UsbTransportManager | None = usb_monitor.manager if usb_monitor is not None else None
        self.adb_discovery: AdbDiscoveryResult | None = None
        self._startup_lock = asyncio.Lock()
        self._started = False
        self._stopped = False

        if self.usb_monitor is not None:
            self.usb_monitor.manager.set_state_change_callback(self._on_transport_change)

    def _on_transport_change(self, forwarded: bool, snapshot: dict[str, object]) -> None:
        self.events.publish(
            "worker.transport.connected" if forwarded else "worker.transport.disconnected",
            payload={
                "state": snapshot.get("state"),
                "serial": snapshot.get("serial"),
                "device_state": snapshot.get("device_state"),
                "forwarded": forwarded,
                "reason": snapshot.get("last_error"),
            },
        )

    def transport_snapshot(self) -> TransportSnapshot:
        monitor = self.usb_transport
        if monitor is None:
            return TransportSnapshot()
        snap = monitor.snapshot()
        return TransportSnapshot(
            state=str(snap.get("state") or "disconnected"),
            serial=snap.get("serial") if isinstance(snap.get("serial"), str) else None,
            device_state=snap.get("device_state") if isinstance(snap.get("device_state"), str) else None,
            forwarded=bool(snap.get("forwarded")),
            forwarded_serial=snap.get("forwarded_serial") if isinstance(snap.get("forwarded_serial"), str) else None,
            selected_serial=snap.get("selected_serial") if isinstance(snap.get("selected_serial"), str) else None,
            last_error=snap.get("last_error") if isinstance(snap.get("last_error"), str) else None,
        )

    async def startup(self) -> None:
        """Idempotently initialize loop bindings, event hub, and optional USB monitor."""
        async with self._startup_lock:
            if self._started:
                return
            self._started = True
            self._stopped = False
            self.events.attach_loop(asyncio.get_running_loop())
            logger.info(
                "Starting PocketCompute coordinator worker=%s:%d admin=%s:%d (usb_auto_monitor=%s, db=%s, fp=%s)",
                self.config.host,
                self.config.port,
                self.config.admin_host,
                self.config.admin_port,
                self.config.usb_auto_monitor or self.initial_usb_monitor is not None,
                self.config.database_path,
                self.identity.fingerprint_sha256,
            )
            self.events.publish(
                "coordinator.started",
                payload={
                    "coordinator_id": self.config.coordinator_id,
                    "protocol_version": self.config.protocol_version,
                    "host": self.config.host,
                    "port": self.config.port,
                    "admin_host": self.config.admin_host,
                    "admin_port": self.config.admin_port,
                },
            )
            if self.usb_monitor is None and self.config.usb_auto_monitor:
                try:
                    adb_config, discovery_result = await asyncio.to_thread(
                        self.adb_config_resolver,
                        default_port=self.config.port,
                    )
                except AdbConfigurationError as exc:
                    logger.error("ADB discovery failed due to invalid explicit configuration: %s", exc)
                    self.events.publish("coordinator.stopped", payload={"reason": "adb_configuration_error"})
                    self.events.shutdown()
                    raise
                except AdbError as exc:
                    logger.warning("ADB discovery failed; USB auto-monitoring disabled: %s", exc)
                    self.adb_discovery = None
                    self.usb_monitor = None
                    self.usb_transport = None
                else:
                    logger.info(
                        "ADB discovered: %s (source=%s, version=%s)",
                        discovery_result.executable,
                        discovery_result.source,
                        discovery_result.version,
                    )
                    monitor = UsbDeviceMonitor(
                        UsbTransportManager(AdbClient(adb_config), on_state_change=self._on_transport_change)
                    )
                    self.adb_discovery = discovery_result
                    self.usb_monitor = monitor
                    self.usb_transport = monitor.manager

            if self.usb_monitor is not None:
                self.usb_monitor.manager.set_state_change_callback(self._on_transport_change)
                started = self.usb_monitor.start()
                snapshot = self.usb_monitor.manager.snapshot()
                logger.info(
                    "USB monitor %s (state=%s, forwarded=%s, selected_serial=%s)",
                    "started" if started else "already running",
                    snapshot["state"],
                    snapshot["forwarded"],
                    snapshot["selected_serial"] or "auto",
                )

    async def shutdown(self) -> None:
        """Idempotently stop the USB monitor and event hub."""
        async with self._startup_lock:
            if self._stopped or not self._started:
                return
            self._stopped = True
            if self.usb_monitor is not None:
                await asyncio.to_thread(self.usb_monitor.stop, remove_forward=True)
                snapshot = self.usb_monitor.manager.snapshot()
                logger.info("USB monitor stopped (state=%s, forwarded=%s)", snapshot["state"], snapshot["forwarded"])
            self.events.publish("coordinator.stopped", payload={"coordinator_id": self.config.coordinator_id})
            self.events.shutdown()


def build_runtime(
    config: CoordinatorConfig,
    *,
    usb_monitor: UsbDeviceMonitor | None = None,
    adb_config_resolver: Callable = discover_adb_config,
    identity: CoordinatorIdentity | None = None,
) -> CoordinatorRuntime:
    """Initialize DB, recover stale states, prune expired records, and load coordinator identity."""
    database = Database(config.database_path)
    now = utc_now()
    recovered = database.recover_stale_node_states(now)
    if recovered:
        logger.info("Recovered %d stale online/busy node state(s) to offline on startup", recovered)
    work_recovery = database.recover_active_work_on_startup(now)
    if work_recovery["requeued"] or work_recovery["failed"] or work_recovery["expired_tasks"]:
        logger.info(
            "Recovered workload state on startup (requeued=%d, failed=%d, expired_tasks=%d)",
            work_recovery["requeued"],
            work_recovery["failed"],
            work_recovery["expired_tasks"],
        )
    cutoff = now - timedelta(days=config.retention_days)
    pruned_pairings = database.prune_terminal_pairings(cutoff)
    pruned_sessions = database.prune_ended_sessions(cutoff, now=now)
    if pruned_pairings or pruned_sessions:
        logger.info(
            "Startup retention cleanup removed %d terminal pairing(s) and %d ended session(s) older than %d days",
            pruned_pairings,
            pruned_sessions,
            config.retention_days,
        )
    coord_identity = identity if identity is not None else CoordinatorIdentity.load_or_create(
        config.resolved_identity_key_path
    )
    return CoordinatorRuntime(
        config,
        database=database,
        identity=coord_identity,
        usb_monitor=usb_monitor,
        adb_config_resolver=adb_config_resolver,
    )


def _is_admin_route(method: str, path: str) -> bool:
    if path in _ADMIN_EXACT_PATHS:
        return True
    if path.startswith("/api/v1/tasks/"):
        return True
    if path.startswith("/api/v1/nodes/") and path.endswith("/sessions/revoke"):
        return True
    if method.upper() == "DELETE" and path.startswith("/api/v1/nodes/"):
        return True
    return False


def _task_summary_from_row(row: sqlite3.Row) -> TaskSummary:
    error_info = None
    if row["error_code"]:
        error_info = TaskErrorInfo(
            code=str(row["error_code"]),
            message=str(row["error_message"] or row["error_code"]),
        )
    return TaskSummary(
        task_id=str(row["task_id"]),
        handler_id=str(row["handler_id"]),
        handler_version=str(row["handler_version"]),
        status=row["status"],
        total_units=int(row["total_units"]),
        completed_units=int(row["completed_units"]),
        failed_units=int(row["failed_units"]),
        deadline_at=decode_time(row["deadline_at"]),
        lease_seconds=int(row["lease_seconds"]),
        max_attempts=int(row["max_attempts"]),
        result_sha256=row["result_sha256"],
        error=error_info,
        created_at=decode_time(row["created_at"]),
        updated_at=decode_time(row["updated_at"]),
        completed_at=decode_time(row["completed_at"]),
    )


def _parse_aggregated_summary(
    handler_id: str, raw_json: str | None
) -> TaskResultSummary | TextWordCountResultSummary | None:
    if not raw_json:
        return None
    if handler_id == TEXT_WORDCOUNT_HANDLER_ID:
        return TextWordCountResultSummary.model_validate_json(raw_json)
    return TaskResultSummary.model_validate_json(raw_json)


def _work_unit_summary_from_row(row: sqlite3.Row) -> WorkUnitSummary:
    error_info = None
    if row["error_code"]:
        error_info = TaskErrorInfo(
            code=str(row["error_code"]),
            message=str(row["error_message"] or row["error_code"]),
        )
    return WorkUnitSummary(
        work_unit_id=str(row["work_unit_id"]),
        task_id=str(row["task_id"]),
        unit_index=int(row["unit_index"]),
        status=row["status"],
        target_role=row["target_role"],
        input_sha256=str(row["input_sha256"]),
        attempt_count=int(row["attempt_count"]),
        max_attempts=int(row["max_attempts"]),
        current_attempt_id=row["current_attempt_id"],
        assigned_node_id=row["assigned_node_id"],
        lease_expires_at=decode_time(row["lease_expires_at"]),
        progress_percent=int(row["progress_percent"]),
        result_sha256=row["result_sha256"],
        error=error_info,
        updated_at=decode_time(row["updated_at"]),
        completed_at=decode_time(row["completed_at"]),
    )


async def _push_worker_state_event(runtime: CoordinatorRuntime, node_id: str, event) -> None:
    envelope = WorkerStateEventMessage(
        protocol_version=runtime.config.protocol_version,
        timestamp_utc=event.occurred_at,
        payload={
            "event_id": event.event_id,
            "event_type": event.event_type,
            "schema_version": event.schema_version,
            "instance_id": event.instance_id,
            "node_id": event.node_id,
            "sequence": event.sequence,
            "occurred_at": encode_time(event.occurred_at),
            "payload": event.payload,
        },
    ).model_dump(mode="json")
    await runtime.connections.send_json_to_node(node_id, envelope)


def _allowed_host_values(port: int, configured_allowed_hosts: tuple[str, ...] | None) -> frozenset[str]:
    if configured_allowed_hosts is not None:
        return frozenset(h.strip().lower() for h in configured_allowed_hosts if h.strip())
    return frozenset(
        {
            "127.0.0.1",
            f"127.0.0.1:{port}",
            "localhost",
            f"localhost:{port}",
            "[::1]",
            f"[::1]:{port}",
        }
    )


def _allowed_admin_origins(port: int) -> frozenset[str]:
    origins = {
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"http://[::1]:{port}",
    }
    if port == 80:
        origins.update({"http://127.0.0.1", "http://localhost", "http://[::1]"})
    return frozenset(origins)


def _safe_log_node_id(node_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "?", node_id)[:64]


def _extract_header_values(headers: list[tuple[bytes, bytes]], name: bytes) -> list[str]:
    return [val.decode("latin-1") for key, val in headers if key.lower() == name]


def _extract_request_id_from_scope(scope: dict) -> str:
    values = _extract_header_values(scope.get("headers") or [], b"x-request-id")
    candidate = validate_request_id(values[0]) if values else None
    return candidate if candidate is not None else secrets.token_hex(8)


def _merge_security_headers(
    headers: list[tuple[bytes, bytes]],
    *,
    is_admin_html: bool = False,
) -> list[tuple[bytes, bytes]]:
    existing_names = {k.lower() for k, _ in headers}
    merged = list(headers)
    for name, value in _SECURITY_HEADERS:
        if name not in existing_names:
            merged.append((name, value))
    if is_admin_html and b"x-frame-options" not in existing_names:
        merged.append((b"x-frame-options", b"DENY"))
    return merged


class SecurityBoundaryMiddleware:
    """Pure ASGI middleware enforcing Host/Origin checks, streaming body cap, and security headers."""

    def __init__(
        self,
        app,
        *,
        role: Literal["worker", "admin", "combined"],
        port: int,
        max_body_bytes: int,
        allowed_hosts: tuple[str, ...] | None = None,
    ) -> None:
        self.app = app
        self.role = role
        self.port = port
        self.max_body_bytes = max_body_bytes
        self.allowed_hosts = _allowed_host_values(port, allowed_hosts)
        self.allowed_admin_origins = _allowed_admin_origins(port)

    async def _send_http_error(self, send, scope: dict, status_code: int, code: str, message: str) -> None:
        payload = ErrorResponse(
            error=APIError(
                code=code,
                message=message,
                request_id=_extract_request_id_from_scope(scope),
            )
        ).model_dump(mode="json")
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = _merge_security_headers(
            [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ]
        )
        await send({"type": "http.response.start", "status": status_code, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers") or []
        path = scope.get("path") or ""
        method = scope.get("method") or "GET"

        # 1. Host allowlist validation.
        host_values = _extract_header_values(headers, b"host")
        if len(host_values) != 1 or host_values[0].strip().lower() not in self.allowed_hosts:
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 4403, "reason": "invalid_host"})
            else:
                await self._send_http_error(send, scope, 403, "invalid_host", "Host header is not allowed")
            return

        # 2. Origin validation (strictly reject any Origin on worker; loopback-same-origin on admin).
        origin_values = _extract_header_values(headers, b"origin")
        is_admin = (self.role == "admin") or (self.role == "combined" and _is_admin_route(method, path))
        if origin_values:
            if not is_admin:
                if scope_type == "websocket":
                    await send({"type": "websocket.close", "code": 4403, "reason": "invalid_origin"})
                else:
                    await self._send_http_error(
                        send, scope, 403, "invalid_origin", "Browser Origin headers are not permitted on worker routes"
                    )
                return
            if len(origin_values) != 1 or origin_values[0].strip().lower() not in self.allowed_admin_origins:
                if scope_type == "websocket":
                    await send({"type": "websocket.close", "code": 4403, "reason": "invalid_origin"})
                else:
                    await self._send_http_error(send, scope, 403, "invalid_origin", "Origin header is not allowed")
                return

        if scope_type == "websocket":
            await self.app(scope, receive, send)
            return

        # 3. Pre-check Content-Length before reading body.
        cl_values = _extract_header_values(headers, b"content-length")
        if len(cl_values) > 1:
            await self._send_http_error(send, scope, 400, "invalid_content_length", "Multiple Content-Length headers")
            return
        if cl_values:
            try:
                content_length = int(cl_values[0].strip())
            except ValueError:
                await self._send_http_error(send, scope, 400, "invalid_content_length", "Invalid Content-Length header")
                return
            if content_length < 0:
                await self._send_http_error(send, scope, 400, "invalid_content_length", "Invalid Content-Length header")
                return
            if content_length > self.max_body_bytes:
                await self._send_http_error(
                    send,
                    scope,
                    413,
                    "payload_too_large",
                    f"Request body exceeds maximum allowed size ({self.max_body_bytes} bytes)",
                )
                return

        # 4. Stream-bound HTTP request body bytes (catches chunked / misleading Content-Length).
        bytes_read = 0
        too_large = False
        response_started = False
        sent_413 = False
        is_admin_html = method.upper() == "GET" and path == "/admin"

        async def limited_receive():
            nonlocal bytes_read, too_large
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body") or b""
                bytes_read += len(chunk)
                if bytes_read > self.max_body_bytes:
                    too_large = True
                    raise _BodyTooLargeError()
            return message

        async def wrapped_send(message):
            nonlocal response_started, sent_413
            if too_large:
                if not response_started and not sent_413:
                    sent_413 = True
                    response_started = True
                    await self._send_http_error(
                        send,
                        scope,
                        413,
                        "payload_too_large",
                        f"Request body exceeds maximum allowed size ({self.max_body_bytes} bytes)",
                    )
                return
            if message.get("type") == "http.response.start":
                response_started = True
                raw_headers = list(message.get("headers") or [])
                message = {
                    **message,
                    "headers": _merge_security_headers(raw_headers, is_admin_html=is_admin_html),
                }
            await send(message)

        try:
            await self.app(scope, limited_receive, wrapped_send)
        except _BodyTooLargeError:
            if not response_started and not sent_413:
                sent_413 = True
                await self._send_http_error(
                    send,
                    scope,
                    413,
                    "payload_too_large",
                    f"Request body exceeds maximum allowed size ({self.max_body_bytes} bytes)",
                )


def _attach_runtime_state(app: FastAPI, runtime: CoordinatorRuntime) -> None:
    app.state.runtime = runtime
    app.state.config = runtime.config
    app.state.database = runtime.database
    app.state.identity = runtime.identity
    app.state.events = runtime.events
    app.state.connections = runtime.connections
    app.state.session_cleanup = runtime.session_cleanup
    app.state.pair_request_ip_limiter = runtime.pair_request_ip_limiter
    app.state.pair_request_node_limiter = runtime.pair_request_node_limiter
    app.state.pair_poll_ip_limiter = runtime.pair_poll_ip_limiter
    app.state.pair_poll_node_limiter = runtime.pair_poll_node_limiter
    app.state.pair_request_limiter = runtime.pair_request_ip_limiter
    app.state.pair_poll_limiter = runtime.pair_poll_ip_limiter
    app.state.admin_auth_limiter = runtime.admin_auth_limiter
    app.state.general_limiter = runtime.general_limiter
    app.state.adb_discovery = runtime.adb_discovery
    app.state.usb_monitor = runtime.usb_monitor
    app.state.usb_transport = runtime.usb_transport


def _register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, dict) else {"code": "http_error", "message": str(exc.detail)}
        safe_code = str(detail.get("code") or "http_error")
        safe_message = str(detail.get("message") or "Request failed")
        payload = ErrorResponse(error=APIError(request_id=request_id(request), code=safe_code, message=safe_message))
        return JSONResponse(status_code=exc.status_code, content=payload.model_dump(mode="json"), headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        payload = ErrorResponse(
            error=APIError(
                code="validation_error",
                message="Request validation failed",
                request_id=request_id(request),
            )
        )
        return JSONResponse(status_code=422, content=payload.model_dump(mode="json"))


def _make_lifespan(runtime: CoordinatorRuntime, *, manage_shutdown: bool):
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await runtime.startup()
        _app.state.adb_discovery = runtime.adb_discovery
        _app.state.usb_monitor = runtime.usb_monitor
        _app.state.usb_transport = runtime.usb_transport
        try:
            yield
        finally:
            if manage_shutdown:
                await runtime.shutdown()

    return lifespan


def _register_health_route(app: FastAPI, runtime: CoordinatorRuntime) -> None:
    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(protocol_version=runtime.config.protocol_version)


def _build_pairing_summaries(runtime: CoordinatorRuntime, now: datetime) -> list[PendingPairingSummary]:
    database = runtime.database
    database.cleanup_expired_pairings(now)
    summaries: list[PendingPairingSummary] = []
    for row in database.list_pairing_requests(now=now):
        try:
            node_data = json.loads(row["node_payload"])
            display_name = node_data["display_name"]
            role = node_data["role"]
            agent_version = node_data["agent_version"]
            protocol_version = node_data["protocol_version"]
        except (TypeError, ValueError, KeyError):
            logger.warning("Skipping corrupt pairing request payload for request_id=%s", row["request_id"])
            continue
        raw_capability = row["capability_json"] if "capability_json" in row.keys() else None
        parsed_capability: CapabilityProfile | None = None
        if raw_capability:
            try:
                parsed_capability = CapabilityProfile.model_validate(json.loads(raw_capability))
            except (TypeError, ValueError, ValidationError):
                parsed_capability = None
        verification_code = derive_pairing_verification_code(
            row["request_id"],
            row["node_id"],
            runtime.identity.fingerprint_sha256,
            row["token_hash"],
        )
        summaries.append(
            PendingPairingSummary(
                request_id=row["request_id"],
                node_id=row["node_id"],
                display_name=display_name,
                role=role,
                agent_version=agent_version,
                protocol_version=protocol_version,
                status=row["status"],
                created_at=decode_time(row["created_at"]),
                expires_at=decode_time(row["expires_at"]),
                capability_profile=parsed_capability,
                verification_code=verification_code,
            )
        )
    return summaries


def _build_node_summaries(runtime: CoordinatorRuntime, now: datetime) -> list[NodeSummary]:
    return [
        node_summary(
            row,
            runtime.database,
            connected=runtime.connections.has_current(row["node_id"]),
            session_active=runtime.database.has_active_session(row["node_id"], now),
        )
        for row in runtime.database.list_nodes()
    ]


def _register_worker_routes(app: FastAPI, runtime: CoordinatorRuntime) -> None:
    runtime_config = runtime.config
    database = runtime.database
    event_hub = runtime.events
    identity = runtime.identity

    async def _push_worker_event(node_id: str, event) -> None:
        envelope = WorkerStateEventMessage(
            protocol_version=runtime_config.protocol_version,
            timestamp_utc=event.occurred_at,
            payload={
                "event_id": event.event_id,
                "event_type": event.event_type,
                "schema_version": event.schema_version,
                "instance_id": event.instance_id,
                "node_id": event.node_id,
                "sequence": event.sequence,
                "occurred_at": encode_time(event.occurred_at),
                "payload": event.payload,
            },
        ).model_dump(mode="json")
        await runtime.connections.send_json_to_node(node_id, envelope)

    @app.get("/api/v1/handshake", response_model=HandshakeResponse)
    def handshake() -> HandshakeResponse:
        return HandshakeResponse(
            protocol_version=runtime_config.protocol_version,
            coordinator_id=runtime_config.coordinator_id,
            supported_endpoints=list(_WORKER_SUPPORTED_ENDPOINTS),
            coordinator_public_key_spki_b64=identity.public_key_spki_b64,
            coordinator_fingerprint_sha256=identity.fingerprint_sha256,
        )

    @app.post("/api/v1/auth/challenge", response_model=CoordinatorChallengeResponse)
    def auth_challenge(payload: CoordinatorChallengeRequest, request: Request) -> CoordinatorChallengeResponse:
        _enforce_rate_limit(runtime.general_limiter, request)
        issued_at = encode_time(utc_now())
        signature_b64 = identity.sign_challenge(runtime_config.coordinator_id, payload.nonce, issued_at)
        return CoordinatorChallengeResponse(
            coordinator_id=runtime_config.coordinator_id,
            coordinator_public_key_spki_b64=identity.public_key_spki_b64,
            coordinator_fingerprint_sha256=identity.fingerprint_sha256,
            nonce=payload.nonce,
            issued_at_utc=issued_at,
            signature_algorithm=SIGNATURE_ALGORITHM,
            signature_b64=signature_b64,
        )

    @app.post("/api/v1/connectivity/announce", response_model=ConnectivityResponse)
    def connectivity_announce(payload: ConnectivityAnnouncement, request: Request) -> ConnectivityResponse:
        # Unauthenticated strictly for the local loopback ADB development transport.
        if not is_loopback_request(request):
            raise api_error(
                403,
                "connectivity_requires_loopback",
                "USB connectivity announcement requires a loopback connection",
            )
        _enforce_rate_limit(runtime.general_limiter, request)
        if not protocol_major_compatible(payload.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_incompatible", "Connectivity protocol major version is not supported")
        return ConnectivityResponse(
            coordinator_id=runtime_config.coordinator_id,
            protocol_version=runtime_config.protocol_version,
        )

    @app.post("/api/v1/pair/request", response_model=PairRequestResponse, status_code=status.HTTP_201_CREATED)
    def pair_request(payload: PairRequestCreate, request: Request) -> PairRequestResponse:
        _enforce_rate_limit(
            runtime.pair_request_ip_limiter,
            request,
            payload.node.node_id,
            node_limiter=runtime.pair_request_node_limiter,
        )
        if not protocol_major_compatible(payload.node.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_incompatible", "Node protocol major version is not supported")
        now = utc_now()
        expires = now + timedelta(seconds=runtime_config.pairing_ttl_seconds)
        request_id_value = str(uuid4())
        claim_token = new_token()
        claim_token_hash = token_hash(claim_token)
        capability_payload = (
            payload.capability_profile.model_dump() if payload.capability_profile is not None else None
        )
        try:
            outcome = database.create_pairing_request_atomic(
                request_id_value,
                payload.node.node_id,
                payload.node.model_dump(),
                claim_token_hash,
                now,
                expires,
                max_active=runtime_config.max_pending_pairings,
                capability_profile=capability_payload,
            )
        except sqlite3.IntegrityError as exc:
            error_text = str(exc).lower()
            is_duplicate_node = (
                "unique constraint failed" in error_text and "pairing_requests.node_id" in error_text
            ) or database.get_active_pairing_for_node(payload.node.node_id, utc_now()) is not None
            if is_duplicate_node:
                raise api_error(
                    409,
                    "pairing_request_exists",
                    "An active pairing request already exists for this node; approve or cancel it in the coordinator admin console, or wait for it to expire.",
                ) from exc
            logger.error("Pairing request database integrity error: %s", exc)
            raise api_error(500, "database_integrity_error", "Unable to persist pairing request") from exc
        if outcome == "limit_reached":
            raise api_error(429, "pairing_limit_reached", "Too many active pairing requests")
        if outcome == "exists":
            raise api_error(
                409,
                "pairing_request_exists",
                "An active pairing request already exists for this node; approve or cancel it in the coordinator admin console, or wait for it to expire.",
            )
        verification_code = derive_pairing_verification_code(
            request_id_value,
            payload.node.node_id,
            identity.fingerprint_sha256,
            claim_token_hash,
        )
        event_hub.publish(
            "worker.pairing.requested",
            node_id=payload.node.node_id,
            payload={
                "request_id": request_id_value,
                "display_name": payload.node.display_name,
                "status": "pending",
                "expires_at": encode_time(expires),
                "has_capability_profile": capability_payload is not None,
            },
            occurred_at=now,
        )
        return PairRequestResponse(
            request_id=request_id_value,
            node_id=payload.node.node_id,
            status="pending",
            expires_at=expires,
            claim_token=claim_token,
            verification_code=verification_code,
            coordinator_public_key_spki_b64=identity.public_key_spki_b64,
            coordinator_fingerprint_sha256=identity.fingerprint_sha256,
        )

    @app.post("/api/v1/pair/status", response_model=PairStatusResponse)
    def pair_status(payload: PairStatusRequest, request: Request) -> PairStatusResponse:
        _enforce_rate_limit(
            runtime.pair_poll_ip_limiter,
            request,
            payload.node_id,
            node_limiter=runtime.pair_poll_node_limiter,
        )
        pairing = database.get_pairing_request(payload.request_id)
        if pairing is None or pairing["node_id"] != payload.node_id:
            raise api_error(404, "pairing_request_not_found", "Pairing request not found")
        if not tokens_match(payload.claim_token, pairing["token_hash"]):
            raise api_error(401, "invalid_pairing_credential", "Pairing credential is invalid")
        current_status = pairing["status"]
        if current_status in ("pending", "approved") and pairing_expired(pairing):
            database.set_pairing_status(payload.request_id, "expired", utc_now())
            refreshed = database.get_pairing_request(payload.request_id)
            current_status = refreshed["status"] if refreshed is not None else "expired"
        verification_code = derive_pairing_verification_code(
            pairing["request_id"],
            pairing["node_id"],
            identity.fingerprint_sha256,
            pairing["token_hash"],
        )
        return PairStatusResponse(
            request_id=pairing["request_id"],
            node_id=pairing["node_id"],
            status=current_status,
            expires_at=decode_time(pairing["expires_at"]),
            verification_code=verification_code,
            coordinator_public_key_spki_b64=identity.public_key_spki_b64,
            coordinator_fingerprint_sha256=identity.fingerprint_sha256,
        )

    @app.post("/api/v1/pair/claim", response_model=PairClaimResponse)
    def pair_claim(payload: PairClaimRequest, request: Request) -> PairClaimResponse:
        _enforce_rate_limit(
            runtime.pair_poll_ip_limiter,
            request,
            payload.node_id,
            node_limiter=runtime.pair_poll_node_limiter,
        )
        pairing = database.get_pairing_request(payload.request_id)
        if pairing is None or pairing["node_id"] != payload.node_id:
            raise api_error(404, "pairing_request_not_found", "Pairing request not found")
        if not tokens_match(payload.claim_token, pairing["token_hash"]):
            raise api_error(401, "invalid_pairing_credential", "Pairing credential is invalid")
        if pairing["status"] == "claimed":
            raise api_error(409, "pairing_claim_replayed", "Pairing credential has already been used")
        if pairing["status"] == "rejected":
            raise api_error(409, "pairing_not_approved", "Coordinator approval is required before claiming")
        if pairing_expired(pairing):
            transitioned = database.set_pairing_status(payload.request_id, "expired", utc_now())
            if not transitioned:
                current = database.get_pairing_request(payload.request_id)
                if current is not None and current["status"] == "claimed":
                    raise api_error(409, "pairing_claim_replayed", "Pairing credential has already been used")
            raise api_error(410, "pairing_credential_expired", "Pairing credential has expired")
        if pairing["status"] != "approved":
            raise api_error(409, "pairing_not_approved", "Coordinator approval is required before claiming")
        now = utc_now()
        session_token = new_token()
        session_id = str(uuid4())
        session_expires = now + timedelta(seconds=runtime_config.session_ttl_seconds)
        claimed = database.claim_pairing(
            payload.request_id,
            payload.node_id,
            token_hash(payload.claim_token),
            now,
            session_id,
            token_hash(session_token),
            session_expires,
        )
        if not claimed:
            current = database.get_pairing_request(payload.request_id)
            if current is not None and current["status"] == "claimed":
                raise api_error(409, "pairing_claim_replayed", "Pairing credential has already been used")
            raise api_error(401, "invalid_pairing_credential", "Pairing credential is invalid")
        event_hub.publish(
            "worker.authenticated",
            node_id=payload.node_id,
            payload={
                "request_id": payload.request_id,
                "session_id": session_id,
                "expires_at": encode_time(session_expires),
            },
            occurred_at=now,
        )
        return PairClaimResponse(
            request_id=payload.request_id,
            node_id=payload.node_id,
            session=SessionInfo(session_id=session_id, expires_at=session_expires),
            access_token=session_token,
        )

    @app.get("/api/v1/sessions/me", response_model=SessionStatusResponse)
    def session_me(principal: Annotated[AuthenticatedPrincipal, Depends(authenticated_principal)]) -> SessionStatusResponse:
        now = utc_now()
        node_id = principal.node["node_id"]
        database.confirm_session(principal.session_id, now)
        if not runtime.connections.has_current(node_id):
            event_hub.publish(
                "worker.authenticated",
                node_id=node_id,
                payload={
                    "session_id": principal.session_id,
                    "expires_at": encode_time(principal.expires_at),
                    "source": "session_verify",
                },
                occurred_at=now,
            )
        return SessionStatusResponse(
            session_id=principal.session_id,
            node_id=node_id,
            expires_at=principal.expires_at,
            protocol_version=runtime_config.protocol_version,
        )

    @app.post("/api/v1/sessions/renew", response_model=SessionRenewResponse)
    async def session_renew(
        request: Request,
        authorization: Annotated[str | None, Header(alias="Authorization")] = None,
        x_idempotency_key: Annotated[str | None, Header(alias="X-Idempotency-Key")] = None,
    ) -> SessionRenewResponse:
        _enforce_rate_limit(runtime.general_limiter, request)
        token = parse_bearer_token(authorization)
        if token is None:
            raise api_error(401, "invalid_authentication", "A valid paired-node bearer token is required")

        idempotency_key_hash: str | None = None
        if x_idempotency_key is not None:
            validated_key = validate_idempotency_key(x_idempotency_key)
            if validated_key is None:
                raise api_error(400, "invalid_idempotency_key", "X-Idempotency-Key format is invalid")
            idempotency_key_hash = token_hash(validated_key)

        principal, error_code, error_message = await asyncio.to_thread(
            authenticate_token_with_reason,
            database,
            token,
            runtime.session_cleanup,
            allow_renewed_for_retry=True,
        )
        if principal is None:
            raise api_error(
                401,
                error_code or "invalid_authentication",
                error_message or "A valid paired-node bearer token is required",
            )

        now = utc_now()
        node_id = principal.node["node_id"]
        new_session_id = str(uuid4())
        new_access_token = new_token()
        new_expires_at = now + timedelta(seconds=runtime_config.session_ttl_seconds)
        result = await asyncio.to_thread(
            database.renew_session_with_grace,
            principal.session_id,
            node_id,
            new_session_id,
            token_hash(new_access_token),
            now,
            new_expires_at,
            idempotency_key_hash=idempotency_key_hash,
            grace_seconds=runtime_config.session_renewal_grace_seconds,
            max_retries=runtime_config.session_renewal_max_retries,
        )
        if not result.succeeded:
            if result.outcome == "expired":
                raise api_error(401, "session_expired", "Worker session has expired")
            raise api_error(401, "session_revoked", "Worker session has been revoked")

        # Detach any active WS, persist offline state, and publish events synchronously
        # with no suspension point in between.
        invalidated = runtime.connections.pop_node(node_id)
        database.set_node_offline(node_id, now)
        if invalidated is not None:
            event_hub.publish(
                "worker.websocket.disconnected",
                node_id=node_id,
                payload={
                    "connection_id": invalidated.connection_id,
                    "status": "offline",
                    "reason": "session_renewed",
                },
                occurred_at=now,
            )
        event_hub.publish(
            "worker.session.renewed",
            node_id=node_id,
            payload={
                "session_id": new_session_id,
                "expires_at": encode_time(new_expires_at),
                "retry": result.is_retry,
            },
            occurred_at=now,
        )
        logger.info(
            "Worker session %s node_id=%s new_session_id=%s expires_at=%s",
            "renewal retried" if result.is_retry else "renewed",
            node_id,
            new_session_id,
            encode_time(new_expires_at),
        )
        if invalidated is not None:
            await close_websocket(invalidated.websocket, code=4001, reason="session renewed")
        return SessionRenewResponse(
            node_id=node_id,
            session=SessionInfo(session_id=new_session_id, expires_at=new_expires_at),
            access_token=new_access_token,
        )

    @app.put("/api/v1/nodes/{node_id}/profile", response_model=NodeProfileResponse)
    async def update_profile(
        node_id: str,
        profile: CapabilityProfile,
        request: Request,
        principal: Annotated[AuthenticatedPrincipal, Depends(authenticated_principal)],
    ) -> NodeProfileResponse:
        _enforce_rate_limit(runtime.general_limiter, request, node_id)
        node = node_summary(principal.node, database)
        require_same_node(node_id, node)
        now = utc_now()
        await asyncio.to_thread(database.confirm_session, principal.session_id, now)
        await asyncio.to_thread(database.update_profile, node_id, profile.model_dump(), now)
        profile_event = event_hub.publish(
            "worker.capabilities.updated",
            node_id=node_id,
            payload={
                "os_name": profile.os_name,
                "os_version": profile.os_version,
                "cpu_architecture": profile.cpu_architecture,
                "logical_cores": profile.logical_cores,
                "total_memory_bytes": profile.total_memory_bytes,
                "available_memory_bytes": profile.available_memory_bytes,
                "battery_percent": profile.battery_percent,
                "charging": profile.charging,
                "thermal_state": profile.thermal_state,
                "updated_at": encode_time(now),
            },
            occurred_at=now,
        )
        await _push_worker_event(node_id, profile_event)
        return await asyncio.to_thread(
            node_profile_response,
            database,
            node_id,
            connected=runtime.connections.has_current(node_id),
            session_active=database.has_active_session(node_id, now),
        )

    @app.post("/api/v1/nodes/{node_id}/heartbeat", response_model=NodeSummary)
    def heartbeat(
        node_id: str,
        payload: HeartbeatMessage,
        request: Request,
        principal: Annotated[AuthenticatedPrincipal, Depends(authenticated_principal)],
    ) -> NodeSummary:
        _enforce_rate_limit(runtime.general_limiter, request, node_id)
        node = node_summary(principal.node, database)
        require_same_node(node_id, node)
        if not protocol_major_compatible(payload.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_incompatible", "Node protocol major version is not supported")
        now = utc_now()
        database.confirm_session(principal.session_id, now)
        database.update_heartbeat(node_id, payload.payload.status, now, preserve_busy=True)
        row = database.get_node(node_id)
        assert row is not None
        event_hub.publish(
            "worker.heartbeat.updated",
            node_id=node_id,
            payload={
                "status": row["status"],
                "last_seen_at": encode_time(now),
                "source": "http",
            },
            occurred_at=now,
        )
        return node_summary(
            row,
            database,
            connected=runtime.connections.has_current(node_id),
            session_active=database.has_active_session(node_id, now),
        )

    @app.get("/api/v1/handlers", response_model=list[HandlerDescriptor])
    def list_worker_handlers() -> list[HandlerDescriptor]:
        return runtime.handler_registry.descriptors()

    @app.put("/api/v1/nodes/{node_id}/handlers", response_model=WorkerHandlersUpdateResponse)
    def update_node_handlers(
        node_id: str,
        payload: WorkerHandlersUpdateRequest,
        request: Request,
        principal: Annotated[AuthenticatedPrincipal, Depends(authenticated_principal)],
    ) -> WorkerHandlersUpdateResponse:
        _enforce_rate_limit(runtime.general_limiter, request, node_id=node_id)
        if not protocol_major_compatible(payload.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_mismatch", "Incompatible protocol major version")
        if principal.node["node_id"] != node_id:
            raise api_error(403, "node_access_denied", "Session cannot update another node's handlers")
        accepted: list[HandlerRegistrationRef] = []
        rejected: list[str] = []
        seen: set[tuple[str, str]] = set()
        for ref in payload.handlers:
            key = (ref.handler_id, ref.handler_version)
            if key in seen:
                continue
            seen.add(key)
            if runtime.handler_registry.supports(ref.handler_id, ref.handler_version):
                accepted.append(ref)
            else:
                rejected.append(f"{ref.handler_id}@{ref.handler_version}")
        now = utc_now()
        database.set_node_handlers(
            node_id,
            [(r.handler_id, r.handler_version) for r in accepted],
            now,
        )
        event_hub.publish(
            "worker.capabilities.updated",
            node_id=node_id,
            payload={"handlers": [f"{r.handler_id}@{r.handler_version}" for r in accepted]},
            occurred_at=now,
        )
        return WorkerHandlersUpdateResponse(
            node_id=node_id,
            accepted_handlers=accepted,
            rejected_handlers=rejected,
        )

    @app.post("/api/v1/work/claim", response_model=WorkClaimResponse)
    def claim_work_unit(
        payload: WorkClaimRequest,
        request: Request,
        principal: Annotated[AuthenticatedPrincipal, Depends(authenticated_principal)],
    ) -> WorkClaimResponse:
        node_id = str(principal.node["node_id"])
        _enforce_rate_limit(runtime.general_limiter, request, node_id=node_id)
        if not protocol_major_compatible(payload.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_mismatch", "Incompatible protocol major version")
        supported = [
            (r.handler_id, r.handler_version)
            for r in payload.supported_handlers
            if runtime.handler_registry.supports(r.handler_id, r.handler_version)
        ]
        if not supported:
            return WorkClaimResponse(assignment=None)
        now = utc_now()
        attempt_id = f"att-{uuid4().hex[:24]}"
        t_claim0 = time.perf_counter()
        claimed = database.claim_next_work_unit(
            node_id=node_id,
            supported_handlers=supported,
            worker_role_tag=payload.worker_role_tag,
            attempt_id=attempt_id,
            now=now,
        )
        claim_ms = (time.perf_counter() - t_claim0) * 1000.0
        if claimed is None:
            return WorkClaimResponse(assignment=None)
        database.record_execution_trace(
            task_id=claimed["task_id"],
            work_unit_id=claimed["work_unit_id"],
            attempt_id=claimed["attempt_id"],
            node_id=node_id,
            handler_id=claimed["handler_id"],
            handler_version=claimed["handler_version"],
            stage="work.assigned",
            status="ASSIGNED",
            duration_ms=claim_ms,
            correlation_id=request_id(request),
            occurred_at=now,
            metadata={"attempt_number": claimed["attempt_number"]},
        )
        event_hub.publish(
            "work.assigned",
            node_id=node_id,
            payload={
                "task_id": claimed["task_id"],
                "work_unit_id": claimed["work_unit_id"],
                "attempt_id": claimed["attempt_id"],
                "attempt_number": claimed["attempt_number"],
                "handler_id": claimed["handler_id"],
                "handler_version": claimed["handler_version"],
            },
            occurred_at=now,
        )
        return WorkClaimResponse(
            assignment=WorkAssignment(
                protocol_version=runtime_config.protocol_version,
                task_id=claimed["task_id"],
                work_unit_id=claimed["work_unit_id"],
                attempt_id=claimed["attempt_id"],
                attempt_number=claimed["attempt_number"],
                handler_id=claimed["handler_id"],
                handler_version=claimed["handler_version"],
                input_sha256=claimed["input_sha256"],
                payload=claimed["payload"],
                lease_expires_at=claimed["lease_expires_at"],
                deadline_at=claimed["deadline_at"],
                timeout_seconds=claimed["timeout_seconds"],
            )
        )

    @app.post("/api/v1/work/progress", response_model=WorkProgressResponse)
    def report_work_progress(
        payload: WorkProgressRequest,
        request: Request,
        principal: Annotated[AuthenticatedPrincipal, Depends(authenticated_principal)],
    ) -> WorkProgressResponse:
        node_id = str(principal.node["node_id"])
        _enforce_rate_limit(runtime.general_limiter, request, node_id=node_id)
        if not protocol_major_compatible(payload.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_mismatch", "Incompatible protocol major version")
        now_prog = utc_now()
        res = database.record_work_progress(
            task_id=payload.task_id,
            work_unit_id=payload.work_unit_id,
            attempt_id=payload.attempt_id,
            node_id=node_id,
            progress_percent=payload.progress_percent,
            now=now_prog,
        )
        if res["accepted"]:
            database.record_execution_trace(
                task_id=payload.task_id,
                work_unit_id=payload.work_unit_id,
                attempt_id=payload.attempt_id,
                node_id=node_id,
                stage="work.progress",
                status=res["status"],
                correlation_id=request_id(request),
                occurred_at=now_prog,
                metadata={"progress_percent": int(payload.progress_percent)},
            )
        return WorkProgressResponse(
            accepted=bool(res["accepted"]),
            status=res["status"],
            cancelled=bool(res["cancelled"]),
            lease_expires_at=res["lease_expires_at"],
        )

    @app.post("/api/v1/work/result", response_model=WorkResultResponse)
    async def submit_work_result(
        payload: WorkResultRequest,
        request: Request,
        principal: Annotated[AuthenticatedPrincipal, Depends(authenticated_principal)],
    ) -> WorkResultResponse:
        node_id = str(principal.node["node_id"])
        _enforce_rate_limit(runtime.general_limiter, request, node_id=node_id)
        if not protocol_major_compatible(payload.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_mismatch", "Incompatible protocol major version")
        try:
            handler = runtime.handler_registry.get(payload.handler_id, payload.handler_version)
        except UnknownHandlerError as exc:
            raise api_error(400, "unknown_handler", str(exc)) from exc

        now = utc_now()
        corr_id = request_id(request)
        task_row = await asyncio.to_thread(database.get_task, payload.task_id)
        if task_row is None:
            raise api_error(404, "task_not_found", "Task not found")
        if task_row["handler_id"] != payload.handler_id or task_row["handler_version"] != payload.handler_version:
            raise api_error(400, "handler_mismatch", "Result handler does not match task handler")

        await asyncio.to_thread(
            database.record_execution_trace,
            task_id=payload.task_id,
            work_unit_id=payload.work_unit_id,
            attempt_id=payload.attempt_id,
            node_id=node_id,
            handler_id=payload.handler_id,
            handler_version=payload.handler_version,
            stage="work.result_received",
            status=payload.status.upper(),
            correlation_id=corr_id,
            occurred_at=now,
            metadata={"worker_duration_ms": payload.duration_ms},
        )

        units = await asyncio.to_thread(database.get_task_units, payload.task_id)
        unit_row = next((u for u in units if u["work_unit_id"] == payload.work_unit_id), None)
        if unit_row is None:
            raise api_error(404, "work_unit_not_found", "Work unit not found")

        verified_json: str | None = None
        verified_sha: str | None = None
        if payload.status == "completed":
            if payload.output is None:
                raise api_error(422, "missing_output", "Completed work result must include output")
            unit_payload = json.loads(unit_row["payload_json"])
            t_val0 = time.perf_counter()
            try:
                verified_output, verified_sha = handler.validate_result(
                    unit_payload, payload.output, payload.output_sha256
                )
            except HandlerValidationError as exc:
                raise api_error(422, "invalid_result", str(exc)) from exc
            val_ms = (time.perf_counter() - t_val0) * 1000.0
            await asyncio.to_thread(
                database.record_execution_trace,
                task_id=payload.task_id,
                work_unit_id=payload.work_unit_id,
                attempt_id=payload.attempt_id,
                node_id=node_id,
                handler_id=payload.handler_id,
                handler_version=payload.handler_version,
                stage="work.result_validated",
                status="VALID",
                duration_ms=val_ms,
                correlation_id=corr_id,
                occurred_at=utc_now(),
            )
            verified_json = canonical_json(verified_output)
            t_commit0 = time.perf_counter()
            commit = await asyncio.to_thread(
                database.commit_work_result,
                task_id=payload.task_id,
                work_unit_id=payload.work_unit_id,
                attempt_id=payload.attempt_id,
                node_id=node_id,
                succeeded=True,
                result_json=verified_json,
                result_sha256=verified_sha,
                error_code=None,
                error_message=None,
                duration_ms=payload.duration_ms,
                now=now,
            )
            commit_ms = (time.perf_counter() - t_commit0) * 1000.0
        else:
            err_code = payload.error.code if payload.error is not None else "execution_failed"
            err_msg = payload.error.message if payload.error is not None else "Worker reported failure"
            t_commit0 = time.perf_counter()
            commit = await asyncio.to_thread(
                database.commit_work_result,
                task_id=payload.task_id,
                work_unit_id=payload.work_unit_id,
                attempt_id=payload.attempt_id,
                node_id=node_id,
                succeeded=False,
                result_json=None,
                result_sha256=None,
                error_code=err_code,
                error_message=err_msg,
                duration_ms=payload.duration_ms,
                now=now,
            )
            commit_ms = (time.perf_counter() - t_commit0) * 1000.0

        if not commit["accepted"]:
            return WorkResultResponse(
                accepted=False,
                task_status=commit["task_status"],
                unit_status=commit["unit_status"],
                attempt_status=commit["attempt_status"],
                result_sha256=None,
                message=str(commit["reason"]),
            )

        final_task_status = commit["task_status"]
        final_result_sha = verified_sha
        if payload.status == "completed":
            await asyncio.to_thread(
                database.record_execution_trace,
                task_id=payload.task_id,
                work_unit_id=payload.work_unit_id,
                attempt_id=payload.attempt_id,
                node_id=node_id,
                handler_id=payload.handler_id,
                handler_version=payload.handler_version,
                stage="work.completed",
                status=commit["unit_status"],
                duration_ms=commit_ms,
                correlation_id=corr_id,
                occurred_at=now,
                metadata={"worker_duration_ms": payload.duration_ms},
            )
            event_hub.publish(
                "work.completed",
                node_id=node_id,
                payload={
                    "task_id": payload.task_id,
                    "work_unit_id": payload.work_unit_id,
                    "attempt_id": payload.attempt_id,
                    "result_sha256": verified_sha,
                },
                occurred_at=now,
            )
        else:
            await asyncio.to_thread(
                database.record_execution_trace,
                task_id=payload.task_id,
                work_unit_id=payload.work_unit_id,
                attempt_id=payload.attempt_id,
                node_id=node_id,
                handler_id=payload.handler_id,
                handler_version=payload.handler_version,
                stage="work.failed",
                status=commit["unit_status"],
                duration_ms=commit_ms,
                correlation_id=corr_id,
                occurred_at=now,
                metadata={
                    "worker_duration_ms": payload.duration_ms,
                    "error_code": payload.error.code if payload.error is not None else "execution_failed",
                },
            )
            event_hub.publish(
                "work.failed",
                node_id=node_id,
                payload={
                    "task_id": payload.task_id,
                    "work_unit_id": payload.work_unit_id,
                    "attempt_id": payload.attempt_id,
                    "unit_status": commit["unit_status"],
                },
                occurred_at=now,
            )

        if commit["all_units_completed"]:
            t_agg0 = time.perf_counter()
            try:
                fresh_units = await asyncio.to_thread(database.get_task_units, payload.task_id)
                verified_inputs = [
                    (int(u["unit_index"]), json.loads(u["result_json"]), u["completed_by_node_id"])
                    for u in fresh_units
                ]
                task_params = json.loads(task_row["parameters_json"])
                summary, _ = await asyncio.to_thread(
                    handler.aggregate, payload.task_id, task_params, verified_inputs
                )
            except (HandlerValidationError, ValidationError, TypeError, ValueError, KeyError) as exc:
                agg_ms = (time.perf_counter() - t_agg0) * 1000.0
                err_time = utc_now()
                await asyncio.to_thread(
                    database.record_execution_trace,
                    task_id=payload.task_id,
                    handler_id=payload.handler_id,
                    handler_version=payload.handler_version,
                    stage="task.aggregation_completed",
                    status="FAILED",
                    duration_ms=agg_ms,
                    correlation_id=corr_id,
                    occurred_at=err_time,
                    metadata={"error_code": "aggregation_failed"},
                )
                await asyncio.to_thread(
                    database.finalize_task_failed,
                    task_id=payload.task_id,
                    error_code="aggregation_failed",
                    error_message=str(exc)[:512],
                    now=err_time,
                )
                latest_task = await asyncio.to_thread(database.get_task, payload.task_id)
                final_task_status = str(latest_task["status"]) if latest_task is not None else "FAILED"
                final_result_sha = None
                event_hub.publish(
                    "task.failed",
                    payload={"task_id": payload.task_id, "error_code": "aggregation_failed"},
                    occurred_at=err_time,
                )
            else:
                agg_ms = (time.perf_counter() - t_agg0) * 1000.0
                done_time = utc_now()
                await asyncio.to_thread(
                    database.record_execution_trace,
                    task_id=payload.task_id,
                    handler_id=payload.handler_id,
                    handler_version=payload.handler_version,
                    stage="task.aggregation_completed",
                    status="COMPLETED",
                    duration_ms=agg_ms,
                    correlation_id=corr_id,
                    occurred_at=done_time,
                )
                finalized = await asyncio.to_thread(
                    database.finalize_task_completed,
                    task_id=payload.task_id,
                    result_sha256=summary.result_sha256,
                    summary_json=summary.model_dump_json(),
                    now=done_time,
                )
                if finalized:
                    final_task_status = "COMPLETED"
                    final_result_sha = summary.result_sha256
                    await asyncio.to_thread(
                        database.record_execution_trace,
                        task_id=payload.task_id,
                        handler_id=payload.handler_id,
                        handler_version=payload.handler_version,
                        stage="task.completed",
                        status="COMPLETED",
                        correlation_id=corr_id,
                        occurred_at=done_time,
                        metadata={"unit_count": getattr(summary, "tile_count", getattr(summary, "chunk_count", 0))},
                    )
                    event_hub.publish(
                        "task.completed",
                        payload={
                            "task_id": payload.task_id,
                            "result_sha256": summary.result_sha256,
                            "unit_count": getattr(summary, "tile_count", getattr(summary, "chunk_count", 0)),
                        },
                        occurred_at=done_time,
                    )
                else:
                    latest_task = await asyncio.to_thread(database.get_task, payload.task_id)
                    if latest_task is not None:
                        final_task_status = str(latest_task["status"])
                        final_result_sha = (
                            latest_task["result_sha256"] if final_task_status == "COMPLETED" else None
                        )
        elif final_task_status == "FAILED":
            event_hub.publish(
                "task.failed",
                payload={"task_id": payload.task_id, "error_code": "work_unit_failed"},
                occurred_at=utc_now(),
            )

        return WorkResultResponse(
            accepted=True,
            task_status=final_task_status,
            unit_status=commit["unit_status"],
            attempt_status=commit["attempt_status"],
            result_sha256=final_result_sha,
            message=str(commit["reason"]),
        )

    @app.websocket("/api/v1/ws/worker/{node_id}")
    async def worker_socket(websocket: WebSocket, node_id: str) -> None:
        instance_id = event_hub.instance_id
        log_node_id = _safe_log_node_id(node_id)
        logger.info("WS incoming connection node_id=%s instance_id=%s", log_node_id, instance_id)
        if any(key.lower() in _FORBIDDEN_QUERY_KEYS for key in websocket.query_params.keys()):
            logger.warning(
                "WS rejected node_id=%s code=4401 reason=token_in_query_forbidden instance_id=%s",
                log_node_id,
                instance_id,
            )
            await close_websocket(websocket, code=4401, reason="token_in_query_forbidden")
            return
        client_host = websocket.client.host if websocket.client is not None else "unknown"
        allowed, _ = runtime.general_limiter.check(f"ws_handshake:{client_host}")
        if not allowed:
            logger.warning(
                "WS rejected node_id=%s code=1008 reason=rate_limit_exceeded instance_id=%s",
                log_node_id,
                instance_id,
            )
            await close_websocket(websocket, code=1008, reason="rate_limit_exceeded")
            return
        token = parse_bearer_token(websocket.headers.get("authorization"))
        if token is None:
            logger.warning(
                "WS auth rejected node_id=%s code=4401 reason=invalid_authentication instance_id=%s",
                log_node_id,
                instance_id,
            )
            await close_websocket(websocket, code=4401, reason="invalid_authentication")
            return
        principal, error_code, _ = await asyncio.to_thread(
            authenticate_token_with_reason, database, token, runtime.session_cleanup
        )
        if principal is None:
            reason = error_code or "invalid_authentication"
            logger.warning(
                "WS auth rejected node_id=%s code=4401 reason=%s instance_id=%s",
                log_node_id,
                reason,
                instance_id,
            )
            await close_websocket(websocket, code=4401, reason=reason)
            return
        if principal.node["node_id"] != node_id:
            logger.warning(
                "WS auth rejected node_id=%s code=4401 reason=node_access_denied instance_id=%s",
                log_node_id,
                instance_id,
            )
            await close_websocket(websocket, code=4401, reason="node_access_denied")
            return
        await websocket.accept()
        connection = ActiveConnection(
            connection_id=str(uuid4()),
            node_id=node_id,
            session_id=principal.session_id,
            websocket=websocket,
        )
        await runtime.connections.register(connection)
        ws_connected_published = False
        close_code: int | None = None
        close_reason = "client_disconnect"

        def _finalize_connection_if_current(*, reason: str | None = None) -> bool:
            removed = runtime.connections.remove_if_current(connection.connection_id, node_id)
            if not removed:
                return False
            disconnect_time = utc_now()
            # Persist offline and release active work assignments synchronously
            # with no suspension point so task cancellation during
            # disconnect/shutdown cannot leave the DB stuck at "busy"/"available"
            # or leave orphaned work leases after removing the connection from
            # the registry.
            database.release_node_assignments(node_id, disconnect_time, reason="worker_disconnected")
            database.set_node_offline(node_id, disconnect_time)
            if ws_connected_published:
                event_payload: dict[str, object] = {
                    "connection_id": connection.connection_id,
                    "status": "offline",
                }
                if reason is not None:
                    event_payload["reason"] = reason
                event_hub.publish(
                    "worker.websocket.disconnected",
                    node_id=node_id,
                    payload=event_payload,
                    occurred_at=disconnect_time,
                )
            return True

        try:
            refreshed, refresh_error_code, _ = await asyncio.to_thread(
                authenticate_token_with_reason, database, token, runtime.session_cleanup
            )
            if refreshed is None:
                reason = refresh_error_code or "invalid_authentication"
                close_code = 4401
                close_reason = reason
                _finalize_connection_if_current(reason=reason)
                logger.warning(
                    "WS post-accept auth rejected node_id=%s connection_id=%s code=4401 reason=%s",
                    log_node_id,
                    connection.connection_id,
                    reason,
                )
                await close_websocket(websocket, code=4401, reason=reason)
                return
            if refreshed.session_id != principal.session_id or refreshed.node["node_id"] != node_id:
                close_code = 4401
                close_reason = "session_revoked"
                _finalize_connection_if_current(reason="session_revoked")
                logger.warning(
                    "WS post-accept session changed node_id=%s connection_id=%s code=4401 reason=session_revoked",
                    log_node_id,
                    connection.connection_id,
                )
                await close_websocket(websocket, code=4401, reason="session_revoked")
                return
            connect_time = utc_now()
            await asyncio.to_thread(database.confirm_session, principal.session_id, connect_time)
            await asyncio.to_thread(database.update_heartbeat, node_id, "available", connect_time)
            ws_connected_published = True
            event_hub.publish(
                "worker.websocket.connected",
                node_id=node_id,
                payload={"connection_id": connection.connection_id, "session_id": principal.session_id},
                occurred_at=connect_time,
            )
            logger.info(
                "WS connected node_id=%s connection_id=%s session_id=%s instance_id=%s",
                log_node_id,
                connection.connection_id,
                principal.session_id,
                instance_id,
            )
            await websocket.send_json(
                ConnectionReadyMessage(
                    message_id=str(uuid4()),
                    protocol_version=runtime_config.protocol_version,
                    timestamp_utc=utc_now(),
                    payload={
                        "node_id": node_id,
                        "connection_id": connection.connection_id,
                        "coordinator_instance_id": instance_id,
                        "heartbeat_interval_seconds": str(runtime_config.websocket_heartbeat_interval_seconds),
                        "idle_timeout_seconds": str(runtime_config.websocket_idle_timeout_seconds),
                    },
                ).model_dump(mode="json")
            )
            msg_limiter = PairingRateLimiter(
                max_requests=runtime_config.websocket_message_rate_limit,
                window_seconds=runtime_config.websocket_rate_window_seconds,
            )
            seen_message_ids: OrderedDict[str, None] = OrderedDict()
            while True:
                remaining = (refreshed.expires_at - utc_now()).total_seconds()
                if remaining <= 0:
                    close_code = 4401
                    close_reason = "session expired"
                    logger.info(
                        "WS session expired node_id=%s connection_id=%s session_id=%s",
                        log_node_id,
                        connection.connection_id,
                        principal.session_id,
                    )
                    await close_websocket(websocket, code=4401, reason="session expired")
                    return
                raw = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=min(runtime_config.websocket_idle_timeout_seconds, remaining),
                )
                allowed, _ = msg_limiter.check("conn")
                if not allowed:
                    close_code = 1008
                    close_reason = "rate_limit_exceeded"
                    await websocket.send_json(
                        WebSocketErrorMessage(
                            message_id=str(uuid4()),
                            protocol_version=runtime_config.protocol_version,
                            timestamp_utc=utc_now(),
                            payload={"code": "rate_limit_exceeded", "message": "Message rate limit exceeded"},
                        ).model_dump(mode="json")
                    )
                    await close_websocket(websocket, code=1008, reason="rate_limit_exceeded")
                    return
                if len(raw.encode("utf-8")) > runtime_config.websocket_max_message_bytes:
                    close_code = 1009
                    close_reason = "message_too_large"
                    await websocket.send_json(
                        WebSocketErrorMessage(
                            message_id=str(uuid4()),
                            protocol_version=runtime_config.protocol_version,
                            timestamp_utc=utc_now(),
                            payload={
                                "code": "message_too_large",
                                "message": "WebSocket message exceeds maximum allowed size",
                            },
                        ).model_dump(mode="json")
                    )
                    await close_websocket(websocket, code=1009, reason="message_too_large")
                    return
                try:
                    message = HeartbeatMessage.model_validate(json.loads(raw))
                except (ValueError, TypeError, ValidationError):
                    await websocket.send_json(
                        WebSocketErrorMessage(
                            message_id=str(uuid4()),
                            protocol_version=runtime_config.protocol_version,
                            timestamp_utc=utc_now(),
                            payload={"code": "invalid_message", "message": "Expected a typed heartbeat envelope"},
                        ).model_dump(mode="json")
                    )
                    continue
                if not protocol_major_compatible(message.protocol_version, runtime_config.protocol_version):
                    close_code = 4406
                    close_reason = "protocol version mismatch"
                    await close_websocket(websocket, code=4406, reason="protocol version mismatch")
                    return
                current_principal, current_error_code, _ = await asyncio.to_thread(
                    authenticate_token_with_reason, database, token, runtime.session_cleanup
                )
                if current_principal is None:
                    reason = current_error_code or "invalid_authentication"
                    close_code = 4401
                    close_reason = reason
                    _finalize_connection_if_current(reason=reason)
                    logger.info(
                        "WS heartbeat auth failed node_id=%s connection_id=%s code=4401 reason=%s",
                        log_node_id,
                        connection.connection_id,
                        reason,
                    )
                    await close_websocket(websocket, code=4401, reason=reason)
                    return
                if current_principal.session_id != principal.session_id or current_principal.node["node_id"] != node_id:
                    close_code = 4401
                    close_reason = "session_revoked"
                    _finalize_connection_if_current(reason="session_revoked")
                    logger.info(
                        "WS heartbeat session rotated/revoked node_id=%s connection_id=%s code=4401",
                        log_node_id,
                        connection.connection_id,
                    )
                    await close_websocket(websocket, code=4401, reason="session_revoked")
                    return
                refreshed = current_principal
                if message.message_id in seen_message_ids:
                    await websocket.send_json(
                        WebSocketErrorMessage(
                            message_id=str(uuid4()),
                            protocol_version=runtime_config.protocol_version,
                            timestamp_utc=utc_now(),
                            payload={"code": "duplicate_message", "message": "Duplicate message_id ignored"},
                        ).model_dump(mode="json")
                    )
                    continue
                seen_message_ids[message.message_id] = None
                while len(seen_message_ids) > _MAX_WS_DEDUPE_IDS:
                    seen_message_ids.popitem(last=False)
                hb_time = utc_now()
                await asyncio.to_thread(
                    database.update_heartbeat,
                    node_id,
                    message.payload.status,
                    hb_time,
                    preserve_busy=True,
                )
                logger.info(
                    "WS heartbeat received node_id=%s connection_id=%s status=%s message_id=%s",
                    log_node_id,
                    connection.connection_id,
                    message.payload.status,
                    message.message_id,
                )
                event_hub.publish(
                    "worker.heartbeat.updated",
                    node_id=node_id,
                    payload={
                        "status": message.payload.status,
                        "last_seen_at": encode_time(hb_time),
                        "source": "websocket",
                    },
                    occurred_at=hb_time,
                )
                await websocket.send_json(
                    HeartbeatAckMessage(
                        message_id=str(uuid4()),
                        protocol_version=runtime_config.protocol_version,
                        timestamp_utc=utc_now(),
                        payload={"ack_message_id": message.message_id, "status": message.payload.status},
                    ).model_dump(mode="json")
                )
        except asyncio.TimeoutError:
            if utc_now() >= refreshed.expires_at:
                close_code = 4401
                close_reason = "session expired"
                logger.info(
                    "WS idle timeout with expired session node_id=%s connection_id=%s",
                    log_node_id,
                    connection.connection_id,
                )
                await close_websocket(websocket, code=4401, reason="session expired")
            else:
                close_code = 1000
                close_reason = "idle timeout"
                logger.info(
                    "WS idle timeout node_id=%s connection_id=%s",
                    log_node_id,
                    connection.connection_id,
                )
                await close_websocket(websocket, code=1000, reason="idle timeout")
        except WebSocketDisconnect as exc:
            close_code = exc.code
            close_reason = exc.reason or "client_disconnect"
        except (OSError, RuntimeError):
            close_reason = "transport_error"
        finally:
            removed = _finalize_connection_if_current()
            logger.info(
                "WS closed node_id=%s connection_id=%s code=%s reason=%s current=%s",
                log_node_id,
                connection.connection_id,
                close_code,
                close_reason,
                removed,
            )


def _register_admin_routes(app: FastAPI, runtime: CoordinatorRuntime) -> None:
    runtime_config = runtime.config
    database = runtime.database
    event_hub = runtime.events
    identity = runtime.identity

    def _require_admin_loopback(request: Request, coordinator_token: str | None, code: str, message: str) -> None:
        if not is_loopback_request(request):
            raise api_error(403, code, message)
        require_admin(
            coordinator_token,
            runtime_config.admin_token,
            request=request,
            limiter=runtime.admin_auth_limiter,
        )

    @app.get("/admin", response_class=HTMLResponse)
    def admin_ui(request: Request) -> HTMLResponse:
        if not is_loopback_request(request):
            raise api_error(403, "admin_ui_requires_loopback", "Admin UI requires a loopback connection")
        nonce = secrets.token_urlsafe(16)
        return HTMLResponse(
            content=render_admin_html(nonce),
            headers={
                "Content-Security-Policy": admin_csp(nonce),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
            },
        )

    @app.get("/api/v1/admin/snapshot", response_model=AdminSnapshotResponse)
    def admin_snapshot(
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> AdminSnapshotResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Admin snapshot requires a loopback connection",
        )
        now = utc_now()
        return AdminSnapshotResponse(
            instance_id=event_hub.instance_id,
            sequence=event_hub.sequence,
            coordinator_id=runtime_config.coordinator_id,
            protocol_version=runtime_config.protocol_version,
            transport=runtime.transport_snapshot(),
            requests=_build_pairing_summaries(runtime, now),
            nodes=_build_node_summaries(runtime, now),
        )

    @app.get("/api/v1/events/recent", response_model=RecentEventsResponse)
    def recent_events(
        request: Request,
        limit: int = 50,
        since_sequence: int = 0,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> RecentEventsResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Events endpoint requires a loopback connection",
        )
        bounded = max(1, min(limit, event_hub.max_history))
        return RecentEventsResponse(
            instance_id=event_hub.instance_id,
            sequence=event_hub.sequence,
            events=event_hub.recent_events(limit=bounded, since_sequence=max(0, since_sequence)),
        )

    @app.get("/api/v1/events/stream")
    async def events_stream(
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> StreamingResponse:
        if any(key.lower() in _FORBIDDEN_QUERY_KEYS for key in request.query_params.keys()):
            raise api_error(401, "token_in_query_forbidden", "Tokens in query parameters are forbidden")
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Event stream requires a loopback connection",
        )
        subscriber = event_hub.subscribe(asyncio.get_running_loop())
        if subscriber is None:
            raise api_error(503, "event_stream_unavailable", "Event stream subscriber limit reached or shutting down")

        async def _sse_generator() -> AsyncIterator[str]:
            def _format(event_name: str, data: dict) -> str:
                return f"event: {event_name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"

            try:
                yield _format(
                    "stream.ready",
                    {
                        "instance_id": event_hub.instance_id,
                        "sequence": event_hub.sequence,
                        "snapshot_required": True,
                    },
                )
                while not await request.is_disconnected():
                    try:
                        frame = await asyncio.wait_for(subscriber.queue.get(), timeout=_SSE_KEEPALIVE_SECONDS)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    event_name = frame["event"]
                    yield _format(event_name, frame["data"])
                    if event_name in ("resync.required", "stream.closed"):
                        break
            finally:
                event_hub.unsubscribe(subscriber)

        return StreamingResponse(
            _sse_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Accel-Buffering": "no",
                "Referrer-Policy": "no-referrer",
            },
        )

    @app.get("/api/v1/pair/requests", response_model=PairingListResponse)
    def list_pair_requests(
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> PairingListResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Pairing requests list requires a loopback connection",
        )
        return PairingListResponse(requests=_build_pairing_summaries(runtime, utc_now()))

    @app.post("/api/v1/pair/confirm", response_model=PairConfirmResponse)
    async def pair_confirm(
        payload: PairConfirmRequest,
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> PairConfirmResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Pairing confirmation requires a loopback connection",
        )
        pairing = await asyncio.to_thread(database.get_pairing_request, payload.request_id)
        if pairing is None or pairing["node_id"] != payload.node_id:
            raise api_error(404, "pairing_request_not_found", "Pairing request not found")
        if payload.approve:
            if pairing["status"] != "pending":
                raise api_error(409, "pairing_request_closed", "Pairing request is no longer pending")
        elif pairing["status"] not in ("pending", "approved"):
            raise api_error(409, "pairing_request_closed", "Pairing request is no longer pending")
        if pairing_expired(pairing):
            await asyncio.to_thread(database.set_pairing_status, payload.request_id, "expired", utc_now())
            raise api_error(410, "pairing_request_expired", "Pairing request has expired")
        if not payload.approve:
            previous_status = pairing["status"]
            rejected = await asyncio.to_thread(database.set_pairing_status, payload.request_id, "rejected")
            if not rejected:
                raise api_error(409, "pairing_request_closed", "Pairing request is no longer pending")
            event_hub.publish(
                "worker.pairing.rejected",
                node_id=payload.node_id,
                payload={
                    "request_id": payload.request_id,
                    "status": "rejected",
                    "previous_status": previous_status,
                },
            )
            return PairConfirmResponse(request_id=payload.request_id, node_id=payload.node_id, status="rejected")
        if not payload.verification_code:
            raise api_error(
                409,
                "verification_code_required",
                "A matching pairing verification code is required to approve this request",
            )
        expected_code = derive_pairing_verification_code(
            pairing["request_id"],
            pairing["node_id"],
            identity.fingerprint_sha256,
            pairing["token_hash"],
        )
        if not hmac.compare_digest(payload.verification_code.encode("utf-8"), expected_code.encode("utf-8")):
            raise api_error(
                409,
                "verification_code_mismatch",
                "Pairing verification code does not match the pending request",
            )
        now = utc_now()
        approved = await asyncio.to_thread(
            database.approve_pairing, payload.request_id, json.loads(pairing["node_payload"]), now
        )
        if not approved:
            raise api_error(409, "pairing_request_closed", "Pairing request is no longer pending")
        database.release_node_assignments(payload.node_id, now, reason="session_rotated_by_repair")
        invalidated = runtime.connections.pop_node(payload.node_id)
        if invalidated is not None:
            event_hub.publish(
                "worker.websocket.disconnected",
                node_id=payload.node_id,
                payload={
                    "connection_id": invalidated.connection_id,
                    "status": "pending",
                    "reason": "session_rotated_by_repair",
                },
                occurred_at=now,
            )
        event_hub.publish(
            "worker.pairing.approved",
            node_id=payload.node_id,
            payload={"request_id": payload.request_id, "status": "approved"},
            occurred_at=now,
        )
        if invalidated is not None:
            await close_websocket(invalidated.websocket, code=4001, reason="session rotated by re-pairing")
        return PairConfirmResponse(request_id=payload.request_id, node_id=payload.node_id, status="approved")

    @app.get("/api/v1/nodes", response_model=NodeListResponse)
    def list_nodes(
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> NodeListResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Node list requires a loopback connection",
        )
        return NodeListResponse(nodes=_build_node_summaries(runtime, utc_now()))

    @app.post("/api/v1/nodes/{node_id}/sessions/revoke", response_model=SessionRevocationResponse)
    async def revoke_sessions(
        node_id: str,
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> SessionRevocationResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Session revocation requires a loopback connection",
        )
        if await asyncio.to_thread(database.get_node, node_id) is None:
            raise api_error(404, "node_not_found", "Node not found")
        now = utc_now()
        revoked = await asyncio.to_thread(database.revoke_sessions, node_id, now)
        logger.info("Worker sessions revoked node_id=%s count=%d", node_id, revoked)
        database.release_node_assignments(node_id, now, reason="session_revoked")
        invalidated = runtime.connections.pop_node(node_id)
        database.set_node_offline(node_id, now)
        event_hub.publish(
            "worker.session.revoked",
            node_id=node_id,
            payload={"revoked_sessions": revoked, "reason": "revoked"},
            occurred_at=now,
        )
        if invalidated is not None:
            event_hub.publish(
                "worker.websocket.disconnected",
                node_id=node_id,
                payload={
                    "connection_id": invalidated.connection_id,
                    "status": "offline",
                    "reason": "session_revoked",
                },
                occurred_at=now,
            )
            await close_websocket(invalidated.websocket, code=4001, reason="session revoked")
        return SessionRevocationResponse(node_id=node_id, revoked_sessions=revoked)

    @app.delete("/api/v1/nodes/{node_id}", response_model=UnpairResponse)
    async def unpair_node(
        node_id: str,
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> UnpairResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Node unpairing requires a loopback connection",
        )
        if not await asyncio.to_thread(database.unpair_node, node_id):
            raise api_error(404, "node_not_found", "Node not found")
        now = utc_now()
        database.release_node_assignments(node_id, now, reason="node_unpaired")
        invalidated = runtime.connections.pop_node(node_id)
        event_hub.publish(
            "worker.removed",
            node_id=node_id,
            payload={"status": "unpaired", "reason": "node_unpaired"},
            occurred_at=now,
        )
        if invalidated is not None:
            event_hub.publish(
                "worker.websocket.disconnected",
                node_id=node_id,
                payload={
                    "connection_id": invalidated.connection_id,
                    "status": "offline",
                    "reason": "node_unpaired",
                },
                occurred_at=now,
            )
            await close_websocket(invalidated.websocket, code=4001, reason="node unpaired")
        return UnpairResponse(node_id=node_id)

    @app.get("/api/v1/handlers", response_model=list[HandlerDescriptor])
    def list_admin_handlers(
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> list[HandlerDescriptor]:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Handler listing requires a loopback connection",
        )
        return runtime.handler_registry.descriptors()

    @app.post("/api/v1/tasks", response_model=TaskDetailResponse, status_code=201)
    async def create_task(
        payload: CreateTaskRequest,
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> JSONResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Task creation requires a loopback connection",
        )
        if not protocol_major_compatible(payload.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_mismatch", "Incompatible protocol major version")
        t_val0 = time.perf_counter()
        submitted_at = utc_now()
        corr_id = request_id(request)
        try:
            handler = runtime.handler_registry.get(payload.handler_id, payload.handler_version)
        except UnknownHandlerError as exc:
            raise api_error(400, "unknown_handler", str(exc)) from exc
        try:
            partitioned = handler.partition(payload.parameters)
        except HandlerValidationError as exc:
            raise api_error(422, "invalid_parameters", str(exc)) from exc
        val_ms = (time.perf_counter() - t_val0) * 1000.0
        if payload.unit_target_roles is not None and len(payload.unit_target_roles) != len(partitioned):
            raise api_error(
                422,
                "invalid_target_roles",
                f"unit_target_roles length ({len(payload.unit_target_roles)}) must match unit count ({len(partitioned)})",
            )
        now = utc_now()
        task_id = f"task-{uuid4().hex[:20]}"
        deadline_at = now + timedelta(seconds=payload.constraints.timeout_seconds)
        unit_rows = []
        for idx, unit in enumerate(partitioned):
            target_role = payload.unit_target_roles[idx] if payload.unit_target_roles is not None else "any"
            unit_rows.append(
                {
                    "work_unit_id": f"{task_id}-u{idx:04d}",
                    "unit_index": unit.unit_index,
                    "payload_json": canonical_json(unit.payload),
                    "input_sha256": unit.input_sha256,
                    "target_role": target_role,
                }
            )
        t_persist0 = time.perf_counter()
        task_row, created = await asyncio.to_thread(
            database.create_task_with_units,
            task_id=task_id,
            idempotency_key=payload.idempotency_key,
            handler_id=payload.handler_id,
            handler_version=payload.handler_version,
            parameters_json=canonical_json(payload.parameters),
            deadline_at=deadline_at,
            lease_seconds=payload.constraints.lease_seconds,
            max_attempts=payload.constraints.max_attempts,
            units=unit_rows,
            now=now,
        )
        persist_ms = (time.perf_counter() - t_persist0) * 1000.0
        resolved_task_id = str(task_row["task_id"])
        units = await asyncio.to_thread(database.get_task_units, resolved_task_id)
        if created:
            await asyncio.to_thread(
                database.record_execution_trace,
                task_id=resolved_task_id,
                handler_id=payload.handler_id,
                handler_version=payload.handler_version,
                stage="task.submitted",
                status="CREATED",
                correlation_id=corr_id,
                occurred_at=submitted_at,
            )
            await asyncio.to_thread(
                database.record_execution_trace,
                task_id=resolved_task_id,
                handler_id=payload.handler_id,
                handler_version=payload.handler_version,
                stage="task.validated",
                status="VALID",
                duration_ms=val_ms,
                correlation_id=corr_id,
                occurred_at=now,
                metadata={"total_units": len(units)},
            )
            await asyncio.to_thread(
                database.record_execution_trace,
                task_id=resolved_task_id,
                handler_id=payload.handler_id,
                handler_version=payload.handler_version,
                stage="task.persisted",
                status="QUEUED",
                duration_ms=persist_ms,
                correlation_id=corr_id,
                occurred_at=utc_now(),
                metadata={"total_units": len(units), "created": True},
            )
            event_hub.publish(
                "task.created",
                payload={
                    "task_id": resolved_task_id,
                    "handler_id": payload.handler_id,
                    "handler_version": payload.handler_version,
                    "total_units": len(units),
                },
                occurred_at=now,
            )
            avail_event = event_hub.publish(
                "work.available",
                payload={
                    "task_id": resolved_task_id,
                    "handler_id": payload.handler_id,
                    "handler_version": payload.handler_version,
                },
                occurred_at=now,
            )
            for conn_node_id in runtime.connections.connected_node_ids():
                await _push_worker_state_event(runtime, conn_node_id, avail_event)
        agg = _parse_aggregated_summary(str(task_row["handler_id"]), task_row["aggregated_summary_json"])
        detail = TaskDetailResponse(
            task=_task_summary_from_row(task_row),
            units=[_work_unit_summary_from_row(u) for u in units],
            aggregated_result=agg,
        )
        return JSONResponse(status_code=201 if created else 200, content=detail.model_dump(mode="json"))

    @app.get("/api/v1/tasks", response_model=TaskListResponse)
    def list_tasks(
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
        limit: int = 50,
    ) -> TaskListResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Task listing requires a loopback connection",
        )
        database.reclaim_expired_work(utc_now())
        rows = database.list_tasks(limit=limit)
        return TaskListResponse(tasks=[_task_summary_from_row(r) for r in rows])

    @app.get("/api/v1/tasks/{task_id}", response_model=TaskDetailResponse)
    def get_task_detail(
        task_id: str,
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> TaskDetailResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Task inspection requires a loopback connection",
        )
        database.reclaim_expired_work(utc_now())
        row = database.get_task(task_id)
        if row is None:
            raise api_error(404, "task_not_found", "Task not found")
        units = database.get_task_units(task_id)
        agg = _parse_aggregated_summary(str(row["handler_id"]), row["aggregated_summary_json"])
        return TaskDetailResponse(
            task=_task_summary_from_row(row),
            units=[_work_unit_summary_from_row(u) for u in units],
            aggregated_result=agg,
        )

    @app.post("/api/v1/tasks/{task_id}/cancel", response_model=TaskDetailResponse)
    async def cancel_task(
        task_id: str,
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> TaskDetailResponse:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Task cancellation requires a loopback connection",
        )
        now = utc_now()
        row, notify = await asyncio.to_thread(database.cancel_task, task_id, now)
        if row is None:
            raise api_error(404, "task_not_found", "Task not found")
        if row["status"] == "CANCELLED":
            await asyncio.to_thread(
                database.record_execution_trace,
                task_id=task_id,
                handler_id=str(row["handler_id"]),
                handler_version=str(row["handler_version"]),
                stage="task.cancelled",
                status="CANCELLED",
                correlation_id=request_id(request),
                occurred_at=now,
            )
            event_hub.publish(
                "task.cancelled",
                payload={"task_id": task_id},
                occurred_at=now,
            )
            for target_node, attempt_id in notify:
                cancel_event = event_hub.publish(
                    "work.cancelled",
                    node_id=target_node,
                    payload={"task_id": task_id, "attempt_id": attempt_id},
                    occurred_at=now,
                )
                await _push_worker_state_event(runtime, target_node, cancel_event)
        units = await asyncio.to_thread(database.get_task_units, task_id)
        agg = _parse_aggregated_summary(str(row["handler_id"]), row["aggregated_summary_json"])
        return TaskDetailResponse(
            task=_task_summary_from_row(row),
            units=[_work_unit_summary_from_row(u) for u in units],
            aggregated_result=agg,
        )

    @app.get("/api/v1/tasks/{task_id}/trace")
    def get_task_trace(
        task_id: str,
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Task execution trace requires a loopback connection",
        )
        row = database.get_task(task_id)
        if row is None:
            raise api_error(404, "task_not_found", "Task not found")
        return database.build_task_trace_summary(task_id, limit=limit)

    @app.post("/api/v1/work/reclaim")
    def reclaim_work(
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> dict[str, list[str]]:
        _require_admin_loopback(
            request,
            coordinator_token,
            "admin_ui_requires_loopback",
            "Work reclaim requires a loopback connection",
        )
        return database.reclaim_expired_work(utc_now())


def create_worker_app(runtime: CoordinatorRuntime, *, manage_shutdown: bool = False) -> FastAPI:
    """Create the worker-only FastAPI listener (safe to expose via local USB ADB reverse)."""
    app = FastAPI(
        title="PocketCompute Coordinator (Worker)",
        version=runtime.config.protocol_version,
        lifespan=_make_lifespan(runtime, manage_shutdown=manage_shutdown),
    )
    _attach_runtime_state(app, runtime)
    _register_exception_handlers(app)
    _register_health_route(app, runtime)
    _register_worker_routes(app, runtime)
    app.add_middleware(
        SecurityBoundaryMiddleware,
        role="worker",
        port=runtime.config.port,
        max_body_bytes=runtime.config.http_max_body_bytes,
        allowed_hosts=runtime.config.allowed_hosts,
    )
    return app


def create_admin_app(runtime: CoordinatorRuntime, *, manage_shutdown: bool = False) -> FastAPI:
    """Create the loopback-only admin FastAPI listener (never exposed via ADB reverse)."""
    app = FastAPI(
        title="PocketCompute Coordinator (Admin)",
        version=runtime.config.protocol_version,
        lifespan=_make_lifespan(runtime, manage_shutdown=manage_shutdown),
    )
    _attach_runtime_state(app, runtime)
    _register_exception_handlers(app)
    _register_health_route(app, runtime)
    _register_admin_routes(app, runtime)
    app.add_middleware(
        SecurityBoundaryMiddleware,
        role="admin",
        port=runtime.config.admin_port,
        max_body_bytes=runtime.config.http_max_body_bytes,
        allowed_hosts=runtime.config.allowed_hosts,
    )
    return app


def create_app(
    database_path: Path | None = None,
    *,
    admin_token: str | None = None,
    config: CoordinatorConfig | None = None,
    usb_monitor: UsbDeviceMonitor | None = None,
    adb_config_resolver=discover_adb_config,
    include_admin: bool = True,
    identity: CoordinatorIdentity | None = None,
) -> FastAPI:
    """Build a standalone coordinator app for unit tests; production __main__ runs separate listeners.

    No import-time app exists. When `include_admin=True`, both worker and admin
    routes share a single app/port for backward-compatible combined tests.
    """
    if config is not None:
        runtime_config = config
    elif admin_token is not None:
        runtime_config = CoordinatorConfig(
            database_path=Path(database_path).expanduser().resolve()
            if database_path is not None
            else default_database_path(),
            admin_token=admin_token,
            coordinator_id="windows-coordinator",
        )
    else:
        runtime_config = CoordinatorConfig.from_environment(database_path)

    runtime = build_runtime(
        runtime_config,
        usb_monitor=usb_monitor,
        adb_config_resolver=adb_config_resolver,
        identity=identity,
    )
    if not include_admin:
        return create_worker_app(runtime, manage_shutdown=True)

    app = FastAPI(
        title="PocketCompute Coordinator",
        version=runtime_config.protocol_version,
        lifespan=_make_lifespan(runtime, manage_shutdown=True),
    )
    _attach_runtime_state(app, runtime)
    _register_exception_handlers(app)
    _register_health_route(app, runtime)
    _register_worker_routes(app, runtime)
    _register_admin_routes(app, runtime)
    app.add_middleware(
        SecurityBoundaryMiddleware,
        role="combined",
        port=runtime_config.port,
        max_body_bytes=runtime_config.http_max_body_bytes,
        allowed_hosts=runtime_config.allowed_hosts,
    )
    return app


def request_id(request: Request) -> str:
    candidate = validate_request_id(request.headers.get("X-Request-ID"))
    return candidate if candidate is not None else secrets.token_hex(8)


def is_loopback_request(request: Request) -> bool:
    client_host = request.client.host if request.client is not None else ""
    try:
        return ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        return False


def _enforce_rate_limit(
    limiter: PairingRateLimiter,
    request: Request,
    node_id: str | None = None,
    *,
    node_limiter: PairingRateLimiter | None = None,
) -> None:
    client_host = request.client.host if request.client is not None else "unknown"
    allowed, retry_after = limiter.check(f"ip:{client_host}")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limit_exceeded", "message": "Too many requests; retry later"},
            headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
        )
    if node_id is not None:
        target_limiter = node_limiter if node_limiter is not None else limiter
        allowed, retry_after = target_limiter.check(f"node:{node_id}")
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail={"code": "rate_limit_exceeded", "message": "Too many requests; retry later"},
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            )


def api_error(code: int, error_code: str, message: str) -> HTTPException:
    return HTTPException(status_code=code, detail={"code": error_code, "message": message})


def require_admin(
    provided: str | None,
    expected: str,
    *,
    request: Request | None = None,
    limiter: PairingRateLimiter | None = None,
) -> None:
    if limiter is not None:
        client_host = request.client.host if request is not None and request.client is not None else "unknown"
        allowed, retry_after = limiter.check(f"admin:{client_host}")
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail={"code": "rate_limit_exceeded", "message": "Too many requests; retry later"},
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            )
    if not admin_tokens_match(provided, expected):
        raise api_error(401, "invalid_coordinator_authentication", "Coordinator authentication is required")


def protocol_major_compatible(candidate: str, expected: str) -> bool:
    try:
        return int(candidate.split(".", 1)[0]) == int(expected.split(".", 1)[0])
    except (AttributeError, ValueError):
        return False


def pairing_expired(pairing) -> bool:
    expires_at = decode_time(pairing["expires_at"])
    from datetime import timezone

    return expires_at is None or expires_at <= datetime.now(timezone.utc)


def authenticate_token_with_reason(
    database: Database,
    token: str,
    cleanup_gate: SessionCleanupGate | None = None,
    *,
    allow_renewed_for_retry: bool = False,
) -> tuple[AuthenticatedPrincipal | None, str | None, str | None]:
    if not token or len(token) > 512:
        return None, "invalid_authentication", "A valid paired-node bearer token is required"
    now = utc_now()
    if cleanup_gate is not None and cleanup_gate.claim():
        database.revoke_expired_sessions(now)
    session = database.get_session_by_hash(token_hash(token))
    if session is None:
        return None, "invalid_authentication", "A valid paired-node bearer token is required"
    revoked_reason = session["revoked_reason"] if "revoked_reason" in session.keys() else None
    expires_at = decode_time(session["expires_at"])
    if revoked_reason == "expired" or (session["revoked_at"] is None and (expires_at is None or expires_at <= now)):
        return None, "session_expired", "Worker session has expired"
    if session["revoked_at"] is not None:
        if not (allow_renewed_for_retry and revoked_reason == "renewed"):
            return None, "session_revoked", "Worker session has been revoked"
    node = database.get_node(session["node_id"])
    if node is None:
        return None, "access_revoked", "Worker access has been revoked"
    return AuthenticatedPrincipal(session_id=session["session_id"], expires_at=expires_at, node=node), None, None


def authenticate_token(
    database: Database, token: str, cleanup_gate: SessionCleanupGate | None = None
) -> AuthenticatedPrincipal | None:
    principal, _, _ = authenticate_token_with_reason(database, token, cleanup_gate)
    return principal


def authenticated_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    request: Request,
) -> AuthenticatedPrincipal:
    raw_token = parse_bearer_token(request.headers.get("authorization"))
    if raw_token is None and credentials is not None:
        raw_token = parse_bearer_token(f"{credentials.scheme} {credentials.credentials}")
    principal, error_code, error_message = authenticate_token_with_reason(
        request.app.state.database,
        raw_token or "",
        request.app.state.session_cleanup,
    )
    if principal is None:
        raise api_error(
            401,
            error_code or "invalid_authentication",
            error_message or "A valid paired-node bearer token is required",
        )
    return principal


def authenticated_node(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    request: Request,
) -> NodeSummary:
    principal = authenticated_principal(credentials, request)
    return node_summary(principal.node, request.app.state.database)


def require_same_node(path_node_id: str, authenticated: NodeSummary) -> None:
    if path_node_id != authenticated.node_id:
        raise api_error(403, "node_access_denied", "The session is not authorized for this node")


def node_summary(row, database: Database, *, connected: bool = False, session_active: bool = False) -> NodeSummary:
    profile_updated_at = row["profile_updated_at"] if "profile_updated_at" in row.keys() else None
    if profile_updated_at is None:
        profile = database.get_profile(row["node_id"])
        profile_updated_at = profile["updated_at"] if profile else None
    return NodeSummary(
        node_id=row["node_id"],
        display_name=row["display_name"],
        role=row["role"],
        agent_version=row["agent_version"],
        protocol_version=row["protocol_version"],
        status=row["status"],
        created_at=decode_time(row["created_at"]),
        last_seen_at=decode_time(row["last_seen_at"]),
        profile_updated_at=decode_time(profile_updated_at),
        connected=connected,
        session_active=session_active,
    )


def node_profile_response(
    database: Database,
    node_id: str,
    *,
    connected: bool = False,
    session_active: bool = False,
) -> NodeProfileResponse:
    node = database.get_node(node_id)
    profile = database.get_profile(node_id)
    if node is None or profile is None:
        raise api_error(404, "profile_not_found", "Node profile not found")
    return NodeProfileResponse(
        node=node_summary(node, database, connected=connected, session_active=session_active),
        profile=CapabilityProfile.model_validate(json.loads(profile["profile_json"])),
    )
