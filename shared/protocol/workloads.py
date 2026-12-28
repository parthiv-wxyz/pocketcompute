"""Transport-neutral Stage 4 workload, work-unit, attempt, and result models."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, StrictInt, field_validator, model_validator

from .models import PROTOCOL_VERSION, ProtocolModel, SafeIdentifier, SemVer

WORKLOAD_PROTOCOL_VERSION = "1.0.0"
MANDELBROT_HANDLER_ID = "pocketcompute.mandelbrot.fixed_point"
MANDELBROT_HANDLER_VERSION = "1.0.0"
TEXT_WORDCOUNT_HANDLER_ID = "pocketcompute.text.wordcount"
TEXT_WORDCOUNT_HANDLER_VERSION = "1.0.0"
MAX_TEXT_DATASET_BYTES = 40 * 1024
MIN_TEXT_CHUNK_BYTES = 256
MAX_TEXT_CHUNK_BYTES = 8 * 1024
MAX_TEXT_CHUNKS_PER_TASK = 64
MAX_TEXT_CHUNK_UNIQUE_TOKENS = 2000
MAX_TEXT_TOKEN_LENGTH = 64
Q28_SCALE = 1 << 28  # 268,435,456
MAX_Q28_COORD = 2 * Q28_SCALE  # 536,870,912 (keeps xx + yy <= 2^59, signed int64 safe)
MAX_IMAGE_DIM = 1024
MAX_TILE_PIXELS = 4096
MAX_TILES_PER_TASK = 256
MAX_ITERATIONS = 1000
MAX_RESULT_B64_LEN = 32_768
MAX_TASK_TIMEOUT_SECONDS = 3600
MAX_LEASE_SECONDS = 300
MAX_ATTEMPTS_LIMIT = 10

TaskState = Literal[
    "CREATED",
    "QUEUED",
    "ASSIGNED",
    "RUNNING",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
    "EXPIRED",
]
WorkUnitState = TaskState
AttemptState = Literal["ASSIGNED", "RUNNING", "COMPLETED", "FAILED", "CANCELLED", "EXPIRED"]
TargetRole = Literal["any", "windows", "android"]
Sha256Ref = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
HandlerKey = Annotated[str, Field(min_length=3, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]*$")]

TERMINAL_TASK_STATES: frozenset[str] = frozenset({"COMPLETED", "FAILED", "CANCELLED", "EXPIRED"})
ACTIVE_TASK_STATES: frozenset[str] = frozenset({"CREATED", "QUEUED", "ASSIGNED", "RUNNING"})

ALLOWED_TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "CREATED": frozenset({"QUEUED", "CANCELLED", "EXPIRED"}),
    "QUEUED": frozenset({"ASSIGNED", "CANCELLED", "EXPIRED", "FAILED"}),
    "ASSIGNED": frozenset({"RUNNING", "QUEUED", "COMPLETED", "FAILED", "CANCELLED", "EXPIRED"}),
    "RUNNING": frozenset({"QUEUED", "COMPLETED", "FAILED", "CANCELLED", "EXPIRED"}),
    "COMPLETED": frozenset(),
    "FAILED": frozenset(),
    "CANCELLED": frozenset(),
    "EXPIRED": frozenset(),
}

ALLOWED_ATTEMPT_TRANSITIONS: dict[str, frozenset[str]] = {
    "ASSIGNED": frozenset({"RUNNING", "COMPLETED", "FAILED", "CANCELLED", "EXPIRED"}),
    "RUNNING": frozenset({"COMPLETED", "FAILED", "CANCELLED", "EXPIRED"}),
    "COMPLETED": frozenset(),
    "FAILED": frozenset(),
    "CANCELLED": frozenset(),
    "EXPIRED": frozenset(),
}


def canonical_json(data: Any) -> str:
    """Deterministic compact JSON encoding for hashing and cross-language equality."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_prefixed(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def canonical_sha256(data: Any) -> str:
    return sha256_prefixed(canonical_json(data).encode("utf-8"))


