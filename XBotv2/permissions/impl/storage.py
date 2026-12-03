"""Durable grants owned by the Permissions plugin."""

from peewee import CompositeKey, TextField
from pydantic import TypeAdapter

from XBotv2.core.api.file_io import run_file_io
from XBotv2.permissions.api.models import PermissionRule
from XBotv2.permissions.api.paths import PathResource
from XBotv2.persistence.api.orm import Record, Repository
from XBotv2.session.api.storage import ThreadRepository

class GrantRecord(Record):
    id = TextField()
    rules = TextField()

    class Meta:
        table_name = "data:permissions:grants"
        without_rowid = True
        primary_key = CompositeKey("scope", "id")


_RULES = TypeAdapter(list[PermissionRule])
_PATHS = TypeAdapter(list[PathResource])
OWNER = "permissions"


class PermissionGrants:
    def __init__(self, data: Repository, thread: ThreadRepository) -> None:
        self._data = data
        self._thread = thread

    async def read(self) -> list[PermissionRule]:
        return await self._read("session", _RULES)

    async def replace(self, grants: list[PermissionRule]) -> None:
        await self._replace("session", _RULES.dump_json(grants, exclude_none=True).decode() if grants else None)

    async def read_paths(self) -> list[PathResource]:
        return await self._read("paths", _PATHS)

    async def replace_paths(self, grants: list[PathResource]) -> None:
        await self._replace("paths", _PATHS.dump_json(grants).decode() if grants else None)

    async def _read(self, key: str, adapter: TypeAdapter[list]) -> list:
        row = await run_file_io(self._data.read, lambda tx: tx.get(GrantRecord, (key,)))
        return adapter.validate_json(row["rules"]) if row else []

    async def _replace(self, key: str, rules: str | None) -> None:
        def write(tx):
            if rules is None:
                tx.delete(GrantRecord, (key,))
            else:
                tx.put(GrantRecord, {"id": key, "rules": rules})

        await self._thread.ensure()
        await run_file_io(self._data.write, write)
