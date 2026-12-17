"""FastAPI coordinator foundation for PocketCompute Milestone 1."""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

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
    PairRequestCreate,
    PairRequestResponse,
    SessionInfo,
    SessionRevocationResponse,
    UnpairResponse,
    WebSocketErrorMessage,
)

from .config import CoordinatorConfig
from .db import Database, decode_time, utc_now
from .security import new_token, token_hash

bearer = HTTPBearer(auto_error=False)


def create_app(database_path: Path | None = None, *, admin_token: str | None = None, config: CoordinatorConfig | None = None) -> FastAPI:
    """Build an app and initialize its database explicitly; no import-time app exists."""
    runtime_config = config or CoordinatorConfig.from_environment(database_path)
    if admin_token is not None:
        runtime_config = CoordinatorConfig(
            database_path=runtime_config.database_path,
            admin_token=admin_token,
            coordinator_id=runtime_config.coordinator_id,
            pairing_ttl_seconds=runtime_config.pairing_ttl_seconds,
            session_ttl_seconds=runtime_config.session_ttl_seconds,
            max_pending_pairings=runtime_config.max_pending_pairings,
            websocket_idle_timeout_seconds=runtime_config.websocket_idle_timeout_seconds,
            protocol_version=runtime_config.protocol_version,
        )
    database = Database(runtime_config.database_path)
    app = FastAPI(title="PocketCompute Coordinator", version=runtime_config.protocol_version)
    app.state.config = runtime_config
    app.state.database = database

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

    @app.get("/api/v1/handshake", response_model=HandshakeResponse)
    def handshake() -> HandshakeResponse:
        return HandshakeResponse(
            protocol_version=runtime_config.protocol_version,
            coordinator_id=runtime_config.coordinator_id,
            supported_endpoints=[
                "GET /health", "GET /api/v1/handshake", "POST /api/v1/pair/request",
                "POST /api/v1/pair/confirm", "POST /api/v1/pair/claim",
                "PUT /api/v1/nodes/{node_id}/profile", "GET /api/v1/nodes",
                "POST /api/v1/nodes/{node_id}/heartbeat",
                "POST /api/v1/nodes/{node_id}/sessions/revoke", "DELETE /api/v1/nodes/{node_id}",
                "WS /api/v1/ws/worker/{node_id}",
            ],
        )

    @app.post("/api/v1/pair/request", response_model=PairRequestResponse, status_code=status.HTTP_201_CREATED)
    def pair_request(payload: PairRequestCreate) -> PairRequestResponse:
        database.cleanup_expired_pairings(utc_now())
        if not protocol_major_compatible(payload.node.protocol_version, runtime_config.protocol_version):
            raise api_error(409, "protocol_version_incompatible", "Node protocol major version is not supported")
        if database.count_active_pairings() >= runtime_config.max_pending_pairings:
            raise api_error(429, "pairing_limit_reached", "Too many active pairing requests")
        if database.get_active_pairing_for_node(payload.node.node_id) is not None:
            raise api_error(409, "pairing_request_exists", "An active pairing request already exists for this node")
        now = utc_now()
        expires = now + timedelta(seconds=runtime_config.pairing_ttl_seconds)
        request_id_value = str(uuid4())
        claim_token = new_token()
        try:
            database.create_pairing_request(request_id_value, payload.node.node_id, payload.node.model_dump(), token_hash(claim_token), now, expires)
        except sqlite3.IntegrityError as exc:
            raise api_error(409, "pairing_request_exists", "An active pairing request already exists for this node") from exc
        return PairRequestResponse(request_id=request_id_value, node_id=payload.node.node_id, status="pending", expires_at=expires, claim_token=claim_token)

    @app.post("/api/v1/pair/confirm", response_model=PairConfirmResponse)
    def pair_confirm(
        payload: PairConfirmRequest,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> PairConfirmResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
        pairing = database.get_pairing_request(payload.request_id)
        if pairing is None or pairing["node_id"] != payload.node_id:
            raise api_error(404, "pairing_request_not_found", "Pairing request not found")
        if pairing["status"] != "pending":
            raise api_error(409, "pairing_request_closed", "Pairing request is no longer pending")
        if pairing_expired(pairing):
            database.set_pairing_status(payload.request_id, "expired")
            raise api_error(410, "pairing_request_expired", "Pairing request has expired")
        if not payload.approve:
            database.set_pairing_status(payload.request_id, "rejected")
            return PairConfirmResponse(request_id=payload.request_id, node_id=payload.node_id, status="rejected")
        approved = database.approve_pairing(payload.request_id, json.loads(pairing["node_payload"]), utc_now())
        if not approved:
            raise api_error(409, "pairing_request_closed", "Pairing request is no longer pending")
        return PairConfirmResponse(request_id=payload.request_id, node_id=payload.node_id, status="approved")

    @app.post("/api/v1/pair/claim", response_model=PairClaimResponse)
    def pair_claim(payload: PairClaimRequest) -> PairClaimResponse:
        pairing = database.get_pairing_request(payload.request_id)
        if pairing is None or pairing["node_id"] != payload.node_id:
            raise api_error(404, "pairing_request_not_found", "Pairing request not found")
        if pairing["status"] == "claimed":
            raise api_error(409, "pairing_claim_replayed", "Pairing credential has already been used")
        if pairing["status"] != "approved":
            raise api_error(409, "pairing_not_approved", "Coordinator approval is required before claiming")
        if pairing_expired(pairing):
            database.set_pairing_status(payload.request_id, "expired")
            raise api_error(410, "pairing_credential_expired", "Pairing credential has expired")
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
        return PairClaimResponse(request_id=payload.request_id, node_id=payload.node_id, session=SessionInfo(session_id=session_id, expires_at=session_expires), access_token=session_token)

    @app.put("/api/v1/nodes/{node_id}/profile", response_model=NodeProfileResponse)
    def update_profile(node_id: str, profile: CapabilityProfile, node: Annotated[NodeSummary, Depends(authenticated_node)]) -> NodeProfileResponse:
        require_same_node(node_id, node)
        database.update_profile(node_id, profile.model_dump(), utc_now())
        return node_profile_response(database, node_id)

    @app.get("/api/v1/nodes", response_model=NodeListResponse)
    def list_nodes(coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None) -> NodeListResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
        return NodeListResponse(nodes=[node_summary(row, database) for row in database.list_nodes()])

    @app.post("/api/v1/nodes/{node_id}/heartbeat", response_model=NodeSummary)
    def heartbeat(node_id: str, payload: HeartbeatMessage, node: Annotated[NodeSummary, Depends(authenticated_node)]) -> NodeSummary:
        require_same_node(node_id, node)
        database.update_heartbeat(node_id, payload.payload.status, utc_now())
        row = database.get_node(node_id)
        assert row is not None
        return node_summary(row, database)

    @app.post("/api/v1/nodes/{node_id}/sessions/revoke", response_model=SessionRevocationResponse)
    def revoke_sessions(node_id: str, coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None) -> SessionRevocationResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
        if database.get_node(node_id) is None:
            raise api_error(404, "node_not_found", "Node not found")
        return SessionRevocationResponse(node_id=node_id, revoked_sessions=database.revoke_sessions(node_id, utc_now()))

    @app.delete("/api/v1/nodes/{node_id}", response_model=UnpairResponse)
    def unpair_node(node_id: str, coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None) -> UnpairResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
        if not database.unpair_node(node_id):
            raise api_error(404, "node_not_found", "Node not found")
        return UnpairResponse(node_id=node_id)

    @app.websocket("/api/v1/ws/worker/{node_id}")
    async def worker_socket(websocket: WebSocket, node_id: str) -> None:
        authorization = websocket.headers.get("authorization", "")
        token = authorization.removeprefix("Bearer ").strip() if authorization.startswith("Bearer ") else ""
        node = await asyncio.to_thread(authenticate_token, database, token)
        if node is None or node["node_id"] != node_id:
            await websocket.close(code=4401, reason="unauthorized")
            return
        await websocket.accept()
        await websocket.send_json(ConnectionReadyMessage(message_id=str(uuid4()), protocol_version=runtime_config.protocol_version, timestamp_utc=utc_now(), payload={"node_id": node_id}).model_dump(mode="json"))
        try:
            while True:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=runtime_config.websocket_idle_timeout_seconds)
                try:
                    message = HeartbeatMessage.model_validate(json.loads(raw))
                except (ValueError, TypeError):
                    await websocket.send_json(WebSocketErrorMessage(message_id=str(uuid4()), protocol_version=runtime_config.protocol_version, timestamp_utc=utc_now(), payload={"code": "invalid_message", "message": "Expected a typed heartbeat envelope"}).model_dump(mode="json"))
                    continue
                if not protocol_major_compatible(message.protocol_version, runtime_config.protocol_version):
                    await websocket.close(code=4406, reason="protocol version mismatch")
                    return
                await asyncio.to_thread(database.update_heartbeat, node_id, message.payload.status, utc_now())
                await websocket.send_json(HeartbeatAckMessage(message_id=str(uuid4()), protocol_version=runtime_config.protocol_version, timestamp_utc=utc_now()).model_dump(mode="json"))
        except asyncio.TimeoutError:
            await asyncio.to_thread(database.update_heartbeat, node_id, "offline", utc_now())
            await websocket.close(code=1000, reason="idle timeout")
        except WebSocketDisconnect:
            await asyncio.to_thread(database.update_heartbeat, node_id, "offline", utc_now())

    return app