def _require_tz_aware(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must include a timezone")
    return value


class HandlerDescriptor(ProtocolModel):
    handler_id: HandlerKey
    handler_version: SemVer
    display_name: str = Field(min_length=1, max_length=128)
    supported_platforms: list[Literal["windows", "android"]] = Field(min_length=1, max_length=4)
    min_memory_bytes: int = Field(gt=0, le=1024 ** 4)
    cpu_only: bool = True
    max_tile_pixels: int = Field(ge=1, le=MAX_TILE_PIXELS)
    description: str = Field(min_length=1, max_length=512)


class HandlerRegistrationRequest(ProtocolModel):
    handlers: list[HandlerDescriptor] = Field(default_factory=list, max_length=32)


class HandlerRegistrationRef(ProtocolModel):
    handler_id: HandlerKey
    handler_version: SemVer


class WorkerHandlersUpdateRequest(ProtocolModel):
    protocol_version: SemVer = PROTOCOL_VERSION
    handlers: list[HandlerRegistrationRef] = Field(min_length=1, max_length=32)


class WorkerHandlersUpdateResponse(ProtocolModel):
    node_id: SafeIdentifier
    accepted_handlers: list[HandlerRegistrationRef]
    rejected_handlers: list[str] = Field(default_factory=list)


class MandelbrotParameters(ProtocolModel):
    width: StrictInt = Field(ge=1, le=MAX_IMAGE_DIM)
    height: StrictInt = Field(ge=1, le=MAX_IMAGE_DIM)
    center_x_q28: StrictInt = Field(ge=-MAX_Q28_COORD, le=MAX_Q28_COORD)
    center_y_q28: StrictInt = Field(ge=-MAX_Q28_COORD, le=MAX_Q28_COORD)
    pixel_step_q28: StrictInt = Field(gt=0, le=Q28_SCALE)
    max_iterations: StrictInt = Field(ge=1, le=MAX_ITERATIONS)
    tile_width: StrictInt = Field(ge=1, le=64)
    tile_height: StrictInt = Field(ge=1, le=64)

    @model_validator(mode="after")
    def validate_bounds(self) -> "MandelbrotParameters":
        if self.tile_width * self.tile_height > MAX_TILE_PIXELS:
            raise ValueError(f"tile_width * tile_height must not exceed {MAX_TILE_PIXELS}")
        max_px = self.width - 1
        max_py = self.height - 1
        half_w = self.width // 2
        half_h = self.height // 2
        min_re = self.center_x_q28 + (0 - half_w) * self.pixel_step_q28
        max_re = self.center_x_q28 + (max_px - half_w) * self.pixel_step_q28
        min_im = self.center_y_q28 + (0 - half_h) * self.pixel_step_q28
        max_im = self.center_y_q28 + (max_py - half_h) * self.pixel_step_q28
        if abs(min_re) > 4 * Q28_SCALE or abs(max_re) > 4 * Q28_SCALE:
            raise ValueError("Horizontal complex plane coordinates exceed Q28 safe range [-4, 4]")
        if abs(min_im) > 4 * Q28_SCALE or abs(max_im) > 4 * Q28_SCALE:
            raise ValueError("Vertical complex plane coordinates exceed Q28 safe range [-4, 4]")
        tiles_x = (self.width + self.tile_width - 1) // self.tile_width
        tiles_y = (self.height + self.tile_height - 1) // self.tile_height
        if tiles_x * tiles_y > MAX_TILES_PER_TASK:
            raise ValueError(f"Task would produce {tiles_x * tiles_y} tiles (max {MAX_TILES_PER_TASK})")
        return self


class MandelbrotTileInput(ProtocolModel):
    tile_index: StrictInt = Field(ge=0, le=MAX_TILES_PER_TASK - 1)
    offset_x: StrictInt = Field(ge=0, lt=MAX_IMAGE_DIM)
    offset_y: StrictInt = Field(ge=0, lt=MAX_IMAGE_DIM)
    tile_width: StrictInt = Field(ge=1, le=64)
    tile_height: StrictInt = Field(ge=1, le=64)
    image_width: StrictInt = Field(ge=1, le=MAX_IMAGE_DIM)
    image_height: StrictInt = Field(ge=1, le=MAX_IMAGE_DIM)
    center_x_q28: StrictInt = Field(ge=-MAX_Q28_COORD, le=MAX_Q28_COORD)
    center_y_q28: StrictInt = Field(ge=-MAX_Q28_COORD, le=MAX_Q28_COORD)
    pixel_step_q28: StrictInt = Field(gt=0, le=Q28_SCALE)
    max_iterations: StrictInt = Field(ge=1, le=MAX_ITERATIONS)

    @model_validator(mode="after")
    def validate_tile(self) -> "MandelbrotTileInput":
        if self.tile_width * self.tile_height > MAX_TILE_PIXELS:
            raise ValueError(f"tile pixel count exceeds {MAX_TILE_PIXELS}")
        if self.offset_x + self.tile_width > self.image_width:
            raise ValueError("tile exceeds image_width")
        if self.offset_y + self.tile_height > self.image_height:
            raise ValueError("tile exceeds image_height")
        half_w = self.image_width // 2
        half_h = self.image_height // 2
        for px in (self.offset_x, self.offset_x + self.tile_width - 1):
            c_re = self.center_x_q28 + (px - half_w) * self.pixel_step_q28
            if abs(c_re) > 4 * Q28_SCALE:
                raise ValueError("tile c_re exceeds Q28 safe range [-4, 4]")
        for py in (self.offset_y, self.offset_y + self.tile_height - 1):
            c_im = self.center_y_q28 + (py - half_h) * self.pixel_step_q28
            if abs(c_im) > 4 * Q28_SCALE:
                raise ValueError("tile c_im exceeds Q28 safe range [-4, 4]")
        return self


class MandelbrotTileOutput(ProtocolModel):
    tile_index: StrictInt = Field(ge=0, le=MAX_TILES_PER_TASK - 1)
    offset_x: StrictInt = Field(ge=0, lt=MAX_IMAGE_DIM)
    offset_y: StrictInt = Field(ge=0, lt=MAX_IMAGE_DIM)
    tile_width: StrictInt = Field(ge=1, le=64)
    tile_height: StrictInt = Field(ge=1, le=64)
    max_iterations: StrictInt = Field(ge=1, le=MAX_ITERATIONS)
    encoding: Literal["u16be_b64"] = "u16be_b64"
    pixel_count: StrictInt = Field(ge=1, le=MAX_TILE_PIXELS)
    iterations_u16be_b64: str = Field(min_length=4, max_length=MAX_RESULT_B64_LEN)
    output_sha256: Sha256Ref


class TextWordCountParameters(ProtocolModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    dataset_name: str = Field(min_length=1, max_length=128)
    dataset_sha256: Sha256Ref
    text: str = Field(min_length=1, max_length=MAX_TEXT_DATASET_BYTES)
    chunk_max_bytes: StrictInt = Field(default=4096, ge=MIN_TEXT_CHUNK_BYTES, le=MAX_TEXT_CHUNK_BYTES)

    @model_validator(mode="after")
    def validate_text_bounds(self) -> "TextWordCountParameters":
        raw_bytes = self.text.encode("utf-8")
        if len(raw_bytes) > MAX_TEXT_DATASET_BYTES:
            raise ValueError(f"UTF-8 dataset size {len(raw_bytes)} exceeds limit of {MAX_TEXT_DATASET_BYTES} bytes")
        if sha256_prefixed(raw_bytes) != self.dataset_sha256:
            raise ValueError("dataset_sha256 does not match UTF-8 bytes of text")
        return self


class TextChunkInput(ProtocolModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    chunk_index: StrictInt = Field(ge=0, le=MAX_TEXT_CHUNKS_PER_TASK - 1)
    line_start: StrictInt = Field(ge=0)
    line_end: StrictInt = Field(ge=1)
    byte_offset: StrictInt = Field(ge=0, lt=MAX_TEXT_DATASET_BYTES)
    byte_length: StrictInt = Field(ge=1, le=MAX_TEXT_DATASET_BYTES)
    text: str = Field(min_length=1, max_length=MAX_TEXT_DATASET_BYTES)
    chunk_sha256: Sha256Ref

    @model_validator(mode="after")
    def validate_chunk_integrity(self) -> "TextChunkInput":
        if self.line_end <= self.line_start:
            raise ValueError("line_end must be greater than line_start")
        raw = self.text.encode("utf-8")
        if len(raw) != self.byte_length:
            raise ValueError("byte_length does not match UTF-8 length of chunk text")
        if sha256_prefixed(raw) != self.chunk_sha256:
            raise ValueError("chunk_sha256 does not match UTF-8 bytes of chunk text")
        return self


class TextChunkOutput(ProtocolModel):
    chunk_index: StrictInt = Field(ge=0, le=MAX_TEXT_CHUNKS_PER_TASK - 1)
    byte_count: StrictInt = Field(ge=1, le=MAX_TEXT_DATASET_BYTES)
    line_count: StrictInt = Field(ge=1)
    token_count: StrictInt = Field(ge=0)
    unique_token_count: StrictInt = Field(ge=0, le=MAX_TEXT_CHUNK_UNIQUE_TOKENS)
    token_sum_lengths: StrictInt = Field(ge=0)
    counts: dict[str, StrictInt]
    output_sha256: Sha256Ref

    @model_validator(mode="after")
    def validate_counts(self) -> "TextChunkOutput":
        if len(self.counts) != self.unique_token_count:
            raise ValueError("unique_token_count does not match counts dictionary length")
        if len(self.counts) > MAX_TEXT_CHUNK_UNIQUE_TOKENS:
            raise ValueError(f"unique token count exceeds {MAX_TEXT_CHUNK_UNIQUE_TOKENS}")
        total = 0
        sum_len = 0
        for token, count in self.counts.items():
            if not token or len(token) > MAX_TEXT_TOKEN_LENGTH or not token.isascii() or not token.isalnum() or token != token.lower():
                raise ValueError("counts keys must be lowercase ASCII alphanumeric tokens")
            if count < 1:
                raise ValueError("token counts must be positive integers")
            total += count
            sum_len += len(token) * count
        if total != self.token_count:
            raise ValueError("token_count does not match sum of counts")
        if sum_len != self.token_sum_lengths:
            raise ValueError("token_sum_lengths does not match counts")
        return self


class TextWordCountResultSummary(ProtocolModel):
    task_id: SafeIdentifier
    handler_id: HandlerKey
    handler_version: SemVer
    dataset_name: str = Field(min_length=1, max_length=128)
    dataset_sha256: Sha256Ref
    reconstructed_sha256: Sha256Ref
    chunk_count: StrictInt = Field(ge=1)
    byte_count: StrictInt = Field(ge=1)
    line_count: StrictInt = Field(ge=1)
    token_count: StrictInt = Field(ge=0)
    unique_token_count: StrictInt = Field(ge=0)
    token_sum_lengths: StrictInt = Field(ge=0)
    top_tokens: list[list[Any]]
    result_sha256: Sha256Ref
    chunk_hashes: list[Sha256Ref]
    executed_by_nodes: dict[str, int]


class ExecutionConstraints(ProtocolModel):
    timeout_seconds: StrictInt = Field(default=60, ge=1, le=MAX_TASK_TIMEOUT_SECONDS)
    lease_seconds: StrictInt = Field(default=60, ge=5, le=MAX_LEASE_SECONDS)
    max_attempts: StrictInt = Field(default=3, ge=1, le=MAX_ATTEMPTS_LIMIT)


class TaskErrorInfo(ProtocolModel):
    code: SafeIdentifier
    message: str = Field(min_length=1, max_length=512)


class CreateTaskRequest(ProtocolModel):
    protocol_version: SemVer = PROTOCOL_VERSION
    handler_id: HandlerKey
    handler_version: SemVer
    parameters: dict[str, Any]
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")
    constraints: ExecutionConstraints = Field(default_factory=ExecutionConstraints)
    unit_target_roles: list[TargetRole] | None = Field(default=None, max_length=MAX_TILES_PER_TASK)


class WorkUnitSummary(ProtocolModel):
    work_unit_id: SafeIdentifier
    task_id: SafeIdentifier
    unit_index: int = Field(ge=0)
    status: WorkUnitState
    target_role: TargetRole = "any"
    input_sha256: Sha256Ref
    attempt_count: int = Field(ge=0)
    max_attempts: int = Field(ge=1)
    current_attempt_id: SafeIdentifier | None = None
    assigned_node_id: SafeIdentifier | None = None
    lease_expires_at: datetime | None = None
    progress_percent: int = Field(default=0, ge=0, le=100)
    result_sha256: Sha256Ref | None = None
    error: TaskErrorInfo | None = None
    updated_at: datetime
    completed_at: datetime | None = None


class TaskResultSummary(ProtocolModel):
    task_id: SafeIdentifier
    handler_id: HandlerKey
    handler_version: SemVer
    width: int = Field(ge=1, le=MAX_IMAGE_DIM)
    height: int = Field(ge=1, le=MAX_IMAGE_DIM)
    pixel_count: int = Field(ge=1)
    tile_count: int = Field(ge=1)
    encoding: Literal["u16be"] = "u16be"
    result_sha256: Sha256Ref
    tile_hashes: list[Sha256Ref]
    executed_by_nodes: dict[str, int]
    min_iterations: int = Field(ge=0)
    max_iterations_observed: int = Field(ge=0)
    checksum_sum_u64: int = Field(ge=0)


class TaskSummary(ProtocolModel):
    task_id: SafeIdentifier
    protocol_version: SemVer = PROTOCOL_VERSION
    handler_id: HandlerKey
    handler_version: SemVer
    status: TaskState
    total_units: int = Field(ge=1)
    completed_units: int = Field(ge=0)
    failed_units: int = Field(ge=0)
    deadline_at: datetime
    lease_seconds: int = Field(ge=5, le=MAX_LEASE_SECONDS)
    max_attempts: int = Field(ge=1, le=MAX_ATTEMPTS_LIMIT)
    result_sha256: Sha256Ref | None = None
    error: TaskErrorInfo | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None


class TaskDetailResponse(ProtocolModel):
    task: TaskSummary
    units: list[WorkUnitSummary]
    aggregated_result: TaskResultSummary | TextWordCountResultSummary | None = None


class TaskListResponse(ProtocolModel):
    tasks: list[TaskSummary]


class WorkClaimRequest(ProtocolModel):
    protocol_version: SemVer = PROTOCOL_VERSION
    supported_handlers: list[HandlerRegistrationRef] = Field(min_length=1, max_length=32)
    worker_role_tag: Literal["windows", "android"] = "android"


class WorkAssignment(ProtocolModel):
    protocol_version: SemVer = PROTOCOL_VERSION
    task_id: SafeIdentifier
    work_unit_id: SafeIdentifier
    attempt_id: SafeIdentifier
    attempt_number: int = Field(ge=1)
    handler_id: HandlerKey
    handler_version: SemVer
    input_sha256: Sha256Ref
    payload: dict[str, Any]
    lease_expires_at: datetime
    deadline_at: datetime
    timeout_seconds: int = Field(ge=1, le=MAX_TASK_TIMEOUT_SECONDS)

    @field_validator("lease_expires_at", "deadline_at")
    @classmethod
    def dates_must_be_tz_aware(cls, value: datetime, info: Any) -> datetime:
        return _require_tz_aware(value, str(info.field_name))


class WorkClaimResponse(ProtocolModel):
    assignment: WorkAssignment | None = None


class WorkProgressRequest(ProtocolModel):
    protocol_version: SemVer = PROTOCOL_VERSION
    task_id: SafeIdentifier
    work_unit_id: SafeIdentifier
    attempt_id: SafeIdentifier
    progress_percent: StrictInt = Field(ge=0, le=100)


class WorkProgressResponse(ProtocolModel):
    accepted: bool
    status: AttemptState
    cancelled: bool = False
    lease_expires_at: datetime | None = None


class WorkResultRequest(ProtocolModel):
    protocol_version: SemVer = PROTOCOL_VERSION
    task_id: SafeIdentifier
    work_unit_id: SafeIdentifier
    attempt_id: SafeIdentifier
    handler_id: HandlerKey
    handler_version: SemVer
    status: Literal["completed", "failed"]
    output: dict[str, Any] | None = None
    output_sha256: Sha256Ref | None = None
    error: TaskErrorInfo | None = None
    duration_ms: StrictInt = Field(ge=0, le=MAX_TASK_TIMEOUT_SECONDS * 1000)


class WorkResultResponse(ProtocolModel):
    accepted: bool
    task_status: TaskState
    unit_status: WorkUnitState
    attempt_status: AttemptState
    result_sha256: Sha256Ref | None = None
    message: str = Field(min_length=1, max_length=256)
