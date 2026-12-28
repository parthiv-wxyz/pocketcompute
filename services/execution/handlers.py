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
    MAX_TEXT_CHUNKS_PER_TASK,
    MAX_TEXT_CHUNK_UNIQUE_TOKENS,
    MAX_TEXT_DATASET_BYTES,
    MAX_TEXT_TOKEN_LENGTH,
    MAX_TILE_PIXELS,
    Q28_SCALE,
    TEXT_WORDCOUNT_HANDLER_ID,
    TEXT_WORDCOUNT_HANDLER_VERSION,
    HandlerDescriptor,
    HandlerRegistrationRef,
    MandelbrotParameters,
    MandelbrotTileInput,
    MandelbrotTileOutput,
    TaskResultSummary,
    TextChunkInput,
    TextChunkOutput,
    TextWordCountParameters,
    TextWordCountResultSummary,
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


def _split_text_into_line_chunks(text: str, chunk_max_bytes: int) -> list[tuple[int, int, int, int, str]]:
    """Partition UTF-8 text into contiguous, non-overlapping line-bounded chunks.

    Returns tuples of ``(line_start, line_end, byte_offset, byte_length, chunk_text)``.
    Concatenating all ``chunk_text`` values reproduces ``text`` byte-for-byte.
    """
    raw_lines = text.splitlines(keepends=True)
    if not raw_lines:
        raise HandlerValidationError("Dataset text must not be empty")
    chunks: list[tuple[int, int, int, int, str]] = []
    cur_lines: list[str] = []
    cur_bytes = 0
    line_cursor = 0
    byte_cursor = 0
    chunk_line_start = 0
    chunk_byte_start = 0

    for line in raw_lines:
        line_bytes = len(line.encode("utf-8"))
        if line_bytes > chunk_max_bytes:
            # Flush any buffered lines first, then split oversized single line cleanly on UTF-8 char boundary.
            if cur_lines:
                joined = "".join(cur_lines)
                chunks.append((chunk_line_start, line_cursor, chunk_byte_start, cur_bytes, joined))
                cur_lines = []
                cur_bytes = 0
            # Oversized line exceeds chunk_max_bytes; reject clearly to keep line boundaries lossless.
            raise HandlerValidationError(
                f"Line {line_cursor + 1} is {line_bytes} UTF-8 bytes, exceeding chunk_max_bytes={chunk_max_bytes}"
            )
        if cur_lines and cur_bytes + line_bytes > chunk_max_bytes:
            joined = "".join(cur_lines)
            chunks.append((chunk_line_start, line_cursor, chunk_byte_start, cur_bytes, joined))
            cur_lines = []
            cur_bytes = 0
            chunk_line_start = line_cursor
            chunk_byte_start = byte_cursor
        cur_lines.append(line)
        cur_bytes += line_bytes
        line_cursor += 1
        byte_cursor += line_bytes

    if cur_lines:
        joined = "".join(cur_lines)
        chunks.append((chunk_line_start, line_cursor, chunk_byte_start, cur_bytes, joined))

    if len(chunks) > MAX_TEXT_CHUNKS_PER_TASK:
        raise HandlerValidationError(
            f"Dataset would produce {len(chunks)} chunks (max {MAX_TEXT_CHUNKS_PER_TASK}); increase chunk_max_bytes"
        )
    return chunks


def count_text_lines(text: str) -> int:
    """Deterministic line count matching Kotlin: number of '\\n' plus trailing non-newline segment."""
    if not text:
        return 0
    nl = text.count("\n")
    return nl if text.endswith("\n") else nl + 1


def tokenize_ascii_lower(text: str) -> list[str]:
    """Deterministic ASCII [a-z0-9]+ tokenizer (max 64 chars per segment) identical across Python & Kotlin."""
    tokens: list[str] = []
    buf: list[str] = []
    for ch in text:
        code = ord(ch)
        if 65 <= code <= 90:  # A-Z
            buf.append(chr(code + 32))
            if len(buf) == MAX_TEXT_TOKEN_LENGTH:
                tokens.append("".join(buf))
                buf.clear()
        elif (97 <= code <= 122) or (48 <= code <= 57):  # a-z or 0-9
            buf.append(ch)
            if len(buf) == MAX_TEXT_TOKEN_LENGTH:
                tokens.append("".join(buf))
                buf.clear()
        else:
            if buf:
                tokens.append("".join(buf))
                buf.clear()
    if buf:
        tokens.append("".join(buf))
    return tokens


