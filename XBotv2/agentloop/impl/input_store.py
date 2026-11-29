"""Durable input records owned by AgentLoop."""

from __future__ import annotations

from XBotv2.agentloop.api.rollout import InboxUpdated
from XBotv2.agentloop.impl.journal import ThreadJournal
from XBotv2.agentloop.api.contracts import (
    Consumed,
    Discarded,
    Edited,
    HumanInput,
    InboxItem,
    InboxMutation,
    Inserted,
    Removed,
    Retargeted,
    RuntimeInput,
)
from XBotv2.agentloop.api.storage import InputRecord
from XBotv2.agentloop.impl.artifacts import remember_artifact
from XBotv2.agentloop.impl.inbox import content_digest, input_fingerprint
from XBotv2.core.api.domain import InboxTarget
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import (
    Change,
    Field,
    Index,
    Model,
    PageRequest,
    Query,
    ScopedStore,
    ValueType,
)


_ITEM = Field("item", ValueType.TEXT)
_ORDER = Field("ordinal", ValueType.INT)
_ACCEPTED_ORDER = Field("accepted_ordinal", ValueType.INT)
_FINGERPRINT = Field("fingerprint", ValueType.TEXT)
_DIGEST = Field("digest", ValueType.TEXT)
_FACTS = (
    Field("id", ValueType.TEXT),
    Field("status", ValueType.TEXT),
    Field("source", ValueType.TEXT, nullable=True),
    Field("event", ValueType.TEXT, nullable=True),
    Field("target", ValueType.TEXT),
)
INPUT = Model(
    "inputs",
    "thread",
    (
        *_FACTS,
        _ITEM,
        _FINGERPRINT,
        _DIGEST,
        Field("wake", ValueType.BOOL),
        _ORDER,
        _ACCEPTED_ORDER,
    ),
    ("id",),
    indexes=(
        Index(("ordinal",), unique=True),
        Index(("status", "ordinal")),
        Index(("status", "wake", "ordinal")),
        Index(("accepted_ordinal",), unique=True),
        Index(("source", "accepted_ordinal")),
        Index(("event", "accepted_ordinal")),
        Index(("source", "event", "accepted_ordinal")),
    ),
)
PENDING = Query(
    "pending_inputs",
    "thread",
    "SELECT item, target, ordinal FROM inputs WHERE status = 'pending'",
    (_ITEM, _FACTS[4], _ORDER),
    order=("ordinal",),
)
PENDING_WAKE = Query(
    "pending_wake",
    "thread",
    "SELECT id, ordinal FROM inputs WHERE status='pending' AND wake=1",
    (_FACTS[0], _ORDER),
    order=("ordinal",),
)
PENDING_IDS = Query(
    "pending_ids", "thread", "SELECT id, ordinal FROM inputs WHERE status = 'pending'",
    (_FACTS[0], _ORDER), order=("ordinal",),
)
NEXT_ORDINAL = Query(
    "next_input_ordinal",
    "thread",
    "SELECT coalesce(max(ordinal), 0) + 1 AS ordinal FROM inputs",
    (_ORDER,),
)
_INPUT_HEADER = Query(
    "input_header", "thread",
    "SELECT status, target, fingerprint, digest FROM inputs WHERE id = :id",
    (_FACTS[1], _FACTS[4], _FINGERPRINT, _DIGEST),
)
_FILTERS = ((), ("source",), ("event",), ("source", "event"))
_LATEST = {
    fields: Query(
        "_".join(("latest_input", *fields)),
        "thread",
        "SELECT id, status, source, event, target FROM inputs"
        + (" WHERE " + " AND ".join(f"{field} = :{field}" for field in fields) if fields else "")
        + " ORDER BY accepted_ordinal DESC LIMIT 1",
        _FACTS,
    )
    for fields in _FILTERS
}
INPUT_QUERIES = (PENDING, PENDING_WAKE, PENDING_IDS, NEXT_ORDINAL, _INPUT_HEADER, *_LATEST.values())


def _read_item(row) -> InboxItem:
    item = InboxItem.model_validate_json(row["item"])
    target = InboxTarget(row["target"])
    return item if item.target is target else item.model_copy(update={"target": target})


def _record(row) -> InputRecord:
    return InputRecord(
        input_id=row["id"],
        status=row["status"],
        source=row["source"],
        event=row["event"],
        target=row["target"],
    )


def _accepted(row, fingerprint: str) -> bool:
    if row is None:
        return False
    if row["fingerprint"] != fingerprint:
        raise OperationError("input_id_conflict", "Input ID already has different content.")
    return True


