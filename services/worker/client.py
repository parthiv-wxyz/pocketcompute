"""Loopback HTTP client for the standalone Windows local CPU worker (Stage 4)."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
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


class CoordinatorIdentityError(RuntimeError):
    """Raised when coordinator identity verification or pin validation fails."""


@dataclass(frozen=True)
class WorkerClientConfig:
    base_url: str
    node_id: str
    access_token: str
    pinned_fingerprint_sha256: str
    expected_coordinator_id: str = "windows-coordinator"
    poll_interval_seconds: float = 0.5
    request_timeout_seconds: float = 10.0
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

    def _http_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        bearer_token: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        url = self.config.base_url.rstrip("/") + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if bearer_token is not None:
            headers["Authorization"] = f"Bearer {bearer_token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.config.request_timeout_seconds) as resp:
                raw = resp.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    self.invalidate_verification_cache()
                    raise RuntimeError("Coordinator response exceeded size limit")
                return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) or exc.code >= 500:
                self.invalidate_verification_cache()
            raw = exc.read(_MAX_RESPONSE_BYTES)
            parsed = {}
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                pass
            return exc.code, parsed
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            self.invalidate_verification_cache()
            raise

    def verify_coordinator_identity(self, *, force: bool = False) -> None:
        """Verify ECDSA P-256 challenge signature & pinned SPKI fingerprint before sending bearer token."""
        if (
            not force
            and self._last_verified_at is not None
            and (time.monotonic() - self._last_verified_at) < self._verify_cache_seconds
        ):
            return
        nonce = secrets.token_hex(32)
        status, data = self._http_json("POST", "/api/v1/auth/challenge", body={"nonce": nonce})
        if status != 200:
            self.invalidate_verification_cache()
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

    def register_handlers(self) -> dict[str, Any]:
        self.verify_coordinator_identity()
        refs = [r.model_dump(mode="json") for r in self.registry.refs()]
        status, data = self._http_json(
            "PUT",
            f"/api/v1/nodes/{self.config.node_id}/handlers",
            body={"protocol_version": PROTOCOL_VERSION, "handlers": refs},
            bearer_token=self.config.access_token,
        )
        if status != 200:
            raise RuntimeError(f"Handler registration failed with HTTP {status}")
        self.handlers_registered = True
        return data

    def send_heartbeat(self, status_value: str = "available") -> None:
        self.verify_coordinator_identity()
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        status, _ = self._http_json(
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
            raise RuntimeError(f"Heartbeat failed with HTTP {status}")

    def run_once(self) -> dict[str, Any] | None:
        """Claim and execute at most one work unit. Returns submission summary or None."""
        self.verify_coordinator_identity()
        if not self.handlers_registered:
            self.register_handlers()
        refs = [r.model_dump(mode="json") for r in self.registry.refs()]
        status, claim_data = self._http_json(
            "POST",
            "/api/v1/work/claim",
            body={
                "protocol_version": PROTOCOL_VERSION,
                "supported_handlers": refs,
                "worker_role_tag": "windows",
            },
            bearer_token=self.config.access_token,
        )
        if status != 200:
            raise RuntimeError(f"Work claim failed with HTTP {status}")
        assignment = claim_data.get("assignment")
        if assignment is None:
            return None

        handler_id = str(assignment["handler_id"])
        handler_version = str(assignment["handler_version"])
        task_id = str(assignment["task_id"])
        work_unit_id = str(assignment["work_unit_id"])
        attempt_id = str(assignment["attempt_id"])
        timeout_seconds = float(assignment.get("timeout_seconds", 60))

        def _report_progress(pct: int) -> bool:
            try:
                p_status, p_data = self._http_json(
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
                return True
            if p_status in (401, 403):
                self.invalidate_verification_cache()
                return False
            if p_status == 200 and p_data.get("cancelled"):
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

        self.verify_coordinator_identity()
        r_status, r_data = self._http_json(
            "POST",
            "/api/v1/work/result",
            body=body,
            bearer_token=self.config.access_token,
        )
        if r_status != 200:
            raise RuntimeError(f"Result submission failed with HTTP {r_status}")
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
                    self.stop_event.wait(self.config.poll_interval_seconds)
            return processed
        finally:
            self.invalidate_verification_cache()
            if self._owns_pool and self._pool is not None:
                self._pool.shutdown()
