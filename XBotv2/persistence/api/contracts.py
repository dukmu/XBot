"""Types shared by the storage service and its callers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol, Self, TypeAlias, TypeVar

from xcore.api.services import ServiceKey


Value: TypeAlias = None | bool | int | float | str | bytes
Row: TypeAlias = dict[str, Value]
Key: TypeAlias = tuple[Value, ...]
Level: TypeAlias = Literal["global", "session", "thread"]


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


class ValueType(StrEnum):
    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    TEXT = "text"
    BYTES = "bytes"


@dataclass(frozen=True, slots=True)
class Field:
    name: str
    type: ValueType
    nullable: bool = False


@dataclass(frozen=True, slots=True)
class Index:
    columns: tuple[str, ...]
    unique: bool = False
    across_scopes: bool = False


@dataclass(frozen=True, slots=True)
class Reference:
    columns: tuple[str, ...]
    model: str
    on_delete: Literal["restrict", "cascade"] = "restrict"


@dataclass(frozen=True, slots=True)
class Model:
    name: str
    level: Level
    fields: tuple[Field, ...]
    primary_key: tuple[str, ...]
    indexes: tuple[Index, ...] = ()
    references: tuple[Reference, ...] = ()


@dataclass(frozen=True, slots=True)
class Query:
    name: str
    level: Level
    sql: str
    fields: tuple[Field, ...]
    order: tuple[str, ...] = ()
    descending: bool = False
    all_scopes: bool = False


@dataclass(frozen=True, slots=True)
class Mutation:
    name: str
    model: str
    where: tuple[str, ...]
    set_fields: tuple[str, ...] = ()
    match_any: bool = False


@dataclass(frozen=True, slots=True)
class OwnerSchema:
    owner: str
    version: int
    models: tuple[Model, ...]
    queries: tuple[Query, ...] = ()
    mutations: tuple[Mutation, ...] = ()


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


T = TypeVar("T")
Params: TypeAlias = Mapping[str, Value]
OpenMode: TypeAlias = Literal["read_only", "read_write"]


class ReadTx(Protocol):
    """One read snapshot, valid for the enclosing callback."""

    def get(self, model: Model, key: Key) -> Row | None: ...
    def one(self, query: Query, params: Params) -> Row | None: ...
    def page(self, query: Query, params: Params, request: PageRequest) -> Page: ...


class WriteTx(ReadTx, Protocol):
    """Atomic reads and mutations within one owner and scope."""

    def insert(self, model: Model, row: Row) -> None: ...
    def update(self, model: Model, key: Key, changes: Params, match: Params | None = None) -> Change: ...
    def delete(self, model: Model, key: Key, match: Params | None = None) -> Change: ...
    def execute(self, mutation: Mutation, params: Params) -> int: ...


class WriteLease(Protocol):
    """Exclusive session writer ownership. Release is idempotent."""

    def release(self) -> None: ...


class ScopedStore(Protocol):
    """An owner store bound to one storage scope."""

    def read(self, callback: Callable[[ReadTx], T]) -> T: ...
    def write(self, callback: Callable[[WriteTx], T]) -> T: ...


class Domain(Protocol):
    """An owner's registration in one open store."""

    def at(self, scope: Scope, lease: WriteLease | None = None) -> ScopedStore: ...


class Store(Protocol):
    """Process-owned access to a data root. Plugins consume a bound Domain."""

    @classmethod
    def open(cls, data_root: Path, mode: OpenMode) -> Self: ...
    def bind(self, schema: OwnerSchema) -> Domain: ...
    def acquire(self, session: SessionScope) -> WriteLease: ...
    def owners(self, scope: SessionScope | ThreadScope) -> frozenset[str]: ...
    def remove_scope(self, scope: SessionScope | ThreadScope, lease: WriteLease) -> Removal: ...
    def check(self) -> IntegrityReport: ...
    def backup(self, destination: Path) -> BackupInfo: ...
    def close(self) -> None: ...


PERSISTENCE = ServiceKey[Store]("persistence")


def open_store(data_root: Path, mode: OpenMode = "read_write") -> Store:
    from XBotv2.persistence.impl.store import Store as SQLiteStore

    return SQLiteStore.open(data_root, mode)
