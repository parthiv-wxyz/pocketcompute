"""FastAPI coordinator foundation for PocketCompute Milestone 1."""

from __future__ import annotations

import json
import sqlite3
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError

from shared.protocol.models import (
    APIError,
    CapabilityProfile,
    ErrorResponse,
    HandshakeResponse,
    HealthResponse,
    HeartbeatRequest,
    NodeListResponse,
    NodeProfileResponse,
    NodeSummary,
    PairConfirmRequest,
    PairConfirmResponse,
    PairRequestCreate,
    PairRequestResponse,
    PROTOCOL_VERSION,
    SessionInfo,
)

from .config import CoordinatorConfig
from .db import Database, decode_time, utc_now
from .security import new_token, token_hash, tokens_match

bearer = HTTPBearer(auto_error=False)


def create_app(
    database_path: Path | None = None,
    *,
    admin_token: str | None = None,
    config: CoordinatorConfig | None = None,
) -> FastAPI:
    runtime_config = config or CoordinatorConfig.from_environment(database_path)
    if admin_token is not None:
        runtime_config = CoordinatorConfig(
            database_path=runtime_config.database_path,
            admin_token=admin_token,
            coordinator_id=runtime_config.coordinator_id,
            pairing_ttl_seconds=runtime_config.pairing_ttl_seconds,
            session_ttl_seconds=runtime_config.session_ttl_seconds,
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
        payload = ErrorResponse(
            error=APIError(
                code="validation_error",
                message="Request validation failed",
                request_id=request_id(request),
            )
        )
        return JSONResponse(status_code=422, content=payload.model_dump(mode="json"))

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(protocol_version=runtime_config.protocol_version)

    @app.get("/api/v1/handshake", response_model=HandshakeResponse)
    async def handshake() -> HandshakeResponse:
        return HandshakeResponse(
            protocol_version=runtime_config.protocol_version,
            coordinator_id=runtime_config.coordinator_id,
            supported_endpoints=[
                "GET /health",
                "GET /api/v1/handshake",
                "POST /api/v1/pair/request",
                "POST /api/v1/pair/confirm",
                "PUT /api/v1/nodes/{node_id}/profile",
                "GET /api/v1/nodes",
                "POST /api/v1/nodes/{node_id}/heartbeat",
                "WS /api/v1/ws/worker/{node_id}",
            ],
        )

    @app.post("/api/v1/pair/request", response_model=PairRequestResponse, status_code=status.HTTP_201_CREATED)
    async def pair_request(payload: PairRequestCreate) -> PairRequestResponse:
        existing = database.get_node(payload.node.node_id)
        if existing is not None:
            raise api_error(409, "node_already_paired", "The node is already paired")
        now = utc_now()
        expires = now + timedelta(seconds=runtime_config.pairing_ttl_seconds)
        request_id_value = str(uuid4())
        pairing_token = new_token()
        database.create_pairing_request(
            request_id_value,
            payload.node.node_id,
            payload.node.model_dump(),
            token_hash(pairing_token),
            now,
            expires,
        )
        return PairRequestResponse(
            request_id=request_id_value,
            node_id=payload.node.node_id,
            status="pending",
            expires_at=expires,
            pairing_token=pairing_token,
        )

    @app.post("/api/v1/pair/confirm", response_model=PairConfirmResponse)
    async def pair_confirm(
        payload: PairConfirmRequest,
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> PairConfirmResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
        pairing = database.get_pairing_request(payload.request_id)
        if pairing is None or pairing["node_id"] != payload.node_id:
            raise api_error(404, "pairing_request_not_found", "Pairing request not found")
        if pairing["status"] != "pending":
            raise api_error(409, "pairing_request_closed", "Pairing request is no longer pending")
        expires_at = decode_time(pairing["expires_at"])
        if expires_at is None or expires_at <= utc_now():
            database.set_pairing_status(payload.request_id, "expired")
            raise api_error(410, "pairing_request_expired", "Pairing request has expired")
        if not tokens_match(payload.pairing_token, pairing["token_hash"]):
            raise api_error(401, "invalid_pairing_token", "Pairing token is invalid")
        if not payload.approve:
            database.set_pairing_status(payload.request_id, "rejected")
            return PairConfirmResponse(
                request_id=payload.request_id,
                node_id=payload.node_id,
                status="rejected",
            )

        node_payload = json.loads(pairing["node_payload"])
        now = utc_now()
        session_token = new_token()
        session_id = str(uuid4())
        session_expires = now + timedelta(seconds=runtime_config.session_ttl_seconds)
        try:
            database.approve_pairing(
                payload.request_id,
                node_payload,
                session_id,
                token_hash(session_token),
                now,
                session_expires,
            )
        except sqlite3.IntegrityError as exc:
            # The database transaction rolls back all approval state together.
            raise api_error(409, "node_registration_conflict", "Node registration conflicts with existing state") from exc
        return PairConfirmResponse(
            request_id=payload.request_id,
            node_id=payload.node_id,
            status="approved",
            session=SessionInfo(session_id=session_id, expires_at=session_expires),
            access_token=session_token,
        )

    @app.put("/api/v1/nodes/{node_id}/profile", response_model=NodeProfileResponse)
    async def update_profile(
        node_id: str,
        profile: CapabilityProfile,
        node: Annotated[NodeSummary, Depends(authenticated_node)],
    ) -> NodeProfileResponse:
        require_same_node(node_id, node)
        database.update_profile(node_id, profile.model_dump(), utc_now())
        return node_profile_response(database, node_id)

    @app.get("/api/v1/nodes", response_model=NodeListResponse)
    async def list_nodes(
        coordinator_token: Annotated[str | None, Header(alias="X-Coordinator-Token")] = None,
    ) -> NodeListResponse:
        require_admin(coordinator_token, runtime_config.admin_token)
        return NodeListResponse(nodes=[node_summary(row, database) for row in database.list_nodes()])

    @app.post("/api/v1/nodes/{node_id}/heartbeat", response_model=NodeSummary)
    async def heartbeat(
        node_id: str,
        payload: HeartbeatRequest,
        node: Annotated[NodeSummary, Depends(authenticated_node)],
    ) -> NodeSummary:
        require_same_node(node_id, node)
        database.update_heartbeat(node_id, payload.status, utc_now())
        row = database.get_node(node_id)
        assert row is not None
        return node_summary(row, database)

    @app.websocket("/api/v1/ws/worker/{node_id}")
    async def worker_socket(websocket: WebSocket, node_id: str) -> None:
        authorization = websocket.headers.get("authorization", "")
        token = authorization.removeprefix("Bearer ").strip()
        node = authenticate_token(database, token)
        if node is None or node["node_id"] != node_id:
            await websocket.close(code=4401, reason="unauthorized")
            return
        await websocket.accept()
        await websocket.send_json({"type": "connection.ready", "protocol_version": runtime_config.protocol_version})
        try:
            while True:
                message = await websocket.receive_text()
                if message == "heartbeat":
                    await websocket.send_json({"type": "heartbeat.ack"})
        except WebSocketDisconnect:
            return

    return app


def request_id(request: Request) -> str:
    value = request.headers.get("X-Request-ID")
    return value[:128] if value else secrets.token_hex(8)


def api_error(code: int, error_code: str, message: str) -> HTTPException:
    return HTTPException(status_code=code, detail={"code": error_code, "message": message})


def require_admin(provided: str | None, expected: str) -> None:
    if not provided or not secrets.compare_digest(provided, expected):
        raise api_error(401, "invalid_coordinator_authentication", "Coordinator authentication is required")


def authenticate_token(database: Database, token: str):
    if not token:
        return None
    session = database.get_session_by_hash(token_hash(token))
    if session is None or session["revoked_at"] is not None:
        return None
    expires_at = decode_time(session["expires_at"])
    if expires_at is None or expires_at <= utc_now():
        return None
    return database.get_node(session["node_id"])


async def authenticated_node(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    request: Request,
) -> NodeSummary:
    database: Database = request.app.state.database
    token = credentials.credentials if credentials else ""
    row = authenticate_token(database, token)
    if row is None:
        raise api_error(401, "invalid_authentication", "A valid paired-node bearer token is required")
    return node_summary(row, database)


def require_same_node(path_node_id: str, authenticated: NodeSummary) -> None:
    if path_node_id != authenticated.node_id:
        raise api_error(403, "node_access_denied", "The session is not authorized for this node")


def node_summary(row, database: Database) -> NodeSummary:
    profile = database.get_profile(row["node_id"])
    return NodeSummary(
        node_id=row["node_id"],
        display_name=row["display_name"],
        role=row["role"],
        agent_version=row["agent_version"],
        protocol_version=row["protocol_version"],
        status=row["status"],
        created_at=decode_time(row["created_at"]),
        last_seen_at=decode_time(row["last_seen_at"]),
        profile_updated_at=decode_time(profile["updated_at"]) if profile else None,
    )


def node_profile_response(database: Database, node_id: str) -> NodeProfileResponse:
    node = database.get_node(node_id)
    profile = database.get_profile(node_id)
    if node is None or profile is None:
        raise api_error(404, "profile_not_found", "Node profile not found")
    return NodeProfileResponse(node=node_summary(node, database), profile=CapabilityProfile.model_validate(json.loads(profile["profile_json"])))


app = create_app()
