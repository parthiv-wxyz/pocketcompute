"""Transport-neutral Pydantic models for the PocketCompute v1 protocol."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PROTOCOL_VERSION = "1.0.0"
NodeRole = Literal["coordinator", "worker", "hybrid"]
NodeStatus = Literal["pending", "available", "busy", "paused", "offline"]
PairingStatus = Literal["pending", "approved", "rejected", "expired", "claimed"]
SemVer = Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$", min_length=5, max_length=32)]
NonEmptyString = Annotated[str, Field(min_length=1, max_length=128)]


class ProtocolModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class NodeIdentity(ProtocolModel):
    node_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    display_name: str = Field(min_length=1, max_length=128)
    role: NodeRole = "worker"
    agent_version: str = Field(min_length=1, max_length=64)
    protocol_version: SemVer = PROTOCOL_VERSION


class CapabilityProfile(ProtocolModel):
    os_name: str = Field(min_length=1, max_length=128)
    os_version: str = Field(min_length=1, max_length=128)
    cpu_architecture: str = Field(min_length=1, max_length=64)
    cpu_model: str | None = Field(default=None, max_length=256)
    logical_cores: int = Field(ge=1, le=1024)
    physical_cores: int | None = Field(default=None, ge=1, le=1024)
    cpu_utilization_percent: float | None = Field(default=None, ge=0, le=100)
    total_memory_bytes: int = Field(gt=0)
    available_memory_bytes: int = Field(ge=0)
    storage_free_bytes: int | None = Field(default=None, ge=0)
    gpu_vendor: str | None = Field(default=None, max_length=128)
    gpu_model: str | None = Field(default=None, max_length=256)
    runtimes: list[NonEmptyString] = Field(default_factory=list, max_length=64)
    battery_percent: float | None = Field(default=None, ge=0, le=100)
    charging: bool | None = None
    thermal_state: str | None = Field(default=None, max_length=64)
    transports: list[NonEmptyString] = Field(default_factory=list, max_length=16)

    @field_validator("available_memory_bytes")
    @classmethod
    def available_memory_not_above_total(cls, value: int, info: Any) -> int:
        total = info.data.get("total_memory_bytes")
        if total is not None and value > total:
            raise ValueError("available_memory_bytes cannot exceed total_memory_bytes")
        return value


class PairRequestCreate(ProtocolModel):
    node: NodeIdentity
    capability_profile: CapabilityProfile | None = None


class PairStatusRequest(ProtocolModel):
    request_id: str = Field(min_length=1, max_length=128)
    node_id: str = Field(min_length=1, max_length=128)
    claim_token: str = Field(min_length=20, max_length=256)


class PairStatusResponse(ProtocolModel):
    request_id: str
    node_id: str
    status: PairingStatus
    expires_at: datetime


class PendingPairingSummary(ProtocolModel):
    request_id: str
    node_id: str
    display_name: str
    role: NodeRole
    agent_version: str
    protocol_version: SemVer
    status: PairingStatus
    created_at: datetime
    expires_at: datetime
    capability_profile: CapabilityProfile | None = None


class PairingListResponse(ProtocolModel):
    requests: list[PendingPairingSummary]


class PairRequestResponse(ProtocolModel):
    request_id: str
    node_id: str
    status: PairingStatus
    expires_at: datetime
    claim_token: str


class PairConfirmRequest(ProtocolModel):
    request_id: str = Field(min_length=1, max_length=128)
    node_id: str = Field(min_length=1, max_length=128)
    approve: bool


class PairClaimRequest(ProtocolModel):
    request_id: str = Field(min_length=1, max_length=128)
    node_id: str = Field(min_length=1, max_length=128)
    claim_token: str = Field(min_length=20, max_length=256)


class SessionInfo(ProtocolModel):
    session_id: str
    expires_at: datetime


class SessionStatusResponse(ProtocolModel):
    session_id: str
    node_id: str
    expires_at: datetime
    status: Literal["authenticated"] = "authenticated"
    protocol_version: SemVer = PROTOCOL_VERSION


class SessionRenewResponse(ProtocolModel):
    node_id: str
    status: Literal["renewed"] = "renewed"
    session: SessionInfo
    access_token: str


class PairConfirmResponse(ProtocolModel):
    request_id: str
    node_id: str
    status: Literal["approved", "rejected"]
    session: SessionInfo | None = None


class PairClaimResponse(ProtocolModel):
    request_id: str
    node_id: str
    status: Literal["claimed"] = "claimed"
    session: SessionInfo
    access_token: str


class NodeSummary(ProtocolModel):
    node_id: str
    display_name: str
    role: NodeRole
    agent_version: str
    protocol_version: SemVer
    status: NodeStatus
    created_at: datetime
    last_seen_at: datetime | None = None
    profile_updated_at: datetime | None = None
    connected: bool = False
    session_active: bool = False


class NodeProfileResponse(ProtocolModel):
    node: NodeSummary
    profile: CapabilityProfile


class HeartbeatRequest(ProtocolModel):
    status: Literal["available", "busy", "paused", "offline"] = "available"
    sent_at: datetime

    @field_validator("sent_at")
    @classmethod
    def sent_at_must_be_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("sent_at must include a timezone")
        return value


class MessageEnvelope(ProtocolModel):
    message_id: str = Field(min_length=1, max_length=128)
    protocol_version: SemVer
    timestamp_utc: datetime

    @field_validator("timestamp_utc")
    @classmethod
    def timestamp_must_be_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp_utc must include a timezone")
        return value


class HeartbeatMessage(MessageEnvelope):
    type: Literal["heartbeat"] = "heartbeat"
    payload: HeartbeatRequest


class ConnectionReadyMessage(MessageEnvelope):
    type: Literal["connection.ready"] = "connection.ready"
    payload: dict[str, str]


class HeartbeatAckMessage(MessageEnvelope):
    type: Literal["heartbeat.ack"] = "heartbeat.ack"
    payload: dict[str, str] = Field(default_factory=dict)


class WebSocketErrorMessage(MessageEnvelope):
    type: Literal["error"] = "error"
    payload: dict[str, str]


class SessionRevocationResponse(ProtocolModel):
    node_id: str
    revoked_sessions: int


class UnpairResponse(ProtocolModel):
    node_id: str
    status: Literal["unpaired"] = "unpaired"


class NodeListResponse(ProtocolModel):
    nodes: list[NodeSummary]


class HandshakeResponse(ProtocolModel):
    protocol_version: SemVer = PROTOCOL_VERSION
    coordinator_id: str
    role: Literal["coordinator"] = "coordinator"
    authentication_required: bool = True
    supported_endpoints: list[str]


class HealthResponse(ProtocolModel):
    status: Literal["ok"] = "ok"
    protocol_version: SemVer = PROTOCOL_VERSION


class ErrorResponse(ProtocolModel):
    error: "APIError"


class APIError(ProtocolModel):
    code: str
    message: str
    request_id: str | None = None
