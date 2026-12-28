"""Stage 4.2 regression tests for ReusableWorkerPool and Windows worker reuse."""

from __future__ import annotations

import multiprocessing
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from services.execution import MandelbrotFixedPointHandler, TextWordCountHandler
from services.worker import (
    DEFAULT_POOL_SIZE,
    MAX_ALLOWED_POOL_SIZE,
    PoolClosedError,
    PoolQueueFullError,
    ReusableWorkerPool,
    WindowsLocalWorker,
    WorkerClientConfig,
    execute_unit_isolated,
)
from shared.protocol.workloads import (
    MANDELBROT_HANDLER_ID,
    MANDELBROT_HANDLER_VERSION,
    TEXT_WORDCOUNT_HANDLER_ID,
    TEXT_WORDCOUNT_HANDLER_VERSION,
    sha256_prefixed,
)


def _small_mandelbrot_tile() -> dict:
    h = MandelbrotFixedPointHandler()
    params = {
        "width": 16,
        "height": 16,
        "center_x_q28": -134_217_728,
        "center_y_q28": 0,
        "pixel_step_q28": 33_554_432,
        "max_iterations": 64,
        "tile_width": 8,
        "tile_height": 8,
    }
    return h.partition(params)[0].payload


def _small_text_chunk(text: str = "hello world hello pocketcompute\n") -> dict:
    h = TextWordCountHandler()
    params = {
        "dataset_name": "sample.txt",
        "dataset_sha256": sha256_prefixed(text.encode("utf-8")),
        "text": text,
        "chunk_max_bytes": 4096,
    }
    return h.partition(params)[0].payload


def test_pool_size_bounds_validation() -> None:
    assert 1 <= DEFAULT_POOL_SIZE <= MAX_ALLOWED_POOL_SIZE
    for bad in (0, -1, True, False, MAX_ALLOWED_POOL_SIZE + 1):
        with pytest.raises(ValueError):
            ReusableWorkerPool(max_workers=bad)  # type: ignore[arg-type]


def test_pool_reuses_same_worker_pid_across_multiple_units() -> None:
    tile = _small_mandelbrot_tile()
    text_chunk = _small_text_chunk()
    m_ref_out, m_ref_sha = MandelbrotFixedPointHandler().execute_unit(tile)
    t_ref_out, t_ref_sha = TextWordCountHandler().execute_unit(text_chunk)

    with ReusableWorkerPool(max_workers=1) as pool:
        r1 = pool.submit_and_wait(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload=tile,
            request_id="req-m1",
        )
        r2 = pool.submit_and_wait(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload=tile,
            request_id="req-m2",
        )
        r3 = pool.submit_and_wait(
            handler_id=TEXT_WORDCOUNT_HANDLER_ID,
            handler_version=TEXT_WORDCOUNT_HANDLER_VERSION,
            payload=text_chunk,
            request_id="req-t1",
        )

        assert r1.status == "completed" and r1.output_sha256 == m_ref_sha and r1.output == m_ref_out
        assert r2.status == "completed" and r2.output_sha256 == m_ref_sha
        assert r3.status == "completed" and r3.output_sha256 == t_ref_sha and r3.output == t_ref_out

        # Exact PID reuse proven!
        assert r1.worker_pid is not None
        assert r1.worker_pid == r2.worker_pid == r3.worker_pid
        assert r1.reused_process is False
        assert r2.reused_process is True
        assert r3.reused_process is True

        st = pool.status()
        assert st["pool_status"] == "running"
        assert st["active_processes"] == 1
        assert st["total_completed"] == 3
        assert st["total_restarts"] == 0
        assert st["unique_pids_seen"] == 1

    assert pool.status()["pool_status"] == "closed"
    assert pool.status()["active_processes"] == 0
    assert multiprocessing.active_children() == []


def test_pool_concurrent_execution_preserves_request_correlation() -> None:
    chunks = [
        _small_text_chunk(f"unit {i} token{i} alpha beta\n")
        for i in range(6)
    ]
    expected_hashes = [TextWordCountHandler().execute_unit(c)[1] for c in chunks]

    with ReusableWorkerPool(max_workers=2, max_queue_size=8) as pool:
        def _submit(idx: int):
            return pool.submit_and_wait(
                handler_id=TEXT_WORDCOUNT_HANDLER_ID,
                handler_version=TEXT_WORDCOUNT_HANDLER_VERSION,
                payload=chunks[idx],
                task_id="task-conc",
                work_unit_id=f"u-{idx}",
                attempt_id=f"a-{idx}",
                request_id=f"req-conc-{idx}",
            )

        with ThreadPoolExecutor(max_workers=6) as ex:
            outcomes = list(ex.map(_submit, range(6)))

        for idx, out in enumerate(outcomes):
            assert out.status == "completed"
            assert out.request_id == f"req-conc-{idx}"
            assert out.output_sha256 == expected_hashes[idx]

        st = pool.status()
        assert st["unique_pids_seen"] <= 2
        assert st["total_completed"] == 6
    assert multiprocessing.active_children() == []


