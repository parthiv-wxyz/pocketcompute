"""Reusable bounded subprocess worker pool for allow-listed handlers (Stage 4.2).

Uses Python ``multiprocessing`` with the Windows-safe ``spawn`` start method.
Workers persist across work units to eliminate per-chunk Python startup overhead
while maintaining strict process isolation, allow-listed handler dispatch,
explicit request/response correlation by ``request_id``, bounded queues,
cooperative + hard-termination cancellation/timeout, and per-slot crash recovery.
"""

from __future__ import annotations

import multiprocessing
import os
import queue
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from services.execution import (
    HandlerValidationError,
    UnknownHandlerError,
    WorkloadCancelledError,
    build_default_registry,
)

DEFAULT_POOL_SIZE = 1
MAX_ALLOWED_POOL_SIZE = 4
_DEFAULT_REQ_QUEUE_SIZE = 2
_DEFAULT_RESP_QUEUE_SIZE = 32
_WORKER_IDLE_POLL_SECONDS = 0.25
_CANCEL_GRACE_SECONDS = 1.5
_SHUTDOWN_JOIN_SECONDS = 2.0


class PoolClosedError(RuntimeError):
    """Raised when submitting work to a closed or shutting-down worker pool."""


class PoolQueueFullError(RuntimeError):
    """Raised when the pool's bounded submission queue is full."""


@dataclass(frozen=True)
class ExecutionOutcome:
    status: str  # "completed" | "failed" | "cancelled" | "timed_out"
    output: dict[str, Any] | None = None
    output_sha256: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: int = 0
    worker_pid: int | None = None
    startup_ms: float = 0.0
    queue_wait_ms: float = 0.0
    request_id: str | None = None
    reused_process: bool = False


@dataclass
class _WorkRequest:
    request_id: str
    task_id: str
    work_unit_id: str
    attempt_id: str
    handler_id: str
    handler_version: str
    payload: dict[str, Any]
    timeout_seconds: float
    enqueued_at: float
    external_cancel: threading.Event | None
    on_progress: Callable[[int], bool] | None
    done_event: threading.Event = field(default_factory=threading.Event)
    outcome: ExecutionOutcome | None = None


@dataclass
class _PoolSlot:
    slot_id: int
    ctx: Any
    process: Any = None
    req_queue: Any = None
    resp_queue: Any = None
    cancel_event: Any = None
    pid: int | None = None
    busy: bool = False
    units_executed: int = 0
    restarts: int = 0
    failed_count: int = 0
    last_startup_ms: float = 0.0
    last_duration_ms: int = 0
    current_request_id: str | None = None
    current_task_id: str | None = None
    current_work_unit_id: str | None = None
    current_attempt_id: str | None = None
    thread: threading.Thread | None = None


def _clamp_pool_size(max_workers: int | None) -> int:
    if max_workers is None:
        raw_env = os.getenv("POCKETCOMPUTE_WINDOWS_POOL_SIZE")
        if raw_env is not None and raw_env.strip():
            max_workers = int(raw_env.strip())
        else:
            max_workers = DEFAULT_POOL_SIZE
    if not isinstance(max_workers, int) or isinstance(max_workers, bool) or max_workers < 1:
        raise ValueError("max_workers must be a positive integer")
    if max_workers > MAX_ALLOWED_POOL_SIZE:
        raise ValueError(f"max_workers must not exceed {MAX_ALLOWED_POOL_SIZE} on 8 GB Windows hosts")
    return max_workers


