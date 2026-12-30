"""Stage 4.x regression tests for HTTP 429 backoff, Retry-After, and polling fixes."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from services.coordinator.identity import CoordinatorIdentity
from services.worker.client import (
    CoordinatorIdentityError,
    OperationBackoff,
    WindowsLocalWorker,
    WorkerClientConfig,
    parse_retry_after_seconds,
)
from shared.protocol.workloads import TEXT_WORDCOUNT_HANDLER_ID, TEXT_WORDCOUNT_HANDLER_VERSION
from tools.dashboard.server import DashboardConfig, LocalWindowsWorkerController


def _make_identity() -> CoordinatorIdentity:
    return CoordinatorIdentity.generate()


def _signed_challenge_body(identity: CoordinatorIdentity, nonce: str, *, tamper: bool = False) -> dict[str, Any]:
    issued_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    sig_b64 = identity.sign_challenge("windows-coordinator", nonce, issued_at)
    if tamper:
        raw = bytearray(base64.b64decode(sig_b64))
        raw[-1] ^= 0xFF
        sig_b64 = base64.b64encode(bytes(raw)).decode("ascii")
    return {
        "coordinator_id": "windows-coordinator",
        "coordinator_public_key_spki_b64": identity.public_key_spki_b64,
        "coordinator_fingerprint_sha256": identity.fingerprint_sha256,
        "nonce": nonce,
        "issued_at_utc": issued_at,
        "signature_algorithm": "ECDSA_P256_SHA256",
        "signature_b64": sig_b64,
    }


def _wordcount_assignment(*, timeout_seconds: int = 60, lease_seconds: int = 60) -> dict[str, Any]:
    text = "hello world hello pocketcompute"
    sha = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    lease = (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return {
        "assignment": {
            "protocol_version": "1.0.0",
            "task_id": "task-wc-1",
            "work_unit_id": "unit-0",
            "attempt_id": "att-1",
            "attempt_number": 1,
            "handler_id": TEXT_WORDCOUNT_HANDLER_ID,
            "handler_version": TEXT_WORDCOUNT_HANDLER_VERSION,
            "input_sha256": sha,
            "payload": {
                "chunk_index": 0,
                "line_start": 0,
                "line_end": 1,
                "byte_offset": 0,
                "byte_length": len(text.encode("utf-8")),
                "text": text,
                "chunk_sha256": sha,
            },
            "timeout_seconds": timeout_seconds,
            "lease_expires_at": lease,
        }
    }


def _make_worker(identity: CoordinatorIdentity, **kwargs: Any) -> WindowsLocalWorker:
    cfg = WorkerClientConfig(
        base_url="http://127.0.0.1:8000",
        node_id="windows-test-1",
        access_token="tok-windows-secret-123",
        pinned_fingerprint_sha256=identity.fingerprint_sha256,
        **kwargs,
    )
    return WindowsLocalWorker(cfg)


def test_parse_retry_after_seconds_strict_and_capped() -> None:
    assert parse_retry_after_seconds("0") == 0
    assert parse_retry_after_seconds("000000000000000") == 0
    assert parse_retry_after_seconds("0000000000001") == 1
    assert parse_retry_after_seconds("5") == 5
    assert parse_retry_after_seconds(" 42 ") == 42
    assert parse_retry_after_seconds("120") == 120
    assert parse_retry_after_seconds("000000000000120") == 120
    assert parse_retry_after_seconds("999") == 120
    assert parse_retry_after_seconds("000000000000999") == 120
    assert parse_retry_after_seconds("9" * 40) == 120

    for bad in (None, "", "   ", "-1", "+5", "1.5", "5s", "Wed, 21 Oct 2015 07:28:00 GMT", "5\r\nX: y"):
        assert parse_retry_after_seconds(bad) is None, f"expected None for {bad!r}"


def test_default_poll_interval_is_two_seconds() -> None:
    identity = _make_identity()
    cfg = WorkerClientConfig(
        base_url="http://127.0.0.1:8000",
        node_id="windows-test-1",
        access_token="tok-windows-secret-123",
        pinned_fingerprint_sha256=identity.fingerprint_sha256,
    )
    assert cfg.poll_interval_seconds == 2.0


def test_operation_backoff_schedule_floor_and_strict_per_op_reset() -> None:
    now = [1000.0]
    bo = OperationBackoff(clock=lambda: now[0], jitter_fn=lambda _base: 0.0)

    for expected in (2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0):
        delay = bo.record_transient_failure("claim", retry_after_seconds=None)
        assert delay == expected
        now[0] += delay

    # Retry-After floor and 120s cap
    assert bo.record_transient_failure("challenge", retry_after_seconds=45) == 45.0
    assert bo.record_transient_failure("challenge", retry_after_seconds=500) == 120.0

    # Strict reset: challenge success must NOT reset claim backoff.
    assert bo.record_transient_failure("claim", retry_after_seconds=None) == 60.0
    bo.record_success("challenge")
    assert bo.remaining_delay("challenge") == 0.0
    assert bo.remaining_delay("claim") == 60.0

    # Resetting claim clears only claim, not result.
    assert bo.record_transient_failure("result", retry_after_seconds=None) == 2.0
    bo.record_success("claim")
    assert bo.remaining_delay("claim") == 0.0
    assert bo.remaining_delay("result") == 2.0


def test_windows_worker_429_on_claim_invalidates_cache_backs_off_and_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = _make_identity()
    worker = _make_worker(identity)
    now = [100.0]
    worker._backoff = OperationBackoff(clock=lambda: now[0], jitter_fn=lambda _b: 0.0)

    calls: list[str] = []
    claim_count = 0

    def fake_http(method: str, path: str, *, body: dict[str, Any] | None = None, bearer_token: str | None = None):
        nonlocal claim_count
        calls.append(path)
        if path == "/api/v1/auth/challenge":
            assert body is not None
            return 200, _signed_challenge_body(identity, str(body["nonce"])), None
        if path.endswith("/handlers"):
            return 200, {"accepted_handlers": []}, None
        if path == "/api/v1/work/claim":
            claim_count += 1
            if claim_count == 1:
                return 429, {"error": {"code": "rate_limit_exceeded"}}, 7
            return 200, {"assignment": None}, None
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(worker, "_http_json_full", fake_http)
    try:
        # First call: challenge OK -> handlers OK -> claim 429.
        res1 = worker.run_once()
        assert res1 is None
        assert worker._last_verified_at is None  # cache MUST be invalidated on 429!
        assert worker._backoff.remaining_delay("claim") == 7.0
        # Challenge success must NOT clear claim backoff.
        worker.verify_coordinator_identity()
        assert worker._backoff.remaining_delay("claim") == 7.0

        # Before backoff expires, run_once does NOT hit claim or challenge.
        calls_before = len(calls)
        assert worker.run_once() is None
        assert len(calls) == calls_before

        # Advance past backoff -> re-verifies identity and empty 200 OK claim resets claim backoff.
        now[0] += 7.0
        assert worker.run_once() is None
        assert worker._backoff.remaining_delay("claim") == 0.0
        assert calls[-2:] == ["/api/v1/auth/challenge", "/api/v1/work/claim"]
    finally:
        worker.close()


def test_windows_worker_429_on_result_retries_same_payload_and_handles_duplicate(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = _make_identity()
    worker = _make_worker(identity, use_spawn_once_baseline=True)
    now = [200.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    worker._backoff = OperationBackoff(clock=lambda: now[0], jitter_fn=lambda _b: 0.0)
    waited: list[float] = []
    worker._wait_fn = lambda secs: (waited.append(secs), now.__setitem__(0, now[0] + secs), False)[2]

    result_bodies: list[dict[str, Any]] = []
    calls: list[str] = []

    def fake_http(method: str, path: str, *, body: dict[str, Any] | None = None, bearer_token: str | None = None):
        calls.append(path)
        if path == "/api/v1/auth/challenge":
            assert body is not None
            return 200, _signed_challenge_body(identity, str(body["nonce"])), None
        if path.endswith("/handlers"):
            return 200, {"accepted_handlers": []}, None
        if path == "/api/v1/work/claim":
            return 200, _wordcount_assignment(), None
        if path == "/api/v1/work/progress":
            return 429, {"error": {"code": "rate_limit_exceeded"}}, 0
        if path == "/api/v1/work/result":
            assert body is not None
            result_bodies.append(json.loads(json.dumps(body)))
            if len(result_bodies) == 1:
                return 429, {"error": {"code": "rate_limit_exceeded"}}, 0
            return 200, {"accepted": False, "task_status": "COMPLETED", "unit_status": "COMPLETED", "message": "duplicate_result"}, None
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(worker, "_http_json_full", fake_http)
    try:
        res = worker.run_once()
        assert res is not None
        assert res["task_status"] == "COMPLETED"
        assert len(result_bodies) == 2
        assert result_bodies[0] == result_bodies[1]
        assert result_bodies[0]["status"] == "completed"
        assert 2.0 in waited
    finally:
        worker.close()


def test_windows_worker_429_on_challenge_handlers_heartbeat_and_bad_sig(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = _make_identity()
    worker = _make_worker(identity)
    now = [300.0]
    worker._backoff = OperationBackoff(clock=lambda: now[0], jitter_fn=lambda _b: 0.0)
    waited: list[float] = []
    worker._wait_fn = lambda secs: (waited.append(secs), now.__setitem__(0, now[0] + secs), False)[2]

    mode = {"step": "challenge_429"}

    def fake_http(method: str, path: str, *, body: dict[str, Any] | None = None, bearer_token: str | None = None):
        step = mode["step"]
        if path == "/api/v1/auth/challenge":
            assert body is not None
            if step == "challenge_429":
                return 429, {"error": {"code": "rate_limit_exceeded"}}, 9
            if step == "bad_sig":
                return 200, _signed_challenge_body(identity, str(body["nonce"]), tamper=True), None
            return 200, _signed_challenge_body(identity, str(body["nonce"])), None
        if path.endswith("/heartbeat"):
            return 429, {"error": {"code": "rate_limit_exceeded"}}, 6
        if path.endswith("/handlers"):
            return 429, {"error": {"code": "rate_limit_exceeded"}}, 8
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(worker, "_http_json_full", fake_http)
    try:
        # challenge 429 backs off and run_once returns None without raising
        assert worker.run_once() is None
        assert worker._backoff.remaining_delay("challenge") == 9.0
        assert worker._last_verified_at is None

        # heartbeat 429 does not raise out of run_loop helper
        now[0] += 9.0
        mode["step"] = "hb_429"
        worker.verify_coordinator_identity()
        assert worker.send_heartbeat("available") is False
        assert worker._backoff.remaining_delay("heartbeat") == 6.0

        # handlers 429 backs off without raising (after heartbeat cooldown expires)
        now[0] += 6.0
        mode["step"] = "handlers_429"
        assert worker.register_handlers() is None
        assert worker._backoff.remaining_delay("handlers") == 8.0

        # bad signature STILL raises CoordinatorIdentityError!
        mode["step"] = "bad_sig"
        with pytest.raises(CoordinatorIdentityError):
            worker.verify_coordinator_identity(force=True)
    finally:
        worker.close()


def test_windows_worker_run_loop_cancels_promptly_during_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = _make_identity()
    worker = _make_worker(identity)
    entered_backoff = threading.Event()
    real_wait = worker.stop_event.wait

    def tracking_wait(timeout: float | None = None) -> bool:
        entered_backoff.set()
        return real_wait(timeout)

    monkeypatch.setattr(worker.stop_event, "wait", tracking_wait)

    def fake_http(method: str, path: str, *, body: dict[str, Any] | None = None, bearer_token: str | None = None):
        if path == "/api/v1/auth/challenge":
            assert body is not None
            return 200, _signed_challenge_body(identity, str(body["nonce"])), None
        if path.endswith("/heartbeat"):
            return 200, {"node_id": "windows-test-1"}, None
        if path.endswith("/handlers"):
            return 200, {"accepted_handlers": []}, None
        if path == "/api/v1/work/claim":
            return 429, {"error": {"code": "rate_limit_exceeded"}}, 60
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(worker, "_http_json_full", fake_http)
    thread = threading.Thread(target=worker.run_loop, daemon=True)
    thread.start()
    assert entered_backoff.wait(timeout=5.0), "worker never entered backoff wait"
    worker.stop_event.set()
    start = time.monotonic()
    thread.join(timeout=2.0)
    elapsed = time.monotonic() - start
    worker.close()
    assert not thread.is_alive()
    assert elapsed < 1.5


def test_dashboard_controller_uses_config_poll_interval_and_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = _make_identity()
    worker = _make_worker(identity, poll_interval_seconds=2.5)
    waits: list[float] = []
    count = 0

    def fake_wait(timeout: float | None = None) -> bool:
        nonlocal count
        waits.append(float(timeout or 0.0))
        count += 1
        if count >= 2:
            worker.stop_event.set()
            return True
        return False

    monkeypatch.setattr(worker.stop_event, "wait", fake_wait)
    monkeypatch.setattr(worker, "send_heartbeat", lambda _s="available": True)
    monkeypatch.setattr(worker, "register_handlers", lambda: {"accepted_handlers": []})
    monkeypatch.setattr(worker, "run_once", lambda: None)

    controller = LocalWindowsWorkerController(DashboardConfig())
    controller._run_loop(worker)
    assert waits[0] >= 2.5

    # Now verify backoff overrides poll interval when > poll_interval_seconds
    waits.clear()
    count = 0
    worker.stop_event.clear()
    worker._backoff.record_transient_failure("claim", retry_after_seconds=9)
    controller._run_loop(worker)
    assert waits[0] >= 8.5


def test_windows_heartbeats_continue_during_result_retry_and_cancel_stops_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = _make_identity()
    worker = _make_worker(identity)
    mono = [100.0]
    heartbeats: list[str] = []

    monkeypatch.setattr(time, "monotonic", lambda: mono[0])
    worker._last_heartbeat_mono = 85.0  # already 15s since last heartbeat
    monkeypatch.setattr(worker, "send_heartbeat", lambda status="available": (heartbeats.append(status), setattr(worker, "_last_heartbeat_mono", mono[0]), True)[2])

    def fake_wait(secs: float) -> bool:
        mono[0] += secs
        return False

    worker._wait_fn = fake_wait
    cancelled = worker._wait_with_heartbeat(32.0, status_during_wait="busy")
    assert cancelled is False
    # At t=100 (due immediately), t=115, t=130 -> 3 heartbeats kept alive during 32s wait.
    assert len(heartbeats) >= 2
    assert all(s == "busy" for s in heartbeats)

    # Shutdown cancels wait immediately (event-driven, zero fixed sleep).
    entered_wait = threading.Event()
    worker._wait_fn = lambda s: (entered_wait.set(), worker.stop_event.wait(s))[1]
    worker.stop_event.clear()
    worker._last_heartbeat_mono = mono[0]
    t = threading.Thread(target=lambda: (entered_wait.wait(timeout=5.0), worker.stop_event.set()), daemon=True)
    t.start()
    start_real = __import__("time").perf_counter()
    assert worker._wait_with_heartbeat(60.0) is True
    assert (__import__("time").perf_counter() - start_real) < 1.5


def test_windows_failing_heartbeat_does_not_spin_and_obeys_absolute_wait_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = _make_identity()
    worker = _make_worker(identity)
    mono = [200.0]
    hb_attempts: list[float] = []

    monkeypatch.setattr(time, "monotonic", lambda: mono[0])
    worker._last_heartbeat_mono = 185.0  # due immediately at t=200

    def slow_failing_hb(_status: str = "available") -> bool:
        hb_attempts.append(mono[0])
        mono[0] += 5.0  # simulate 5s timeout inside send_heartbeat
        raise urllib.error.URLError("temporary network glitch")

    monkeypatch.setattr(worker, "send_heartbeat", slow_failing_hb)
    worker._wait_fn = lambda secs: (mono.__setitem__(0, mono[0] + secs), False)[1]

    cancelled = worker._wait_with_heartbeat(20.0, status_during_wait="busy")
    assert cancelled is False
    # Must NOT overrun wait deadline (200 + 20 = 220s) even though send_heartbeat spent 5s.
    assert mono[0] <= 220.5
    # Must NOT spin every 1s on failing heartbeat (at most 2 attempts over 20s at 15s spacing!).
    assert len(hb_attempts) <= 2, f"hb_attempts={hb_attempts}"


def test_windows_heartbeat_401_or_identity_error_ends_result_retry_without_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = _make_identity()
    for exc_factory in (
        lambda: CoordinatorIdentityError("pin mismatch"),
        lambda: RuntimeError("Heartbeat failed with HTTP 401"),
    ):
        worker = _make_worker(identity)
        mono = [300.0]
        monkeypatch.setattr(time, "monotonic", lambda: mono[0])
        worker._last_heartbeat_mono = 280.0  # due immediately
        monkeypatch.setattr(worker, "verify_coordinator_identity", lambda force=False: None)
        monkeypatch.setattr(worker, "send_heartbeat", lambda _s="available", ef=exc_factory: (_ for _ in ()).throw(ef()))
        monkeypatch.setattr(worker, "_http_json_full", lambda *_a, **_kw: (429, {"error": {"code": "rate_limit_exceeded"}}, 20))
        worker._wait_fn = lambda secs: (mono.__setitem__(0, mono[0] + secs), False)[1]

        assignment = {"task_id": "t1", "work_unit_id": "u1"}
        body = {"status": "completed", "task_id": "t1", "work_unit_id": "u1"}
        hb_calls: list[int] = []
        orig_hb = worker.send_heartbeat
        monkeypatch.setattr(worker, "send_heartbeat", lambda _s="available": (hb_calls.append(1), orig_hb(_s))[1])
        res = worker._submit_result_with_retry(assignment=assignment, body=body, deadline_mono=400.0)
        assert res is None
        assert len(hb_calls) == 1, f"expected immediate abort on auth/identity failure, got {len(hb_calls)} heartbeats"
        assert worker._last_verified_at is None


def test_windows_result_deadline_immune_to_local_clock_skew() -> None:
    from email.utils import format_datetime

    identity = _make_identity()
    worker = _make_worker(identity)
    server_now = datetime(2026, 12, 28, 14, 0, 0, tzinfo=timezone.utc)
    server_date = format_datetime(server_now, usegmt=True)

    # Even if lease is 10 years in the past relative to local PC clock, server Date anchors it to 30s!
    assignment_30s = {
        "lease_expires_at": (server_now + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "deadline_at": (server_now + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }
    start_mono = 500.0
    deadline = worker._result_deadline_monotonic(assignment_30s, start_mono, 120.0, server_date_header=server_date)
    assert deadline == pytest.approx(530.0, abs=0.5)

    # If lease is larger than timeout_seconds, clamp to timeout_seconds so we don't run too long.
    assignment_huge = {
        "lease_expires_at": (server_now + timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }
    deadline_clamped = worker._result_deadline_monotonic(assignment_huge, start_mono, 60.0, server_date_header=server_date)
    assert deadline_clamped == pytest.approx(560.0, abs=0.5)

    # Without server Date header, fall back cleanly to start_mono + timeout_seconds.
    deadline_fallback = worker._result_deadline_monotonic(assignment_30s, start_mono, 45.0, server_date_header=None)
    assert deadline_fallback == pytest.approx(545.0, abs=0.01)


def test_operation_backoff_respects_short_retry_after_on_first_failure_and_keeps_shared_cooldown() -> None:
    now = [1000.0]
    bo = OperationBackoff(clock=lambda: now[0], jitter_fn=lambda _base: 0.0)

    # First failure with explicit Retry-After: 1 respects 1s (no unnecessary 2s floor).
    d1 = bo.record_transient_failure("progress", retry_after_seconds=1)
    assert d1 == 1.0
    assert bo.shared_cooldown_remaining() == 1.0

    # Strict reset: challenge success must NOT clear shared cooldown set by progress 429.
    bo.record_success("challenge")
    assert bo.shared_cooldown_remaining() == 1.0

    # Second failure on same op still grows exponentially even when server says Retry-After: 1.
    now[0] += 1.0
    d2 = bo.record_transient_failure("progress", retry_after_seconds=1)
    assert d2 == 4.0
    assert bo.shared_cooldown_remaining() == 4.0


def test_windows_worker_throttles_fast_progress_and_honors_shared_cooldown_before_challenge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = _make_identity()
    worker = _make_worker(identity, use_spawn_once_baseline=True, progress_min_interval_seconds=0.5)
    now = [500.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    worker._backoff = OperationBackoff(clock=lambda: now[0], jitter_fn=lambda _b: 0.0)
    waited: list[float] = []
    worker._wait_fn = lambda secs: (waited.append(secs), now.__setitem__(0, now[0] + secs), False)[2]

    calls: list[tuple[str, float]] = []

    def fake_http(method: str, path: str, *, body: dict[str, Any] | None = None, bearer_token: str | None = None):
        calls.append((path, now[0]))
        if path == "/api/v1/auth/challenge":
            assert body is not None
            return 200, _signed_challenge_body(identity, str(body["nonce"])), None
        if path.endswith("/handlers"):
            return 200, {"accepted_handlers": []}, None
        if path == "/api/v1/work/claim":
            return 200, _wordcount_assignment(), None
        if path == "/api/v1/work/progress":
            return 200, {"cancelled": False}, None
        if path == "/api/v1/work/result":
            return 200, {"accepted": True, "task_status": "COMPLETED", "unit_status": "COMPLETED"}, None
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(worker, "_http_json_full", fake_http)
    try:
        # Fast unit completes in <0.5s -> zero redundant /api/v1/work/progress calls!
        res = worker.run_once()
        assert res is not None
        assert all(p != "/api/v1/work/progress" for p, _ in calls)

        # Shared cooldown set by a progress 429 delays follow-up challenge/claim/result until elapsed.
        worker.invalidate_verification_cache()
        worker._backoff.record_transient_failure("progress", retry_after_seconds=1)
        calls.clear()
        assert worker.run_once() is None
        assert calls == []
        assert worker.pending_backoff_seconds() == 1.0
    finally:
        worker.close()

