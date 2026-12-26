"""Bounded, sanitized, thread-safe coordinator event hub for real-time state sync."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from shared.protocol.events import StateEventEnvelope, StateEventType

logger = logging.getLogger(__name__)

_FORBIDDEN_KEY_MARKERS = (
    "token",
    "secret",
    "password",
    "authorization",
    "bearer",
    "credential",
    "private_key",
    "api_key",
)

DEFAULT_MAX_HISTORY = 128
DEFAULT_MAX_SUBSCRIBERS = 16
DEFAULT_SUBSCRIBER_QUEUE_SIZE = 64


def sanitize_event_payload(value: Any) -> Any:
    """Recursively drop secret-bearing keys and coerce values to JSON-safe types."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            lowered = key.lower()
            if any(marker in lowered for marker in _FORBIDDEN_KEY_MARKERS):
                continue
            sanitized[key] = sanitize_event_payload(item)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [sanitize_event_payload(item) for item in value[:64]]
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, str) and len(value) > 512:
            return value[:512]
        return value
    return str(value)[:256]


@dataclass
class EventSubscriber:
    """One bounded admin SSE subscriber queue."""

    subscriber_id: str
    queue: asyncio.Queue[dict[str, Any]]
    loop: asyncio.AbstractEventLoop
    overflowed: bool = False
    closed: bool = False


class CoordinatorEventHub:
    """Authoritative in-memory broadcaster with bounded buffers and backpressure.

    Never stores secrets and never blocks coordinator writes or DB transactions.
    """

    def __init__(
        self,
        *,
        max_history: int = DEFAULT_MAX_HISTORY,
        max_subscribers: int = DEFAULT_MAX_SUBSCRIBERS,
        subscriber_queue_size: int = DEFAULT_SUBSCRIBER_QUEUE_SIZE,
    ) -> None:
        if max_history < 1 or max_subscribers < 1 or subscriber_queue_size < 1:
            raise ValueError("Event hub bounds must be positive integers")
        self.instance_id: str = uuid4().hex
        self.max_history = max_history
        self.max_subscribers = max_subscribers
        self.subscriber_queue_size = subscriber_queue_size
        self._lock = threading.Lock()
        self._sequence = 0
        self._history: deque[StateEventEnvelope] = deque(maxlen=max_history)
        self._subscribers: dict[str, EventSubscriber] = {}
        self._shutdown = False
        self._loop: asyncio.AbstractEventLoop | None = None

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop
            self._shutdown = False

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._sequence

    def is_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown

    def publish(
        self,
        event_type: StateEventType,
        *,
        node_id: str | None = None,
        payload: dict[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> StateEventEnvelope:
        """Publish a sanitized event without blocking callers or slow subscribers."""
        timestamp = (occurred_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
        safe_payload = sanitize_event_payload(payload or {})
        with self._lock:
            self._sequence += 1
            event = StateEventEnvelope(
                event_id=str(uuid4()),
                event_type=event_type,
                instance_id=self.instance_id,
                node_id=node_id,
                sequence=self._sequence,
                occurred_at=timestamp,
                payload=safe_payload,
            )
            self._history.append(event)
            subscribers = list(self._subscribers.values())
        frame = {"event": "state.event", "data": event.model_dump(mode="json")}
        for subscriber in subscribers:
            self._enqueue_nonblocking(subscriber, frame)
        return event

    def recent_events(self, *, limit: int = 50, since_sequence: int = 0) -> list[StateEventEnvelope]:
        bounded_limit = max(1, min(limit, self.max_history))
        with self._lock:
            items = [event for event in self._history if event.sequence > since_sequence]
        return items[-bounded_limit:]

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> EventSubscriber | None:
        """Register a bounded subscriber; returns None if hub is shutting down or full."""
        subscriber_id = uuid4().hex
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self.subscriber_queue_size)
        subscriber = EventSubscriber(subscriber_id=subscriber_id, queue=queue, loop=loop)
        with self._lock:
            if self._shutdown or len(self._subscribers) >= self.max_subscribers:
                return None
            self._subscribers[subscriber_id] = subscriber
        return subscriber

    def unsubscribe(self, subscriber: EventSubscriber) -> None:
        with self._lock:
            subscriber.closed = True
            self._subscribers.pop(subscriber.subscriber_id, None)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def shutdown(self) -> None:
        """Signal all active SSE subscribers to terminate cleanly."""
        with self._lock:
            self._shutdown = True
            subscribers = list(self._subscribers.values())
            self._subscribers.clear()
        frame = {"event": "stream.closed", "data": {"instance_id": self.instance_id, "reason": "coordinator_stopped"}}
        for subscriber in subscribers:
            subscriber.closed = True
            self._enqueue_terminal(subscriber, frame)

    def _enqueue_nonblocking(self, subscriber: EventSubscriber, frame: dict[str, Any]) -> None:
        if subscriber.closed or subscriber.loop.is_closed():
            return

        def _deliver() -> None:
            if subscriber.closed:
                return
            try:
                subscriber.queue.put_nowait(frame)
            except asyncio.QueueFull:
                subscriber.overflowed = True
                # Evict oldest item so the resync sentinel is guaranteed room.
                try:
                    subscriber.queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    subscriber.queue.put_nowait(
                        {
                            "event": "resync.required",
                            "data": {
                                "instance_id": self.instance_id,
                                "reason": "slow_consumer",
                                "sequence": self.sequence,
                            },
                        }
                    )
                except asyncio.QueueFull:
                    pass

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is subscriber.loop:
            _deliver()
        else:
            try:
                subscriber.loop.call_soon_threadsafe(_deliver)
            except RuntimeError:
                subscriber.closed = True

    def _enqueue_terminal(self, subscriber: EventSubscriber, frame: dict[str, Any]) -> None:
        if subscriber.loop.is_closed():
            return

        def _deliver_terminal() -> None:
            try:
                subscriber.queue.put_nowait(frame)
            except asyncio.QueueFull:
                try:
                    subscriber.queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    subscriber.queue.put_nowait(frame)
                except asyncio.QueueFull:
                    pass

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is subscriber.loop:
            _deliver_terminal()
        else:
            try:
                subscriber.loop.call_soon_threadsafe(_deliver_terminal)
            except RuntimeError:
                return
