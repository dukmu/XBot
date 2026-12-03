"""Owner-scoped ORM behavior through the mounted persistence service."""

import asyncio

import pytest
from peewee import CompositeKey, IntegerField, TextField

from XBotv2.core.api.paths import RuntimePaths
from XBotv2.runtime import open_runtime
from XBotv2.persistence.api.contracts import Global, PERSISTENCE, PageRequest
from XBotv2.persistence.api.orm import Record


class Entry(Record):
    key = TextField()
    value = IntegerField()

    class Meta:
        scope_level = "global"
        primary_key = CompositeKey("scope", "key")


def _model(owner):
    class OwnerEntry(Entry):
        class Meta:
            table_name = f"data:{owner}:entries"
            primary_key = CompositeKey("scope", "key")

    return OwnerEntry


@pytest.fixture
async def store(tmp_path):
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path))
    try:
        yield root.require(PERSISTENCE)
    finally:
        await root.close()


def owner(store, name):
    model = _model(name)
    return store.bind(name, model).at(Global()), model


async def test_committed_changes_are_visible_to_another_runtime(store, tmp_path):
    writer, entries = owner(store, "sample")
    writer.write(lambda tx: tx.insert(entries, {"key": "enabled", "value": 1}))
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path))
    try:
        reader, reader_entries = owner(root.require(PERSISTENCE), "sample")
        assert reader.read(lambda tx: tx.get(reader_entries, ("enabled",))) == {
            "key": "enabled",
            "value": 1,
        }
        writer.write(lambda tx: tx.delete(entries, ("enabled",)))
        assert reader.read(lambda tx: tx.get(reader_entries, ("enabled",))) is None
    finally:
        await root.close()


def test_independent_owner_handles_preserve_updates(store):
    first, entries = owner(store, "shared")
    second, second_entries = owner(store, "shared")
    first.write(lambda tx: tx.insert(entries, {"key": "first", "value": 1}))
    second.write(lambda tx: tx.insert(second_entries, {"key": "second", "value": 2}))
    assert first.read(lambda tx: tx.get(entries, ("second",)))["value"] == 2
    assert second.read(lambda tx: tx.get(second_entries, ("first",)))["value"] == 1


async def test_concurrent_tasks_preserve_each_committed_row(store):
    scope, entries = owner(store, "concurrent")

    def insert(index):
        scope.write(lambda tx: tx.insert(entries, {"key": f"key_{index}", "value": index}))

    await asyncio.gather(*(asyncio.to_thread(insert, index) for index in range(10)))
    page = scope.read(lambda tx: tx.page_records(entries, PageRequest(10, 8192)))
    assert [row["value"] for row in page.rows] == list(range(10))


def test_models_with_the_same_name_are_isolated_by_owner(store):
    first, entries = owner(store, "first_owner")
    other, other_entries = owner(store, "other_owner")
    first.write(lambda tx: tx.insert(entries, {"key": "shared", "value": 42}))
    assert other.read(lambda tx: tx.get(other_entries, ("shared",))) is None
    assert first.read(lambda tx: tx.get(entries, ("shared",)))["value"] == 42


def test_modifying_a_read_row_does_not_change_durable_values(store):
    scope, entries = owner(store, "copy")
    scope.write(lambda tx: tx.insert(entries, {"key": "sample", "value": 1}))
    row = scope.read(lambda tx: tx.get(entries, ("sample",)))
    row["value"] = 99
    assert scope.read(lambda tx: tx.get(entries, ("sample",)))["value"] == 1