def request_id(request: Request) -> str:
    value = request.headers.get("X-Request-ID")
    return value[:128] if value else secrets.token_hex(8)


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


def authenticate_token(database: Database, token: str):
    if not token:
        return None
    database.revoke_expired_sessions(utc_now())
    session = database.get_session_by_hash(token_hash(token))
    if session is None or session["revoked_at"] is not None:
        return None
    expires_at = decode_time(session["expires_at"])
    if expires_at is None or expires_at <= utc_now():
        return None
    return database.get_node(session["node_id"])


def authenticated_node(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)], request: Request) -> NodeSummary:
    row = authenticate_token(request.app.state.database, credentials.credentials if credentials else "")
    if row is None:
        raise api_error(401, "invalid_authentication", "A valid paired-node bearer token is required")
    return node_summary(row, request.app.state.database)


def require_same_node(path_node_id: str, authenticated: NodeSummary) -> None:
    if path_node_id != authenticated.node_id:
        raise api_error(403, "node_access_denied", "The session is not authorized for this node")


def node_summary(row, database: Database) -> NodeSummary:
    profile_updated_at = row["profile_updated_at"] if "profile_updated_at" in row.keys() else None
    if profile_updated_at is None:
        profile = database.get_profile(row["node_id"])
        profile_updated_at = profile["updated_at"] if profile else None
    return NodeSummary(node_id=row["node_id"], display_name=row["display_name"], role=row["role"], agent_version=row["agent_version"], protocol_version=row["protocol_version"], status=row["status"], created_at=decode_time(row["created_at"]), last_seen_at=decode_time(row["last_seen_at"]), profile_updated_at=decode_time(profile_updated_at))


def node_profile_response(database: Database, node_id: str) -> NodeProfileResponse:
    import json
    node = database.get_node(node_id)
    profile = database.get_profile(node_id)
    if node is None or profile is None:
        raise api_error(404, "profile_not_found", "Node profile not found")
    return NodeProfileResponse(node=node_summary(node, database), profile=CapabilityProfile.model_validate(json.loads(profile["profile_json"])))