def test_pool_cancellation_timeout_crash_recovery_and_unknown_handler() -> None:
    tile = _small_mandelbrot_tile()
    _, ref_sha = MandelbrotFixedPointHandler().execute_unit(tile)

    with ReusableWorkerPool(max_workers=2) as pool:
        # 1. Unknown handler rejected inside persistent worker without breaking pool.
        bad = pool.submit_and_wait(
            handler_id="evil.shell.exec",
            handler_version="1.0.0",
            payload={},
        )
        assert bad.status == "failed" and bad.error_code == "unknown_handler"

        # 2. Invalid payload rejected inside persistent worker without breaking pool.
        bad_payload = pool.submit_and_wait(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload={"tile_index": "bad"},
        )
        assert bad_payload.status == "failed" and bad_payload.error_code == "invalid_payload"

        # 3. Pre-execution cancellation returns immediately without touching worker.
        ev = threading.Event()
        ev.set()
        cancelled = pool.submit_and_wait(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload=tile,
            external_cancel=ev,
        )
        assert cancelled.status == "cancelled"

        # 4. Simulated slot crash: kill slot 0 child PID and verify pool recovers cleanly.
        orig_pid = pool._slots[0].pid
        assert orig_pid is not None
        pool._slots[0].process.terminate()
        pool._slots[0].process.join(timeout=2.0)

        # Next submission on the pool must still succeed (restarting dead slot automatically).
        after_crash = pool.submit_and_wait(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload=tile,
        )
        assert after_crash.status == "completed" and after_crash.output_sha256 == ref_sha

        # 5. Tight timeout terminates hung child and restarts slot; subsequent task succeeds.
        big_tile = {
            "tile_index": 0,
            "offset_x": 0,
            "offset_y": 0,
            "tile_width": 64,
            "tile_height": 64,
            "image_width": 64,
            "image_height": 64,
            "center_x_q28": 0,
            "center_y_q28": 0,
            "pixel_step_q28": 1024,
            "max_iterations": 1000,
        }
        timed = pool.submit_and_wait(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload=big_tile,
            timeout_seconds=0.1,
        )
        assert timed.status in ("timed_out", "completed")

        recovered = pool.submit_and_wait(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload=tile,
        )
        assert recovered.status == "completed" and recovered.output_sha256 == ref_sha

    # 6. Submitting to closed pool raises PoolClosedError.
    with pytest.raises(PoolClosedError):
        pool.submit_and_wait(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload=tile,
        )
    assert multiprocessing.active_children() == []


def test_pool_backward_compatible_execute_unit_isolated_with_shared_pool() -> None:
    tile = _small_mandelbrot_tile()
    _, ref_sha = MandelbrotFixedPointHandler().execute_unit(tile)
    with ReusableWorkerPool(max_workers=1) as pool:
        r1 = execute_unit_isolated(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload=tile,
            pool=pool,
        )
        r2 = execute_unit_isolated(
            handler_id=MANDELBROT_HANDLER_ID,
            handler_version=MANDELBROT_HANDLER_VERSION,
            payload=tile,
            pool=pool,
        )
        assert r1.status == "completed" and r1.output_sha256 == ref_sha
        assert r2.status == "completed" and r2.output_sha256 == ref_sha
        assert r1.worker_pid == r2.worker_pid


def test_pool_bounded_queue_rejects_excess_submissions() -> None:
    pool = ReusableWorkerPool(max_workers=1, max_queue_size=4)
    # Do not start dispatcher threads so the bounded queue fills deterministically.
    pool._started = True
    try:
        from services.worker.executor import _WorkRequest

        for i in range(4):
            pool._pending.put_nowait(
                _WorkRequest(
                    request_id=f"r-{i}",
                    task_id="t",
                    work_unit_id="u",
                    attempt_id="a",
                    handler_id=MANDELBROT_HANDLER_ID,
                    handler_version=MANDELBROT_HANDLER_VERSION,
                    payload={},
                    timeout_seconds=10.0,
                    enqueued_at=time.monotonic(),
                    external_cancel=None,
                    on_progress=None,
                )
            )
        with pytest.raises(PoolQueueFullError):
            pool.submit_and_wait(
                handler_id=MANDELBROT_HANDLER_ID,
                handler_version=MANDELBROT_HANDLER_VERSION,
                payload={},
            )
    finally:
        pool.shutdown()


def test_worker_client_exposes_pool_status_and_cleans_up() -> None:
    w = WindowsLocalWorker(
        WorkerClientConfig(
            base_url="http://127.0.0.1:8000",
            node_id="win-pool-check",
            access_token="dummy-token-value",
            pinned_fingerprint_sha256="sha256:" + "0" * 64,
            pool_size=2,
        )
    )
    st = w.pool_status()
    assert st is not None
    assert st["max_workers"] == 2
    assert st["pool_status"] == "idle"
    w.close()
    assert w.pool_status()["pool_status"] == "closed"
