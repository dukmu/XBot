"""Physical SQLite open, publication and error handling."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.impl.schema import APPLICATION_ID, CATALOG, FORMAT_VERSION


DATABASE = Path("storage/state.sqlite3")


def connect(path: Path, mode: str, *, shared_thread: bool = False) -> sqlite3.Connection:
    connection = sqlite3.connect(
        path.as_uri() + f"?mode={mode}",
        uri=True,
        isolation_level=None,
        check_same_thread=not shared_thread,
    )
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA trusted_schema = OFF")
        if mode == "ro":
            connection.execute("PRAGMA query_only = ON")
        else:
            connection.execute("PRAGMA synchronous = FULL")
        return connection
    except BaseException:
        connection.close()
        raise


def verify_format(connection: sqlite3.Connection) -> None:
    application = connection.execute("PRAGMA application_id").fetchone()[0]
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if (application, version) != (APPLICATION_ID, FORMAT_VERSION):
        raise OperationError("unsupported_format", "Unsupported storage database format.")


def sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def initialize(root: Path, path: Path) -> None:
    sessions = root / "sessions"
    if any((root / entry).exists() for entry in ("store.json", "plugin-state.sqlite3")) or (
        sessions.is_dir()
        and any(
            (session / "state.sqlite3").exists() or (session / "threads").exists()
            for session in sessions.iterdir()
        )
    ):
        raise OperationError("unsupported_format", "Choose a new data root for this storage format.")

    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".initialize-", dir=path.parent) as staging:
        staged = Path(staging) / path.name
        with closing(connect(staged, "rwc")) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                "BEGIN IMMEDIATE;\n"
                f"PRAGMA application_id = {APPLICATION_ID};\n"
                f"PRAGMA user_version = {FORMAT_VERSION};\n"
                + CATALOG
                + "COMMIT;\n"
            )
        try:
            os.link(staged, path)
        except FileExistsError:
            # Another opener already published a database.
            pass
        sync_directory(path.parent)
        sync_directory(root)


def sql_error(error: sqlite3.Error) -> OperationError:
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        return OperationError("busy", "The storage database is busy.", retryable=True)
    if code in {sqlite3.SQLITE_CONSTRAINT, sqlite3.SQLITE_MISMATCH}:
        return OperationError("constraint", str(error))
    if code == sqlite3.SQLITE_READONLY:
        return OperationError("read_only", "The storage database is read-only.")
    if code == sqlite3.SQLITE_NOTADB:
        return OperationError("unsupported_format", "The storage file is not a database.")
    if code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_SCHEMA}:
        return OperationError("corrupt", str(error))
    if code in {sqlite3.SQLITE_AUTH, sqlite3.SQLITE_RANGE, sqlite3.SQLITE_ERROR}:
        return OperationError("invalid_statement", str(error))
    return OperationError("storage_io", str(error))
