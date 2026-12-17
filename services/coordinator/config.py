"""Coordinator configuration with safe local defaults."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CoordinatorConfig:
    database_path: Path
    admin_token: str
    coordinator_id: str
    pairing_ttl_seconds: int = 300
    session_ttl_seconds: int = 86_400
    max_pending_pairings: int = 100
    websocket_idle_timeout_seconds: int = 120
    protocol_version: str = "1.0.0"

    @classmethod
    def from_environment(cls, database_path: Path | None = None) -> "CoordinatorConfig":
        default_db = Path(__file__).resolve().parents[2] / "data" / "pocketcompute.sqlite3"
        token_file = os.getenv("POCKETCOMPUTE_ADMIN_TOKEN_FILE")
        file_token = Path(token_file).read_text(encoding="utf-8").strip() if token_file else None
        configured_token = os.getenv("POCKETCOMPUTE_ADMIN_TOKEN") or file_token
        return cls(
            database_path=database_path or Path(os.getenv("POCKETCOMPUTE_DATABASE", default_db)),
            admin_token=configured_token or secrets.token_urlsafe(32),
            coordinator_id=os.getenv("POCKETCOMPUTE_COORDINATOR_ID", "windows-coordinator"),
        )
