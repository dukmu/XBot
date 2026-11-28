"""Bounded workspace event replay and fan-out."""

from pydantic_core import to_json

from XBotv2.workspaces.api.events import WorkspaceCatalogChange, WorkspaceCursorExpired, WorkspaceEventFrame
from XBotv2.session.api.replay import ReplayPoolPort, ReplaySubscriptionPort


class WorkspaceEventStream:
    """Bounded replay and live fan-out for committed catalog changes."""

    def __init__(self, *, pool: ReplayPoolPort, capacity: int = 512, max_bytes: int = 8 * 1024 * 1024) -> None:
        self._window = pool.window(capacity=capacity, max_bytes=max_bytes)
        self._sequence = 0

    @property
    def sequence(self) -> int:
        return self._sequence

    @property
    def oldest_sequence(self) -> int:
        frame = self._window.oldest
        return frame.sequence if frame is not None else self._sequence + 1

    def publish(self, change: WorkspaceCatalogChange) -> WorkspaceEventFrame:
        if self._window.closed:
            raise RuntimeError("Workspace event stream is closed")
        frame = WorkspaceEventFrame(self._sequence + 1, change)
        size = len(to_json(frame))
        self._sequence = frame.sequence
        self._window.append(frame, size)
        return frame

    def subscribe(self, after: int) -> ReplaySubscriptionPort[WorkspaceEventFrame]:
        if self._window.closed:
            raise RuntimeError("Workspace event stream is closed")
        if after < 0 or after > self._sequence:
            raise ValueError("Workspace event cursor is outside the current sequence")
        oldest = self.oldest_sequence
        if after < oldest - 1:
            raise WorkspaceCursorExpired(after, oldest)
        return self._window.subscribe(self.frame_after, after)

    def frame_after(self, cursor: int) -> WorkspaceEventFrame | None:
        oldest = self.oldest_sequence
        if cursor < oldest - 1:
            raise WorkspaceCursorExpired(cursor, oldest)
        index = cursor + 1 - oldest
        frame = self._window.get(index)
        if frame is None:
            return None
        if frame.sequence != cursor + 1:
            raise WorkspaceCursorExpired(cursor, oldest)
        return frame

    def close(self) -> None:
        self._window.close()
