"""Concurrency-safe registry for active authenticated worker connections."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from typing import Any

from starlette.websockets import WebSocketDisconnect


@dataclass(frozen=True)
class ActiveConnection:
    connection_id: str
    node_id: str
    session_id: str
    websocket: Any


class ConnectionRegistry:
    """Keep at most one active WebSocket per node without shared-state races."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._current_by_node: dict[str, ActiveConnection] = {}

    async def register(self, connection: ActiveConnection) -> None:
        with self._lock:
            previous = self._current_by_node.get(connection.node_id)
            self._current_by_node[connection.node_id] = connection
        if previous is not None and previous.connection_id != connection.connection_id:
            await close_websocket(previous.websocket, code=4001, reason="superseded")

    def pop_node(self, node_id: str) -> ActiveConnection | None:
        """Synchronously detach the node's current connection without awaiting close."""
        with self._lock:
            return self._current_by_node.pop(node_id, None)

    async def invalidate_node(self, node_id: str, reason: str) -> ActiveConnection | None:
        connection = self.pop_node(node_id)
        if connection is not None:
            await close_websocket(connection.websocket, reason=reason)
        return connection

    async def send_json_to_node(self, node_id: str, message: dict[str, Any], *, timeout_seconds: float = 0.3) -> bool:
        """Best-effort typed event push to the owning node's active WebSocket."""
        with self._lock:
            connection = self._current_by_node.get(node_id)
        if connection is None:
            return False
        try:
            await asyncio.wait_for(connection.websocket.send_json(message), timeout=timeout_seconds)
            return True
        except (asyncio.TimeoutError, OSError, RuntimeError, WebSocketDisconnect):
            return False

    def remove_if_current(self, connection_id: str, node_id: str) -> bool:
        with self._lock:
            current = self._current_by_node.get(node_id)
            if current is None or current.connection_id != connection_id:
                return False
            del self._current_by_node[node_id]
            return True

    def has_current(self, node_id: str) -> bool:
        with self._lock:
            return node_id in self._current_by_node

    def connected_node_ids(self) -> list[str]:
        with self._lock:
            return list(self._current_by_node.keys())


async def close_websocket(websocket: Any, *, code: int = 4001, reason: str = "") -> None:
    """Close a socket without letting an already-closed transport block control routes."""
    try:
        await asyncio.wait_for(websocket.close(code=code, reason=reason), timeout=1.0)
    except (asyncio.TimeoutError, OSError, RuntimeError, WebSocketDisconnect):
        return
