"""Scoped, callback-lifetime transactions for owner models."""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Mapping

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.contracts import (
    Change,
    Cursor,
    Global,
    Page,
    SessionScope,
    ThreadScope,
    ValueType,
)
from XBotv2.persistence.impl import schema
from XBotv2.persistence.impl.store import scope_id


def _level(scope):
    return (
        "global"
        if isinstance(scope, Global)
        else "session"
        if isinstance(scope, SessionScope)
        else "thread"
    )


def _value(field, value):
    if value is None:
        if field.nullable:
            return None
    elif field.type is ValueType.BOOL and type(value) is bool:
        return int(value)
    elif field.type is ValueType.INT and type(value) is int and -(2**63) <= value < 2**63:
        return value
    elif field.type is ValueType.FLOAT and type(value) is float and math.isfinite(value):
        return value
    elif field.type is ValueType.TEXT and type(value) is str:
        value.encode("utf-8")
        return value
    elif field.type is ValueType.BYTES and type(value) is bytes:
        return value
    raise OperationError("constraint", f"Invalid value for {field.name}.")


def _result(fields, values):
    return {
        field.name: bool(value) if field.type is ValueType.BOOL and value is not None else value
        for field, value in zip(fields, values, strict=True)
    }


def _size(row):
    return sum(
        0
        if v is None
        else 1
        if type(v) is bool
        else 8
        if type(v) in (int, float)
        else len(v.encode("utf-8"))
        if type(v) is str
        else len(v)
        for v in row.values()
    )


class Domain:
    def __init__(self, store, owner, models):
        self.store, self.owner, self.models = store, owner, models

    def at(self, scope, lease=None):
        from XBotv2.persistence.impl.store import scope_key

        scope_key(scope)
        return Scoped(self, scope, lease)


