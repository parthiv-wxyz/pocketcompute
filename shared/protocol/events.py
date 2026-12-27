"""Transport-neutral real-time state event models for PocketCompute v1."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, field_validator

from .models import (
    NodeSummary,
    PendingPairingSummary,
    PROTOCOL_VERSION,
    ProtocolModel,
    SemVer,
)

EVENT_SCHEMA_VERSION = "1.0.0"

StateEventType = Literal[
    "coordinator.started",
    "coordinator.stopped",
    "worker.transport.connected",
    "worker.transport.disconnected",
    "worker.pairing.requested",
    "worker.pairing.approved",
    "worker.pairing.rejected",
    "worker.authenticated",
    "worker.session.renewed",
    "worker.session.revoked",
    "worker.websocket.connected",
    "worker.websocket.disconnected",
    "worker.heartbeat.updated",
    "worker.removed",
    "worker.capabilities.updated",
    "task.created",
    "task.updated",
    "task.completed",
    "task.failed",
    "task.cancelled",
    "task.expired",
    "work.available",
    "work.assigned",
    "work.cancelled",
    "work.completed",
    "work.failed",
]

WORKER_SCOPED_PUSH_EVENTS: frozenset[str] = frozenset(
    {
        "worker.capabilities.updated",
        "worker.session.renewed",
        "worker.session.revoked",
        "worker.removed",
        "work.available",
        "work.assigned",
        "work.cancelled",
    }
)


class StateEventEnvelope(ProtocolModel):
    """Sanitized real-time state transition event envelope."""

    event_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=128)
    event_type: StateEventType
    schema_version: SemVer = EVENT_SCHEMA_VERSION
    instance_id: str = Field(min_length=1, max_length=128)
    node_id: str | None = Field(default=None, min_length=1, max_length=128)
    sequence: int = Field(ge=1)
    occurred_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("occurred_at")
    @classmethod
    def occurred_at_must_be_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("occurred_at must include a timezone")
        return value


class WorkerStateEventMessage(ProtocolModel):
    """Typed WebSocket push message delivered to an authenticated owning worker."""

    message_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=128)
    protocol_version: SemVer = PROTOCOL_VERSION
    timestamp_utc: datetime
    type: Literal["state.event"] = "state.event"
    payload: dict[str, Any]

    @field_validator("timestamp_utc")
    @classmethod
    def timestamp_must_be_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp_utc must include a timezone")
        return value


class TransportSnapshot(ProtocolModel):
    """Safe summary of Windows USB/ADB transport state."""

    state: str = "disconnected"
    serial: str | None = None
    device_state: str | None = None
    forwarded: bool = False
    forwarded_serial: str | None = None
    selected_serial: str | None = None
    last_error: str | None = None


class AdminSnapshotResponse(ProtocolModel):
    """Authoritative REST snapshot paired with event stream instance/sequence."""

    instance_id: str
    sequence: int = Field(ge=0)
    coordinator_id: str
    protocol_version: SemVer = PROTOCOL_VERSION
    event_schema_version: SemVer = EVENT_SCHEMA_VERSION
    transport: TransportSnapshot
    requests: list[PendingPairingSummary]
    nodes: list[NodeSummary]


class RecentEventsResponse(ProtocolModel):
    """Bounded recent sanitized events for diagnostics/recovery."""

    instance_id: str
    sequence: int = Field(ge=0)
    events: list[StateEventEnvelope]