def _pool_worker_loop(
    slot_id: int,
    req_queue: Any,
    resp_queue: Any,
    cancel_event: Any,
) -> None:
    """Persistent child-process loop executing only allow-listed registered handlers."""
    registry = build_default_registry()
    pid = os.getpid()
    try:
        resp_queue.put({"type": "ready", "slot_id": slot_id, "pid": pid})
    except Exception:
        return

    while True:
        try:
            msg = req_queue.get(timeout=_WORKER_IDLE_POLL_SECONDS)
        except queue.Empty:
            continue
        except (EOFError, OSError):
            break

        if not isinstance(msg, dict):
            continue
        msg_type = msg.get("type")
        if msg_type == "shutdown":
            break
        if msg_type != "execute":
            continue

        request_id = str(msg["request_id"])
        handler_id = str(msg["handler_id"])
        handler_version = str(msg["handler_version"])
        payload = msg["payload"]
        cancel_event.clear()
        start = time.monotonic()

        try:
            handler = registry.get(handler_id, handler_version)

            def _on_progress(pct: int) -> None:
                try:
                    resp_queue.put_nowait(
                        {
                            "type": "progress",
                            "request_id": request_id,
                            "slot_id": slot_id,
                            "progress_percent": int(pct),
                        }
                    )
                except queue.Full:
                    pass

            output, digest = handler.execute_unit(
                payload,
                is_cancelled=cancel_event.is_set,
                on_progress=_on_progress,
            )
            duration_ms = max(0, int((time.monotonic() - start) * 1000))
            resp_queue.put(
                {
                    "type": "result",
                    "request_id": request_id,
                    "slot_id": slot_id,
                    "pid": pid,
                    "status": "completed",
                    "output": output,
                    "output_sha256": digest,
                    "duration_ms": duration_ms,
                }
            )
        except WorkloadCancelledError:
            duration_ms = max(0, int((time.monotonic() - start) * 1000))
            resp_queue.put(
                {
                    "type": "result",
                    "request_id": request_id,
                    "slot_id": slot_id,
                    "pid": pid,
                    "status": "cancelled",
                    "error_code": "task_cancelled",
                    "error_message": "Execution cancelled",
                    "duration_ms": duration_ms,
                }
            )
        except UnknownHandlerError as exc:
            duration_ms = max(0, int((time.monotonic() - start) * 1000))
            resp_queue.put(
                {
                    "type": "result",
                    "request_id": request_id,
                    "slot_id": slot_id,
                    "pid": pid,
                    "status": "failed",
                    "error_code": "unknown_handler",
                    "error_message": str(exc)[:500],
                    "duration_ms": duration_ms,
                }
            )
        except HandlerValidationError as exc:
            duration_ms = max(0, int((time.monotonic() - start) * 1000))
            resp_queue.put(
                {
                    "type": "result",
                    "request_id": request_id,
                    "slot_id": slot_id,
                    "pid": pid,
                    "status": "failed",
                    "error_code": "invalid_payload",
                    "error_message": str(exc)[:500],
                    "duration_ms": duration_ms,
                }
            )
        except Exception as exc:
            duration_ms = max(0, int((time.monotonic() - start) * 1000))
            resp_queue.put(
                {
                    "type": "result",
                    "request_id": request_id,
                    "slot_id": slot_id,
                    "pid": pid,
                    "status": "failed",
                    "error_code": "worker_exception",
                    "error_message": type(exc).__name__,
                    "duration_ms": duration_ms,
                }
            )


