"""Bounded least-recently-used values for runtime projections."""

from collections import OrderedDict
from collections.abc import Callable, Hashable
from typing import Generic, TypeVar

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")


class SizedLRU(Generic[K, V]):
    def __init__(self, *, max_items: int, max_weight: int) -> None:
        self._entries: OrderedDict[K, tuple[V, int]] = OrderedDict()
        self._weight = 0
        self._max_items = max_items
        self._max_weight = max_weight

    def get(self, key: K) -> V | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        self._entries.move_to_end(key)
        return entry[0]

    def put(self, key: K, value: V, weight: int) -> None:
        previous = self._entries.pop(key, None)
        if previous is not None:
            self._weight -= previous[1]
        if weight > self._max_weight:
            return
        while self._entries and (
            len(self._entries) >= self._max_items or self._weight + weight > self._max_weight
        ):
            _, (_, removed) = self._entries.popitem(last=False)
            self._weight -= removed
        self._entries[key] = value, weight
        self._weight += weight

    def discard_where(self, matches: Callable[[K], bool]) -> None:
        for key in tuple(self._entries):
            if matches(key):
                _, removed = self._entries.pop(key)
                self._weight -= removed
