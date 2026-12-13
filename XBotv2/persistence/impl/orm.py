"""Execute Peewee expressions within the store's transaction and scope."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from hashlib import sha256

from peewee import CompositeKey, Select, SQL, Tuple

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.contracts import Change, Cursor, Global, Page, SessionScope
from XBotv2.persistence.api.orm import Record, ScopeRecord
from XBotv2.persistence.impl.catalog import ddl, execute
from XBotv2.persistence.impl.schema import name, owner_triggers
from XBotv2.persistence.impl.store import scope_id, scope_key


def _scope_level(scope):
    if isinstance(scope, Global):
        return "global"
    return "session" if isinstance(scope, SessionScope) else "thread"


def _row_bytes(row):
    return sum(
        0 if value is None
        else 8 if isinstance(value, (int, float))
        else len(value.encode("utf-8")) if isinstance(value, str)
        else len(value)
        for value in row.values()
    )


def model_key(model: type[Record]) -> tuple[str, ...]:
    key = model._meta.primary_key
    if not isinstance(key, CompositeKey) or key.field_names[0] != "scope":
        raise ValueError(f"{model.__name__} needs a composite key led by scope")
    return key.field_names[1:]


def schema_statements(model: type[Record]):
    model_key(model)
    for statement, params in ddl(model):
        if params:
            raise ValueError("Storage schema declarations cannot have unbound parameters")
        yield statement


def owner_schema(owner, models):
    statements = []
    for model in models:
        table = name(model._meta.table_name.removeprefix(f"data:{owner}:"))
        statements.extend(schema_statements(model))
        statements.extend(owner_triggers(owner, table))
    levels = (f"{model._meta.table_name}:{model._meta.scope_level}" for model in models)
    definition = "\n".join(sorted((*levels, *statements))).encode()
    return sha256(definition).digest(), statements


class Domain:
    def __init__(self, store, owner, models, catalog):
        self.store, self.owner, self.models = store, owner, frozenset(models)
        self.catalog_models = frozenset(catalog)

    def at(self, scope, lease=None):
        scope_key(scope)
        return Repository(self, scope, lease)


class Repository:
    def __init__(self, domain, scope, lease):
        self.domain, self.scope, self.lease = domain, scope, lease

    def _call(self, callback, write):
        store = self.domain.store
        with store._transaction(write=write) as connection:
            if write:
                store._require_lease(self.scope, self.lease)
            identity = scope_id(connection, self.scope, create=write)
            tx = Transaction(self.domain, self.scope, identity, connection, write)
            try:
                return callback(tx)
            finally:
                tx.active = False

    def read(self, callback):
        return self._call(callback, False)

    def write(self, callback):
        return self._call(callback, True)


class Transaction:
    def __init__(self, domain, scope, identity, connection, writable):
        self.domain = domain
        self.scope = scope
        self.identity = identity
        self.connection = connection
        self.writable = writable
        self.active = True
        self.relations = {}
        self.catalog_relations = {}

    def _check(self, model=None, *, write=False):
        if not self.active:
            raise OperationError("transaction_closed", "Transaction callback has ended.")
        if write and not self.writable:
            raise OperationError("read_only", "Transaction is read-only.")
        if model is not None and (
            model not in self.domain.models or model._meta.scope_level != _scope_level(self.scope)
        ):
            raise OperationError("invalid_statement", "Model is not declared for this scope.")

    @staticmethod
    def _fields(model):
        return tuple(field for field in model._meta.sorted_fields if field.name != "scope")

    @staticmethod
    def _values(model, values):
        if "scope" in values or not values.keys() <= model._meta.fields.keys():
            raise OperationError("constraint", "Invalid model fields.")
        return values

    def _condition(self, model, key, match=None):
        names = model_key(model)
        if not isinstance(key, tuple) or len(key) != len(names):
            raise OperationError("constraint", "Invalid primary key.")
        condition = model.scope == self.identity
        for name, value in (*zip(names, key, strict=True), *(match or {}).items()):
            condition &= model._meta.fields[name] == value
        return condition

    def _execute(self, query):
        return execute(self.connection, query)

    def get(self, model, key):
        self._check(model)
        fields = self._fields(model)
        row = self._execute(model.select(*fields).where(self._condition(model, key))).fetchone()
        if row is None:
            return None
        return {field.name: field.python_value(value) for field, value in zip(fields, row, strict=True)}

    def insert(self, model, values):
        self._check(model, write=True)
        self._execute(model.insert(scope=self.identity, **self._values(model, values)))

    def put(self, model, values):
        self._check(model, write=True)
        fields = model._meta.fields
        key = ("scope", *model_key(model))
        query = model.insert(scope=self.identity, **self._values(model, values))
        changes = [fields[name] for name in values if name not in key]
        if changes:
            query = query.on_conflict(conflict_target=[fields[name] for name in key], preserve=changes)
        else:
            query = query.on_conflict_ignore()
        self._execute(query)

    def _change(self, model, key, query, match):
        condition = self._condition(model, key, self._values(model, match or {}))
        if self._execute(query.where(condition)).rowcount:
            return Change.CHANGED
        if match and self._execute(model.select(model.scope).where(self._condition(model, key))).fetchone():
            return Change.CONFLICT
        return Change.MISSING

    def update(self, model, key, changes, match=None):
        self._check(model, write=True)
        if not changes or changes.keys() & set(model_key(model)):
            raise OperationError("constraint", "Invalid changes.")
        return self._change(model, key, model.update(**self._values(model, changes)), match)

    def delete(self, model, key, match=None):
        self._check(model, write=True)
        return self._change(model, key, model.delete(), match)

    def delete_matching(self, model, match):
        self._check(model, write=True)
        if not match:
            raise OperationError("constraint", "Bulk deletion requires a filter.")
        filters = self._values(model, match)
        predicates = (model._meta.fields[name] == value for name, value in filters.items())
        query = model.delete().where(model.scope == self.identity, *predicates)
        return self._execute(query).rowcount

    def relation(self, model, *, instance=""):
        self._check(model)
        key = (model, instance)
        relation = self.relations.get(key)
        if relation is None:
            fields = (field.alias(field.name) for field in self._fields(model))
            source = model.select(*fields).where(model.scope == self.identity)
            relation = self.relations[key] = source.cte(f"scoped_{len(self.relations)}")
        return relation

    def catalog(self, model):
        self._check()
        if not isinstance(self.scope, Global) or model not in self.domain.catalog_models:
            raise OperationError("invalid_statement", "Model is not declared for global catalog reads.")
        relation = self.catalog_relations.get(model)
        if relation is None:
            fields = (field.alias(field.name) for field in self._fields(model))
            source = model.select(
                *fields, ScopeRecord.session.alias("_session"), ScopeRecord.thread.alias("_thread"),
            ).join(ScopeRecord, on=(model.scope == ScopeRecord.id))
            relation = self.catalog_relations[model] = source.cte(f"catalog_{len(self.catalog_relations)}")
        return relation

    def _read(self, query, *, order=(), request=None, descending=False):
        self._check()
        scoped = ((model, cte) for (model, _), cte in self.relations.items())
        relations = (*scoped, *self.catalog_relations.items())
        ctes = tuple(dict.fromkeys((*(cte for _, cte in relations), *(query._cte_list or ()))))
        query = query.with_cte()
        statement, values = query.sql()
        query_key = f"{order} {descending} {statement}"
        params = tuple((str(index), value) for index, value in enumerate(values))
        source = query.alias("result")
        select = Select((source,), (SQL("*"),)).with_cte(*ctes)
        if request is None:
            select = select.limit(2)
        else:
            if request.rows < 1 or request.bytes < 1:
                raise OperationError("constraint", "Invalid page size or order.")
            columns = tuple(getattr(source.c, name) for name in order)
            after = request.after
            if after is not None:
                if (
                    not columns or not isinstance(after, Cursor)
                    or (after.domain, after.query, after.scope, after.params)
                    != (self.domain.owner, query_key, self.scope, params)
                    or len(after.key) != len(order)
                ):
                    raise OperationError("invalid_cursor", "Cursor does not belong to this query.")
                bound = Tuple(*after.key)
                key = Tuple(*columns)
                select = select.where(key < bound if descending else key > bound)
            if columns:
                select = select.order_by(*(column.desc() if descending else column.asc() for column in columns))
            select = select.limit(request.rows + 1)

        access = {(model._meta.table_name, relation._alias) for model, relation in relations}
        access.update((ScopeRecord._meta.table_name, relation._alias) for relation in self.catalog_relations.values())

        def authorize(action, table, _column, _database, source):
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ and (table, source) in access:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        self.connection.set_authorizer(authorize)
        try:
            cursor = self._execute(select)
            names = tuple(column[0] for column in cursor.description)
            rows = []
            remaining = request.bytes if request else None
            for raw in cursor:
                row = dict(zip(names, raw, strict=True))
                if request:
                    remaining -= _row_bytes(row)
                    if remaining < 0 or len(rows) == request.rows:
                        if not rows:
                            raise OperationError("budget_exceeded", "First row exceeds the page budget.")
                        key = tuple(rows[-1][name] for name in order)
                        next_cursor = Cursor(self.domain.owner, query_key, self.scope, params, key)
                        return Page(tuple(rows), next_cursor)
                rows.append(row)
            return Page(tuple(rows), None)
        finally:
            self.connection.set_authorizer(None)

    def one(self, query):
        rows = self._read(query).rows
        if len(rows) > 1:
            raise OperationError("constraint", "Query returned more than one row.")
        return rows[0] if rows else None

    def page(self, query, request, *, order, descending=False):
        if not order:
            raise OperationError("constraint", "Pagination requires a stable order.")
        return self._read(query, order=order, request=request, descending=descending)

    def scan(self, query, request, *, order, descending=False):
        while True:
            page = self.page(query, request, order=order, descending=descending)
            yield from page.rows
            if page.next is None:
                return
            request = replace(request, after=page.next)

    def page_records(self, model, request):
        relation = self.relation(model)
        fields = self._fields(model)
        query = relation.select_from(*(getattr(relation.c, field.name) for field in fields))
        page = self._read(query, request=request, order=model_key(model))
        return Page(tuple(
            {field.name: field.python_value(row[field.name]) for field in fields}
            for row in page.rows
        ), page.next)