def compute_text_wordcount_chunk(
    chunk: TextChunkInput,
    *,
    is_cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> TextChunkOutput:
    """Execute one validated UTF-8 text/CSV chunk with deterministic SHA-256."""
    if is_cancelled is not None and is_cancelled():
        raise WorkloadCancelledError("Text wordcount chunk cancelled")
    raw_bytes = chunk.text.encode("utf-8")
    byte_count = len(raw_bytes)
    line_count = count_text_lines(chunk.text)
    counts: dict[str, int] = {}
    token_count = 0
    token_sum_lengths = 0

    lines = chunk.text.splitlines(keepends=True)
    total_lines = max(1, len(lines))
    last_reported = -1
    for idx, line in enumerate(lines):
        if is_cancelled is not None and is_cancelled():
            raise WorkloadCancelledError("Text wordcount chunk cancelled")
        for token in tokenize_ascii_lower(line):
            prev = counts.get(token, 0)
            if prev == 0 and len(counts) >= MAX_TEXT_CHUNK_UNIQUE_TOKENS:
                raise HandlerValidationError(
                    f"Chunk exceeds MAX_TEXT_CHUNK_UNIQUE_TOKENS={MAX_TEXT_CHUNK_UNIQUE_TOKENS}"
                )
            counts[token] = prev + 1
            token_count += 1
            token_sum_lengths += len(token)
        if on_progress is not None:
            pct = ((idx + 1) * 100) // total_lines
            if pct != last_reported:
                last_reported = pct
                on_progress(pct)

    sorted_counts = dict(sorted(counts.items()))
    body_for_hash = {
        "byte_count": byte_count,
        "chunk_index": chunk.chunk_index,
        "counts": sorted_counts,
        "line_count": line_count,
        "token_count": token_count,
        "token_sum_lengths": token_sum_lengths,
        "unique_token_count": len(sorted_counts),
    }
    digest = canonical_sha256(body_for_hash)
    return TextChunkOutput(
        chunk_index=chunk.chunk_index,
        byte_count=byte_count,
        line_count=line_count,
        token_count=token_count,
        unique_token_count=len(sorted_counts),
        token_sum_lengths=token_sum_lengths,
        counts=sorted_counts,
        output_sha256=digest,
    )


class TextWordCountHandler(WorkloadHandler):
    """Registered deterministic UTF-8 text/CSV/log line-partitioned word-count handler."""

    _DESCRIPTOR = HandlerDescriptor(
        handler_id=TEXT_WORDCOUNT_HANDLER_ID,
        handler_version=TEXT_WORDCOUNT_HANDLER_VERSION,
        display_name="Text / CSV Word & Token Count",
        supported_platforms=["windows", "android"],
        min_memory_bytes=16 * 1024 * 1024,
        cpu_only=True,
        max_tile_pixels=MAX_TEXT_CHUNK_UNIQUE_TOKENS,
        description="Deterministic line-partitioned UTF-8 text/CSV ASCII token frequency counting and integrity verification.",
    )

    @property
    def descriptor(self) -> HandlerDescriptor:
        return self._DESCRIPTOR

    def validate_parameters(self, parameters: dict[str, Any]) -> TextWordCountParameters:
        try:
            return TextWordCountParameters.model_validate(parameters)
        except ValidationError as exc:
            raise HandlerValidationError(f"Invalid text wordcount parameters: {exc.errors()[0]['msg']}") from exc

    def partition(self, parameters: dict[str, Any]) -> list[PartitionedUnit]:
        params = self.validate_parameters(parameters)
        raw_chunks = _split_text_into_line_chunks(params.text, params.chunk_max_bytes)
        units: list[PartitionedUnit] = []
        for idx, (line_start, line_end, byte_offset, byte_length, chunk_text) in enumerate(raw_chunks):
            chunk_sha = sha256_prefixed(chunk_text.encode("utf-8"))
            chunk_in = TextChunkInput(
                chunk_index=idx,
                line_start=line_start,
                line_end=line_end,
                byte_offset=byte_offset,
                byte_length=byte_length,
                text=chunk_text,
                chunk_sha256=chunk_sha,
            )
            payload = chunk_in.model_dump(mode="json")
            units.append(
                PartitionedUnit(
                    unit_index=idx,
                    payload=payload,
                    input_sha256=chunk_sha,
                )
            )
        return units

    def validate_unit_payload(self, payload: dict[str, Any]) -> TextChunkInput:
        try:
            return TextChunkInput.model_validate(payload)
        except ValidationError as exc:
            raise HandlerValidationError(f"Invalid text chunk payload: {exc.errors()[0]['msg']}") from exc

    def execute_unit(
        self,
        payload: dict[str, Any],
        *,
        is_cancelled: Callable[[], bool] | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> tuple[dict[str, Any], str]:
        chunk = self.validate_unit_payload(payload)
        output = compute_text_wordcount_chunk(chunk, is_cancelled=is_cancelled, on_progress=on_progress)
        return output.model_dump(mode="json"), output.output_sha256

    def validate_result(
        self,
        unit_payload: dict[str, Any],
        output: dict[str, Any],
        claimed_sha256: str | None,
    ) -> tuple[dict[str, Any], str]:
        chunk = self.validate_unit_payload(unit_payload)
        try:
            parsed = TextChunkOutput.model_validate(output)
        except ValidationError as exc:
            raise HandlerValidationError(f"Invalid text chunk output: {exc.errors()[0]['msg']}") from exc
        if parsed.chunk_index != chunk.chunk_index or parsed.byte_count != chunk.byte_length:
            raise HandlerValidationError("Chunk output metadata does not match assigned work unit")
        expected_line_count = count_text_lines(chunk.text)
        if parsed.line_count != expected_line_count:
            raise HandlerValidationError("Chunk output line_count does not match assigned chunk")
        body_for_hash = {
            "byte_count": parsed.byte_count,
            "chunk_index": parsed.chunk_index,
            "counts": dict(sorted(parsed.counts.items())),
            "line_count": parsed.line_count,
            "token_count": parsed.token_count,
            "token_sum_lengths": parsed.token_sum_lengths,
            "unique_token_count": parsed.unique_token_count,
        }
        actual_sha = canonical_sha256(body_for_hash)
        if actual_sha != parsed.output_sha256:
            raise HandlerValidationError("output_sha256 mismatch against canonical chunk output")
        if claimed_sha256 is not None and claimed_sha256 != actual_sha:
            raise HandlerValidationError("claimed output_sha256 does not match verified chunk hash")
        normalized = parsed.model_dump(mode="json")
        normalized["counts"] = dict(sorted(parsed.counts.items()))
        return normalized, actual_sha

    def aggregate(
        self,
        task_id: str,
        parameters: dict[str, Any],
        verified_results: list[tuple[int, dict[str, Any], str | None]],
    ) -> tuple[TextWordCountResultSummary, bytes]:
        params = self.validate_parameters(parameters)
        expected_units = self.partition(parameters)
        expected_count = len(expected_units)
        if len(verified_results) != expected_count:
            raise HandlerValidationError(
                f"Cannot aggregate incomplete task: got {len(verified_results)} of {expected_count} chunks"
            )
        by_index: dict[int, tuple[TextChunkOutput, str | None]] = {}
        for unit_index, raw_output, node_id in verified_results:
            if unit_index in by_index:
                raise HandlerValidationError(f"Duplicate unit_index {unit_index} during aggregation")
            parsed = TextChunkOutput.model_validate(raw_output)
            by_index[unit_index] = (parsed, node_id)

        merged_counts: dict[str, int] = {}
        reconstructed_parts: list[str] = []
        chunk_hashes: list[str] = []
        executed_by_nodes: dict[str, int] = {}
        byte_count = 0
        line_count = 0
        token_count = 0
        token_sum_lengths = 0

        for unit in expected_units:
            if unit.unit_index not in by_index:
                raise HandlerValidationError(f"Missing chunk index {unit.unit_index} during aggregation")
            out, node_id = by_index[unit.unit_index]
            reconstructed_parts.append(str(unit.payload["text"]))
            chunk_hashes.append(out.output_sha256)
            node_key = node_id or "unknown"
            executed_by_nodes[node_key] = executed_by_nodes.get(node_key, 0) + 1
            byte_count += out.byte_count
            line_count += out.line_count
            token_count += out.token_count
            token_sum_lengths += out.token_sum_lengths
            for token, cnt in out.counts.items():
                merged_counts[token] = merged_counts.get(token, 0) + cnt

        reconstructed_bytes = "".join(reconstructed_parts).encode("utf-8")
        reconstructed_sha = sha256_prefixed(reconstructed_bytes)
        if reconstructed_sha != params.dataset_sha256:
            raise HandlerValidationError("Reconstructed dataset SHA-256 does not match original dataset_sha256")

        sorted_counts = dict(sorted(merged_counts.items()))
        top_tokens = [
            [tok, cnt]
            for tok, cnt in sorted(sorted_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:25]
        ]
        result_body = {
            "byte_count": byte_count,
            "counts": sorted_counts,
            "dataset_sha256": params.dataset_sha256,
            "line_count": line_count,
            "token_count": token_count,
            "token_sum_lengths": token_sum_lengths,
            "unique_token_count": len(sorted_counts),
        }
        result_sha = canonical_sha256(result_body)
        summary = TextWordCountResultSummary(
            task_id=task_id,
            handler_id=TEXT_WORDCOUNT_HANDLER_ID,
            handler_version=TEXT_WORDCOUNT_HANDLER_VERSION,
            dataset_name=params.dataset_name,
            dataset_sha256=params.dataset_sha256,
            reconstructed_sha256=reconstructed_sha,
            chunk_count=expected_count,
            byte_count=byte_count,
            line_count=line_count,
            token_count=token_count,
            unique_token_count=len(sorted_counts),
            token_sum_lengths=token_sum_lengths,
            top_tokens=top_tokens,
            result_sha256=result_sha,
            chunk_hashes=chunk_hashes,
            executed_by_nodes=dict(sorted(executed_by_nodes.items())),
        )
        return summary, reconstructed_bytes


def build_default_registry() -> HandlerRegistry:
    registry = HandlerRegistry()
    registry.register(MandelbrotFixedPointHandler())
    registry.register(TextWordCountHandler())
    return registry
