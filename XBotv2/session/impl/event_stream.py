"""Bounded replay for one active Session runtime's shared events."""

from __future__ import annotations

from pydantic_core import to_json
from XBotv2.core.api.domain import EventScope, SessionScope
from XBotv2.session.api.contracts import SessionEventCursorExpired, SessionEventFrame, SessionEventSubscription as SessionEventSubscriptionPort, SessionEvent
from XBotv2.agentloop.api.state import ThreadExecution
from XBotv2.session.api.replay import ReplayPoolPort

class SessionEventStream:
    def __init__(
        self,
        state: ThreadExecution,
        *,
        pool: ReplayPoolPort,
        capacity: int = 512,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self._window = pool.window(capacity=capacity, max_bytes=max_bytes)
        self._state = state

    @property
    def sequence(self) -> int:
        return self._state.event_cursor

    @property
    def subscriber_count(self) -> int:
        return self._window.subscriber_count

    @property
    def oldest_sequence(self) -> int:
        frame = self._window.oldest
        return frame.sequence if frame is not None else self.sequence + 1

    def publish(
        self,
        event: SessionEvent,
        *,
        scope: EventScope = SessionScope(),
    ) -> SessionEventFrame:
        if self._window.closed:
            raise RuntimeError("Session event stream is closed")
        frame = SessionEventFrame(self.sequence + 1, scope, event)
        size = len(to_json(frame))
        self._state.event_cursor = frame.sequence
        self._window.append(frame, size)
        return frame

    def subscribe(self, after: int | None = None) -> SessionEventSubscriptionPort:
        if self._window.closed:
            raise RuntimeError("Session event stream is closed")
        cursor = self.sequence if after is None else after
        if cursor < 0 or cursor > self.sequence:
            raise ValueError("Session event cursor is outside the current sequence")
        oldest = self.oldest_sequence
        if cursor < oldest - 1:
            raise SessionEventCursorExpired(cursor, oldest)
        return self._window.subscribe(self.frame_after, cursor)

    def frame_after(self, cursor: int) -> SessionEventFrame | None:
        oldest = self.oldest_sequence
        if cursor < oldest - 1:
            raise SessionEventCursorExpired(cursor, oldest)
        next_sequence = cursor + 1
        if next_sequence > self.sequence:
            return None
        frame = self._window.get(next_sequence - oldest)
        if frame is None or frame.sequence != next_sequence:
            raise SessionEventCursorExpired(cursor, oldest)
        return frame

    def close(self) -> None:
        self._window.close()


