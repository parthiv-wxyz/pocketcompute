"""Coordinator configuration with safe local defaults."""

from __future__ import annotations

import ipaddress
import math
import os
from dataclasses import dataclass
from pathlib import Path

from .identity import DEFAULT_IDENTITY_KEY_FILENAME


def default_database_path() -> Path:
    return (Path(__file__).resolve().parents[2] / "data" / "pocketcompute.sqlite3").resolve()


def validate_loopback_host(value: str, *, field_name: str = "host") -> str:
    """Ensure a bind host resolves strictly to loopback (127.0.0.1, ::1, or localhost)."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a non-empty loopback address")
    candidate = value.strip()
    if not candidate:
        raise ValueError(f"{field_name} must not be empty")
    if candidate.lower() == "localhost":
        return "localhost"
    normalized = candidate[1:-1] if candidate.startswith("[") and candidate.endswith("]") else candidate
    try:
        parsed = ipaddress.ip_address(normalized)
    except ValueError as exc:
        raise ValueError(
            f"{field_name} must be a loopback address (127.0.0.1, ::1, or localhost); got {candidate!r}"
        ) from exc
    if not parsed.is_loopback:
        raise ValueError(
            f"{field_name} must be a loopback address (127.0.0.1, ::1, or localhost); got {candidate!r}"
        )
    return str(parsed)


def _read_int_env(name: str, default: int, *, min_value: int = 1, max_value: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < min_value or (max_value is not None and value > max_value):
        if max_value is not None:
            raise ValueError(f"{name} must be between {min_value} and {max_value}")
        raise ValueError(f"{name} must be at least {min_value}")
    return value


def _read_float_env(name: str, default: float, *, allow_zero: bool = False) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(value) or (value < 0 if allow_zero else value <= 0):
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be a {qualifier} finite number")
    return value


@dataclass(frozen=True)
class CoordinatorConfig:
    database_path: Path
    admin_token: str
    coordinator_id: str = "windows-coordinator"
    host: str = "127.0.0.1"
    port: int = 8000
    admin_host: str = "127.0.0.1"
    admin_port: int = 8001
    identity_key_path: Path | None = None
    pairing_ttl_seconds: int = 300
    session_ttl_seconds: int = 86_400
    max_pending_pairings: int = 100
    websocket_idle_timeout_seconds: int = 120
    websocket_heartbeat_interval_seconds: int = 20
    websocket_max_message_bytes: int = 64 * 1024
    websocket_message_rate_limit: int = 30
    websocket_rate_window_seconds: float = 60.0
    http_max_body_bytes: int = 64 * 1024
    ws_max_queue: int = 16
    ws_concurrency_limit: int = 64
    admin_auth_rate_limit: int = 60
    general_rate_limit: int = 120
    session_renewal_grace_seconds: float = 60.0
    session_renewal_max_retries: int = 3
    retention_days: int = 30
    allowed_hosts: tuple[str, ...] | None = None
    protocol_version: str = "1.0.0"
    usb_auto_monitor: bool = False
    pair_request_rate_limit: int = 20
    pair_poll_rate_limit: int = 60
    pair_rate_window_seconds: float = 60.0

    def __post_init__(self) -> None:
        normalized_host = validate_loopback_host(self.host, field_name="host")
        normalized_admin_host = validate_loopback_host(self.admin_host, field_name="admin_host")
        object.__setattr__(self, "host", normalized_host)
        object.__setattr__(self, "admin_host", normalized_admin_host)
        if not 1 <= self.port <= 65535:
            raise ValueError("port must be between 1 and 65535")
        if not 1 <= self.admin_port <= 65535:
            raise ValueError("admin_port must be between 1 and 65535")
        if self.admin_port == self.port:
            raise ValueError("admin_port must differ from worker port")
        if self.pair_request_rate_limit < 1:
            raise ValueError("pair_request_rate_limit must be a positive integer")
        if self.pair_poll_rate_limit < 1:
            raise ValueError("pair_poll_rate_limit must be a positive integer")
        if not math.isfinite(self.pair_rate_window_seconds) or self.pair_rate_window_seconds <= 0:
            raise ValueError("pair_rate_window_seconds must be a positive finite number")
        if self.websocket_heartbeat_interval_seconds < 1:
            raise ValueError("websocket_heartbeat_interval_seconds must be a positive integer")
        if self.websocket_max_message_bytes < 1:
            raise ValueError("websocket_max_message_bytes must be a positive integer")
        if self.websocket_message_rate_limit < 1:
            raise ValueError("websocket_message_rate_limit must be a positive integer")
        if not math.isfinite(self.websocket_rate_window_seconds) or self.websocket_rate_window_seconds <= 0:
            raise ValueError("websocket_rate_window_seconds must be a positive finite number")
        if self.http_max_body_bytes < 1:
            raise ValueError("http_max_body_bytes must be a positive integer")
        if self.ws_max_queue < 1:
            raise ValueError("ws_max_queue must be a positive integer")
        if self.ws_concurrency_limit < 1:
            raise ValueError("ws_concurrency_limit must be a positive integer")
        if self.admin_auth_rate_limit < 1:
            raise ValueError("admin_auth_rate_limit must be a positive integer")
        if self.general_rate_limit < 1:
            raise ValueError("general_rate_limit must be a positive integer")
        if not math.isfinite(self.session_renewal_grace_seconds) or self.session_renewal_grace_seconds < 0:
            raise ValueError("session_renewal_grace_seconds must be a non-negative finite number")
        if self.session_renewal_max_retries < 0:
            raise ValueError("session_renewal_max_retries must be a non-negative integer")
        if self.retention_days < 1:
            raise ValueError("retention_days must be a positive integer")

    @property
    def resolved_identity_key_path(self) -> Path:
        if self.identity_key_path is not None:
            return Path(self.identity_key_path).expanduser().resolve()
        return (Path(self.database_path).expanduser().resolve().parent / DEFAULT_IDENTITY_KEY_FILENAME).resolve()

    @classmethod
    def from_environment(cls, database_path: Path | None = None) -> "CoordinatorConfig":
        raw_db = os.getenv("POCKETCOMPUTE_DATABASE")
        if database_path is not None:
            resolved_db = Path(database_path).expanduser().resolve()
        elif raw_db is not None and raw_db.strip():
            resolved_db = Path(raw_db.strip()).expanduser().resolve()
        else:
            resolved_db = default_database_path()
        direct_token = os.getenv("POCKETCOMPUTE_ADMIN_TOKEN")
        if direct_token is not None:
            configured_token = direct_token.strip()
        else:
            token_file = os.getenv("POCKETCOMPUTE_ADMIN_TOKEN_FILE")
            configured_token = Path(token_file).read_text(encoding="utf-8").strip() if token_file else ""
        if len(configured_token) < 16:
            raise ValueError(
                "Set a non-empty POCKETCOMPUTE_ADMIN_TOKEN or "
                "POCKETCOMPUTE_ADMIN_TOKEN_FILE value of at least 16 characters"
            )
        host_value = os.getenv("POCKETCOMPUTE_HOST")
        host = host_value.strip() if host_value is not None else "127.0.0.1"
        if not host:
            raise ValueError("POCKETCOMPUTE_HOST must not be empty")
        host = validate_loopback_host(host, field_name="POCKETCOMPUTE_HOST")
        port = _read_int_env("POCKETCOMPUTE_PORT", 8000, min_value=1, max_value=65535)

        admin_host_value = os.getenv("POCKETCOMPUTE_ADMIN_HOST")
        admin_host = admin_host_value.strip() if admin_host_value is not None else "127.0.0.1"
        if not admin_host:
            raise ValueError("POCKETCOMPUTE_ADMIN_HOST must not be empty")
        admin_host = validate_loopback_host(admin_host, field_name="POCKETCOMPUTE_ADMIN_HOST")
        admin_port = _read_int_env("POCKETCOMPUTE_ADMIN_PORT", 8001, min_value=1, max_value=65535)
        if admin_port == port:
            raise ValueError("POCKETCOMPUTE_ADMIN_PORT must differ from POCKETCOMPUTE_PORT")

        raw_identity_key = os.getenv("POCKETCOMPUTE_IDENTITY_KEY_PATH")
        identity_key_path = (
            Path(raw_identity_key.strip()).expanduser().resolve()
            if raw_identity_key is not None and raw_identity_key.strip()
            else None
        )

        raw_auto_monitor = os.getenv("POCKETCOMPUTE_USB_AUTO_MONITOR", "true").strip().lower()
        usb_auto_monitor = raw_auto_monitor not in {"0", "false", "no", "off"}

        return cls(
            database_path=resolved_db,
            admin_token=configured_token,
            coordinator_id=os.getenv("POCKETCOMPUTE_COORDINATOR_ID", "windows-coordinator"),
            host=host,
            port=port,
            admin_host=admin_host,
            admin_port=admin_port,
            identity_key_path=identity_key_path,
            http_max_body_bytes=_read_int_env("POCKETCOMPUTE_HTTP_MAX_BODY_BYTES", 64 * 1024, min_value=1),
            ws_max_queue=_read_int_env("POCKETCOMPUTE_WS_MAX_QUEUE", 16, min_value=1),
            ws_concurrency_limit=_read_int_env("POCKETCOMPUTE_WS_CONCURRENCY_LIMIT", 64, min_value=1),
            admin_auth_rate_limit=_read_int_env("POCKETCOMPUTE_ADMIN_AUTH_RATE_LIMIT", 60, min_value=1),
            general_rate_limit=_read_int_env("POCKETCOMPUTE_GENERAL_RATE_LIMIT", 120, min_value=1),
            session_renewal_grace_seconds=_read_float_env(
                "POCKETCOMPUTE_SESSION_RENEWAL_GRACE_SECONDS", 60.0, allow_zero=True
            ),
            session_renewal_max_retries=_read_int_env(
                "POCKETCOMPUTE_SESSION_RENEWAL_MAX_RETRIES", 3, min_value=0
            ),
            retention_days=_read_int_env("POCKETCOMPUTE_RETENTION_DAYS", 30, min_value=1),
            usb_auto_monitor=usb_auto_monitor,
            pair_request_rate_limit=_read_int_env("POCKETCOMPUTE_PAIR_REQUEST_LIMIT", 20, min_value=1),
            pair_poll_rate_limit=_read_int_env("POCKETCOMPUTE_PAIR_POLL_LIMIT", 60, min_value=1),
            pair_rate_window_seconds=_read_float_env("POCKETCOMPUTE_PAIR_RATE_WINDOW_SECONDS", 60.0),
        )
