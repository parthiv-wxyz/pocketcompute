"""Authentication and one-time pairing token utilities."""

from __future__ import annotations

from collections import OrderedDict, deque
import hashlib
import hmac
import math
import secrets
import threading
import time


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_match(token: str, expected_hash: str) -> bool:
    return hmac.compare_digest(token_hash(token), expected_hash)


class SessionCleanupGate:
    """Throttle cleanup writes while authentication remains immediately read-safe."""

    def __init__(self, interval_seconds: float = 60.0) -> None:
        self.interval_seconds = interval_seconds
        self._lock = threading.Lock()
        self._last_cleanup = 0.0

    def claim(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if now - self._last_cleanup < self.interval_seconds:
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
