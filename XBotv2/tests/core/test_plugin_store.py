"""Owner-scoped ORM behavior through the mounted persistence service."""

import asyncio

import pytest

from XBotv2.core.api.paths import RuntimePaths
from XBotv2.runtime import open_runtime
from XBotv2.persistence.api.contracts import (
    PERSISTENCE,
    Field,
    Global,
    Model,
    OwnerSchema,
    PageRequest,
    Query,
    ValueType,
)


KEY = Field("key", ValueType.TEXT)
VALUE = Field("value", ValueType.INT)
ENTRIES = Model("entries", "global", (KEY, VALUE), ("key",))
ORDERED = Query(
    "ordered_entries", "global", "SELECT key, value FROM entries", (KEY, VALUE), ("key",)
)


@pytest.fixture
async def store(tmp_path):
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path))
    try:
        yield root.require(PERSISTENCE)
    finally:
        await root.close()


def owner(store, name):
    return store.bind(OwnerSchema(name, 1, (ENTRIES,), (ORDERED,))).at(Global())


async def test_committed_changes_are_visible_to_another_runtime(store, tmp_path):
    writer = owner(store, "sample")
    writer.write(lambda tx: tx.insert(ENTRIES, {"key": "enabled", "value": 1}))
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path))
    try:
        reader = owner(root.require(PERSISTENCE), "sample")
        assert reader.read(lambda tx: tx.get(ENTRIES, ("enabled",))) == {
            "key": "enabled",
            "value": 1,
        }
        writer.write(lambda tx: tx.delete(ENTRIES, ("enabled",)))
        assert reader.read(lambda tx: tx.get(ENTRIES, ("enabled",))) is None
    finally:
        await root.close()


def test_independent_owner_handles_preserve_updates(store):
    first = owner(store, "shared")
    second = owner(store, "shared")
    first.write(lambda tx: tx.insert(ENTRIES, {"key": "first", "value": 1}))
    second.write(lambda tx: tx.insert(ENTRIES, {"key": "second", "value": 2}))
    assert first.read(lambda tx: tx.get(ENTRIES, ("second",)))["value"] == 2
    assert second.read(lambda tx: tx.get(ENTRIES, ("first",)))["value"] == 1


async def test_concurrent_tasks_preserve_each_committed_row(store):
    scope = owner(store, "concurrent")

    def insert(index):
        scope.write(lambda tx: tx.insert(ENTRIES, {"key": f"key_{index}", "value": index}))

    await asyncio.gather(*(asyncio.to_thread(insert, index) for index in range(10)))
    page = scope.read(lambda tx: tx.page(ORDERED, {}, PageRequest(10, 8192)))
    assert [row["value"] for row in page.rows] == list(range(10))


def test_models_with_the_same_name_are_isolated_by_owner(store):
    first = owner(store, "first_owner")
    other = owner(store, "other_owner")
    first.write(lambda tx: tx.insert(ENTRIES, {"key": "shared", "value": 42}))
    assert other.read(lambda tx: tx.get(ENTRIES, ("shared",))) is None
    assert first.read(lambda tx: tx.get(ENTRIES, ("shared",)))["value"] == 42


def test_modifying_a_read_row_does_not_change_durable_values(store):
    scope = owner(store, "copy")
    scope.write(lambda tx: tx.insert(ENTRIES, {"key": "sample", "value": 1}))
    row = scope.read(lambda tx: tx.get(ENTRIES, ("sample",)))
    row["value"] = 99
    assert scope.read(lambda tx: tx.get(ENTRIES, ("sample",)))["value"] == 1
