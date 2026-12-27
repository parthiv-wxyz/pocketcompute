"""Registered, allow-listed CPU workload handlers (Stage 4)."""

from __future__ import annotations

import base64
import binascii
import struct
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from shared.protocol.workloads import (
    MANDELBROT_HANDLER_ID,
    MANDELBROT_HANDLER_VERSION,
    MAX_TILE_PIXELS,
    Q28_SCALE,
    HandlerDescriptor,
    HandlerRegistrationRef,
    MandelbrotParameters,
    MandelbrotTileInput,
    MandelbrotTileOutput,
    TaskResultSummary,
    canonical_sha256,
    sha256_prefixed,
)

ESCAPE_RADIUS_SQ_Q56 = 4 * Q28_SCALE * Q28_SCALE  # 1 << 58


class WorkloadCancelledError(RuntimeError):
    """Raised when an active work-unit execution is cancelled."""


class HandlerValidationError(ValueError):
    """Raised when task parameters, tile payloads, or results fail strict validation."""


class UnknownHandlerError(LookupError):
    """Raised when a caller requests an unregistered handler ID or version."""


def mandelbrot_escape_q28(c_re: int, c_im: int, max_iterations: int) -> int:
    """Deterministic Q28 fixed-point Mandelbrot escape count (identical in Python & Kotlin).

    Invariant: before each iteration, |x|, |y| <= 2 * 2^28 = 2^29, so x*x and y*y are <= 2^58,
    and xx + yy <= 2^59, strictly inside signed 64-bit integer range (max 2^63 - 1).
    Both Python ``>>`` and Kotlin ``shr`` perform two's-complement arithmetic shift (floor).
    """
    x = 0
    y = 0
    for iteration in range(max_iterations):
        xx = x * x
        yy = y * y
        if xx + yy > ESCAPE_RADIUS_SQ_Q56:
            return iteration
        xy = x * y
        x_next = ((xx - yy) >> 28) + c_re
        y_next = (xy >> 27) + c_im
        x = x_next
        y = y_next
    return max_iterations


