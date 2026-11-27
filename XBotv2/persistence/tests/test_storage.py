from pathlib import Path

import pytest

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.contracts import (
    Change, Field, Model, Mutation, OwnerSchema, PageRequest, Query, Removal,
    SessionScope, ThreadScope, ValueType,
)
from XBotv2.persistence.impl.store import Store


ID = Field('id', ValueType.INT)
TEXT = Field('text', ValueType.TEXT)
MODEL = Model('items', 'session', (ID, TEXT), ('id',))
QUERY = Query('items', 'session', 'SELECT id, text FROM items', (ID, TEXT), ('id',))
DELETE = Mutation('delete_text', 'items', ('text',))
OWNER = OwnerSchema('owner', 1, (MODEL,), (QUERY,), (DELETE,))


def test_transactions_scopes_and_reopen(tmp_path: Path):
    store = Store.open(tmp_path)
    domain = store.bind(OWNER)
    lease = store.acquire(SessionScope('one'))
    scoped = domain.at(SessionScope('one'), lease)
    with pytest.raises(RuntimeError):
        def abort(tx):
            tx.insert(MODEL, {'id': 1, 'text': 'rolled back'})
            raise RuntimeError()
        scoped.write(abort)
    assert scoped.read(lambda tx: tx.get(MODEL, (1,))) is None
    scoped.write(lambda tx: tx.insert(MODEL, {'id': 1, 'text': 'first'}))
    assert scoped.write(lambda tx: tx.update(MODEL, (1,), {'text': 'second'}, {'text': 'wrong'})) == Change.CONFLICT
    assert scoped.write(lambda tx: tx.update(MODEL, (2,), {'text': 'second'})) == Change.MISSING
    assert store.owners(SessionScope('one')) == frozenset({'owner'})
    tx = scoped.read(lambda tx: tx)
    with pytest.raises(OperationError, match='ended'):
        tx.get(MODEL, (1,))
    lease.release()
    with pytest.raises(OperationError) as error:
        scoped.write(lambda tx: None)
    assert error.value.code == 'scope_conflict'
    store.close()
    store = Store.open(tmp_path, 'read_only')
    assert store.bind(OWNER).at(SessionScope('one')).read(lambda tx: tx.get(MODEL, (1,))) == {'id': 1, 'text': 'first'}
    store.close()


def test_page_and_owner_isolation(tmp_path):
    store = Store.open(tmp_path)
    domain = store.bind(OWNER)
    for session in ('a', 'b'):
        lease = store.acquire(SessionScope(session))
        scoped = domain.at(SessionScope(session), lease)
        for i in range(3):
            scoped.write(lambda tx: tx.insert(MODEL, {'id': i, 'text': session}))
        lease.release()
    scoped = domain.at(SessionScope('a'))
    first = scoped.read(lambda tx: tx.page(QUERY, {}, PageRequest(1, 100)))
    second = scoped.read(lambda tx: tx.page(QUERY, {}, PageRequest(5, 100, first.next)))
    assert [row['id'] for row in first.rows + second.rows] == [0, 1, 2]
    assert all(row['text'] == 'a' for row in first.rows + second.rows)
    with pytest.raises(OperationError) as error:
        domain.at(SessionScope('b')).read(lambda tx: tx.page(QUERY, {}, PageRequest(1, 100, first.next)))
    assert error.value.code == 'invalid_cursor'
    with pytest.raises(OperationError) as error:
        scoped.read(lambda tx: tx.page(QUERY, {}, PageRequest(1, 1)))
    assert error.value.code == 'budget_exceeded'
    store.close()


def test_lease_removal_and_mutation(tmp_path):
    store = Store.open(tmp_path)
    domain = store.bind(OWNER)
    lease = store.acquire(SessionScope('a'))
    with pytest.raises(OperationError) as error:
        store.acquire(SessionScope('a'))
    assert error.value.code == 'busy'
    scoped = domain.at(SessionScope('a'), lease)
    scoped.write(lambda tx: tx.insert(MODEL, {'id': 1, 'text': 'x'}))
    assert scoped.write(lambda tx: tx.execute(DELETE, {'text': 'x'})) == 1
    assert store.owners(SessionScope('a')) == frozenset()
    assert store.remove_scope(SessionScope('a'), lease) == Removal.REMOVED
    with pytest.raises(OperationError) as error:
        scoped.read(lambda tx: None)
    assert error.value.code == 'scope_conflict'
    store.close()
