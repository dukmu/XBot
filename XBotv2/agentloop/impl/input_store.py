"""Durable input records owned by AgentLoop."""

from __future__ import annotations

from peewee import BooleanField, CompositeKey, IntegerField, TextField, fn

from XBotv2.agentloop.api.rollout import InboxUpdated
from XBotv2.agentloop.impl.journal import EVENT_POSITION_FIELDS, EventIndexRecord, EventPosition, ThreadJournal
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
from XBotv2.core.api.domain import InboxTarget
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import Change, PageRequest
from XBotv2.persistence.api.orm import Repository


class InputRow(EventIndexRecord):
    id = TextField()
    status = TextField()
    source = TextField(null=True)
    event = TextField(null=True)
    target = TextField()
    media_offset = IntegerField(null=True)
    media_batch_end = IntegerField(null=True)
    media_sequence = IntegerField(null=True)
    media_event_index = IntegerField(null=True)
    fingerprint = TextField()
    digest = TextField()
    wake = BooleanField()
    ordinal = IntegerField()
    accepted_ordinal = IntegerField()

    class Meta:
        table_name = "data:agentloop:inputs"
        without_rowid = True
        primary_key = CompositeKey("scope", "id")
        indexes = (
            (("scope", "ordinal"), True),
            (("scope", "status", "ordinal"), False),
            (("scope", "status", "wake", "ordinal"), False),
            (("scope", "accepted_ordinal"), True),
            (("scope", "source", "accepted_ordinal"), False),
            (("scope", "event", "accepted_ordinal"), False),
            (("scope", "source", "event", "accepted_ordinal"), False),
        )


_NO_MEDIA = {name: None for name in InputRow._meta.fields if name.startswith("media_")}


def pending_inputs(tx, *columns):
    rows = tx.relation(InputRow)
    query = rows.select_from(*(getattr(rows.c, name) for name in columns))
    return rows, query.where(rows.c.status == "pending")


def _next_ordinal(tx):
    rows = tx.relation(InputRow)
    query = rows.select_from((fn.COALESCE(fn.MAX(rows.c.ordinal), 0) + 1).alias("ordinal"))
    return tx.one(query)["ordinal"]


def _input_change(row, read_event, prefix=""):
    event = read_event(EventPosition.from_row(row, prefix))
    if isinstance(event, InboxUpdated):
        if isinstance(event.change, Inserted) and event.change.item.id == row["id"]:
            return event.change
        if isinstance(event.change, Edited) and event.change.id == row["id"]:
            return event.change
    raise OperationError("rollout_corrupt", f"Invalid indexed body for input {row['id']}.")


def read_item(row, read_event) -> InboxItem:
    change = _input_change(row, read_event)
    if isinstance(change, Inserted):
        payload = change.item.input
    else:
        media = change.media
        if media is None and row["media_offset"] is not None:
            original = _input_change(row, read_event, "media_")
            media = original.item.input.media if isinstance(original, Inserted) else original.media
        values = {"content": change.content, "artifacts": change.artifacts, "media": media or ()}
        payload = (
            HumanInput(**values) if row["source"] is None
            else RuntimeInput(source=row["source"], event=row["event"], **values)
        )
    return InboxItem(id=row["id"], target=InboxTarget(row["target"]), input=payload)


def pending_input(tx, input_id: str, read_event) -> InboxItem | None:
    row = tx.get(InputRow, (input_id,))
    return read_item(row, read_event) if row is not None and row["status"] == "pending" else None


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
    def __init__(self, data: Repository, journal: ThreadJournal) -> None:
        self._data = data
        self._journal = journal

    async def load(self) -> list[InboxItem]:
        def read(transaction):
            _, query = pending_inputs(
                transaction, "id", "source", "event", "target", *EVENT_POSITION_FIELDS, *_NO_MEDIA, "ordinal",
            )
            rows = transaction.scan(query, PageRequest(128, 16 * 1024 * 1024), order=("ordinal",))
            with self._journal.reader(transaction) as read_event:
                return [read_item(row, read_event) for row in rows]

        return await run_file_io(self._data.read, read)

    async def accepted(self, input_id: str, fingerprint: str) -> bool:
        return await run_file_io(
            self._data.read, lambda tx: _accepted(tx.get(InputRow, (input_id,)), fingerprint)
        )

    async def pending_wake_ids(self) -> tuple[str, ...]:
        def read(tx):
            rows, query = pending_inputs(tx, "id", "ordinal")
            query = query.where(rows.c.wake == 1)
            pending = tx.scan(query, PageRequest(128, 64 * 1024), order=("ordinal",))
            return tuple(row["id"] for row in pending)

        return await run_file_io(self._data.read, read)

    async def current_content_sha256(self, input_id: str) -> str:
        row = await run_file_io(self._data.read, lambda tx: tx.get(InputRow, (input_id,)))
        if row is None:
            raise KeyError(input_id)
        return row["digest"]

    async def input_for_id(self, input_id: str) -> tuple[InboxItem, InputRecord] | None:
        def read(tx):
            row = tx.get(InputRow, (input_id,))
            if row is not None:
                with self._journal.reader(tx) as read_event:
                    return read_item(row, read_event), _record(row)
            return None

        return await run_file_io(self._data.read, read)

    async def latest(self, *, source=None, event=None) -> InputRecord | None:
        def read(tx):
            rows = tx.relation(InputRow)
            query = rows.select_from(rows.c.id, rows.c.status, rows.c.source, rows.c.event, rows.c.target)
            if source is not None:
                query = query.where(rows.c.source == source)
            if event is not None:
                query = query.where(rows.c.event == event)
            row = tx.one(query.order_by(rows.c.accepted_ordinal.desc()).limit(1))
            return _record(row) if row is not None else None

        return await run_file_io(self._data.read, read)

    async def append(self, change: InboxMutation) -> bool:
        return await self._journal.commit(InboxUpdated(change=change))


def project_input(transaction, change: InboxMutation, position: EventPosition) -> bool:
    if isinstance(change, Inserted):
        item = change.item
        runtime_input = item.input if isinstance(item.input, RuntimeInput) else None
        fingerprint = change.request_fingerprint
        if _accepted(transaction.get(InputRow, (str(item.id),)), fingerprint):
            return False
        ordinal = _next_ordinal(transaction)
        transaction.insert(
            InputRow,
            {
                "id": str(item.id),
                **position.columns(),
                **(position.columns("media_") if item.input.media else _NO_MEDIA),
                "fingerprint": fingerprint,
                "digest": change.content_sha256,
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
        row = transaction.get(InputRow, key)
        if row is None or row["status"] != "pending":
            raise KeyError(change.id)
        if change.target.value == row["target"]:
            return False
        transaction.update(InputRow, key, {
            "target": change.target.value,
            "ordinal": _next_ordinal(transaction),
        })
    elif isinstance(change, Edited):
        key = (str(change.id),)
        row = transaction.get(InputRow, key)
        if row is None or row["status"] != "pending":
            raise KeyError(change.id)
        updates = {"digest": change.content_sha256, **position.columns()}
        if change.media is not None:
            updates.update(position.columns("media_") if change.media else _NO_MEDIA)
        if change.target is not None and change.target.value != row["target"]:
            updates["ordinal"] = _next_ordinal(transaction)
            updates["target"] = change.target.value
        transaction.update(InputRow, key, updates)
        for artifact in (*change.artifacts, *(change.media or ())):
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
                InputRow, (str(identity),), {"status": status}, {"status": "pending"}
            )
            changed |= result is Change.CHANGED
        return changed
    return True
