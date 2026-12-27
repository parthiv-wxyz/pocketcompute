"""Authentication and one-time pairing token utilities."""

from __future__ import annotations

from collections import OrderedDict, deque
import hashlib
import hmac
import math
import re
import secrets
import threading
import time

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._-]{16,128}$")
_SAS_DOMAIN_PREFIX = "pocketcompute-pair-sas-v1"
DEFAULT_MAX_AUTH_HEADER_LENGTH = 512


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_match(token: str, expected_hash: str) -> bool:
    return hmac.compare_digest(token_hash(token), expected_hash)


def admin_tokens_match(
    provided: str | None,
    expected: str,
    *,
    max_len: int = DEFAULT_MAX_AUTH_HEADER_LENGTH,
) -> bool:
    """Constant-time admin token check safe against non-ASCII, empty, or oversized inputs."""
    if not isinstance(provided, str) or not isinstance(expected, str):
        return False
    if not provided or not expected:
        return False
    if len(provided) > max_len or len(expected) > max_len:
        return False
    if not provided.strip() or _has_control_chars(provided):
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def parse_bearer_token(
    header_value: str | None,
    max_len: int = DEFAULT_MAX_AUTH_HEADER_LENGTH,
) -> str | None:
    """Parse an RFC 7235 case-insensitive Bearer token strictly, or return None."""
    if not isinstance(header_value, str) or not header_value:
        return None
    if _has_control_chars(header_value):
        return None
    trimmed = header_value.strip()
    if not trimmed:
        return None
    parts = trimmed.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    if not token or len(token) > max_len:
        return None
    if any(ch.isspace() for ch in token):
        return None
    return token


def derive_pairing_verification_code(
    request_id: str,
    node_id: str,
    coordinator_fingerprint_sha256: str,
    token_hash: str,
) -> str:
    """Derive a deterministic 6-digit human-verifiable SAS code (NNN-NNN)."""
    material = (
        f"{_SAS_DOMAIN_PREFIX}\n{request_id}\n{node_id}\n"
        f"{coordinator_fingerprint_sha256}\n{token_hash}"
    ).encode("utf-8")
    code_int = int.from_bytes(hashlib.sha256(material).digest()[:4], "big") % 1_000_000
    return f"{code_int // 1000:03d}-{code_int % 1000:03d}"


def validate_request_id(value: str | None) -> str | None:
    """Return value if it is a safe request identifier, otherwise None."""
    if not isinstance(value, str):
        return None
    return value if _REQUEST_ID_PATTERN.fullmatch(value) else None


def validate_idempotency_key(value: str | None) -> str | None:
    """Return value if it is a valid idempotency key, otherwise None."""
    if not isinstance(value, str):
        return None
    return value if _IDEMPOTENCY_KEY_PATTERN.fullmatch(value) else None


class SessionCleanupGate:
    """Throttle cleanup writes while authentication remains immediately read-safe."""

    def __init__(self, interval_seconds: float = 60.0) -> None:
        self.interval_seconds = interval_seconds
        self._lock = threading.Lock()
        self._last_cleanup: float | None = None

    def claim(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if self._last_cleanup is not None and now - self._last_cleanup < self.interval_seconds:
                return False
            self._last_cleanup = now
            return True


class PairingRateLimiter:
    """Thread-safe bounded in-memory sliding-window rate limiter."""

    def __init__(
        self,
        max_requests: int,
        window_seconds: float,
        max_keys: int = 1024,
    ) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be at least 1")
        if not math.isfinite(window_seconds) or window_seconds <= 0:
            raise ValueError("window_seconds must be a positive finite number")
        if max_keys < 1:
            raise ValueError("max_keys must be at least 1")
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def check(self, key: str) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds) for key."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is not None:
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                self._buckets.move_to_end(key)
            else:
                if len(self._buckets) >= self.max_keys:
                    expired_keys = [
                        existing_key
                        for existing_key, timestamps in self._buckets.items()
                        if not timestamps or timestamps[-1] <= cutoff
                    ]
                    for existing_key in expired_keys:
                        del self._buckets[existing_key]
                    while len(self._buckets) >= self.max_keys:
                        self._buckets.popitem(last=False)
                bucket = deque()
                self._buckets[key] = bucket

            if len(bucket) >= self.max_requests:
                retry_after = max(0.0, (bucket[0] + self.window_seconds) - now)
                return False, retry_after
            bucket.append(now)
            return True, 0.0
