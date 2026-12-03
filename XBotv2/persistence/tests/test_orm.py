import pytest
from peewee import CompositeKey, IntegerField, TextField

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.contracts import PageRequest, SessionScope
from XBotv2.persistence.api.orm import DocumentField, Record
from XBotv2.persistence.impl.store import Store


class Sample(Record):
    id = TextField()
    position = IntegerField()
    document = DocumentField(list[str])

    class Meta:
        table_name = "data:sample:items"
        scope_level = "session"
        without_rowid = True
        primary_key = CompositeKey("scope", "id")
        indexes = ((("scope", "position", "id"), False),)


def _page(tx, after=None):
    records = tx.relation(Sample)
    query = records.select_from(records.c.position, records.c.id)
    return tx.page(query, PageRequest(1, 128, after), order=("position", "id"))


def test_model_transactions_scope_rows_and_paginate_by_key(tmp_path):
    store = Store.open(tmp_path)
    records = store.bind("sample", Sample)
    try:
        with store.acquire(SessionScope("one")) as lease:
            first = records.at(SessionScope("one"), lease)
            first.write(lambda tx: tx.put(Sample, {"id": "a", "position": 1, "document": ["a"]}))
            first.write(lambda tx: tx.put(Sample, {"id": "b", "position": 1, "document": ["b"]}))
            first.write(lambda tx: tx.update(Sample, ("a",), {"document": ["changed"]}))
            assert first.read(lambda tx: tx.get(Sample, ("a",)))["document"] == ["changed"]
        with store.acquire(SessionScope("two")) as lease:
            second = records.at(SessionScope("two"), lease)
            second.write(lambda tx: tx.put(Sample, {"id": "a", "position": 0, "document": ["other"]}))

        page = first.read(_page)
        assert page.rows == ({"position": 1, "id": "a"},)
        next_page = first.read(lambda tx: _page(tx, page.next))
        assert next_page.rows == ({"position": 1, "id": "b"},)
        assert next_page.next is None
        assert second.read(_page).rows == ({"position": 0, "id": "a"},)
        with pytest.raises(OperationError, match="Cursor does not belong"):
            second.read(lambda tx: _page(tx, page.next))
        with pytest.raises(OperationError):
            first.read(lambda tx: tx.one(Sample.select(Sample.id)))
    finally:
        store.close()



class Singleton(Record):
    document = DocumentField(list[str])

    class Meta:
        table_name = "data:sample:singleton"
        scope_level = "session"
        primary_key = CompositeKey("scope")
        without_rowid = True


def test_singleton_pages_enforce_budget_and_cursor(tmp_path):
    with Store.open(tmp_path) as store:
        records = store.bind("sample", Sample, Singleton)
        scope = SessionScope("one")
        with store.acquire(scope) as lease:
            repository = records.at(scope, lease)
            repository.write(lambda tx: tx.put(Singleton, {"document": ["a document"]}))
            for identity in ("a", "b"):
                repository.write(lambda tx: tx.put(Sample, {
                    "id": identity, "position": 1, "document": [],
                }))
            cursor = repository.read(_page).next
            page = repository.read(lambda tx: tx.page_records(Singleton, PageRequest(1, 128)))
            assert page.rows == ({"document": ["a document"]},)
            assert page.next is None
            with pytest.raises(OperationError, match="First row exceeds the page budget"):
                repository.read(lambda tx: tx.page_records(Singleton, PageRequest(1, 1)))
            with pytest.raises(OperationError, match="Cursor does not belong"):
                repository.read(lambda tx: tx.page_records(Singleton, PageRequest(1, 128, cursor)))