class InputRepository:
    def __init__(self, data: ScopedStore, journal: ThreadJournal) -> None:
        self._data = data
        self._journal = journal

    async def load(self) -> list[InboxItem]:
        def read(transaction):
            items = []
            cursor = None
            while True:
                page = transaction.page(PENDING, {}, PageRequest(128, 16 * 1024 * 1024, cursor))
                items.extend(_read_item(row) for row in page.rows)
                cursor = page.next
                if cursor is None:
                    return items

        return await run_file_io(self._data.read, read)

    async def accepted(self, input_id: str, fingerprint: str) -> bool:
        return await run_file_io(
            self._data.read, lambda tx: _accepted(tx.one(_INPUT_HEADER, {"id": input_id}), fingerprint)
        )

    async def pending_wake_ids(self) -> tuple[str, ...]:
        def read(tx):
            ids = []
            cursor = None
            while True:
                page = tx.page(PENDING_WAKE, {}, PageRequest(128, 64 * 1024, cursor))
                ids.extend(row["id"] for row in page.rows)
                cursor = page.next
                if cursor is None:
                    return tuple(ids)

        return await run_file_io(self._data.read, read)

    async def current_content_sha256(self, input_id: str) -> str:
        row = await run_file_io(self._data.read, lambda tx: tx.one(_INPUT_HEADER, {"id": input_id}))
        if row is None:
            raise KeyError(input_id)
        return row["digest"]

    async def input_for_id(self, input_id: str) -> tuple[InboxItem, InputRecord] | None:
        row = await run_file_io(self._data.read, lambda tx: tx.get(INPUT, (input_id,)))
        if row is None:
            return None
        return _read_item(row), _record(row)

    async def latest(self, *, source=None, event=None) -> InputRecord | None:
        params = {
            name: value
            for name, value in (("source", source), ("event", event))
            if value is not None
        }
        query = _LATEST[tuple(params)]
        row = await run_file_io(self._data.read, lambda tx: tx.one(query, params))
        return _record(row) if row is not None else None

    async def append(self, change: InboxMutation) -> bool:
        return await self._journal.commit(InboxUpdated(change=change))


def project_input(transaction, change: InboxMutation) -> bool:
    if isinstance(change, Inserted):
        item = change.item
        runtime_input = item.input if isinstance(item.input, RuntimeInput) else None
        fingerprint = change.request_fingerprint or input_fingerprint(item.input)
        if _accepted(transaction.one(_INPUT_HEADER, {"id": str(item.id)}), fingerprint):
            return False
        ordinal = transaction.one(NEXT_ORDINAL, {})["ordinal"]
        transaction.insert(
            INPUT,
            {
                "id": str(item.id),
                "item": item.model_dump_json(),
                "fingerprint": fingerprint,
                "digest": change.content_sha256 or content_digest(item.input.content),
                "wake": change.wake or isinstance(item.input, HumanInput),
                "status": "pending",
                "source": runtime_input.source if runtime_input is not None else None,
                "event": runtime_input.event if runtime_input is not None else None,
                "target": item.target.value,
                "ordinal": ordinal,
                "accepted_ordinal": ordinal,
            },
        )
        for artifact in (*item.input.artifacts, *item.input.media):
            remember_artifact(transaction, artifact)
    elif isinstance(change, Retargeted):
        key = (str(change.id),)
        row = transaction.one(_INPUT_HEADER, {"id": key[0]})
        if row is None or row["status"] != "pending":
            raise KeyError(change.id)
        if change.target.value == row["target"]:
            return False
        transaction.update(INPUT, key, {
            "target": change.target.value,
            "ordinal": transaction.one(NEXT_ORDINAL, {})["ordinal"],
        })
    elif isinstance(change, Edited):
        key = (str(change.id),)
        row = transaction.get(INPUT, key)
        if row is None or row["status"] != "pending":
            raise KeyError(change.id)
        item = _read_item(row)
        target = item.target if change.target is None else change.target
        payload = item.input.model_copy(update={
            "content": change.content,
            "artifacts": change.artifacts,
            "media": item.input.media if change.media is None else change.media,
        })
        updates = {"digest": change.content_sha256 or content_digest(change.content)}
        if target != item.target:
            updates["ordinal"] = transaction.one(NEXT_ORDINAL, {})["ordinal"]
            updates["target"] = target.value
        item = item.model_copy(update={"input": payload, "target": target})
        transaction.update(INPUT, key, {"item": item.model_dump_json(), **updates})
        for artifact in (*payload.artifacts, *payload.media):
            remember_artifact(transaction, artifact)
    else:
        if isinstance(change, Removed):
            identities, status = (change.id,), "removed"
        elif isinstance(change, Discarded):
            identities, status = change.ids, "discarded"
        elif isinstance(change, Consumed):
            identities, status = change.ids, "consumed"
        else:
            raise TypeError("Unsupported inbox mutation")
        changed = False
        for identity in identities:
            result = transaction.update(
                INPUT, (str(identity),), {"status": status}, {"status": "pending"}
            )
            changed |= result is Change.CHANGED
        return changed
    return True
