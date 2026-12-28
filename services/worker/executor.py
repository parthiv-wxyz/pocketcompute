"""Subprocess-isolated execution of allow-listed workload handlers."""

from __future__ import annotations

import multiprocessing
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from services.execution import (
    HandlerValidationError,
    UnknownHandlerError,
    WorkloadCancelledError,
    build_default_registry,
)


@dataclass(frozen=True)
class ExecutionOutcome:
    status: str  # "completed" | "failed" | "cancelled" | "timed_out"
    output: dict[str, Any] | None = None
    output_sha256: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: int = 0


def _subprocess_worker_entry(
    handler_id: str,
    handler_version: str,
    payload: dict[str, Any],
    cancel_event: Any,
    result_queue: Any,
) -> None:
    """Entry point executed inside a spawned child process (never accepts code)."""
    start = time.monotonic()
    try:
        registry = build_default_registry()
        handler = registry.get(handler_id, handler_version)

        def _on_progress(pct: int) -> None:
            try:
                result_queue.put_nowait(("progress", int(pct)))
            except queue.Full:
                pass

        output, digest = handler.execute_unit(
            payload,
            is_cancelled=cancel_event.is_set,
            on_progress=_on_progress,
        )
        duration_ms = max(0, int((time.monotonic() - start) * 1000))
        result_queue.put(("completed", {"output": output, "output_sha256": digest, "duration_ms": duration_ms}))
    except WorkloadCancelledError:
        duration_ms = max(0, int((time.monotonic() - start) * 1000))
        result_queue.put(("cancelled", {"error_code": "task_cancelled", "error_message": "Execution cancelled", "duration_ms": duration_ms}))
    except UnknownHandlerError as exc:
        duration_ms = max(0, int((time.monotonic() - start) * 1000))
        result_queue.put(("failed", {"error_code": "unknown_handler", "error_message": str(exc)[:500], "duration_ms": duration_ms}))
    except HandlerValidationError as exc:
        duration_ms = max(0, int((time.monotonic() - start) * 1000))
        result_queue.put(("failed", {"error_code": "invalid_payload", "error_message": str(exc)[:500], "duration_ms": duration_ms}))
    except Exception as exc:
        duration_ms = max(0, int((time.monotonic() - start) * 1000))
        result_queue.put(("failed", {"error_code": "worker_exception", "error_message": type(exc).__name__, "duration_ms": duration_ms}))


def execute_unit_isolated(
    *,
    handler_id: str,
    handler_version: str,
    payload: dict[str, Any],
    timeout_seconds: float = 60.0,
    external_cancel: threading.Event | None = None,
    on_progress: Callable[[int], bool] | None = None,
) -> ExecutionOutcome:
    """Run one registered work unit in a separate spawned process with timeout & cancel.

    ``on_progress(pct)`` may return ``False`` to signal coordinator-side cancellation.
    """
    start = time.monotonic()
    ctx = multiprocessing.get_context("spawn")
    cancel_event = ctx.Event()
    result_queue: Any = ctx.Queue(maxsize=32)
    proc = ctx.Process(
        target=_subprocess_worker_entry,
        args=(handler_id, handler_version, payload, cancel_event, result_queue),
        daemon=True,
    )
    proc.start()
    last_pct = -1
    deadline = start + max(0.1, float(timeout_seconds))
    try:
        while True:
            if external_cancel is not None and external_cancel.is_set():
                cancel_event.set()
                proc.join(timeout=2.0)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=2.0)
                if proc.is_alive():
                    proc.kill()
                    proc.join(timeout=1.0)
                return ExecutionOutcome(
                    status="cancelled",
                    error_code="task_cancelled",
                    error_message="Work unit cancelled locally",
                    duration_ms=max(0, int((time.monotonic() - start) * 1000)),
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                cancel_event.set()
                proc.terminate()
                proc.join(timeout=2.0)
                if proc.is_alive():
                    proc.kill()
                    proc.join(timeout=1.0)
                return ExecutionOutcome(
                    status="timed_out",
                    error_code="execution_timeout",
                    error_message=f"Work unit exceeded timeout of {timeout_seconds}s",
                    duration_ms=max(0, int((time.monotonic() - start) * 1000)),
                )
            try:
                kind, data = result_queue.get(timeout=min(0.15, remaining))
            except queue.Empty:
                if not proc.is_alive():
                    break
                continue
            if kind == "progress":
                pct = int(data)
                if pct != last_pct and (pct == 100 or last_pct < 0 or pct - last_pct >= 25):
                    last_pct = pct
                    if on_progress is not None and not on_progress(pct):
                        cancel_event.set()
                        proc.join(timeout=2.0)
                        if proc.is_alive():
                            proc.terminate()
                            proc.join(timeout=2.0)
                        if proc.is_alive():
                            proc.kill()
                            proc.join(timeout=1.0)
                        return ExecutionOutcome(
                            status="cancelled",
                            error_code="task_cancelled",
                            error_message="Work unit cancelled by coordinator",
                            duration_ms=max(0, int((time.monotonic() - start) * 1000)),
                        )
                continue
            proc.join(timeout=2.0)
            if kind == "completed":
                return ExecutionOutcome(
                    status="completed",
                    output=data["output"],
                    output_sha256=data["output_sha256"],
                    duration_ms=int(data["duration_ms"]),
                )
            if kind == "cancelled":
                return ExecutionOutcome(
                    status="cancelled",
                    error_code=data.get("error_code", "task_cancelled"),
                    error_message=data.get("error_message", "Execution cancelled"),
                    duration_ms=int(data.get("duration_ms", 0)),
                )
            return ExecutionOutcome(
                status="failed",
                error_code=data.get("error_code", "execution_failed"),
                error_message=data.get("error_message", "Worker execution failed"),
                duration_ms=int(data.get("duration_ms", 0)),
            )

        proc.join(timeout=1.0)
        exit_code = proc.exitcode
        return ExecutionOutcome(
            status="failed",
            error_code="worker_process_crashed",
            error_message=f"Worker subprocess exited without result (exit_code={exit_code})",
            duration_ms=max(0, int((time.monotonic() - start) * 1000)),
        )
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=1.0)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=1.0)
        try:
            result_queue.cancel_join_thread()
            result_queue.close()
        except Exception:
            pass
        try:
            proc.close()
        except Exception:
            pass
