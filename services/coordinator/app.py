"""FastAPI coordinator foundation for PocketCompute Milestone 1."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import secrets
import sqlite3
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError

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
from shared.protocol.connectivity import ConnectivityAnnouncement, ConnectivityResponse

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

logger = logging.getLogger(__name__)
from .connections import ActiveConnection, ConnectionRegistry, close_websocket
from .db import Database, decode_time, encode_time, utc_now
from .events import CoordinatorEventHub
from .security import PairingRateLimiter, SessionCleanupGate, new_token, token_hash, tokens_match

bearer = HTTPBearer(auto_error=False)
_FORBIDDEN_WS_QUERY_KEYS = frozenset({"token", "access_token", "authorization", "auth", "bearer"})
_MAX_WS_DEDUPE_IDS = 128
_SSE_KEEPALIVE_SECONDS = 15.0


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    session_id: str
    expires_at: datetime
    node: object


def create_app(
    database_path: Path | None = None,
    *,
    admin_token: str | None = None,
    config: CoordinatorConfig | None = None,
    usb_monitor: UsbDeviceMonitor | None = None,
    adb_config_resolver=discover_adb_config,
) -> FastAPI:
    """Build an app and initialize its database explicitly; no import-time app exists."""
    if config is not None:
        runtime_config = config
    elif admin_token is not None:
        runtime_config = CoordinatorConfig(
            database_path=Path(database_path).expanduser().resolve() if database_path is not None else default_database_path(),
            admin_token=admin_token,
            coordinator_id="windows-coordinator",
        )
    else:
        runtime_config = CoordinatorConfig.from_environment(database_path)
    database = Database(runtime_config.database_path)
    event_hub = CoordinatorEventHub()
    initial_usb_monitor = usb_monitor
    managed_usb_monitor: UsbDeviceMonitor | None = initial_usb_monitor
    discovery_result: AdbDiscoveryResult | None = None

    def _on_transport_change(forwarded: bool, snapshot: dict[str, object]) -> None:
        event_hub.publish(
            "worker.transport.connected" if forwarded else "worker.transport.disconnected",
            payload={
                "state": snapshot.get("state"),
                "serial": snapshot.get("serial"),
                "device_state": snapshot.get("device_state"),
                "forwarded": forwarded,
                "reason": snapshot.get("last_error"),
            },
        )

    def _transport_snapshot() -> TransportSnapshot:
        monitor = app.state.usb_transport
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
        await app.state.connections.send_json_to_node(node_id, envelope)

    if managed_usb_monitor is not None:
        managed_usb_monitor.manager.set_state_change_callback(_on_transport_change)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal managed_usb_monitor, discovery_result
        event_hub.attach_loop(asyncio.get_running_loop())
        logger.info(
            "Starting PocketCompute coordinator on %s:%d (usb_auto_monitor=%s, db=%s)",
            runtime_config.host,
            runtime_config.port,
            runtime_config.usb_auto_monitor or initial_usb_monitor is not None,
            runtime_config.database_path,
        )
        event_hub.publish(
            "coordinator.started",
            payload={
                "coordinator_id": runtime_config.coordinator_id,
                "protocol_version": runtime_config.protocol_version,
                "host": runtime_config.host,
                "port": runtime_config.port,
            },
        )
        if managed_usb_monitor is None and runtime_config.usb_auto_monitor:
            try:
                adb_config, discovery_result = await asyncio.to_thread(
                    adb_config_resolver,
                    default_port=runtime_config.port,
                )
            except AdbConfigurationError as exc:
                logger.error("ADB discovery failed due to invalid explicit configuration: %s", exc)
                event_hub.publish("coordinator.stopped", payload={"reason": "adb_configuration_error"})
                event_hub.shutdown()
                raise
            except AdbError as exc:
                logger.warning("ADB discovery failed; USB auto-monitoring disabled: %s", exc)
                _app.state.adb_discovery = None
                _app.state.usb_monitor = None
                _app.state.usb_transport = None
            else:
                logger.info(
                    "ADB discovered: %s (source=%s, version=%s)",
                    discovery_result.executable,
                    discovery_result.source,
                    discovery_result.version,
                )
                managed_usb_monitor = UsbDeviceMonitor(
                    UsbTransportManager(AdbClient(adb_config), on_state_change=_on_transport_change)
                )
                _app.state.adb_discovery = discovery_result
                _app.state.usb_monitor = managed_usb_monitor
                _app.state.usb_transport = managed_usb_monitor.manager

        if managed_usb_monitor is not None:
            managed_usb_monitor.manager.set_state_change_callback(_on_transport_change)
            started = managed_usb_monitor.start()
            snapshot = managed_usb_monitor.manager.snapshot()
            logger.info(
                "USB monitor %s (state=%s, forwarded=%s, selected_serial=%s)",
                "started" if started else "already running",
                snapshot["state"],
                snapshot["forwarded"],
                snapshot["selected_serial"] or "auto",
            )
        try:
            yield
        finally:
            if managed_usb_monitor is not None:
                await asyncio.to_thread(managed_usb_monitor.stop, remove_forward=True)
                snapshot = managed_usb_monitor.manager.snapshot()
                logger.info("USB monitor stopped (state=%s, forwarded=%s)", snapshot["state"], snapshot["forwarded"])
            event_hub.publish("coordinator.stopped", payload={"coordinator_id": runtime_config.coordinator_id})
            event_hub.shutdown()

    app = FastAPI(title="PocketCompute Coordinator", version=runtime_config.protocol_version, lifespan=lifespan)
    app.state.config = runtime_config
    app.state.database = database
    app.state.events = event_hub
    app.state.connections = ConnectionRegistry()
    app.state.session_cleanup = SessionCleanupGate()
    app.state.pair_request_ip_limiter = PairingRateLimiter(
        max_requests=runtime_config.pair_request_rate_limit,
        window_seconds=runtime_config.pair_rate_window_seconds,
    )
    app.state.pair_request_node_limiter = PairingRateLimiter(
        max_requests=runtime_config.pair_request_rate_limit,
        window_seconds=runtime_config.pair_rate_window_seconds,
    )
    app.state.pair_poll_ip_limiter = PairingRateLimiter(
        max_requests=runtime_config.pair_poll_rate_limit,
        window_seconds=runtime_config.pair_rate_window_seconds,
    )
    app.state.pair_poll_node_limiter = PairingRateLimiter(
        max_requests=runtime_config.pair_poll_rate_limit,
        window_seconds=runtime_config.pair_rate_window_seconds,
    )
    app.state.pair_request_limiter = app.state.pair_request_ip_limiter
    app.state.pair_poll_limiter = app.state.pair_poll_ip_limiter
    app.state.adb_discovery = discovery_result
    app.state.usb_monitor = managed_usb_monitor
    app.state.usb_transport = managed_usb_monitor.manager if managed_usb_monitor is not None else None

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, dict) else {"code": "http_error", "message": str(exc.detail)}
        payload = ErrorResponse(error=APIError(request_id=request_id(request), **detail))
        return JSONResponse(status_code=exc.status_code, content=payload.model_dump(mode="json"), headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        payload = ErrorResponse(error=APIError(code="validation_error", message="Request validation failed", request_id=request_id(request)))
        return JSONResponse(status_code=422, content=payload.model_dump(mode="json"))

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(protocol_version=runtime_config.protocol_version)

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
            },
        )

    @app.get("/api/v1/handshake", response_model=HandshakeResponse)
    def handshake() -> HandshakeResponse:
        return HandshakeResponse(
            protocol_version=runtime_config.protocol_version,
            coordinator_id=runtime_config.coordinator_id,
            supported_endpoints=[
                "GET /health", "GET /api/v1/handshake", "POST /api/v1/pair/request",
                "POST /api/v1/pair/status", "GET /api/v1/pair/requests",
                "POST /api/v1/pair/confirm", "POST /api/v1/pair/claim",
                "GET /api/v1/sessions/me", "POST /api/v1/sessions/renew",
                "PUT /api/v1/nodes/{node_id}/profile", "GET /api/v1/nodes",
                "POST /api/v1/nodes/{node_id}/heartbeat",
                "POST /api/v1/nodes/{node_id}/sessions/revoke", "DELETE /api/v1/nodes/{node_id}",
                "POST /api/v1/connectivity/announce",
                "GET /api/v1/admin/snapshot",
                "GET /api/v1/events/stream",
                "GET /api/v1/events/recent",
                "WS /api/v1/ws/worker/{node_id}",
            ],
        )

    def _build_pairing_summaries(now: datetime) -> list[PendingPairingSummary]:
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
                )
            )
        return summaries

    def _build_node_summaries(now: datetime) -> list[NodeSummary]:
        return [
            node_summary(
                row,
                database,
                connected=app.state.connections.has_current(row["node_id"]),
                session_active=database.has_active_session(row["node_id"], now),
            )
            for row in database.list_nodes()
        ]

    @app.get("/api/v1/admin/snapshot", response_model=AdminSnapshotResponse)
    def admin_snapshot(
        request: Request,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> AdminSnapshotResponse:
        if not is_loopback_request(request):
            raise api_error(403, "admin_ui_requires_loopback", "Admin snapshot requires a loopback connection")
        require_admin(coordinator_token, runtime_config.admin_token)
        now = utc_now()
        seq = event_hub.sequence
        return AdminSnapshotResponse(
            instance_id=event_hub.instance_id,
            sequence=seq,
            coordinator_id=runtime_config.coordinator_id,
            protocol_version=runtime_config.protocol_version,
            transport=_transport_snapshot(),
            requests=_build_pairing_summaries(now),
            nodes=_build_node_summaries(now),
        )

    @app.get("/api/v1/events/recent", response_model=RecentEventsResponse)
    def recent_events(
        request: Request,
        limit: int = 50,
        since_sequence: int = 0,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> RecentEventsResponse:
        if not is_loopback_request(request):
            raise api_error(403, "admin_ui_requires_loopback", "Events endpoint requires a loopback connection")
        require_admin(coordinator_token, runtime_config.admin_token)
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
        if any(key.lower() in _FORBIDDEN_WS_QUERY_KEYS for key in request.query_params.keys()):
            raise api_error(401, "token_in_query_forbidden", "Tokens in query parameters are forbidden")
        if not is_loopback_request(request):
            raise api_error(403, "admin_ui_requires_loopback", "Event stream requires a loopback connection")
        require_admin(coordinator_token, runtime_config.admin_token)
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

    @app.post("/api/v1/connectivity/announce", response_model=ConnectivityResponse)
    def connectivity_announce(payload: ConnectivityAnnouncement, request: Request) -> ConnectivityResponse:
        # This endpoint is deliberately unauthenticated only for the local ADB
        # development transport. Pairing/session authentication remains separate.
        if not is_loopback_request(request):
            raise api_error(403, "connectivity_requires_loopback", "USB connectivity announcement requires a loopback connection")
        if not protocol_major_compatible(payload.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_incompatible", "Connectivity protocol major version is not supported")
        return ConnectivityResponse(coordinator_id=runtime_config.coordinator_id, protocol_version=runtime_config.protocol_version)

    @app.post("/api/v1/pair/request", response_model=PairRequestResponse, status_code=status.HTTP_201_CREATED)
    def pair_request(payload: PairRequestCreate, request: Request) -> PairRequestResponse:
        _enforce_rate_limit(
            app.state.pair_request_ip_limiter,
            request,
            payload.node.node_id,
            node_limiter=app.state.pair_request_node_limiter,
        )
        if not protocol_major_compatible(payload.node.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_incompatible", "Node protocol major version is not supported")
        now = utc_now()
        expires = now + timedelta(seconds=runtime_config.pairing_ttl_seconds)
        request_id_value = str(uuid4())
        claim_token = new_token()
        capability_payload = (
            payload.capability_profile.model_dump() if payload.capability_profile is not None else None
        )
        try:
            outcome = database.create_pairing_request_atomic(
                request_id_value,
                payload.node.node_id,
                payload.node.model_dump(),
                token_hash(claim_token),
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
        return PairRequestResponse(request_id=request_id_value, node_id=payload.node.node_id, status="pending", expires_at=expires, claim_token=claim_token)

    @app.post("/api/v1/pair/status", response_model=PairStatusResponse)
    def pair_status(payload: PairStatusRequest, request: Request) -> PairStatusResponse:
        _enforce_rate_limit(
            app.state.pair_poll_ip_limiter,
            request,
            payload.node_id,
            node_limiter=app.state.pair_poll_node_limiter,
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
        return PairStatusResponse(
            request_id=pairing["request_id"],
            node_id=pairing["node_id"],
            status=current_status,
            expires_at=decode_time(pairing["expires_at"]),
        )

    @app.get("/api/v1/pair/requests", response_model=PairingListResponse)
    def list_pair_requests(
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> PairingListResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
        return PairingListResponse(requests=_build_pairing_summaries(utc_now()))

    @app.post("/api/v1/pair/confirm", response_model=PairConfirmResponse)
    async def pair_confirm(
        payload: PairConfirmRequest,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> PairConfirmResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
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
        approved = await asyncio.to_thread(
            database.approve_pairing, payload.request_id, json.loads(pairing["node_payload"]), utc_now()
        )
        if not approved:
            raise api_error(409, "pairing_request_closed", "Pairing request is no longer pending")
        event_hub.publish(
            "worker.pairing.approved",
            node_id=payload.node_id,
            payload={"request_id": payload.request_id, "status": "approved"},
        )
        await app.state.connections.invalidate_node(payload.node_id, "session rotated by re-pairing")
        return PairConfirmResponse(request_id=payload.request_id, node_id=payload.node_id, status="approved")

    @app.post("/api/v1/pair/claim", response_model=PairClaimResponse)
    def pair_claim(payload: PairClaimRequest, request: Request) -> PairClaimResponse:
        _enforce_rate_limit(
            app.state.pair_poll_ip_limiter,
            request,
            payload.node_id,
            node_limiter=app.state.pair_poll_node_limiter,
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
        claimed = database.claim_pairing(payload.request_id, payload.node_id, token_hash(payload.claim_token), now, session_id, token_hash(session_token), session_expires)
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
        return PairClaimResponse(request_id=payload.request_id, node_id=payload.node_id, session=SessionInfo(session_id=session_id, expires_at=session_expires), access_token=session_token)

    @app.get("/api/v1/sessions/me", response_model=SessionStatusResponse)
    def session_me(principal: Annotated[AuthenticatedPrincipal, Depends(authenticated_principal)]) -> SessionStatusResponse:
        node_id = principal.node["node_id"]
        if not app.state.connections.has_current(node_id):
            event_hub.publish(
                "worker.authenticated",
                node_id=node_id,
                payload={
                    "session_id": principal.session_id,
                    "expires_at": encode_time(principal.expires_at),
                    "source": "session_verify",
                },
            )
        return SessionStatusResponse(
            session_id=principal.session_id,
            node_id=node_id,
            expires_at=principal.expires_at,
            protocol_version=runtime_config.protocol_version,
        )

    @app.post("/api/v1/sessions/renew", response_model=SessionRenewResponse)
    async def session_renew(principal: Annotated[AuthenticatedPrincipal, Depends(authenticated_principal)]) -> SessionRenewResponse:
        now = utc_now()
        node_id = principal.node["node_id"]
        new_session_id = str(uuid4())
        new_access_token = new_token()
        new_expires_at = now + timedelta(seconds=runtime_config.session_ttl_seconds)
        renewed = await asyncio.to_thread(
            database.renew_session,
            principal.session_id,
            node_id,
            new_session_id,
            token_hash(new_access_token),
            now,
            new_expires_at,
        )
        if not renewed:
            if principal.expires_at <= now:
                raise api_error(401, "session_expired", "Worker session has expired")
            raise api_error(401, "session_revoked", "Worker session has been revoked")
        event_hub.publish(
            "worker.session.renewed",
            node_id=node_id,
            payload={
                "session_id": new_session_id,
                "expires_at": encode_time(new_expires_at),
            },
            occurred_at=now,
        )
        logger.info(
            "Worker session renewed node_id=%s new_session_id=%s expires_at=%s",
            node_id,
            new_session_id,
            encode_time(new_expires_at),
        )
        invalidated = await app.state.connections.invalidate_node(node_id, "session renewed")
        if invalidated is not None and not app.state.connections.has_current(node_id):
            event_hub.publish(
                "worker.websocket.disconnected",
                node_id=node_id,
                payload={"connection_id": invalidated.connection_id, "reason": "session_renewed"},
            )
        return SessionRenewResponse(
            node_id=node_id,
            session=SessionInfo(session_id=new_session_id, expires_at=new_expires_at),
            access_token=new_access_token,
        )

    @app.put("/api/v1/nodes/{node_id}/profile", response_model=NodeProfileResponse)
    async def update_profile(node_id: str, profile: CapabilityProfile, node: Annotated[NodeSummary, Depends(authenticated_node)]) -> NodeProfileResponse:
        require_same_node(node_id, node)
        now = utc_now()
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
        return await asyncio.to_thread(node_profile_response, database, node_id)

    @app.get("/api/v1/nodes", response_model=NodeListResponse)
    def list_nodes(coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None) -> NodeListResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
        return NodeListResponse(nodes=_build_node_summaries(utc_now()))

    @app.post("/api/v1/nodes/{node_id}/heartbeat", response_model=NodeSummary)
    def heartbeat(node_id: str, payload: HeartbeatMessage, node: Annotated[NodeSummary, Depends(authenticated_node)]) -> NodeSummary:
        require_same_node(node_id, node)
        if not protocol_major_compatible(payload.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_incompatible", "Node protocol major version is not supported")
        now = utc_now()
        database.update_heartbeat(node_id, payload.payload.status, now)
        event_hub.publish(
            "worker.heartbeat.updated",
            node_id=node_id,
            payload={
                "status": payload.payload.status,
                "last_seen_at": encode_time(now),
                "source": "http",
            },
            occurred_at=now,
        )
        row = database.get_node(node_id)
        assert row is not None
        return node_summary(row, database)

    @app.post("/api/v1/nodes/{node_id}/sessions/revoke", response_model=SessionRevocationResponse)
    async def revoke_sessions(node_id: str, coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None) -> SessionRevocationResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
        if await asyncio.to_thread(database.get_node, node_id) is None:
            raise api_error(404, "node_not_found", "Node not found")
        now = utc_now()
        revoked = await asyncio.to_thread(database.revoke_sessions, node_id, now)
        logger.info(
            "Worker sessions revoked node_id=%s count=%d",
            node_id,
            revoked,
        )
        event_hub.publish(
            "worker.session.revoked",
            node_id=node_id,
            payload={"revoked_sessions": revoked, "reason": "revoked"},
            occurred_at=now,
        )
        invalidated = await app.state.connections.invalidate_node(node_id, "session revoked")
        if invalidated is not None and not app.state.connections.has_current(node_id):
            disconnect_time = utc_now()
            event_hub.publish(
                "worker.websocket.disconnected",
                node_id=node_id,
                payload={"connection_id": invalidated.connection_id, "status": "offline", "reason": "session_revoked"},
                occurred_at=disconnect_time,
            )
            await asyncio.to_thread(database.update_heartbeat, node_id, "offline", disconnect_time)
        return SessionRevocationResponse(node_id=node_id, revoked_sessions=revoked)

    @app.delete("/api/v1/nodes/{node_id}", response_model=UnpairResponse)
    async def unpair_node(node_id: str, coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None) -> UnpairResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
        if not await asyncio.to_thread(database.unpair_node, node_id):
            raise api_error(404, "node_not_found", "Node not found")
        event_hub.publish(
            "worker.removed",
            node_id=node_id,
            payload={"status": "unpaired", "reason": "node_unpaired"},
        )
        invalidated = await app.state.connections.invalidate_node(node_id, "node unpaired")
        if invalidated is not None:
            event_hub.publish(
                "worker.websocket.disconnected",
                node_id=node_id,
                payload={"connection_id": invalidated.connection_id, "reason": "node_unpaired"},
            )
        return UnpairResponse(node_id=node_id)

    @app.websocket("/api/v1/ws/worker/{node_id}")
    async def worker_socket(websocket: WebSocket, node_id: str) -> None:
        instance_id = event_hub.instance_id
        logger.info("WS incoming connection node_id=%s instance_id=%s", node_id, instance_id)
        if any(key.lower() in _FORBIDDEN_WS_QUERY_KEYS for key in websocket.query_params.keys()):
            logger.warning(
                "WS rejected node_id=%s code=4401 reason=token_in_query_forbidden instance_id=%s",
                node_id,
                instance_id,
            )
            await close_websocket(websocket, code=4401, reason="token_in_query_forbidden")
            return
        authorization = websocket.headers.get("authorization", "")
        token = authorization.removeprefix("Bearer ").strip() if authorization.startswith("Bearer ") else ""
        principal, error_code, _ = await asyncio.to_thread(
            authenticate_token_with_reason, database, token, app.state.session_cleanup
        )
        if principal is None:
            reason = error_code or "invalid_authentication"
            logger.warning(
                "WS auth rejected node_id=%s code=4401 reason=%s instance_id=%s",
                node_id,
                reason,
                instance_id,
            )
            await close_websocket(websocket, code=4401, reason=reason)
            return
        if principal.node["node_id"] != node_id:
            logger.warning(
                "WS auth rejected node_id=%s code=4401 reason=node_access_denied instance_id=%s",
                node_id,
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
        await app.state.connections.register(connection)
        ws_connected_published = False
        close_code: int | None = None
        close_reason = "client_disconnect"
        try:
            refreshed, refresh_error_code, _ = await asyncio.to_thread(
                authenticate_token_with_reason, database, token, app.state.session_cleanup
            )
            if refreshed is None:
                reason = refresh_error_code or "invalid_authentication"
                close_code = 4401
                close_reason = reason
                if app.state.connections.remove_if_current(connection.connection_id, node_id):
                    disconnect_time = utc_now()
                    if ws_connected_published:
                        event_hub.publish(
                            "worker.websocket.disconnected",
                            node_id=node_id,
                            payload={"connection_id": connection.connection_id, "status": "offline", "reason": reason},
                            occurred_at=disconnect_time,
                        )
                    await asyncio.to_thread(database.update_heartbeat, node_id, "offline", disconnect_time)
                logger.warning(
                    "WS post-accept auth rejected node_id=%s connection_id=%s code=4401 reason=%s",
                    node_id,
                    connection.connection_id,
                    reason,
                )
                await close_websocket(websocket, code=4401, reason=reason)
                return
            if refreshed.session_id != principal.session_id or refreshed.node["node_id"] != node_id:
                close_code = 4401
                close_reason = "session_revoked"
                if app.state.connections.remove_if_current(connection.connection_id, node_id):
                    disconnect_time = utc_now()
                    if ws_connected_published:
                        event_hub.publish(
                            "worker.websocket.disconnected",
                            node_id=node_id,
                            payload={"connection_id": connection.connection_id, "status": "offline", "reason": "session_revoked"},
                            occurred_at=disconnect_time,
                        )
                    await asyncio.to_thread(database.update_heartbeat, node_id, "offline", disconnect_time)
                logger.warning(
                    "WS post-accept session changed node_id=%s connection_id=%s code=4401 reason=session_revoked",
                    node_id,
                    connection.connection_id,
                )
                await close_websocket(websocket, code=4401, reason="session_revoked")
                return
            await asyncio.to_thread(database.update_heartbeat, node_id, "available", utc_now())
            ws_connected_published = True
            event_hub.publish(
                "worker.websocket.connected",
                node_id=node_id,
                payload={"connection_id": connection.connection_id, "session_id": principal.session_id},
            )
            logger.info(
                "WS connected node_id=%s connection_id=%s session_id=%s instance_id=%s",
                node_id,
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
                        node_id,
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
                    authenticate_token_with_reason, database, token, app.state.session_cleanup
                )
                if current_principal is None:
                    reason = current_error_code or "invalid_authentication"
                    close_code = 4401
                    close_reason = reason
                    if app.state.connections.remove_if_current(connection.connection_id, node_id):
                        disconnect_time = utc_now()
                        if ws_connected_published:
                            event_hub.publish(
                                "worker.websocket.disconnected",
                                node_id=node_id,
                                payload={"connection_id": connection.connection_id, "status": "offline", "reason": reason},
                                occurred_at=disconnect_time,
                            )
                        await asyncio.to_thread(database.update_heartbeat, node_id, "offline", disconnect_time)
                    logger.info(
                        "WS heartbeat auth failed node_id=%s connection_id=%s code=4401 reason=%s",
                        node_id,
                        connection.connection_id,
                        reason,
                    )
                    await close_websocket(websocket, code=4401, reason=reason)
                    return
                if current_principal.session_id != principal.session_id or current_principal.node["node_id"] != node_id:
                    close_code = 4401
                    close_reason = "session_revoked"
                    if app.state.connections.remove_if_current(connection.connection_id, node_id):
                        disconnect_time = utc_now()
                        if ws_connected_published:
                            event_hub.publish(
                                "worker.websocket.disconnected",
                                node_id=node_id,
                                payload={"connection_id": connection.connection_id, "status": "offline", "reason": "session_revoked"},
                                occurred_at=disconnect_time,
                            )
                        await asyncio.to_thread(database.update_heartbeat, node_id, "offline", disconnect_time)
                    logger.info(
                        "WS heartbeat session rotated/revoked node_id=%s connection_id=%s code=4401",
                        node_id,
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
                await asyncio.to_thread(database.update_heartbeat, node_id, message.payload.status, hb_time)
                logger.info(
                    "WS heartbeat received node_id=%s connection_id=%s status=%s message_id=%s",
                    node_id,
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
                    node_id,
                    connection.connection_id,
                )
                await close_websocket(websocket, code=4401, reason="session expired")
            else:
                close_code = 1000
                close_reason = "idle timeout"
                logger.info(
                    "WS idle timeout node_id=%s connection_id=%s",
                    node_id,
                    connection.connection_id,
                )
                await close_websocket(websocket, code=1000, reason="idle timeout")
        except WebSocketDisconnect as exc:
            close_code = exc.code
            close_reason = exc.reason or "client_disconnect"
        except (OSError, RuntimeError):
            close_reason = "transport_error"
        finally:
            removed = app.state.connections.remove_if_current(connection.connection_id, node_id)
            logger.info(
                "WS closed node_id=%s connection_id=%s code=%s reason=%s current=%s",
                node_id,
                connection.connection_id,
                close_code,
                close_reason,
                removed,
            )
            if removed:
                disconnect_time = utc_now()
                if ws_connected_published:
                    event_hub.publish(
                        "worker.websocket.disconnected",
                        node_id=node_id,
                        payload={"connection_id": connection.connection_id, "status": "offline"},
                        occurred_at=disconnect_time,
                    )
                await asyncio.to_thread(database.update_heartbeat, node_id, "offline", disconnect_time)

    return app


def request_id(request: Request) -> str:
    value = request.headers.get("X-Request-ID")
    return value[:128] if value else secrets.token_hex(8)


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


def require_admin(provided: str | None, expected: str) -> None:
    if not provided or not secrets.compare_digest(provided, expected):
        raise api_error(401, "invalid_coordinator_authentication", "Coordinator authentication is required")


def protocol_major_compatible(candidate: str, expected: str) -> bool:
    try:
        return int(candidate.split(".", 1)[0]) == int(expected.split(".", 1)[0])
    except (AttributeError, ValueError):
        return False


def pairing_expired(pairing) -> bool:
    expires_at = decode_time(pairing["expires_at"])
    from datetime import datetime, timezone
    return expires_at is None or expires_at <= datetime.now(timezone.utc)


def authenticate_token_with_reason(
    database: Database,
    token: str,
    cleanup_gate: SessionCleanupGate | None = None,
) -> tuple[AuthenticatedPrincipal | None, str | None, str | None]:
    if not token:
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
        return None, "session_revoked", "Worker session has been revoked"
    node = database.get_node(session["node_id"])
    if node is None:
        return None, "access_revoked", "Worker access has been revoked"
    return AuthenticatedPrincipal(session_id=session["session_id"], expires_at=expires_at, node=node), None, None


def authenticate_token(database: Database, token: str, cleanup_gate: SessionCleanupGate | None = None) -> AuthenticatedPrincipal | None:
    principal, _, _ = authenticate_token_with_reason(database, token, cleanup_gate)
    return principal


def authenticated_principal(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)], request: Request) -> AuthenticatedPrincipal:
    principal, error_code, error_message = authenticate_token_with_reason(
        request.app.state.database,
        credentials.credentials if credentials else "",
        request.app.state.session_cleanup,
    )
    if principal is None:
        raise api_error(
            401,
            error_code or "invalid_authentication",
            error_message or "A valid paired-node bearer token is required",
        )
    return principal


def authenticated_node(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)], request: Request) -> NodeSummary:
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


def node_profile_response(database: Database, node_id: str) -> NodeProfileResponse:
    import json
    node = database.get_node(node_id)
    profile = database.get_profile(node_id)
    if node is None or profile is None:
        raise api_error(404, "profile_not_found", "Node profile not found")
    return NodeProfileResponse(node=node_summary(node, database), profile=CapabilityProfile.model_validate(json.loads(profile["profile_json"])))
