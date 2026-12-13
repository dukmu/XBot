"""Scoped Peewee models and typed documents for storage owners."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any, Protocol, TypeVar

from peewee import EnclosedNodeList, Entity, ForeignKeyField, Model, NodeList, SQL, SqliteDatabase, TextField
from pydantic import TypeAdapter

from XBotv2.persistence.api.contracts import Change, Page, PageRequest, Scope, WriteLease


_dialect = SqliteDatabase(None)


class ScopeRecord(Model):
    session = TextField()
    thread = TextField()
    parent = ForeignKeyField("self", column_name="parent", null=True, on_delete="CASCADE", lazy_load=False)

    class Meta:
        database = _dialect
        table_name = "storage_scopes"
        strict_tables = True
        indexes = ((("session", "thread"), True),)


class Record(Model):
    scope = ForeignKeyField(
        ScopeRecord, column_name="_scope", on_delete="CASCADE", lazy_load=False, index=False,
    )

    class Meta:
        database = _dialect
        strict_tables = True
        scope_level = "thread"


class DocumentField(TextField):
    """Validate and map one typed document using SQLite TEXT."""

    def __init__(self, annotation: Any, **options):
        self.adapter = TypeAdapter(annotation)
        super().__init__(**options)

    def db_value(self, value):
        if value is None and self.null:
            return None
        return self.adapter.dump_json(self.adapter.validate_python(value)).decode("utf-8")

    def python_value(self, value):
        return None if value is None and self.null else self.adapter.validate_json(value)


def scoped_reference(columns: tuple[str, ...], target: type[Record], *, cascade: bool = False):
    """Declare a same-scope foreign key to a composite Peewee record."""
    key = tuple(target._meta.fields[name].column_name for name in target._meta.primary_key.field_names)
    if len(key) != len(columns) + 1:
        raise ValueError("Reference must match the target key")
    return NodeList((
        SQL("FOREIGN KEY"),
        EnclosedNodeList(tuple(map(Entity, ("_scope", *columns)))),
        SQL("REFERENCES"), Entity(target._meta.table_name), EnclosedNodeList(tuple(map(Entity, key))),
        SQL("ON DELETE CASCADE" if cascade else "ON DELETE RESTRICT"),
    ))


class Read(Protocol):
    def get(self, model: type[Record], key: tuple) -> dict | None: ...
    def relation(self, model: type[Record], *, instance: str = "") -> Any: ...
    def catalog(self, model: type[Record]) -> Any: ...
    def one(self, query) -> dict | None: ...
    def page(self, query, request: PageRequest, *, order: tuple[str, ...], descending: bool = False) -> Page: ...
    def scan(self, query, request: PageRequest, *, order: tuple[str, ...], descending: bool = False) -> Iterator[dict]: ...
    def page_records(self, model: type[Record], request: PageRequest) -> Page: ...


class Write(Read, Protocol):
    def insert(self, model: type[Record], values: dict) -> None: ...
    def put(self, model: type[Record], values: dict) -> None: ...
    def update(self, model: type[Record], key: tuple, changes: dict, match: dict | None = None) -> Change: ...
    def delete(self, model: type[Record], key: tuple, match: dict | None = None) -> Change: ...
    def delete_matching(self, model: type[Record], match: dict) -> int: ...


T = TypeVar("T")


class Repository(Protocol):
    def read(self, callback: Callable[[Read], T]) -> T: ...
    def write(self, callback: Callable[[Write], T]) -> T: ...


class Models(Protocol):
    def at(self, scope: Scope, lease: WriteLease | None = None) -> Repository: ...
