"""Coordinator configuration with safe local defaults."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path


def default_database_path() -> Path:
    return (Path(__file__).resolve().parents[2] / "data" / "pocketcompute.sqlite3").resolve()


@dataclass(frozen=True)
class CoordinatorConfig:
    database_path: Path
    admin_token: str
    coordinator_id: str = "windows-coordinator"
    host: str = "127.0.0.1"
    port: int = 8000
    pairing_ttl_seconds: int = 300
    session_ttl_seconds: int = 86_400
    max_pending_pairings: int = 100
    websocket_idle_timeout_seconds: int = 120
    websocket_heartbeat_interval_seconds: int = 20
    websocket_max_message_bytes: int = 64 * 1024
    websocket_message_rate_limit: int = 30
    websocket_rate_window_seconds: float = 60.0
    protocol_version: str = "1.0.0"
    usb_auto_monitor: bool = False
    pair_request_rate_limit: int = 20
    pair_poll_rate_limit: int = 60
    pair_rate_window_seconds: float = 60.0

    def __post_init__(self) -> None:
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
        try:
            port = int(os.getenv("POCKETCOMPUTE_PORT", "8000"))
        except ValueError as exc:
            raise ValueError("POCKETCOMPUTE_PORT must be an integer between 1 and 65535") from exc
        if not 1 <= port <= 65535:
            raise ValueError("POCKETCOMPUTE_PORT must be between 1 and 65535")
        raw_auto_monitor = os.getenv("POCKETCOMPUTE_USB_AUTO_MONITOR", "true").strip().lower()
        usb_auto_monitor = raw_auto_monitor not in {"0", "false", "no", "off"}
        try:
            pair_request_rate_limit = int(os.getenv("POCKETCOMPUTE_PAIR_REQUEST_LIMIT", "20"))
        except ValueError as exc:
            raise ValueError("POCKETCOMPUTE_PAIR_REQUEST_LIMIT must be a positive integer") from exc
        if pair_request_rate_limit < 1:
            raise ValueError("POCKETCOMPUTE_PAIR_REQUEST_LIMIT must be a positive integer")
        try:
            pair_poll_rate_limit = int(os.getenv("POCKETCOMPUTE_PAIR_POLL_LIMIT", "60"))
        except ValueError as exc:
            raise ValueError("POCKETCOMPUTE_PAIR_POLL_LIMIT must be a positive integer") from exc
        if pair_poll_rate_limit < 1:
            raise ValueError("POCKETCOMPUTE_PAIR_POLL_LIMIT must be a positive integer")
        try:
            pair_rate_window_seconds = float(os.getenv("POCKETCOMPUTE_PAIR_RATE_WINDOW_SECONDS", "60.0"))
        except ValueError as exc:
            raise ValueError(
                "POCKETCOMPUTE_PAIR_RATE_WINDOW_SECONDS must be a positive finite number"
            ) from exc
        if not math.isfinite(pair_rate_window_seconds) or pair_rate_window_seconds <= 0:
            raise ValueError("POCKETCOMPUTE_PAIR_RATE_WINDOW_SECONDS must be a positive finite number")
        return cls(
            database_path=resolved_db,
            admin_token=configured_token,
            coordinator_id=os.getenv("POCKETCOMPUTE_COORDINATOR_ID", "windows-coordinator"),
            host=host,
            port=port,
            usb_auto_monitor=usb_auto_monitor,
            pair_request_rate_limit=pair_request_rate_limit,
            pair_poll_rate_limit=pair_poll_rate_limit,
            pair_rate_window_seconds=pair_rate_window_seconds,
        )
