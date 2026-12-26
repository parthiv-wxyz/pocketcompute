"""Coordinator configuration with safe local defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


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
    protocol_version: str = "1.0.0"
    usb_auto_monitor: bool = False

    @classmethod
    def from_environment(cls, database_path: Path | None = None) -> "CoordinatorConfig":
        default_db = Path(__file__).resolve().parents[2] / "data" / "pocketcompute.sqlite3"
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
        return cls(
            database_path=database_path or Path(os.getenv("POCKETCOMPUTE_DATABASE", default_db)),
            admin_token=configured_token,
            coordinator_id=os.getenv("POCKETCOMPUTE_COORDINATOR_ID", "windows-coordinator"),
            host=host,
            port=port,
            usb_auto_monitor=usb_auto_monitor,
        )
