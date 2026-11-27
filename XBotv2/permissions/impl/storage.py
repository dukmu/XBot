"""Durable grants owned by the Permissions plugin."""

from pydantic import TypeAdapter

from XBotv2.core.api.file_io import run_file_io
from XBotv2.permissions.api.models import PermissionRule
from XBotv2.persistence.api.contracts import Field, Model, OwnerSchema, ScopedStore, ValueType
from XBotv2.session.api.storage import ThreadRepository

_GRANTS = Model(
    "grants",
    "thread",
    (Field("id", ValueType.TEXT), Field("rules", ValueType.BYTES)),
    ("id",),
)
_KEY = ("session",)
_RULES = TypeAdapter(list[PermissionRule])
SCHEMA = OwnerSchema("permissions", 1, (_GRANTS,))


class PermissionGrants:
    def __init__(self, data: ScopedStore, thread: ThreadRepository) -> None:
        self._data = data
        self._thread = thread

    async def read(self) -> list[PermissionRule]:
        row = await run_file_io(self._data.read, lambda tx: tx.get(_GRANTS, _KEY))
        return _RULES.validate_json(row["rules"]) if row else []

    async def replace(self, grants: list[PermissionRule]) -> None:
        def write(tx):
            if not grants:
                tx.delete(_GRANTS, _KEY)
                return
            rules = _RULES.dump_json(grants, exclude_none=True)
            if tx.get(_GRANTS, _KEY) is None:
                tx.insert(_GRANTS, {"id": _KEY[0], "rules": rules})
            else:
                tx.update(_GRANTS, _KEY, {"rules": rules})

        await self._thread.ensure()
        await run_file_io(self._data.write, write)
