"""SQLite file format and owner participation triggers."""

import re


APPLICATION_ID = 0x58424442
FORMAT_VERSION = 4

_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


def name(value: str) -> str:
    if _NAME.fullmatch(value) is None:
        raise ValueError(f"Invalid storage name: {value!r}")
    return value


def quoted(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def owner_triggers(owner: str, model: str):
    # Exact owner participation can be queried without opening owner records.
    prefix = f"count:{owner}:{model}"
    table = quoted(f"data:{owner}:{model}")
    yield (
        f"CREATE TRIGGER {quoted(prefix + ':insert')} AFTER INSERT ON {table} BEGIN "
        "INSERT INTO storage_scope_owners VALUES (NEW._scope, "
        f"'{owner}', 1) ON CONFLICT (scope, owner) DO UPDATE SET rows = rows + 1; END"
    )
    yield (
        f"CREATE TRIGGER {quoted(prefix + ':delete')} AFTER DELETE ON {table} BEGIN "
        f"UPDATE storage_scope_owners SET rows = rows - 1 WHERE scope = OLD._scope AND owner = '{owner}'; "
        f"DELETE FROM storage_scope_owners WHERE scope = OLD._scope AND owner = '{owner}' AND rows = 0; END"
    )
