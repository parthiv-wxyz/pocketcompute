"""PocketCompute registered CPU workload execution package (Stage 4)."""

from .handlers import (
    HandlerRegistry,
    HandlerValidationError,
    MandelbrotFixedPointHandler,
    PartitionedUnit,
    TextWordCountHandler,
    UnknownHandlerError,
    WorkloadCancelledError,
    WorkloadHandler,
    build_default_registry,
    compute_mandelbrot_tile,
    compute_text_wordcount_chunk,
    count_text_lines,
    decode_tile_bytes,
    mandelbrot_escape_q28,
    tokenize_ascii_lower,
)

__all__ = [
    "HandlerRegistry",
    "HandlerValidationError",
    "MandelbrotFixedPointHandler",
    "PartitionedUnit",
    "TextWordCountHandler",
    "UnknownHandlerError",
    "WorkloadCancelledError",
    "WorkloadHandler",
    "build_default_registry",
    "compute_mandelbrot_tile",
    "compute_text_wordcount_chunk",
    "count_text_lines",
    "decode_tile_bytes",
    "mandelbrot_escape_q28",
    "tokenize_ascii_lower",
]
