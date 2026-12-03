from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import errno
import os
from pathlib import Path
import sqlite3

import pytest
from peewee import CompositeKey, IntegerField, TextField

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.contracts import (
    Change, PageRequest, Removal, SessionScope,
)
from XBotv2.persistence.api.orm import Record
from XBotv2.persistence.impl.store import Store
from XBotv2.persistence.impl.jsonl import Jsonl


class Item(Record):
    id = IntegerField()
    text = TextField()

    class Meta:
        table_name = "data:owner:items"
        scope_level = "session"
        primary_key = CompositeKey("scope", "id")


class Extra(Record):
    id = IntegerField()

    class Meta:
        table_name = "data:owner:extra"
        scope_level = "session"
        primary_key = CompositeKey("scope", "id")


def test_jsonl_retry_and_fixed_prefix_reads(tmp_path):
    log = Jsonl(tmp_path / "thread" / "rollout.jsonl")
    first, second = b'{"sequence":1}', b'{"sequence":2}'
    prefix = log.append_batch(0, first)
    end = log.append_batch(prefix, second)
    assert log.append_batch(0, first) == prefix
    assert log.head() == end
    with pytest.raises(OperationError, match="conflicts at byte 0"):
        log.append_batch(0, second)

    page = log.read_page(0, end, limit=3, budget=prefix)
    assert [item.body for item in page.batches] == [first]
    assert page.through == prefix
    assert not page.torn_tail
    remaining = log.read_page(page.through, end, limit=3, budget=prefix)
    assert [item.body for item in remaining.batches] == [second]
    assert remaining.through == end


def test_concurrent_initialization_and_backup_without_hardlinks(tmp_path, monkeypatch):
    def unsupported_link(*args):
        raise OSError(errno.EOPNOTSUPP, "hard links unavailable")

    monkeypatch.setattr(os, "link", unsupported_link)
    root = tmp_path / "data"

    def initialize(_):
        with Store.open(root) as store:
            store.bind("owner", Item)
            return store.check().issues

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(initialize, range(4))) == [()] * 4

    target = tmp_path / "backup.sqlite3"
    with Store.open(root) as store:
        assert store.backup(target).database_bytes == target.stat().st_size
        with pytest.raises(OperationError) as error:
            store.backup(target)
        assert error.value.code == "destination_conflict"
    with closing(sqlite3.connect(target)) as backup:
        assert backup.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_transactions_scopes_and_reopen(tmp_path: Path):
    store = Store.open(tmp_path)
    domain = store.bind("owner", Item)
    lease = store.acquire(SessionScope('one'))
    scoped = domain.at(SessionScope('one'), lease)
    with pytest.raises(RuntimeError):
        def abort(tx):
            tx.insert(Item, {'id': 1, 'text': 'rolled back'})
            raise RuntimeError()
        scoped.write(abort)
    assert scoped.read(lambda tx: tx.get(Item, (1,))) is None
    scoped.write(lambda tx: tx.insert(Item, {'id': 1, 'text': 'first'}))
    assert scoped.write(lambda tx: tx.update(Item, (1,), {'text': 'second'}, {'text': 'wrong'})) == Change.CONFLICT
    assert scoped.write(lambda tx: tx.update(Item, (2,), {'text': 'second'})) == Change.MISSING
    assert store.owners(SessionScope('one')) == frozenset({'owner'})
    tx = scoped.read(lambda tx: tx)
    with pytest.raises(OperationError, match='ended'):
        tx.get(Item, (1,))
    lease.release()
    with pytest.raises(OperationError) as error:
        scoped.write(lambda tx: None)
    assert error.value.code == 'scope_conflict'
    store.close()
    store = Store.open(tmp_path, 'read_only')
    assert store.bind("owner", Item).at(SessionScope('one')).read(lambda tx: tx.get(Item, (1,))) == {'id': 1, 'text': 'first'}
    store.close()


def test_owner_binding_leaves_schema_changes_to_release_migrations(tmp_path):
    with Store.open(tmp_path) as store:
        domain = store.bind("owner", Item)
        lease = store.acquire(SessionScope("one"))
        try:
            domain.at(SessionScope("one"), lease).write(
                lambda tx: tx.insert(Item, {"id": 1, "text": "original"}),
            )
        finally:
            lease.release()

    with Store.open(tmp_path) as store:
        with pytest.raises(OperationError) as error:
            store.bind("owner", Item, Extra)
        assert error.value.code == "schema_conflict"
        domain = store.bind("owner", Item)
        scoped = domain.at(SessionScope("one"))
        assert scoped.read(lambda tx: tx.get(Item, (1,))) == {"id": 1, "text": "original"}
        assert store.check().issues == ()
    with Store.open(tmp_path, "read_only") as store:
        store.bind("owner", Item)


def test_page_and_owner_isolation(tmp_path):
    store = Store.open(tmp_path)
    domain = store.bind("owner", Item)
    for session in ('a', 'b'):
        lease = store.acquire(SessionScope(session))
        scoped = domain.at(SessionScope(session), lease)
        for i in range(3):
            scoped.write(lambda tx: tx.insert(Item, {'id': i, 'text': session}))
        lease.release()
    scoped = domain.at(SessionScope('a'))
    first = scoped.read(lambda tx: tx.page_records(Item, PageRequest(1, 100)))
    second = scoped.read(lambda tx: tx.page_records(Item, PageRequest(5, 100, first.next)))
    assert [row['id'] for row in first.rows + second.rows] == [0, 1, 2]
    assert all(row['text'] == 'a' for row in first.rows + second.rows)
    with pytest.raises(OperationError) as error:
        domain.at(SessionScope('b')).read(lambda tx: tx.page_records(Item, PageRequest(1, 100, first.next)))
    assert error.value.code == 'invalid_cursor'
    with pytest.raises(OperationError) as error:
        scoped.read(lambda tx: tx.page_records(Item, PageRequest(1, 1)))
    assert error.value.code == 'budget_exceeded'
    store.close()


def test_lease_removal_and_mutation(tmp_path):
    store = Store.open(tmp_path)
    domain = store.bind("owner", Item)
    lease = store.acquire(SessionScope('a'))
    with pytest.raises(OperationError) as error:
        store.acquire(SessionScope('a'))
    assert error.value.code == 'busy'
    scoped = domain.at(SessionScope('a'), lease)
    scoped.write(lambda tx: tx.insert(Item, {'id': 1, 'text': 'x'}))
    assert scoped.write(lambda tx: tx.delete_matching(Item, {'text': 'x'})) == 1
    assert store.owners(SessionScope('a')) == frozenset()
    assert store.remove_scope(SessionScope('a'), lease) == Removal.REMOVED
    with pytest.raises(OperationError) as error:
        scoped.read(lambda tx: None)
    assert error.value.code == 'scope_conflict'
    store.close()