def compute_mandelbrot_tile(
    tile: MandelbrotTileInput,
    *,
    is_cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> MandelbrotTileOutput:
    """Execute one validated fixed-point Mandelbrot tile into big-endian uint16 bytes."""
    pixel_count = tile.tile_width * tile.tile_height
    values = bytearray(pixel_count * 2)
    half_w = tile.image_width // 2
    half_h = tile.image_height // 2
    write_pos = 0
    last_reported = -1

    for ly in range(tile.tile_height):
        if is_cancelled is not None and is_cancelled():
            raise WorkloadCancelledError("Mandelbrot tile cancelled")
        py = tile.offset_y + ly
        c_im = tile.center_y_q28 + (py - half_h) * tile.pixel_step_q28
        for lx in range(tile.tile_width):
            px = tile.offset_x + lx
            c_re = tile.center_x_q28 + (px - half_w) * tile.pixel_step_q28
            iters = mandelbrot_escape_q28(c_re, c_im, tile.max_iterations)
            struct.pack_into(">H", values, write_pos, iters)
            write_pos += 2
        if on_progress is not None:
            pct = ((ly + 1) * 100) // tile.tile_height
            if pct != last_reported:
                last_reported = pct
                on_progress(pct)

    raw_bytes = bytes(values)
    digest = sha256_prefixed(raw_bytes)
    encoded = base64.b64encode(raw_bytes).decode("ascii")
    return MandelbrotTileOutput(
        tile_index=tile.tile_index,
        offset_x=tile.offset_x,
        offset_y=tile.offset_y,
        tile_width=tile.tile_width,
        tile_height=tile.tile_height,
        max_iterations=tile.max_iterations,
        encoding="u16be_b64",
        pixel_count=pixel_count,
        iterations_u16be_b64=encoded,
        output_sha256=digest,
    )


def decode_tile_bytes(output: MandelbrotTileOutput) -> bytes:
    """Strictly decode and integrity-verify a MandelbrotTileOutput payload."""
    try:
        raw = base64.b64decode(output.iterations_u16be_b64.encode("ascii"), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HandlerValidationError("Invalid base64 encoding in iterations_u16be_b64") from exc
    expected_len = output.tile_width * output.tile_height * 2
    if output.pixel_count != output.tile_width * output.tile_height:
        raise HandlerValidationError("pixel_count does not match tile dimensions")
    if len(raw) != expected_len:
        raise HandlerValidationError(f"Decoded byte length {len(raw)} does not match expected {expected_len}")
    actual_sha = sha256_prefixed(raw)
    if actual_sha != output.output_sha256:
        raise HandlerValidationError("output_sha256 mismatch against decoded tile bytes")
    for offset in range(0, len(raw), 2):
        val = struct.unpack_from(">H", raw, offset)[0]
        if val > output.max_iterations:
            raise HandlerValidationError(f"Pixel iteration {val} exceeds max_iterations {output.max_iterations}")
    return raw


@dataclass(frozen=True)
class PartitionedUnit:
    unit_index: int
    payload: dict[str, Any]
    input_sha256: str


class WorkloadHandler(ABC):
    """Contract for allow-listed, versioned CPU task handlers."""

    @property
    @abstractmethod
    def descriptor(self) -> HandlerDescriptor: ...

    @abstractmethod
    def validate_parameters(self, parameters: dict[str, Any]) -> Any: ...

    @abstractmethod
    def partition(self, parameters: dict[str, Any]) -> list[PartitionedUnit]: ...

    @abstractmethod
    def validate_unit_payload(self, payload: dict[str, Any]) -> Any: ...

    @abstractmethod
    def execute_unit(
        self,
        payload: dict[str, Any],
        *,
        is_cancelled: Callable[[], bool] | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> tuple[dict[str, Any], str]: ...

    @abstractmethod
    def validate_result(
        self,
        unit_payload: dict[str, Any],
        output: dict[str, Any],
        claimed_sha256: str | None,
    ) -> tuple[dict[str, Any], str]: ...

    @abstractmethod
    def aggregate(
        self,
        task_id: str,
        parameters: dict[str, Any],
        verified_results: list[tuple[int, dict[str, Any], str | None]],
    ) -> tuple[TaskResultSummary, bytes]: ...


class MandelbrotFixedPointHandler(WorkloadHandler):
    """Built-in deterministic Q28 fixed-point Mandelbrot tile handler."""

    _DESCRIPTOR = HandlerDescriptor(
        handler_id=MANDELBROT_HANDLER_ID,
        handler_version=MANDELBROT_HANDLER_VERSION,
        display_name="Fixed-Point Mandelbrot (Q28)",
        supported_platforms=["windows", "android"],
        min_memory_bytes=16 * 1024 * 1024,
        cpu_only=True,
        max_tile_pixels=MAX_TILE_PIXELS,
        description="Deterministic Q28 signed 64-bit integer Mandelbrot escape-count tile computation.",
    )

    @property
    def descriptor(self) -> HandlerDescriptor:
        return self._DESCRIPTOR

    def validate_parameters(self, parameters: dict[str, Any]) -> MandelbrotParameters:
        try:
            return MandelbrotParameters.model_validate(parameters)
        except ValidationError as exc:
            raise HandlerValidationError(f"Invalid Mandelbrot parameters: {exc.errors()[0]['msg']}") from exc

    def partition(self, parameters: dict[str, Any]) -> list[PartitionedUnit]:
        params = self.validate_parameters(parameters)
        units: list[PartitionedUnit] = []
        tile_index = 0
        for offset_y in range(0, params.height, params.tile_height):
            t_h = min(params.tile_height, params.height - offset_y)
            for offset_x in range(0, params.width, params.tile_width):
                t_w = min(params.tile_width, params.width - offset_x)
                tile = MandelbrotTileInput(
                    tile_index=tile_index,
                    offset_x=offset_x,
                    offset_y=offset_y,
                    tile_width=t_w,
                    tile_height=t_h,
                    image_width=params.width,
                    image_height=params.height,
                    center_x_q28=params.center_x_q28,
                    center_y_q28=params.center_y_q28,
                    pixel_step_q28=params.pixel_step_q28,
                    max_iterations=params.max_iterations,
                )
                payload = tile.model_dump(mode="json")
                units.append(
                    PartitionedUnit(
                        unit_index=tile_index,
                        payload=payload,
                        input_sha256=canonical_sha256(payload),
                    )
                )
                tile_index += 1
        return units

    def validate_unit_payload(self, payload: dict[str, Any]) -> MandelbrotTileInput:
        try:
            return MandelbrotTileInput.model_validate(payload)
        except ValidationError as exc:
            raise HandlerValidationError(f"Invalid Mandelbrot tile payload: {exc.errors()[0]['msg']}") from exc

    def execute_unit(
        self,
        payload: dict[str, Any],
        *,
        is_cancelled: Callable[[], bool] | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> tuple[dict[str, Any], str]:
        tile = self.validate_unit_payload(payload)
        output = compute_mandelbrot_tile(tile, is_cancelled=is_cancelled, on_progress=on_progress)
        return output.model_dump(mode="json"), output.output_sha256

    def validate_result(
        self,
        unit_payload: dict[str, Any],
        output: dict[str, Any],
        claimed_sha256: str | None,
    ) -> tuple[dict[str, Any], str]:
        tile = self.validate_unit_payload(unit_payload)
        try:
            parsed = MandelbrotTileOutput.model_validate(output)
        except ValidationError as exc:
            raise HandlerValidationError(f"Invalid Mandelbrot tile output: {exc.errors()[0]['msg']}") from exc
        if (
            parsed.tile_index != tile.tile_index
            or parsed.offset_x != tile.offset_x
            or parsed.offset_y != tile.offset_y
            or parsed.tile_width != tile.tile_width
            or parsed.tile_height != tile.tile_height
            or parsed.max_iterations != tile.max_iterations
        ):
            raise HandlerValidationError("Tile output metadata does not match assigned work unit")
        decode_tile_bytes(parsed)
        if claimed_sha256 is not None and claimed_sha256 != parsed.output_sha256:
            raise HandlerValidationError("claimed output_sha256 does not match verified tile hash")
        return parsed.model_dump(mode="json"), parsed.output_sha256

    def aggregate(
        self,
        task_id: str,
        parameters: dict[str, Any],
        verified_results: list[tuple[int, dict[str, Any], str | None]],
    ) -> tuple[TaskResultSummary, bytes]:
        params = self.validate_parameters(parameters)
        expected_units = self.partition(parameters)
        expected_count = len(expected_units)
        if len(verified_results) != expected_count:
            raise HandlerValidationError(
                f"Cannot aggregate incomplete task: got {len(verified_results)} of {expected_count} tiles"
            )
        by_index: dict[int, tuple[MandelbrotTileOutput, bytes, str | None]] = {}
        for unit_index, raw_output, node_id in verified_results:
            if unit_index in by_index:
                raise HandlerValidationError(f"Duplicate unit_index {unit_index} during aggregation")
            parsed = MandelbrotTileOutput.model_validate(raw_output)
            raw_bytes = decode_tile_bytes(parsed)
            by_index[unit_index] = (parsed, raw_bytes, node_id)

        full_buf = bytearray(params.width * params.height * 2)
        tile_hashes: list[str] = []
        executed_by_nodes: dict[str, int] = {}
        min_iter = params.max_iterations
        max_iter_obs = 0
        checksum_sum = 0

        for unit in expected_units:
            if unit.unit_index not in by_index:
                raise HandlerValidationError(f"Missing tile index {unit.unit_index} during aggregation")
            tile_out, tile_bytes, node_id = by_index[unit.unit_index]
            tile_hashes.append(tile_out.output_sha256)
            node_key = node_id or "unknown"
            executed_by_nodes[node_key] = executed_by_nodes.get(node_key, 0) + 1
            src_pos = 0
            for ly in range(tile_out.tile_height):
                dst_row = (tile_out.offset_y + ly) * params.width + tile_out.offset_x
                row_bytes = tile_out.tile_width * 2
                full_buf[dst_row * 2 : dst_row * 2 + row_bytes] = tile_bytes[src_pos : src_pos + row_bytes]
                for lx in range(tile_out.tile_width):
                    val = struct.unpack_from(">H", tile_bytes, src_pos + lx * 2)[0]
                    if val < min_iter:
                        min_iter = val
                    if val > max_iter_obs:
                        max_iter_obs = val
                    checksum_sum = (checksum_sum + val) & 0xFFFFFFFFFFFFFFFF
                src_pos += row_bytes

        final_bytes = bytes(full_buf)
        result_sha = sha256_prefixed(final_bytes)
        summary = TaskResultSummary(
            task_id=task_id,
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            width=params.width,
            height=params.height,
            pixel_count=params.width * params.height,
            tile_count=expected_count,
            encoding="u16be",
            result_sha256=result_sha,
            tile_hashes=tile_hashes,
            executed_by_nodes=dict(sorted(executed_by_nodes.items())),
            min_iterations=min_iter,
            max_iterations_observed=max_iter_obs,
            checksum_sum_u64=checksum_sum,
        )
        return summary, final_bytes


class HandlerRegistry:
    """Explicit allow-list registry mapping (handler_id, handler_version) -> WorkloadHandler."""

    def __init__(self) -> None:
        self._handlers: dict[tuple[str, str], WorkloadHandler] = {}

    def register(self, handler: WorkloadHandler) -> None:
        desc = handler.descriptor
        key = (desc.handler_id, desc.handler_version)
        if key in self._handlers:
            raise ValueError(f"Handler already registered: {key[0]}@{key[1]}")
        self._handlers[key] = handler

    def get(self, handler_id: str, handler_version: str) -> WorkloadHandler:
        key = (handler_id, handler_version)
        handler = self._handlers.get(key)
        if handler is None:
            raise UnknownHandlerError(f"Unsupported handler {handler_id}@{handler_version}")
        return handler

    def supports(self, handler_id: str, handler_version: str) -> bool:
        return (handler_id, handler_version) in self._handlers

    def descriptors(self) -> list[HandlerDescriptor]:
        return [self._handlers[key].descriptor for key in sorted(self._handlers.keys())]

    def refs(self) -> list[HandlerRegistrationRef]:
        return [
            HandlerRegistrationRef(handler_id=key[0], handler_version=key[1])
            for key in sorted(self._handlers.keys())
        ]


def build_default_registry() -> HandlerRegistry:
    registry = HandlerRegistry()
    registry.register(MandelbrotFixedPointHandler())
    return registry
