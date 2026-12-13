"""One process budget for all event replay windows."""

import asyncio
from collections import OrderedDict, deque


class ReplaySubscription:
    def __init__(self, frame_after, cursor, detach):
        self._frame_after, self._cursor, self._detach = frame_after, cursor, detach
        self._ready = asyncio.Event()
        self._closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            while not self._closed:
                frame = self._frame_after(self._cursor)
                if frame is not None:
                    self._cursor = frame.sequence
                    return frame
                await self._ready.wait()
                self._ready.clear()
            raise StopAsyncIteration
        except BaseException:
            self.close()
            raise

    def wake(self):
        self._ready.set()

    async def aclose(self):
        self.close()

    def close(self):
        if not self._closed:
            self._closed = True
            self._detach(self)
            self.wake()


class ReplayPool:
    def __init__(self, max_bytes: int) -> None:
        if max_bytes < 0:
            raise ValueError("Replay process budget must be non-negative")
        self._max_bytes = max_bytes
        self._bytes = 0
        self._next = 0
        self._frames = OrderedDict()
        self._windows = set()
        self._closed = False

    @property
    def stats(self) -> dict[str, int]:
        return {
            "budget_bytes": self._max_bytes,
            "resident_bytes": self._bytes,
            "frames": len(self._frames),
            "windows": len(self._windows),
        }

    def window(self, *, capacity: int, max_bytes: int):
        if self._closed:
            raise RuntimeError("Replay pool is closed")
        if capacity < 1 or max_bytes < 1:
            raise ValueError("Replay window limits must be positive")
        window = ReplayWindow(self, capacity, max_bytes)
        self._windows.add(window)
        return window

    def _remove(self, token):
        window, frame, size = self._frames.pop(token)
        self._bytes -= size
        window._remove(token, size)
        return frame

    def close(self):
        if self._closed:
            return
        self._closed = True
        for window in tuple(self._windows):
            window.close()


class ReplayWindow:
    def __init__(self, pool, capacity, max_bytes):
        self._pool = pool
        self._capacity = capacity
        self._max_bytes = max_bytes
        self._tokens = deque()
        self._bytes = 0
        self._subscriptions: set[ReplaySubscription] = set()
        self._closed = False

    @property
    def closed(self):
        return self._closed

    @property
    def subscriber_count(self):
        return len(self._subscriptions)

    @property
    def oldest(self):
        return self.get(0)

    def get(self, index):
        if index < 0 or index >= len(self._tokens):
            return None
        return self._pool._frames[self._tokens[index]][1]

    def append(self, frame, size):
        if self._closed:
            raise RuntimeError("Replay window is closed")
        while self._tokens and (len(self._tokens) >= self._capacity or self._bytes + size > self._max_bytes):
            self._pool._remove(self._tokens[0])
        if size > self._max_bytes or size > self._pool._max_bytes:
            while self._tokens:
                self._pool._remove(self._tokens[0])
            self._wake()
            return
        while self._pool._bytes + size > self._pool._max_bytes:
            self._pool._remove(next(iter(self._pool._frames)))
        self._pool._next += 1
        token = self._pool._next
        self._pool._frames[token] = (self, frame, size)
        self._pool._bytes += size
        self._tokens.append(token)
        self._bytes += size
        self._wake()

    def _remove(self, token, size):
        if self._tokens.popleft() != token:
            raise RuntimeError("Replay window order is inconsistent")
        self._bytes -= size
        self._wake()

    def subscribe(self, frame_after, cursor):
        if self._closed:
            raise RuntimeError("Replay window is closed")
        subscription = ReplaySubscription(frame_after, cursor, self._subscriptions.discard)
        self._subscriptions.add(subscription)
        return subscription

    def _wake(self):
        for subscription in self._subscriptions:
            subscription.wake()

    def close(self):
        if self._closed:
            return
        self._closed = True
        for subscription in tuple(self._subscriptions):
            subscription.close()
        while self._tokens:
            self._pool._remove(self._tokens[0])
        self._pool._windows.discard(self)
