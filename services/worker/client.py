"""Loopback HTTP client for the standalone Windows local CPU worker (Stage 4)."""

from __future__ import annotations

import base64
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import random
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlparse

from services.coordinator.identity import verify_challenge_signature
from services.execution import HandlerRegistry, build_default_registry
from shared.protocol.models import PROTOCOL_VERSION

from .executor import (
    DEFAULT_POOL_SIZE,
    ExecutionOutcome,
    ReusableWorkerPool,
    execute_unit_isolated,
    execute_unit_spawn_once,
)

logger = logging.getLogger(__name__)
_MAX_RESPONSE_BYTES = 64 * 1024
_MAX_CHALLENGE_SKEW_SECONDS = 300.0
MAX_RETRY_AFTER_SECONDS = 120
_BACKOFF_DELAYS_SECONDS: tuple[float, ...] = (2.0, 4.0, 8.0, 16.0, 32.0, 60.0)


def parse_retry_after_seconds(raw: str | None) -> int | None:
    """Strictly parse HTTP Retry-After header as non-negative integer seconds capped at 120."""
    if raw is None or not isinstance(raw, str):
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    trimmed = raw.strip()
    if not trimmed or not all("0" <= ch <= "9" for ch in trimmed):
        return None
    digits = trimmed.lstrip("0") or "0"
    if len(digits) > 12:
        return MAX_RETRY_AFTER_SECONDS
    return min(int(digits), MAX_RETRY_AFTER_SECONDS)


def is_transient_http_status(status_code: int) -> bool:
    return status_code in (0, 408, 425, 429) or status_code >= 500