class ReusableWorkerPool:
    """Bounded, slot-isolated reusable process pool for Windows CPU execution."""

    def __init__(
        self,
        max_workers: int | None = None,
        *,
        max_queue_size: int | None = None,
        startup_timeout_seconds: float = 15.0,
    ) -> None:
        self.max_workers = _clamp_pool_size(max_workers)
        resolved_q = max_queue_size if max_queue_size is not None else max(4, self.max_workers * 4)
        if resolved_q < 1 or resolved_q > 64:
            raise ValueError("max_queue_size must be between 1 and 64")
        self.max_queue_size = resolved_q
        self.startup_timeout_seconds = max(1.0, float(startup_timeout_seconds))

        self._ctx = multiprocessing.get_context("spawn")
        self._lock = threading.RLock()
        self._pending: queue.Queue[_WorkRequest | None] = queue.Queue(maxsize=self.max_queue_size)
        self._slots: list[_PoolSlot] = [
            _PoolSlot(slot_id=i, ctx=self._ctx) for i in range(self.max_workers)
        ]
        self._started = False
        self._closed = False
        self._total_completed = 0
        self._total_failed = 0
        self._total_restarts = 0
        self._total_startup_ms = 0.0
        self._total_exec_ms = 0
        self._total_queue_wait_ms = 0.0
        self._seen_pids: set[int] = set()

    def start(self) -> None:
        """Start all slot threads and eagerly spawn persistent child processes."""
        with self._lock:
            if self._closed:
                raise PoolClosedError("Worker pool is already closed")
            if self._started:
                return
            self._started = True
            for slot in self._slots:
                self._spawn_slot_locked(slot, is_restart=False)
                t = threading.Thread(
                    target=self._slot_dispatcher,
                    args=(slot,),
                    name=f"pc-win-pool-{slot.slot_id}",
                    daemon=True,
                )
                slot.thread = t
                t.start()

    def _close_slot_ipc(self, slot: _PoolSlot) -> None:
        for q in (slot.req_queue, slot.resp_queue):
            if q is not None:
                try:
                    q.cancel_join_thread()
                    q.close()
                except Exception:
                    pass
        slot.req_queue = None
        slot.resp_queue = None
        slot.cancel_event = None

    def _terminate_slot_process(self, slot: _PoolSlot, *, graceful: bool = True) -> None:
        proc = slot.process
        if proc is not None:
            try:
                if graceful and slot.req_queue is not None and proc.is_alive():
                    try:
                        slot.req_queue.put_nowait({"type": "shutdown"})
                    except Exception:
                        pass
                if graceful and proc.is_alive():
                    proc.join(timeout=_SHUTDOWN_JOIN_SECONDS)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=1.5)
                if proc.is_alive():
                    proc.kill()
                    proc.join(timeout=1.0)
            except Exception:
                pass
            try:
                proc.close()
            except Exception:
                pass
        slot.process = None
        slot.pid = None
        self._close_slot_ipc(slot)

    def _spawn_slot_locked(self, slot: _PoolSlot, *, is_restart: bool) -> None:
        self._terminate_slot_process(slot, graceful=False)
        t0 = time.monotonic()
        req_q = slot.ctx.Queue(maxsize=_DEFAULT_REQ_QUEUE_SIZE)
        resp_q = slot.ctx.Queue(maxsize=_DEFAULT_RESP_QUEUE_SIZE)
        cancel_ev = slot.ctx.Event()
        proc = slot.ctx.Process(
            target=_pool_worker_loop,
            args=(slot.slot_id, req_q, resp_q, cancel_ev),
            daemon=True,
        )
        proc.start()
        slot.process = proc
        slot.req_queue = req_q
        slot.resp_queue = resp_q
        slot.cancel_event = cancel_ev
        slot.pid = proc.pid
        slot.units_executed = 0

        # Wait for explicit "ready" message so startup timing is measured accurately.
        ready_deadline = t0 + self.startup_timeout_seconds
        ready_ok = False
        while time.monotonic() < ready_deadline:
            if not proc.is_alive():
                break
            try:
                msg = resp_q.get(timeout=0.1)
                if isinstance(msg, dict) and msg.get("type") == "ready":
                    ready_ok = True
                    slot.pid = int(msg.get("pid") or proc.pid or 0)
                    break
            except queue.Empty:
                continue
        startup_ms = round((time.monotonic() - t0) * 1000.0, 2)
        slot.last_startup_ms = startup_ms
        self._total_startup_ms += startup_ms
        if slot.pid:
            self._seen_pids.add(slot.pid)
        if is_restart:
            slot.restarts += 1
            self._total_restarts += 1
        if not ready_ok:
            self._terminate_slot_process(slot, graceful=False)
            slot.failed_count += 1
            self._total_failed += 1
            raise RuntimeError(f"Pool worker slot {slot.slot_id} failed to become ready")

    def _drain_stale_responses(self, slot: _PoolSlot) -> None:
        if slot.resp_queue is None:
            return
        while True:
            try:
                slot.resp_queue.get_nowait()
            except (queue.Empty, OSError, EOFError, ValueError):
                break

    def _slot_dispatcher(self, slot: _PoolSlot) -> None:
        while True:
            item = self._pending.get()
            if item is None:
                return
            self._execute_on_slot(slot, item)

    def _execute_on_slot(self, slot: _PoolSlot, req: _WorkRequest) -> None:
        queue_wait_ms = round(max(0.0, (time.monotonic() - req.enqueued_at) * 1000.0), 2)
        with self._lock:
            self._total_queue_wait_ms += queue_wait_ms

        # Cancellation before execution / while queued.
        if req.external_cancel is not None and req.external_cancel.is_set():
            req.outcome = ExecutionOutcome(
                status="cancelled",
                error_code="task_cancelled",
                error_message="Work unit cancelled before execution",
                duration_ms=0,
                request_id=req.request_id,
                queue_wait_ms=queue_wait_ms,
            )
            req.done_event.set()
            return

        with self._lock:
            if self._closed:
                req.outcome = ExecutionOutcome(
                    status="cancelled",
                    error_code="worker_pool_closed",
                    error_message="Worker pool closed before execution",
                    duration_ms=0,
                    request_id=req.request_id,
                    queue_wait_ms=queue_wait_ms,
                )
                req.done_event.set()
                return
            reused = slot.process is not None and slot.process.is_alive() and slot.units_executed > 0
            startup_ms = 0.0
            if slot.process is None or not slot.process.is_alive():
                try:
                    self._spawn_slot_locked(slot, is_restart=True)
                    startup_ms = slot.last_startup_ms
                    reused = False
                except Exception as exc:
                    req.outcome = ExecutionOutcome(
                        status="failed",
                        error_code="worker_start_failed",
                        error_message=str(exc)[:300],
                        duration_ms=0,
                        request_id=req.request_id,
                        queue_wait_ms=queue_wait_ms,
                    )
                    req.done_event.set()
                    return
            slot.busy = True
            slot.current_request_id = req.request_id
            slot.current_task_id = req.task_id
            slot.current_work_unit_id = req.work_unit_id
            slot.current_attempt_id = req.attempt_id
            active_pid = slot.pid
            req_q = slot.req_queue
            resp_q = slot.resp_queue
            cancel_ev = slot.cancel_event
            proc = slot.process

        self._drain_stale_responses(slot)
        cancel_ev.clear()
        exec_start = time.monotonic()
        deadline = exec_start + max(0.1, float(req.timeout_seconds))
        last_pct = -1
        needs_restart = False
        outcome: ExecutionOutcome | None = None

        try:
            req_q.put(
                {
                    "type": "execute",
                    "request_id": req.request_id,
                    "task_id": req.task_id,
                    "work_unit_id": req.work_unit_id,
                    "attempt_id": req.attempt_id,
                    "handler_id": req.handler_id,
                    "handler_version": req.handler_version,
                    "payload": req.payload,
                },
                timeout=2.0,
            )
            while True:
                if req.external_cancel is not None and req.external_cancel.is_set():
                    cancel_ev.set()
                    grace_end = time.monotonic() + _CANCEL_GRACE_SECONDS
                    while time.monotonic() < grace_end and proc.is_alive():
                        try:
                            msg = resp_q.get(timeout=0.05)
                            if isinstance(msg, dict) and msg.get("request_id") == req.request_id and msg.get("type") == "result":
                                break
                        except queue.Empty:
                            continue
                    else:
                        needs_restart = True
                    outcome = ExecutionOutcome(
                        status="cancelled",
                        error_code="task_cancelled",
                        error_message="Work unit cancelled locally",
                        duration_ms=max(0, int((time.monotonic() - exec_start) * 1000)),
                        worker_pid=active_pid,
                        startup_ms=startup_ms,
                        queue_wait_ms=queue_wait_ms,
                        request_id=req.request_id,
                        reused_process=reused,
                    )
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    cancel_ev.set()
                    needs_restart = True
                    outcome = ExecutionOutcome(
                        status="timed_out",
                        error_code="execution_timeout",
                        error_message=f"Work unit exceeded timeout of {req.timeout_seconds}s",
                        duration_ms=max(0, int((time.monotonic() - exec_start) * 1000)),
                        worker_pid=active_pid,
                        startup_ms=startup_ms,
                        queue_wait_ms=queue_wait_ms,
                        request_id=req.request_id,
                        reused_process=reused,
                    )
                    break

                try:
                    msg = resp_q.get(timeout=min(0.1, remaining))
                except queue.Empty:
                    if not proc.is_alive():
                        needs_restart = True
                        outcome = ExecutionOutcome(
                            status="failed",
                            error_code="worker_process_crashed",
                            error_message=f"Pool worker exited unexpectedly (exit_code={proc.exitcode})",
                            duration_ms=max(0, int((time.monotonic() - exec_start) * 1000)),
                            worker_pid=active_pid,
                            startup_ms=startup_ms,
                            queue_wait_ms=queue_wait_ms,
                            request_id=req.request_id,
                            reused_process=reused,
                        )
                        break
                    continue

                if not isinstance(msg, dict) or msg.get("request_id") != req.request_id:
                    # Ignore stale/uncorrelated responses explicitly.
                    continue

                if msg.get("type") == "progress":
                    pct = int(msg.get("progress_percent", 0))
                    if pct != last_pct and (pct == 100 or last_pct < 0 or pct - last_pct >= 25):
                        last_pct = pct
                        if req.on_progress is not None and not req.on_progress(pct):
                            cancel_ev.set()
                            grace_end = time.monotonic() + _CANCEL_GRACE_SECONDS
                            while time.monotonic() < grace_end and proc.is_alive():
                                try:
                                    r_msg = resp_q.get(timeout=0.05)
                                    if isinstance(r_msg, dict) and r_msg.get("request_id") == req.request_id and r_msg.get("type") == "result":
                                        break
                                except queue.Empty:
                                    continue
                            else:
                                needs_restart = True
                            outcome = ExecutionOutcome(
                                status="cancelled",
                                error_code="task_cancelled",
                                error_message="Work unit cancelled by coordinator",
                                duration_ms=max(0, int((time.monotonic() - exec_start) * 1000)),
                                worker_pid=active_pid,
                                startup_ms=startup_ms,
                                queue_wait_ms=queue_wait_ms,
                                request_id=req.request_id,
                                reused_process=reused,
                            )
                            break
                    continue

                if msg.get("type") == "result":
                    status_val = str(msg.get("status", "failed"))
                    dur = int(msg.get("duration_ms", max(0, int((time.monotonic() - exec_start) * 1000))))
                    if status_val == "completed":
                        outcome = ExecutionOutcome(
                            status="completed",
                            output=msg.get("output"),
                            output_sha256=msg.get("output_sha256"),
                            duration_ms=dur,
                            worker_pid=int(msg.get("pid") or active_pid or 0),
                            startup_ms=startup_ms,
                            queue_wait_ms=queue_wait_ms,
                            request_id=req.request_id,
                            reused_process=reused,
                        )
                    else:
                        outcome = ExecutionOutcome(
                            status=status_val,
                            error_code=msg.get("error_code", "execution_failed"),
                            error_message=msg.get("error_message", "Worker execution failed"),
                            duration_ms=dur,
                            worker_pid=int(msg.get("pid") or active_pid or 0),
                            startup_ms=startup_ms,
                            queue_wait_ms=queue_wait_ms,
                            request_id=req.request_id,
                            reused_process=reused,
                        )
                    break
        except Exception as exc:
            needs_restart = True
            outcome = ExecutionOutcome(
                status="failed",
                error_code="pool_ipc_error",
                error_message=type(exc).__name__,
                duration_ms=max(0, int((time.monotonic() - exec_start) * 1000)),
                worker_pid=active_pid,
                startup_ms=startup_ms,
                queue_wait_ms=queue_wait_ms,
                request_id=req.request_id,
                reused_process=reused,
            )
        finally:
            if outcome is None:
                outcome = ExecutionOutcome(
                    status="failed",
                    error_code="worker_no_outcome",
                    error_message="Worker completed without outcome",
                    duration_ms=max(0, int((time.monotonic() - exec_start) * 1000)),
                    worker_pid=active_pid,
                    request_id=req.request_id,
                    queue_wait_ms=queue_wait_ms,
                )
            with self._lock:
                slot.busy = False
                slot.current_request_id = None
                slot.current_task_id = None
                slot.current_work_unit_id = None
                slot.current_attempt_id = None
                slot.last_duration_ms = outcome.duration_ms
                self._total_exec_ms += outcome.duration_ms
                if outcome.status == "completed":
                    slot.units_executed += 1
                    self._total_completed += 1
                else:
                    if outcome.status in ("failed", "timed_out"):
                        slot.failed_count += 1
                        self._total_failed += 1
                if needs_restart:
                    self._terminate_slot_process(slot, graceful=False)
                    if not self._closed:
                        try:
                            self._spawn_slot_locked(slot, is_restart=True)
                        except Exception:
                            pass
            req.outcome = outcome
            req.done_event.set()

    def submit_and_wait(
        self,
        *,
        handler_id: str,
        handler_version: str,
        payload: dict[str, Any],
        task_id: str = "local",
        work_unit_id: str = "unit-0",
        attempt_id: str = "att-0",
        timeout_seconds: float = 60.0,
        external_cancel: threading.Event | None = None,
        on_progress: Callable[[int], bool] | None = None,
        request_id: str | None = None,
    ) -> ExecutionOutcome:
        """Enqueue one work unit on the bounded pool and block until completion."""
        if external_cancel is not None and external_cancel.is_set():
            return ExecutionOutcome(
                status="cancelled",
                error_code="task_cancelled",
                error_message="Work unit cancelled before submission",
                duration_ms=0,
                request_id=request_id,
            )
        with self._lock:
            if self._closed:
                raise PoolClosedError("Worker pool is closed")
            if not self._started:
                self.start()
        rid = request_id or f"req-{secrets.token_hex(8)}"
        req = _WorkRequest(
            request_id=rid,
            task_id=task_id,
            work_unit_id=work_unit_id,
            attempt_id=attempt_id,
            handler_id=handler_id,
            handler_version=handler_version,
            payload=payload,
            timeout_seconds=timeout_seconds,
            enqueued_at=time.monotonic(),
            external_cancel=external_cancel,
            on_progress=on_progress,
        )
        try:
            self._pending.put(req, timeout=0.5)
        except queue.Full as exc:
            raise PoolQueueFullError("Windows worker pool queue is full") from exc
        req.done_event.wait()
        assert req.outcome is not None
        return req.outcome

    def status(self) -> dict[str, Any]:
        with self._lock:
            active_procs = sum(1 for s in self._slots if s.process is not None and s.process.is_alive())
            busy_workers = sum(1 for s in self._slots if s.busy)
            slots_info = [
                {
                    "slot_id": s.slot_id,
                    "pid": s.pid,
                    "alive": bool(s.process is not None and s.process.is_alive()),
                    "busy": s.busy,
                    "units_executed": s.units_executed,
                    "restarts": s.restarts,
                    "failed_count": s.failed_count,
                    "last_startup_ms": s.last_startup_ms,
                    "last_duration_ms": s.last_duration_ms,
                    "current_task_id": s.current_task_id,
                    "current_work_unit_id": s.current_work_unit_id,
                    "current_attempt_id": s.current_attempt_id,
                }
                for s in self._slots
            ]
            return {
                "pool_status": "closed" if self._closed else ("running" if self._started else "idle"),
                "max_workers": self.max_workers,
                "active_processes": active_procs,
                "busy_workers": busy_workers,
                "idle_workers": max(0, active_procs - busy_workers),
                "queue_depth": self._pending.qsize(),
                "max_queue_size": self.max_queue_size,
                "total_completed": self._total_completed,
                "total_failed": self._total_failed,
                "total_restarts": self._total_restarts,
                "unique_pids_seen": len(self._seen_pids),
                "total_startup_ms": round(self._total_startup_ms, 2),
                "total_exec_ms": self._total_exec_ms,
                "total_queue_wait_ms": round(self._total_queue_wait_ms, 2),
                "slots": slots_info,
            }

    def shutdown(self) -> None:
        """Gracefully stop all pool dispatcher threads and terminate child processes."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            slots = list(self._slots)
        # Wake all dispatchers to exit cleanly.
        for _ in slots:
            try:
                self._pending.put_nowait(None)
            except queue.Full:
                pass
        # Trigger cooperative cancel on any active execution.
        for slot in slots:
            if slot.cancel_event is not None:
                try:
                    slot.cancel_event.set()
                except Exception:
                    pass
        for slot in slots:
            if slot.thread is not None and slot.thread.is_alive():
                slot.thread.join(timeout=2.5)
        with self._lock:
            for slot in slots:
                self._terminate_slot_process(slot, graceful=True)
            # Drain any leftover queued items and unblock waiters.
            while True:
                try:
                    pending_item = self._pending.get_nowait()
                except queue.Empty:
                    break
                if pending_item is not None and not pending_item.done_event.is_set():
                    pending_item.outcome = ExecutionOutcome(
                        status="cancelled",
                        error_code="worker_pool_closed",
                        error_message="Worker pool closed while queued",
                        request_id=pending_item.request_id,
                    )
                    pending_item.done_event.set()

    def __enter__(self) -> "ReusableWorkerPool":
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.shutdown()


def _subprocess_worker_entry(
    handler_id: str,
    handler_version: str,
    payload: dict[str, Any],
    cancel_event: Any,
    result_queue: Any,
) -> None:
    """Single-shot spawned child entry retained strictly for baseline benchmarking."""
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


def execute_unit_spawn_once(
    *,
    handler_id: str,
    handler_version: str,
    payload: dict[str, Any],
    timeout_seconds: float = 60.0,
    external_cancel: threading.Event | None = None,
    on_progress: Callable[[int], bool] | None = None,
) -> ExecutionOutcome:
    """Execute one work unit in a brand-new spawned process (baseline comparison helper)."""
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
                    worker_pid=proc.pid,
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
                    worker_pid=proc.pid,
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
                            worker_pid=proc.pid,
                        )
                continue
            proc.join(timeout=2.0)
            if kind == "completed":
                return ExecutionOutcome(
                    status="completed",
                    output=data["output"],
                    output_sha256=data["output_sha256"],
                    duration_ms=int(data["duration_ms"]),
                    worker_pid=proc.pid,
                )
            if kind == "cancelled":
                return ExecutionOutcome(
                    status="cancelled",
                    error_code=data.get("error_code", "task_cancelled"),
                    error_message=data.get("error_message", "Execution cancelled"),
                    duration_ms=int(data.get("duration_ms", 0)),
                    worker_pid=proc.pid,
                )
            return ExecutionOutcome(
                status="failed",
                error_code=data.get("error_code", "execution_failed"),
                error_message=data.get("error_message", "Worker execution failed"),
                duration_ms=int(data.get("duration_ms", 0)),
                worker_pid=proc.pid,
            )
        proc.join(timeout=1.0)
        return ExecutionOutcome(
            status="failed",
            error_code="worker_process_crashed",
            error_message=f"Worker subprocess exited without result (exit_code={proc.exitcode})",
            duration_ms=max(0, int((time.monotonic() - start) * 1000)),
            worker_pid=proc.pid,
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


def execute_unit_isolated(
    *,
    handler_id: str,
    handler_version: str,
    payload: dict[str, Any],
    timeout_seconds: float = 60.0,
    external_cancel: threading.Event | None = None,
    on_progress: Callable[[int], bool] | None = None,
    pool: ReusableWorkerPool | None = None,
    task_id: str = "local",
    work_unit_id: str = "unit-0",
    attempt_id: str = "att-0",
) -> ExecutionOutcome:
    """Backward-compatible entry point backed by ``ReusableWorkerPool`` when supplied."""
    if pool is not None:
        return pool.submit_and_wait(
            handler_id=handler_id,
            handler_version=handler_version,
            payload=payload,
            task_id=task_id,
            work_unit_id=work_unit_id,
            attempt_id=attempt_id,
            timeout_seconds=timeout_seconds,
            external_cancel=external_cancel,
            on_progress=on_progress,
        )
    with ReusableWorkerPool(max_workers=1) as temp_pool:
        return temp_pool.submit_and_wait(
            handler_id=handler_id,
            handler_version=handler_version,
            payload=payload,
            task_id=task_id,
            work_unit_id=work_unit_id,
            attempt_id=attempt_id,
            timeout_seconds=timeout_seconds,
            external_cancel=external_cancel,
            on_progress=on_progress,
        )
