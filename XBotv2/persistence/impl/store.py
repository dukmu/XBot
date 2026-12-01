"""Store lifecycle, owner registration and generic storage scopes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
import fcntl
import json
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Condition, Lock, local
from typing import Literal

from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import publish_new_file
from XBotv2.persistence.api.contracts import (
    BackupInfo,
    Global,
    IntegrityReport,
    OwnerSchema,
    Removal,
    Scope,
    SessionScope,
    ThreadScope,
)
from XBotv2.persistence.impl import database, schema


def scope_key(scope: Scope) -> tuple[str, str]:
    if isinstance(scope, Global):
        return "", ""
    if (
        not isinstance(scope, (SessionScope, ThreadScope))
        or not isinstance(scope.session_id, str)
        or not scope.session_id
    ):
        raise ValueError("A session scope requires a nonempty session ID")
    if isinstance(scope, SessionScope):
        return scope.session_id, ""
    if not isinstance(scope.thread_id, str) or not scope.thread_id:
        raise ValueError("A thread scope requires a nonempty thread ID")
    return scope.session_id, scope.thread_id


def scope_id(
    connection: sqlite3.Connection, scope: Scope, *, create: bool = False
) -> int | None:
    session, thread = scope_key(scope)
    row = connection.execute(
        "SELECT id FROM storage_scopes WHERE session=? AND thread=?", (session, thread)
    ).fetchone()
    if row is not None:
        return row[0]
    if connection.execute(
        "SELECT 1 FROM storage_removed_scopes WHERE session=? AND (thread='' OR thread=?)",
        (session, thread),
    ).fetchone():
        raise OperationError("scope_conflict", "The storage scope has been removed.")
    if not create:
        return None
    parent = 1 if not thread else scope_id(connection, SessionScope(session))
    if parent is None:
        raise OperationError("scope_conflict", "The parent session is missing.")
    return connection.execute(
        "INSERT INTO storage_scopes(session, thread, parent) VALUES (?, ?, ?) RETURNING id",
        (session, thread, parent),
    ).fetchone()[0]


class WriteLease:
    def __init__(self, store: Store, session: SessionScope, descriptor: int) -> None:
        self._store = store
        self._session = session
        self._descriptor = descriptor

    def release(self) -> None:
        self._store._require_outside_transaction()
        with self._store._writer_lock:
            self._release()

    def _release(self) -> None:
        if self._descriptor != -1:
            os.close(self._descriptor)
            self._descriptor = -1
            with self._store._changed:
                self._store._leases.discard(self)

    def __enter__(self) -> WriteLease:
        return self

    def __exit__(self, *args) -> None:
        self.release()


class Store:
    @classmethod
    def open(cls, data_root: Path, mode: Literal["read_only", "read_write"] = "read_write") -> Store:
        if mode not in {"read_only", "read_write"}:
            raise ValueError("Invalid storage open mode")
        root = Path(data_root).resolve()
        path = root / database.DATABASE
        read_only = mode == "read_only"
        try:
            if not path.exists() and not path.is_symlink():
                if read_only:
                    raise OperationError("storage_missing", "Storage database does not exist.")
                database.initialize(root, path)
            if path.is_symlink() or not path.is_file():
                raise OperationError("unsupported_format", "Storage requires a regular database file.")
            with closing(database.connect(path, "ro")) as connection:
                database.verify_format(connection)
            writer = None if read_only else database.connect(path, "rw", shared_thread=True)
        except sqlite3.Error as error:
            raise database.sql_error(error) from error
        return cls(root, path, writer)

    def __init__(self, root: Path, path: Path, writer: sqlite3.Connection | None) -> None:
        self._root = root
        self._path = path
        self._writer = writer
        self._read_only = writer is None
        self._writer_lock = Lock()
        self._changed = Condition()
        self._closing = False
        self._closed = False
        self._active = 0
        self._leases: set[WriteLease] = set()
        self._local = local()

    def _require_outside_transaction(self) -> None:
        if getattr(self._local, "transaction", False):
            raise OperationError("transaction_active", "Use the existing transaction handle.")

    @contextmanager
    def _admit(self, *, write: bool = False) -> Iterator[None]:
        self._require_outside_transaction()
        with self._changed:
            if self._closing:
                raise OperationError("storage_closed", "Storage is closing.")
            if write and self._read_only:
                raise OperationError("read_only", "The storage store is read-only.")
            self._active += 1
        try:
            yield
        finally:
            with self._changed:
                self._active -= 1
                self._changed.notify_all()

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            with self._admit(write=write):
                if write:
                    with self._writer_lock:
                        assert self._writer is not None
                        with self._run(self._writer, write=True):
                            yield self._writer
                else:
                    with closing(database.connect(self._path, "ro")) as connection:
                        with self._run(connection, write=False):
                            yield connection
        except sqlite3.Error as error:
            raise database.sql_error(error) from error

    @contextmanager
    def _run(self, connection: sqlite3.Connection, *, write: bool) -> Iterator[None]:
        connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        self._local.transaction = True
        try:
            yield
            try:
                connection.commit()
            except sqlite3.Error as error:
                if write and not connection.in_transaction:
                    raise OperationError("commit_unknown", "Could not confirm the write commit.") from error
                raise
        finally:
            self._local.transaction = False
            if connection.in_transaction:
                connection.rollback()

    def bind(self, owner: OwnerSchema):
        from XBotv2.persistence.impl.transactions import Domain

        schema.validate(owner)
        models = {model.name: model for model in owner.models}
        definition = schema.definition(owner)

        def stored(connection):
            return connection.execute(
                "SELECT version, models FROM storage_domains WHERE owner=?", (owner.owner,)
            ).fetchone()

        with self._transaction() as connection:
            registered = stored(connection)
        if not self._read_only and registered != (owner.version, definition):
            with self._transaction(write=True) as connection:
                registered = stored(connection)
                if registered is None:
                    connection.execute(
                        "INSERT INTO storage_domains VALUES (?, ?, ?)",
                        (owner.owner, owner.version, definition),
                    )
                    additions = models
                elif registered[0] + 1 == owner.version:
                    previous = {item["name"]: item for item in json.loads(registered[1])}
                    current = {item["name"]: item for item in json.loads(definition)}
                    if not current.keys() - previous.keys() or any(
                        current.get(name) != value for name, value in previous.items()
                    ):
                        raise OperationError("schema_conflict", f"Storage schema changed for {owner.owner!r}.")
                    additions = {name: model for name, model in models.items() if name not in previous}
                    connection.execute(
                        "UPDATE storage_domains SET version=?, models=? WHERE owner=?",
                        (owner.version, definition, owner.owner),
                    )
                else:
                    additions = None
                if additions is not None:
                    for model in additions.values():
                        for statement in schema.create_model(owner.owner, model, models):
                            connection.execute(statement)
                    registered = (owner.version, definition)
        if registered is None:
            raise OperationError("storage_missing", f"Storage owner {owner.owner!r} is unregistered.")
        if registered != (owner.version, definition):
            raise OperationError("schema_conflict", f"Storage schema changed for {owner.owner!r}.")
        return Domain(self, owner, models)

    def acquire(self, session: SessionScope) -> WriteLease:
        if not isinstance(session, SessionScope):
            raise ValueError("A write lease belongs to a session")
        identity, _ = scope_key(session)
        with self._admit(write=True):
            directory = self._root / "locks" / "sessions"
            directory.mkdir(parents=True, exist_ok=True)
            filename = sha256(identity.encode("utf-8")).hexdigest() + ".lock"
            descriptor = os.open(directory / filename, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise OperationError("busy", "The session already has a writer.", retryable=True) from error
                with self._transaction() as connection:
                    scope_id(connection, session)
                lease = WriteLease(self, session, descriptor)
                with self._changed:
                    self._leases.add(lease)
                return lease
            except BaseException:
                os.close(descriptor)
                raise

    def _require_lease(self, scope: Scope, lease: WriteLease | None) -> None:
        if isinstance(scope, Global):
            return
        if (
            lease is None
            or lease._store is not self
            or lease._descriptor == -1
            or scope.session_id != lease._session.session_id
        ):
            raise OperationError("scope_conflict", "The current session write lease is required.")

    def owners(self, scope: SessionScope | ThreadScope) -> frozenset[str]:
        if isinstance(scope, Global):
            raise ValueError("Owner listing requires a session or thread")
        with self._transaction() as connection:
            identity = scope_id(connection, scope)
            if identity is None:
                return frozenset()
            return frozenset(
                row[0]
                for row in connection.execute(
                    "SELECT DISTINCT owned.owner FROM storage_scope_owners owned "
                    "JOIN storage_scopes space ON owned.scope = space.id "
                    "WHERE space.id=? OR (? AND space.parent=?)",
                    (identity, isinstance(scope, SessionScope), identity),
                )
            )

    def remove_scope(self, scope: SessionScope | ThreadScope, lease: WriteLease) -> Removal:
        if isinstance(scope, Global):
            raise ValueError("The global storage scope cannot be removed")
        with self._transaction(write=True) as connection:
            self._require_lease(scope, lease)
            session, thread = scope_key(scope)
            row = connection.execute(
                "SELECT id FROM storage_scopes WHERE session=? AND thread=?", (session, thread)
            ).fetchone()
            if row is None:
                return Removal.MISSING
            connection.execute("DELETE FROM storage_scopes WHERE id=?", (row[0],))
            connection.execute("INSERT INTO storage_removed_scopes VALUES (?, ?)", (session, thread))
        if isinstance(scope, SessionScope):
            lease.release()
        return Removal.REMOVED

    def check(self) -> IntegrityReport:
        with self._transaction() as connection:
            issues = [
                issue for (issue,) in connection.execute("PRAGMA integrity_check") if issue != "ok"
            ]
            issues.extend(
                f"Foreign key {number} in {table} references {parent}, row {row}"
                for table, row, parent, number in connection.execute("PRAGMA foreign_key_check")
            )
            return IntegrityReport(tuple(issues))

    def backup(self, destination: Path) -> BackupInfo:
        destination = Path(destination).absolute()
        if destination.exists() or destination.is_symlink():
            raise OperationError("destination_conflict", "Backup destination already exists.")
        try:
            with self._admit(), TemporaryDirectory(
                dir=destination.parent, prefix=".storage-backup-"
            ) as staging:
                staged = Path(staging) / destination.name
                with (
                    closing(database.connect(self._path, "ro")) as source,
                    closing(database.connect(staged, "rwc")) as target,
                ):
                    source.backup(target, pages=128)
                size = staged.stat().st_size
                publish_new_file(staged, destination)
                return BackupInfo(size)
        except FileExistsError as error:
            raise OperationError("destination_conflict", "Backup destination already exists.") from error
        except sqlite3.Error as error:
            raise database.sql_error(error) from error

    def close(self) -> None:
        self._require_outside_transaction()
        with self._changed:
            if self._closing:
                self._changed.wait_for(lambda: self._closed)
                return
            self._closing = True
            self._changed.wait_for(lambda: self._active == 0)
        try:
            with self._writer_lock:
                for lease in tuple(self._leases):
                    lease._release()
                if self._writer is not None:
                    self._writer.close()
        finally:
            with self._changed:
                self._closed = True
                self._changed.notify_all()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *args) -> None:
        self.close()
