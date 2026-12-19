"""Authentication and one-time pairing token utilities."""

from __future__ import annotations

import hashlib
import hmac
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