class Scoped:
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
    def __init__(self, domain, scope, identity, connection, write):
        self.domain, self.scope, self.identity, self.connection, self.write = (
            domain,
            scope,
            identity,
            connection,
            write,
        )
        self.active = True

    def _model(self, model, write=False):
        self._active(write)
        if self.domain.models.get(model.name) != model or model.level != _level(self.scope):
            raise OperationError("invalid_statement", "Model is not declared for this scope.")
        return schema.quoted(schema.model_table(self.domain.owner.owner, model.name))

    def _active(self, write=False):
        if not self.active:
            raise OperationError("transaction_closed", "Transaction callback has ended.")
        if write and not self.write:
            raise OperationError("read_only", "Transaction is read-only.")

    def _fields(self, model, values, *, required=False):
        fields = {f.name: f for f in model.fields}
        if (
            not isinstance(values, Mapping)
            or not set(values) <= fields.keys()
            or (required and set(values) != fields.keys())
        ):
            raise OperationError("constraint", "Invalid model fields.")
        return {name: _value(fields[name], value) for name, value in values.items()}

    def _key(self, model, key):
        if not isinstance(key, tuple) or len(key) != len(model.primary_key):
            raise OperationError("constraint", "Invalid primary key.")
        return self._fields(model, dict(zip(model.primary_key, key, strict=True)))

    def get(self, model, key):
        table = self._model(model)
        keys = self._key(model, key)
        if self.identity is None:
            return None
        where = " AND ".join(f"{schema.quoted(k)}=?" for k in keys)
        row = self.connection.execute(
            f"SELECT {schema.columns(f.name for f in model.fields)} FROM {table} WHERE _scope=? AND {where}",
            (self.identity, *keys.values()),
        ).fetchone()
        return None if row is None else _result(model.fields, row)

    def insert(self, model, row):
        table = self._model(model, True)
        values = self._fields(model, row, required=True)
        self.connection.execute(
            f"INSERT INTO {table} ({schema.columns(('_scope', *values))}) VALUES ({','.join('?' for _ in range(len(values) + 1))})",
            (self.identity, *values.values()),
        )

    def _change(self, model, key, changes, match, delete):
        table = self._model(model, True)
        keys = self._key(model, key)
        tests = self._fields(model, match or {})
        values = self._fields(model, changes)
        if set(values) & set(model.primary_key) or (not delete and not values):
            raise OperationError("constraint", "Invalid changes.")
        where = " AND ".join(f"{schema.quoted(k)} IS ?" for k in (*keys, *tests))
        prefix = "DELETE" if delete else "UPDATE"
        assignment = "" if delete else " SET " + ", ".join(f"{schema.quoted(k)}=?" for k in values)
        result = self.connection.execute(
            f"{prefix} FROM {table} WHERE _scope=? AND {where}"
            if delete
            else f"{prefix} {table}{assignment} WHERE _scope=? AND {where}",
            (*values.values(), self.identity, *keys.values(), *tests.values()),
        )
        if result.rowcount:
            return Change.CHANGED
        if not tests:
            return Change.MISSING
        key_where = " AND ".join(f"{schema.quoted(k)}=?" for k in keys)
        exists = self.connection.execute(
            f"SELECT 1 FROM {table} WHERE _scope=? AND {key_where}",
            (self.identity, *keys.values()),
        ).fetchone()
        return Change.CONFLICT if exists else Change.MISSING

    def update(self, model, key, changes, match=None):
        return self._change(model, key, changes, match, False)

    def delete(self, model, key, match=None):
        return self._change(model, key, {}, match, True)

    def execute(self, mutation, params):
        self._active(True)
        if mutation not in self.domain.owner.mutations:
            raise OperationError("invalid_statement", "Undeclared mutation.")
        model = self.domain.models[mutation.model]
        table = self._model(model, True)
        fields = self._fields(model, params)
        if set(fields) != set(mutation.where) | set(mutation.set_fields):
            raise OperationError("constraint", "Invalid mutation parameters.")
        operator = " OR " if mutation.match_any else " AND "
        where = operator.join(f"{schema.quoted(k)} IS ?" for k in mutation.where)
        if mutation.set_fields:
            statement = f"UPDATE {table} SET " + ", ".join(
                f"{schema.quoted(k)}=?" for k in mutation.set_fields
            )
        else:
            statement = f"DELETE FROM {table}"
        result = self.connection.execute(
            f"{statement} WHERE _scope=? AND ({where})",
            (
                *[fields[k] for k in mutation.set_fields],
                self.identity,
                *[fields[k] for k in mutation.where],
            ),
        )
        return result.rowcount

    def _query(self, query, params, request=None):
        self._active()
        if query not in self.domain.owner.queries or query.level != _level(self.scope):
            raise OperationError("invalid_statement", "Undeclared query or scope.")
        if not isinstance(params, Mapping) or any(
            not isinstance(k, str) or k.startswith("__storage_") for k in params
        ):
            raise OperationError("constraint", "Invalid query parameters.")
        # Physical identifiers are private; prevent SQL from shadowing a logical
        # CTE and naming an underlying table directly.
        if re.search(r"data\s*:", query.sql, re.IGNORECASE) or re.search(
            r"\bstorage_", query.sql, re.IGNORECASE
        ):
            raise OperationError("invalid_statement", "Physical storage names are private.")
        ctes = []
        tables = {}
        for model in self.domain.models.values():
            table = schema.model_table(self.domain.owner.owner, model.name)
            tables[table] = model.name
            condition = "" if query.all_scopes else " WHERE _scope=:__storage_scope"
            ctes.append(
                f"{schema.quoted(model.name)} AS (SELECT {schema.columns(f.name for f in model.fields)} FROM {schema.quoted(table)}{condition})"
            )
        args = dict(params, __storage_scope=self.identity)
        sql = "WITH " + ", ".join(ctes) + " SELECT * FROM (" + query.sql + ") AS __storage_query"
        if request is not None:
            if (
                not query.order
                or type(request.rows) is not int
                or type(request.bytes) is not int
                or request.rows < 1
                or request.bytes < 1
            ):
                raise OperationError("constraint", "Invalid page request or ordering.")
            if request.after is not None:
                cursor = request.after
                if (
                    not isinstance(cursor, Cursor)
                    or (cursor.domain, cursor.query, cursor.scope, cursor.params)
                    != (
                        self.domain.owner.owner,
                        query.name,
                        self.scope,
                        tuple(sorted(params.items())),
                    )
                    or len(cursor.key) != len(query.order)
                ):
                    raise OperationError("invalid_cursor", "Cursor does not belong to this query.")
                fields = {f.name: f for f in query.fields}
                for i, (name, value) in enumerate(zip(query.order, cursor.key, strict=True)):
                    args[f"__storage_key{i}"] = _value(fields[name], value)
                op = "<" if query.descending else ">"
                sql += (
                    f" WHERE ({schema.columns(query.order)}) {op} ("
                    + ",".join(f":__storage_key{i}" for i in range(len(query.order)))
                    + ")"
                )
            sql += (
                " ORDER BY "
                + ", ".join(
                    schema.quoted(k) + (" DESC" if query.descending else " ASC")
                    for k in query.order
                )
                + " LIMIT :__storage_limit"
            )
            args["__storage_limit"] = request.rows + 1
        if request is None:
            sql += " LIMIT 2"

        def authorize(action, arg1, arg2, db, source):
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ and arg1 in tables and source == tables[arg1]:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        self.connection.set_authorizer(authorize)
        try:
            result = self.connection.execute(sql, args)
            if tuple(column[0] for column in result.description) != tuple(
                f.name for f in query.fields
            ):
                raise OperationError(
                    "invalid_statement", "Query result fields differ from declaration."
                )
            if request is None:
                return [_result(query.fields, row) for row in result]
            accepted, size, more = [], 0, False
            for raw in result:
                row = _result(query.fields, raw)
                if len(accepted) == request.rows:
                    more = True
                    break
                size += _size(row)
                if size > request.bytes:
                    if not accepted:
                        raise OperationError(
                            "budget_exceeded", "First row exceeds the page budget."
                        )
                    more = True
                    break
                accepted.append(row)
            next_cursor = None
            if more:
                next_cursor = Cursor(
                    self.domain.owner.owner,
                    query.name,
                    self.scope,
                    tuple(sorted(params.items())),
                    tuple(accepted[-1][k] for k in query.order),
                )
            return Page(tuple(accepted), next_cursor)
        finally:
            self.connection.set_authorizer(None)

    def one(self, query, params):
        rows = self._query(query, params)
        if len(rows) > 1:
            raise OperationError("constraint", "Query returned more than one row.")
        return rows[0] if rows else None

    def page(self, query, params, request):
        return self._query(query, params, request)
