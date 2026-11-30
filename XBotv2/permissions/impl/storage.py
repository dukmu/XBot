"""Durable grants owned by the Permissions plugin."""

from pydantic import TypeAdapter

from XBotv2.core.api.file_io import run_file_io
from XBotv2.permissions.api.models import PermissionRule
from XBotv2.permissions.api.paths import PathResource
from XBotv2.persistence.api.contracts import Field, Model, OwnerSchema, ScopedStore, ValueType
from XBotv2.session.api.storage import ThreadRepository

_GRANTS = Model(
    "grants",
    "thread",
    (Field("id", ValueType.TEXT), Field("rules", ValueType.BYTES)),
    ("id",),
)
_RULES = TypeAdapter(list[PermissionRule])
_PATHS = TypeAdapter(list[PathResource])
SCHEMA = OwnerSchema("permissions", 1, (_GRANTS,))


class PermissionGrants:
    def __init__(self, data: ScopedStore, thread: ThreadRepository) -> None:
        self._data = data
        self._thread = thread

    async def read(self) -> list[PermissionRule]:
        return await self._read("session", _RULES)

    async def replace(self, grants: list[PermissionRule]) -> None:
        await self._replace("session", _RULES.dump_json(grants, exclude_none=True) if grants else None)

    async def read_paths(self) -> list[PathResource]:
        return await self._read("paths", _PATHS)

    async def replace_paths(self, grants: list[PathResource]) -> None:
        await self._replace("paths", _PATHS.dump_json(grants) if grants else None)

    async def _read(self, key: str, adapter: TypeAdapter[list]) -> list:
        row = await run_file_io(self._data.read, lambda tx: tx.get(_GRANTS, (key,)))
        return adapter.validate_json(row["rules"]) if row else []

    async def _replace(self, key: str, rules: bytes | None) -> None:
        def write(tx):
            if rules is None:
                tx.delete(_GRANTS, (key,))
            elif tx.get(_GRANTS, (key,)) is None:
                tx.insert(_GRANTS, {"id": key, "rules": rules})
            else:
                tx.update(_GRANTS, (key,), {"rules": rules})

        await self._thread.ensure()
        await run_file_io(self._data.write, write)
