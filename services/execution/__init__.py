"""PocketCompute registered CPU workload execution package (Stage 4)."""

from .handlers import (
    HandlerRegistry,
    HandlerValidationError,
    MandelbrotFixedPointHandler,
    PartitionedUnit,
    UnknownHandlerError,
    WorkloadCancelledError,
    WorkloadHandler,
    build_default_registry,
    compute_mandelbrot_tile,
    decode_tile_bytes,
    mandelbrot_escape_q28,
)

__all__ = [
    "HandlerRegistry",
    "HandlerValidationError",
    "MandelbrotFixedPointHandler",
    "PartitionedUnit",
    "UnknownHandlerError",
    "WorkloadCancelledError",
    "WorkloadHandler",
    "build_default_registry",
    "compute_mandelbrot_tile",
    "decode_tile_bytes",
    "mandelbrot_escape_q28",
]
