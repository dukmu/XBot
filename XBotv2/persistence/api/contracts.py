"""Types shared by the storage service and its callers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeAlias

from xcore.api.services import ServiceKey

if TYPE_CHECKING:
    from XBotv2.persistence.api.orm import Models, Record


Value: TypeAlias = None | bool | int | float | str | bytes
Row: TypeAlias = dict[str, Value]
Key: TypeAlias = tuple[Value, ...]


@dataclass(frozen=True, slots=True)
class Global:
    pass


@dataclass(frozen=True, slots=True)
class SessionScope:
    session_id: str


@dataclass(frozen=True, slots=True)
class ThreadScope:
    session_id: str
    thread_id: str


Scope: TypeAlias = Global | SessionScope | ThreadScope


@dataclass(frozen=True, slots=True)
class Cursor:
    domain: str
    query: str
    scope: Scope
    params: tuple[tuple[str, Value], ...]
    key: Key


@dataclass(frozen=True, slots=True)
class PageRequest:
    rows: int
    bytes: int
    after: Cursor | None = None


@dataclass(frozen=True, slots=True)
class Page:
    rows: tuple[Row, ...]
    next: Cursor | None


class Change(StrEnum):
    CHANGED = "changed"
    MISSING = "missing"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class IntegrityReport:
    issues: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BackupInfo:
    database_bytes: int


class Removal(StrEnum):
    REMOVED = "removed"
    MISSING = "missing"


class WriteLease(Protocol):
    """Exclusive session writer ownership. Release is idempotent."""

    def release(self) -> None: ...


class Store(Protocol):
    """Process-owned access to a data root. Plugins consume bound models."""

    def bind(
        self, owner: str, *models: type[Record], catalog: tuple[type[Record], ...] = (),
    ) -> Models: ...
    def acquire(self, session: SessionScope) -> WriteLease: ...
    def owners(self, scope: SessionScope | ThreadScope) -> frozenset[str]: ...
    def remove_scope(self, scope: SessionScope | ThreadScope, lease: WriteLease) -> Removal: ...
    def check(self) -> IntegrityReport: ...
    def backup(self, destination: Path) -> BackupInfo: ...
    def close(self) -> None: ...


PERSISTENCE = ServiceKey[Store]("persistence")