class OperationBackoff:
    """Thread-safe per-operation exponential backoff (2, 4, 8, 16, 32, 60 s + jitter).

    A successful response resets ONLY the operation that succeeded.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        jitter_fn: Callable[[float], float] | None = None,
    ) -> None:
        self._clock = clock
        self._jitter_fn = jitter_fn or (lambda base: random.uniform(0.0, min(1.0, base * 0.25)))
        self._lock = threading.Lock()
        self._states: dict[str, tuple[int, float]] = {}
        self._shared_cooldown_until: float = 0.0

    def record_transient_failure(
        self,
        operation: str,
        retry_after_seconds: int | None = None,
    ) -> float:
        now = self._clock()
        with self._lock:
            failures, _ = self._states.get(operation, (0, 0.0))
            base = _BACKOFF_DELAYS_SECONDS[min(failures, len(_BACKOFF_DELAYS_SECONDS) - 1)]
            jitter = max(0.0, float(self._jitter_fn(base)))
            delay = base + jitter
            if retry_after_seconds is not None:
                clamped = max(0, min(int(retry_after_seconds), MAX_RETRY_AFTER_SECONDS))
                if failures == 0 and clamped > 0 and float(clamped) < delay:
                    # Respect an explicit positive Retry-After shorter than 2s on the first failure.
                    delay = float(clamped) + max(0.0, float(self._jitter_fn(float(clamped))))
                else:
                    delay = max(delay, float(clamped))
            until = now + delay
            self._states[operation] = (min(failures + 1, 1000), until)
            self._shared_cooldown_until = max(self._shared_cooldown_until, until)
            return delay

    def record_success(self, operation: str) -> None:
        with self._lock:
            self._states.pop(operation, None)

    def shared_cooldown_remaining(self) -> float:
        now = self._clock()
        with self._lock:
            return max(0.0, self._shared_cooldown_until - now)

    def remaining_delay(self, operation: str) -> float:
        now = self._clock()
        with self._lock:
            entry = self._states.get(operation)
            if entry is None:
                return 0.0
            return max(0.0, entry[1] - now)

    def max_remaining_delay(self, operations: tuple[str, ...]) -> float:
        now = self._clock()
        with self._lock:
            best = 0.0
            for op in operations:
                entry = self._states.get(op)
                if entry is not None:
                    best = max(best, entry[1] - now)
            return best


class CoordinatorIdentityError(RuntimeError):
    """Raised when coordinator identity verification or pin validation fails."""


class _TransientChallengeError(RuntimeError):
    """Internal signal for transient HTTP failures on /api/v1/auth/challenge."""


@dataclass(frozen=True)
class WorkerClientConfig:
    base_url: str
    node_id: str
    access_token: str
    pinned_fingerprint_sha256: str
    expected_coordinator_id: str = "windows-coordinator"
    poll_interval_seconds: float = 2.0
    request_timeout_seconds: float = 10.0
    progress_min_interval_seconds: float = 0.5
    pool_size: int = DEFAULT_POOL_SIZE
    use_spawn_once_baseline: bool = False

    def __post_init__(self) -> None:
        parsed = urlparse(self.base_url.strip())
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise ValueError("WindowsLocalWorker only supports loopback http:// coordinator URLs")
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("Coordinator URL must not include userinfo, query, or fragment")
        if not self.access_token or any(ch in self.access_token for ch in ("\r", "\n")):
            raise ValueError("Invalid worker access token")
        if not self.pinned_fingerprint_sha256.startswith("sha256:") or len(self.pinned_fingerprint_sha256) != 71:
            raise ValueError("pinned_fingerprint_sha256 must be 'sha256:<64 hex>'")


class WindowsLocalWorker:
    """Executes allow-listed CPU work units in isolated child processes."""

    def __init__(
        self,
        config: WorkerClientConfig,
        *,
        registry: HandlerRegistry | None = None,
        pool: ReusableWorkerPool | None = None,
    ) -> None:
        self.config = config
        self.registry = registry if registry is not None else build_default_registry()
        self.stop_event = threading.Event()
        self.handlers_registered = False
        self._last_verified_at: float | None = None
        self._verify_cache_seconds = 30.0
        self._last_heartbeat_mono: float = 0.0
        self._last_server_date: str | None = None
        self._backoff = OperationBackoff()
        self._wait_fn: Callable[[float], bool] = self.stop_event.wait
        self._owns_pool = pool is None and not config.use_spawn_once_baseline
        self._pool: ReusableWorkerPool | None = (
            None
            if config.use_spawn_once_baseline
            else (pool if pool is not None else ReusableWorkerPool(max_workers=config.pool_size))
        )

    def pool_status(self) -> dict[str, Any] | None:
        """Return live reusable pool telemetry, or None in spawn-once baseline mode."""
        return self._pool.status() if self._pool is not None else None

    def start_pool(self) -> None:
        if self._pool is not None:
            self._pool.start()

    def close(self) -> None:
        """Gracefully shut down any owned worker pool and clear challenge cache."""
        self.stop_event.set()
        self.invalidate_verification_cache()
        if self._owns_pool and self._pool is not None:
            self._pool.shutdown()

    def invalidate_verification_cache(self) -> None:
        """Clear the bounded execution-loop challenge cache on disconnect, failure, or stop."""
        self._last_verified_at = None

    def pending_backoff_seconds(self, operations: tuple[str, ...] = ("challenge", "handlers", "claim")) -> float:
        return max(
            self._backoff.max_remaining_delay(operations),
            self._backoff.shared_cooldown_remaining(),
        )

    def recommended_wait_seconds(self) -> float:
        return max(self.config.poll_interval_seconds, self.pending_backoff_seconds())

    def _http_json_full(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        bearer_token: str | None = None,
    ) -> tuple[int, dict[str, Any], int | None]:
        url = self.config.base_url.rstrip("/") + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if bearer_token is not None:
            headers["Authorization"] = f"Bearer {bearer_token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        self._last_server_date = None
        try:
            with urllib.request.urlopen(req, timeout=self.config.request_timeout_seconds) as resp:
                self._last_server_date = resp.headers.get("Date") if resp.headers else None
                raw = resp.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    self.invalidate_verification_cache()
                    raise RuntimeError("Coordinator response exceeded size limit")
                return resp.status, (json.loads(raw.decode("utf-8")) if raw else {}), None
        except urllib.error.HTTPError as exc:
            self._last_server_date = exc.headers.get("Date") if exc.headers else None
            if exc.code in (401, 403) or is_transient_http_status(exc.code):
                self.invalidate_verification_cache()
            retry_after = parse_retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None)
            raw = exc.read(_MAX_RESPONSE_BYTES)
            parsed = {}
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                pass
            return exc.code, parsed, retry_after
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            self.invalidate_verification_cache()
            raise

    def _http_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        bearer_token: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        status, data, _ = self._http_json_full(method, path, body=body, bearer_token=bearer_token)
        return status, data

    def verify_coordinator_identity(self, *, force: bool = False) -> None:
        """Verify ECDSA P-256 challenge signature & pinned SPKI fingerprint before sending bearer token."""
        if (
            not force
            and self._last_verified_at is not None
            and (time.monotonic() - self._last_verified_at) < self._verify_cache_seconds
        ):
            return
        nonce = secrets.token_hex(32)
        status, data, retry_after = self._http_json_full("POST", "/api/v1/auth/challenge", body={"nonce": nonce})
        if status != 200:
            self.invalidate_verification_cache()
            if is_transient_http_status(status):
                self._backoff.record_transient_failure("challenge", retry_after_seconds=retry_after)
                raise _TransientChallengeError(f"Challenge endpoint transiently returned HTTP {status}")
            raise CoordinatorIdentityError(f"Challenge endpoint returned HTTP {status}")
        if data.get("coordinator_id") != self.config.expected_coordinator_id:
            self.invalidate_verification_cache()
            raise CoordinatorIdentityError("Coordinator ID mismatch")
        if data.get("nonce") != nonce:
            self.invalidate_verification_cache()
            raise CoordinatorIdentityError("Challenge nonce mismatch")
        if data.get("signature_algorithm") != "ECDSA_P256_SHA256":
            self.invalidate_verification_cache()
            raise CoordinatorIdentityError("Unsupported signature algorithm")
        spki_b64 = str(data.get("coordinator_public_key_spki_b64") or "")
        fp = str(data.get("coordinator_fingerprint_sha256") or "")
        sig_b64 = str(data.get("signature_b64") or "")
        issued_at = str(data.get("issued_at_utc") or "")
        try:
            spki_der = base64.b64decode(spki_b64.encode("ascii"), validate=True)
        except Exception as exc:
            self.invalidate_verification_cache()
            raise CoordinatorIdentityError("Invalid coordinator SPKI encoding") from exc
        computed_fp = "sha256:" + hashlib.sha256(spki_der).hexdigest()
        if computed_fp != fp or not secrets.compare_digest(fp, self.config.pinned_fingerprint_sha256):
            self.invalidate_verification_cache()
            raise CoordinatorIdentityError("Coordinator fingerprint mismatch; refusing to send credentials")
        try:
            issued_dt = datetime.fromisoformat(issued_at.replace("Z", "+00:00"))
        except ValueError as exc:
            self.invalidate_verification_cache()
            raise CoordinatorIdentityError("Invalid challenge timestamp") from exc
        if abs((datetime.now(timezone.utc) - issued_dt).total_seconds()) > _MAX_CHALLENGE_SKEW_SECONDS:
            self.invalidate_verification_cache()
            raise CoordinatorIdentityError("Challenge timestamp outside allowed clock skew")
        if not verify_challenge_signature(spki_b64, self.config.expected_coordinator_id, nonce, issued_at, sig_b64):
            self.invalidate_verification_cache()
            raise CoordinatorIdentityError("Coordinator challenge signature verification failed")
        self._last_verified_at = time.monotonic()
        # Strict reset rule: challenge success resets ONLY challenge backoff.
        self._backoff.record_success("challenge")

    def register_handlers(self) -> dict[str, Any] | None:
        if self._backoff.remaining_delay("handlers") > 0.0 or self._backoff.shared_cooldown_remaining() > 0.0:
            return None
        try:
            self.verify_coordinator_identity()
        except _TransientChallengeError as exc:
            logger.warning("Handler registration deferred due to challenge error: %s", exc)
            return None
        refs = [r.model_dump(mode="json") for r in self.registry.refs()]
        status, data, retry_after = self._http_json_full(
            "PUT",
            f"/api/v1/nodes/{self.config.node_id}/handlers",
            body={"protocol_version": PROTOCOL_VERSION, "handlers": refs},
            bearer_token=self.config.access_token,
        )
        if status != 200:
            if is_transient_http_status(status):
                self.invalidate_verification_cache()
                delay_s = self._backoff.record_transient_failure("handlers", retry_after_seconds=retry_after)
                logger.warning("Handler registration returned HTTP %s; backing off %.2fs", status, delay_s)
                return None
            raise RuntimeError(f"Handler registration failed with HTTP {status}")
        self._backoff.record_success("handlers")
        self.handlers_registered = True
        return data

    def send_heartbeat(self, status_value: str = "available") -> bool:
        if self._backoff.remaining_delay("heartbeat") > 0.0 or self._backoff.shared_cooldown_remaining() > 0.0:
            return False
        try:
            self.verify_coordinator_identity()
        except _TransientChallengeError as exc:
            logger.warning("Heartbeat deferred due to challenge error: %s", exc)
            return False
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        status, _, retry_after = self._http_json_full(
            "POST",
            f"/api/v1/nodes/{self.config.node_id}/heartbeat",
            body={
                "message_id": f"hb-{secrets.token_hex(12)}",
                "protocol_version": PROTOCOL_VERSION,
                "timestamp_utc": now_iso,
                "type": "heartbeat",
                "payload": {"status": status_value, "sent_at": now_iso},
            },
            bearer_token=self.config.access_token,
        )
        if status != 200:
            if is_transient_http_status(status):
                self.invalidate_verification_cache()
                delay_s = self._backoff.record_transient_failure("heartbeat", retry_after_seconds=retry_after)
                logger.warning("Heartbeat returned HTTP %s; backing off %.2fs", status, delay_s)
                return False
            raise RuntimeError(f"Heartbeat failed with HTTP {status}")
        self._backoff.record_success("heartbeat")
        self._last_heartbeat_mono = time.monotonic()
        return True

    def _wait_with_heartbeat(self, wait_seconds: float, *, status_during_wait: str = "busy") -> bool:
        """Wait cancellably up to an absolute deadline while keeping 15s heartbeats alive.

        Propagates CoordinatorIdentityError and non-transient RuntimeError (e.g., HTTP 401/403)
        so callers abort retry cleanly without spinning or crashing run_loop().
        """
        heartbeat_interval = 15.0
        now = time.monotonic()
        wait_deadline = now + max(0.0, wait_seconds)
        next_hb_at = (
            self._last_heartbeat_mono + heartbeat_interval
            if self._last_heartbeat_mono > 0.0
            else now + heartbeat_interval
        )
        while True:
            if self.stop_event.is_set():
                return True
            now = time.monotonic()
            remaining = wait_deadline - now
            if remaining <= 0.0:
                return self.stop_event.is_set()
            if now >= next_hb_at:
                hb_backoff = self._backoff.remaining_delay("heartbeat")
                if hb_backoff == 0.0:
                    try:
                        sent = self.send_heartbeat(status_during_wait)
                    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                        logger.warning("Heartbeat failed during result retry wait: %s", exc)
                        sent = False
                    now = time.monotonic()
                    remaining = wait_deadline - now
                    if remaining <= 0.0:
                        return self.stop_event.is_set()
                    if sent:
                        next_hb_at = now + heartbeat_interval
                    else:
                        next_hb_at = now + max(heartbeat_interval, self._backoff.remaining_delay("heartbeat"))
                else:
                    next_hb_at = now + hb_backoff
            until_hb = max(0.0, next_hb_at - time.monotonic())
            slice_s = min(remaining, until_hb) if until_hb > 0.0 else min(remaining, heartbeat_interval)
            if self._wait_fn(slice_s):
                return True

    def _result_deadline_monotonic(
        self,
        assignment: dict[str, Any],
        start_mono: float,
        timeout_seconds: float,
        server_date_header: str | None = None,
    ) -> float:
        max_timeout = max(1.0, float(timeout_seconds))
        fallback = start_mono + max_timeout
        if not isinstance(server_date_header, str) or not server_date_header.strip():
            return fallback
        try:
            server_now = parsedate_to_datetime(server_date_header.strip())
            if server_now.tzinfo is None:
                server_now = server_now.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return fallback
        candidates = [fallback]
        for key in ("lease_expires_at", "deadline_at"):
            raw = assignment.get(key)
            if isinstance(raw, str) and raw.strip():
                try:
                    dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    remaining = max(0.0, (dt - server_now).total_seconds())
                    candidates.append(start_mono + min(remaining, max_timeout))
                except ValueError:
                    pass
        return min(candidates)

    def _submit_result_with_retry(
        self,
        *,
        assignment: dict[str, Any],
        body: dict[str, Any],
        deadline_mono: float,
    ) -> dict[str, Any] | None:
        task_id = str(assignment["task_id"])
        work_unit_id = str(assignment["work_unit_id"])
        def _wait_for_retry(seconds: float) -> bool:
            try:
                return self._wait_with_heartbeat(seconds)
            except (CoordinatorIdentityError, RuntimeError) as exc:
                self.invalidate_verification_cache()
                logger.warning("Aborting result retry after auth/identity failure during heartbeat: %s", exc)
                return True

        while not self.stop_event.is_set():
            shared_wait = self._backoff.shared_cooldown_remaining()
            if shared_wait > 0.0:
                if time.monotonic() + shared_wait >= deadline_mono:
                    logger.warning("Result retry window expired during shared cooldown task_id=%s unit_id=%s", task_id, work_unit_id)
                    return None
                if _wait_for_retry(shared_wait):
                    return None
                continue
            challenge_wait = self._backoff.remaining_delay("challenge")
            if challenge_wait > 0.0:
                if time.monotonic() + challenge_wait >= deadline_mono:
                    logger.warning("Result retry window expired during challenge backoff task_id=%s unit_id=%s", task_id, work_unit_id)
                    return None
                if _wait_for_retry(challenge_wait):
                    return None
                continue
            try:
                self.verify_coordinator_identity()
            except _TransientChallengeError:
                wait_s = self._backoff.remaining_delay("challenge")
                if wait_s <= 0.0:
                    wait_s = self._backoff.record_transient_failure("challenge")
                if time.monotonic() + wait_s >= deadline_mono:
                    logger.warning("Result retry window expired verifying coordinator task_id=%s unit_id=%s", task_id, work_unit_id)
                    return None
                if _wait_for_retry(wait_s):
                    return None
                continue

            result_wait = self._backoff.remaining_delay("result")
            if result_wait > 0.0:
                if time.monotonic() + result_wait >= deadline_mono:
                    logger.warning("Result retry window expired during result backoff task_id=%s unit_id=%s", task_id, work_unit_id)
                    return None
                if _wait_for_retry(result_wait):
                    return None
                continue

            try:
                r_status, r_data, retry_after = self._http_json_full(
                    "POST",
                    "/api/v1/work/result",
                    body=body,
                    bearer_token=self.config.access_token,
                )
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                self.invalidate_verification_cache()
                wait_s = self._backoff.record_transient_failure("result")
                if time.monotonic() + wait_s >= deadline_mono:
                    logger.warning("Result retry window expired after transport error task_id=%s unit_id=%s", task_id, work_unit_id)
                    return None
                if _wait_for_retry(wait_s):
                    return None
                continue

            if r_status == 200:
                self._backoff.record_success("result")
                if r_data.get("message") == "duplicate_result":
                    logger.info("Result already delivered (duplicate_result) task_id=%s unit_id=%s", task_id, work_unit_id)
                return r_data
            if is_transient_http_status(r_status):
                self.invalidate_verification_cache()
                wait_s = self._backoff.record_transient_failure("result", retry_after_seconds=retry_after)
                if time.monotonic() + wait_s >= deadline_mono:
                    logger.warning("Result retry window expired after HTTP %s task_id=%s unit_id=%s", r_status, task_id, work_unit_id)
                    return None
                logger.warning("Result submit returned HTTP %s; retrying in %.2fs", r_status, wait_s)
                if _wait_for_retry(wait_s):
                    return None
                continue
            if r_status in (401, 403):
                self.invalidate_verification_cache()
            raise RuntimeError(f"Result submission failed with HTTP {r_status}")
        return None

    def run_once(self) -> dict[str, Any] | None:
        """Claim and execute at most one work unit. Returns submission summary or None."""
        if (
            self._backoff.shared_cooldown_remaining() > 0.0
            or self._backoff.remaining_delay("challenge") > 0.0
            or self._backoff.remaining_delay("claim") > 0.0
        ):
            return None
        try:
            self.verify_coordinator_identity()
        except _TransientChallengeError as exc:
            logger.warning("Work cycle deferred due to challenge error: %s", exc)
            return None
        if not self.handlers_registered:
            if self.register_handlers() is None:
                return None
        refs = [r.model_dump(mode="json") for r in self.registry.refs()]
        status, claim_data, retry_after = self._http_json_full(
            "POST",
            "/api/v1/work/claim",
            body={
                "protocol_version": PROTOCOL_VERSION,
                "supported_handlers": refs,
                "worker_role_tag": "windows",
            },
            bearer_token=self.config.access_token,
        )
        claim_server_date = self._last_server_date
        if status != 200:
            if is_transient_http_status(status):
                self.invalidate_verification_cache()
                delay_s = self._backoff.record_transient_failure("claim", retry_after_seconds=retry_after)
                logger.warning("Work claim returned HTTP %s; backing off %.2fs", status, delay_s)
                return None
            if status in (401, 403):
                self.invalidate_verification_cache()
            raise RuntimeError(f"Work claim failed with HTTP {status}")
        # Strict reset rule: HTTP 200 on claim (even assignment=None) resets claim backoff only.
        self._backoff.record_success("claim")
        assignment = claim_data.get("assignment")
        if assignment is None:
            return None

        start_mono = time.monotonic()
        handler_id = str(assignment["handler_id"])
        handler_version = str(assignment["handler_version"])
        task_id = str(assignment["task_id"])
        work_unit_id = str(assignment["work_unit_id"])
        attempt_id = str(assignment["attempt_id"])
        timeout_seconds = float(assignment.get("timeout_seconds", 60))

        last_progress_sent_at = start_mono
        progress_interval = max(0.0, float(self.config.progress_min_interval_seconds))

        def _report_progress(pct: int) -> bool:
            nonlocal last_progress_sent_at
            now_mono = time.monotonic()
            # Throttle redundant progress calls on fast (e.g., 3-4ms) units; final result reports completion.
            if progress_interval > 0.0 and (now_mono - last_progress_sent_at) < progress_interval:
                return True
            if self._backoff.remaining_delay("progress") > 0.0 or self._backoff.shared_cooldown_remaining() > 0.0:
                return True
            last_progress_sent_at = now_mono
            try:
                p_status, p_data, p_retry = self._http_json_full(
                    "POST",
                    "/api/v1/work/progress",
                    body={
                        "protocol_version": PROTOCOL_VERSION,
                        "task_id": task_id,
                        "work_unit_id": work_unit_id,
                        "attempt_id": attempt_id,
                        "progress_percent": pct,
                    },
                    bearer_token=self.config.access_token,
                )
            except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError):
                self.invalidate_verification_cache()
                self._backoff.record_transient_failure("progress")
                return True
            if p_status in (401, 403):
                self.invalidate_verification_cache()
                return False
            if is_transient_http_status(p_status):
                self.invalidate_verification_cache()
                self._backoff.record_transient_failure("progress", retry_after_seconds=p_retry)
                return True
            if p_status == 200:
                self._backoff.record_success("progress")
                if p_data.get("cancelled"):
                    return False
            return True

        outcome: ExecutionOutcome
        if not self.registry.supports(handler_id, handler_version):
            outcome = ExecutionOutcome(
                status="failed",
                error_code="unknown_handler",
                error_message=f"Worker does not support {handler_id}@{handler_version}",
            )
        elif self.config.use_spawn_once_baseline:
            outcome = execute_unit_spawn_once(
                handler_id=handler_id,
                handler_version=handler_version,
                payload=assignment["payload"],
                timeout_seconds=timeout_seconds,
                external_cancel=self.stop_event,
                on_progress=_report_progress,
            )
        else:
            outcome = execute_unit_isolated(
                handler_id=handler_id,
                handler_version=handler_version,
                payload=assignment["payload"],
                timeout_seconds=timeout_seconds,
                external_cancel=self.stop_event,
                on_progress=_report_progress,
                pool=self._pool,
                task_id=task_id,
                work_unit_id=work_unit_id,
                attempt_id=attempt_id,
            )

        if outcome.status == "completed":
            body: dict[str, Any] = {
                "protocol_version": PROTOCOL_VERSION,
                "task_id": task_id,
                "work_unit_id": work_unit_id,
                "attempt_id": attempt_id,
                "handler_id": handler_id,
                "handler_version": handler_version,
                "status": "completed",
                "output": outcome.output,
                "output_sha256": outcome.output_sha256,
                "duration_ms": outcome.duration_ms,
            }
        else:
            body = {
                "protocol_version": PROTOCOL_VERSION,
                "task_id": task_id,
                "work_unit_id": work_unit_id,
                "attempt_id": attempt_id,
                "handler_id": handler_id,
                "handler_version": handler_version,
                "status": "failed",
                "error": {
                    "code": outcome.error_code or "execution_failed",
                    "message": outcome.error_message or "Execution failed",
                },
                "duration_ms": outcome.duration_ms,
            }

        deadline_mono = self._result_deadline_monotonic(
            assignment,
            start_mono,
            timeout_seconds,
            server_date_header=claim_server_date,
        )
        r_data = self._submit_result_with_retry(
            assignment=assignment,
            body=body,
            deadline_mono=deadline_mono,
        )
        if r_data is None:
            return None
        logger.info(
            "Submitted work result task_id=%s unit_id=%s status=%s accepted=%s task_status=%s",
            task_id,
            work_unit_id,
            outcome.status,
            r_data.get("accepted"),
            r_data.get("task_status"),
        )
        return r_data

    def run_loop(self, *, max_units: int | None = None) -> int:
        processed = 0
        try:
            self.start_pool()
            self.send_heartbeat("available")
            self.register_handlers()
            while not self.stop_event.is_set():
                if max_units is not None and processed >= max_units:
                    break
                res = self.run_once()
                if res is not None:
                    processed += 1
                else:
                    self.stop_event.wait(self.recommended_wait_seconds())
            return processed
        finally:
            self.invalidate_verification_cache()
            if self._owns_pool and self._pool is not None:
                self._pool.shutdown()
