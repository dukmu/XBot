"""AgentLoop-owned history, transcript order, and trajectory."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timezone
from functools import lru_cache

from peewee import CompositeKey, FloatField, IntegerField, TextField, fn
from pydantic import TypeAdapter

from XBotv2.agentloop.impl.artifacts import ArtifactRecord, remember_artifact
from XBotv2.agentloop.impl.inbox import message_from_input
from XBotv2.agentloop.impl.input_store import InputRow, pending_input, read_item
from XBotv2.agentloop.api.rollout import (
    HistoryEdited, HistorySpan, InputPromoted, LiteralContext, MessagesCommitted, RequestStarted,
    TransactionRecorded, TurnEndedRecorded,
)
from XBotv2.agentloop.impl.journal import (
    EVENT_POSITION_FIELDS, EventIndexRecord, EventPosition, RolloutPageFull, ThreadJournal,
)
from XBotv2.agentloop.impl.request_trace import index_literals
from XBotv2.core.api.domain import (
    HistoryRevision, TransactionCommitted, TransactionEnded, TransactionRef, TransactionStarted,
)
from XBotv2.core.api.history import (
    DurableEvent,
    DurableEventRecorded,
    HistoryCursorInvalid,
    HistoryPage,
    HistoryRevisionConflict,
    MessageAppended,
    SurfaceReplaced,
    TrajectoryEntry,
    TrajectoryRead,
    decode_history_cursor,
    encode_history_cursor,
)
from XBotv2.core.api.messages import (
    AssistantMessage,
    CompactionSummaryMessage,
    ConversationMessage,
    HumanInputMessage,
    RuntimeNoticeMessage,
    ToolMessage,
    message_artifacts,
)
from XBotv2.core.api.timing import SessionStats, message_stats
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.tools import ToolCall
from XBotv2.core.api.provider import ResolvedMediaPart
from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import Global, PageRequest, ThreadScope
from XBotv2.persistence.api.orm import Models, Read, Record, Repository, Write
from XBotv2.session.api.records import DisplayHistoryPage

_MESSAGE = TypeAdapter(ConversationMessage)
_VERSION = "version"
_TRANSCRIPT_VERSION = "transcript_version"
_TURNS = "turns"
_SEQUENCE = "sequence"
_SURFACE_COUNT = "surface_count"
_TRANSCRIPT_COUNT = "transcript_count"
_HEAD_FIELDS = (_VERSION, _TRANSCRIPT_VERSION, _TURNS, _SEQUENCE, _SURFACE_COUNT, _TRANSCRIPT_COUNT)


class _HistoryStats(Record):
    steps = IntegerField()
    llm_ms = FloatField()
    tool_ms = FloatField()
    ttft_ms = FloatField()
    ttft_steps = IntegerField()
    decode_ms = FloatField()
    decode_tokens = IntegerField()


class HistoryHead(_HistoryStats):
    version = IntegerField()
    transcript_version = IntegerField()
    turns = IntegerField()
    sequence = IntegerField()
    surface_count = IntegerField()
    transcript_count = IntegerField()

    class Meta:
        table_name = "data:agentloop:history_head"
        primary_key = CompositeKey("scope")
        without_rowid = True


class MessageRow(EventIndexRecord, _HistoryStats):
    id = TextField()
    message_index = IntegerField()
    body_bytes = IntegerField()

    class Meta:
        table_name = "data:agentloop:messages"
        primary_key = CompositeKey("scope", "id")
        without_rowid = True


class _MessageOrder(Record):
    id = TextField()
    position = IntegerField()

    class Meta:
        indexes = ((("scope", "position"), True),)
        primary_key = CompositeKey("scope", "id")


class SurfaceRow(_MessageOrder):
    class Meta:
        table_name = "data:agentloop:surface"
        primary_key = CompositeKey("scope", "id")
        without_rowid = True


class TranscriptRow(_MessageOrder):
    class Meta:
        table_name = "data:agentloop:transcript"
        primary_key = CompositeKey("scope", "id")
        without_rowid = True


class TurnEndRow(EventIndexRecord):
    id = TextField()

    class Meta:
        table_name = "data:agentloop:turn_ends"
        primary_key = CompositeKey("scope", "id")
        without_rowid = True


class LineageRow(Record):
    id = TextField()
    first_message = TextField()
    last_message = TextField()

    class Meta:
        table_name = "data:agentloop:lineage"
        primary_key = CompositeKey("scope", "id")
        without_rowid = True


class TrajectoryRow(Record):
    position = IntegerField()
    kind = TextField()
    message_id = TextField(null=True)
    offset = IntegerField(null=True)
    batch_end = IntegerField(null=True)
    sequence = IntegerField(null=True)
    event_index = IntegerField(null=True)

    class Meta:
        table_name = "data:agentloop:trajectory"
        primary_key = CompositeKey("scope", "position")
        without_rowid = True


class OpenTransactionRow(Record):
    kind = TextField()
    id = TextField()

    class Meta:
        table_name = "data:agentloop:open_transactions"
        primary_key = CompositeKey("scope", "kind", "id")
        without_rowid = True


class CallOwnerRow(Record):
    call_id = TextField()
    id = TextField()

    class Meta:
        table_name = "data:agentloop:call_owners"
        primary_key = CompositeKey("scope", "call_id", "id")
        without_rowid = True


HISTORY_MODELS = (
    HistoryHead, MessageRow, SurfaceRow, TranscriptRow, TurnEndRow, LineageRow,
    TrajectoryRow, OpenTransactionRow, CallOwnerRow, ArtifactRecord,
)
_STATS = ("steps", "llm_ms", "tool_ms", "ttft_ms", "ttft_steps", "decode_ms", "decode_tokens")
_MESSAGE_FIELDS = ("id", *EVENT_POSITION_FIELDS, "message_index", "body_bytes")
_TRAJECTORY_FIELDS = ("position", "kind", "message_id", *EVENT_POSITION_FIELDS)
_EMPTY_HEAD = {**dict.fromkeys(_HEAD_FIELDS, 0), **{name: getattr(SessionStats(), name) for name in _STATS}}

# Reserve positions between messages. Most replacements reuse the deleted
# span, so appending and compacting do not move the retained suffix.
_SPACING = 1024
_MAX_POSITION = 2**63 - 1
_PAGE_BYTES = 32 * 1024 * 1024
_SCAN = PageRequest(256, _PAGE_BYTES)


def _ordered_messages(tx: Read, model: type[Record]):
    order, messages = tx.relation(model), tx.relation(MessageRow)
    query = order.select_from(
        order.c.position, *(getattr(messages.c, name) for name in _MESSAGE_FIELDS),
    ).join(messages, on=(messages.c.id == order.c.id))
    return order, query


def _trajectory(tx: Read):
    rows = tx.relation(TrajectoryRow)
    return rows, rows.select_from(*(getattr(rows.c, name) for name in _TRAJECTORY_FIELDS))


def _head(tx: Read) -> dict:
    return tx.get(HistoryHead, ()) or _EMPTY_HEAD


def _set_head(tx: Write, **changes) -> None:
    if tx.get(HistoryHead, ()) is None:
        tx.insert(HistoryHead, {**_EMPTY_HEAD, **changes})
    else:
        tx.update(HistoryHead, (), changes)


async def session_has_messages(domain: Models, session_id: str) -> bool:
    def has_messages(tx):
        heads = tx.catalog(HistoryHead)
        return tx.one(heads.select_from(heads.c._session).where(
            heads.c._session == session_id, heads.c.transcript_count > 0,
        ).limit(1)) is not None

    return await run_file_io(domain.at(Global()).read, has_messages)


async def sessions_with_messages(domain: Models, session_ids: Sequence[str]) -> set[str]:
    if not session_ids:
        return set()

    def with_messages(tx):
        heads = tx.catalog(HistoryHead)
        present = set()
        for start in range(0, len(session_ids), 500):
            query = heads.select_from(heads.c._session).where(
                heads.c._session.in_(session_ids[start:start + 500]), heads.c.transcript_count > 0,
            ).distinct()
            present.update(row["_session"] for row in tx.scan(query, _SCAN, order=("_session",)))
        return present

    return await run_file_io(domain.at(Global()).read, with_messages)


def _summed_stats(head, added: SessionStats, removed=None) -> dict:
    values = {}
    for name in _STATS:
        total = head[name] + getattr(added, name)
        values[name] = max(_EMPTY_HEAD[name], total - removed[name]) if removed else total
    return values


def _check_version(head: dict, expected: int | None) -> None:
    if expected is not None and head[_VERSION] != expected:
        raise HistoryRevisionConflict("Canonical working set changed before commit")


def _append_position(tx: Write, model: type[Record], identity: str, position: int) -> None:
    tx.insert(model, {"id": identity, "position": position})


def _edge(tx: Read, model: type[Record], *, last: bool) -> int:
    ordered = tx.relation(model)
    position = ordered.c.position
    row = tx.one(ordered.select_from(position).order_by(position.desc() if last else position).limit(1))
    return row["position"] if row else 0


def _record(tx: Write, sequence: int, kind: str, *, message_id=None, event: EventPosition | None = None) -> None:
    location = event.columns() if event is not None else dict.fromkeys(EVENT_POSITION_FIELDS)
    tx.insert(
        TrajectoryRow,
        {"position": sequence, "kind": kind, "message_id": message_id, **location},
    )


def _read_record(
    tx: Read, row: dict, read_event, budget: int | None = None,
) -> tuple[TrajectoryEntry, int] | None:
    position, kind = row["position"], row["kind"]
    if kind == "message_appended":
        header = _message_row(tx, row["message_id"])
        size = header["body_bytes"]
        if budget is not None and size > budget:
            return None
        return MessageAppended(position=position, message=_read_message_row(tx, header, read_event)), size

    location = EventPosition.from_row(row)
    size = location.batch_end - location.offset
    if budget is not None and size > budget:
        return None
    event = read_event(location)
    if kind == "surface_replaced" and isinstance(event, HistoryEdited):
        record = SurfaceReplaced(
            position=position,
            operation=event.operation,
            transcript_policy="preserve" if event.preserve_transcript else "replace",
            source_ids=event.source_ids,
            replacements=event.messages,
        )
    elif kind == "durable_event_recorded" and isinstance(event, TransactionRecorded):
        record = DurableEventRecorded(position=position, timestamp=event.timestamp, event=event.event)
    else:
        raise OperationError("rollout_corrupt", f"Invalid indexed trajectory event at position {position}.")
    return record, size


def _read_trajectory_page(tx: Read, query, limit: int, journal: ThreadJournal, *, descending=False):
    page = tx.page(query, PageRequest(limit, _PAGE_BYTES), order=("position",), descending=descending)
    entries = []
    remaining = _PAGE_BYTES
    with journal.page_reader(tx, _PAGE_BYTES) as read_event:
        for row in page.rows:
            try:
                result = _read_record(tx, row, read_event, remaining if entries else None)
            except RolloutPageFull:
                break
            if result is None:
                break
            entry, size = result
            entries.append(entry)
            read_event.item_read()
            remaining -= size
            if remaining <= 0:
                break
    return entries, len(entries) < len(page.rows) or page.next is not None


def _insert_message(
    tx: Write, message: ConversationMessage, position: EventPosition, message_index: int,
) -> SessionStats:
    if tx.get(MessageRow, (message.id,)) is not None:
        raise ValueError(f"Conversation message identity already committed: {message.id}")
    stats = message_stats(message) or SessionStats()
    tx.insert(
        MessageRow,
        {
            "id": message.id,
            **position.columns(),
            "message_index": message_index,
            "body_bytes": len(_MESSAGE.dump_json(message)),
            **{name: getattr(stats, name) for name in _STATS},
        },
    )
    for artifact in message_artifacts(message):
        remember_artifact(tx, artifact)
    if isinstance(message, AssistantMessage):
        for call_id in {part.id for part in message.parts if isinstance(part, ToolCall)}:
            tx.insert(CallOwnerRow, {"call_id": call_id, "id": message.id})
    return stats


def _message_row(tx: Read, identity: str) -> dict:
    row = tx.get(MessageRow, (identity,))
    if row is None:
        raise KeyError(identity)
    return row


def _read_message_row(tx: Read, row, read_event) -> ConversationMessage:
    index = row["message_index"]
    if index == -1:
        item = tx.get(InputRow, (row["id"],))
        if item is not None and item["status"] == "consumed":
            return message_from_input(read_item(item, read_event))
    else:
        event = read_event(EventPosition.from_row(row))
        if isinstance(event, (MessagesCommitted, HistoryEdited)) and 0 <= index < len(event.messages):
            message = event.messages[index]
            if message.id == row["id"]:
                return message
    raise OperationError("rollout_corrupt", f"Invalid indexed body for message {row['id']}.")


def _read_message(tx: Read, identity: str, read_event) -> ConversationMessage:
    return _read_message_row(tx, _message_row(tx, identity), read_event)


def _compaction_on_page(tx: Read, rows, last: int):
    """Locate the active summary just before the first later transcript entry."""
    surface = tx.relation(SurfaceRow)
    head = tx.one(surface.select_from(surface.c.id).order_by(surface.c.position).limit(1))
    if head is None or tx.get(LineageRow, (head["id"],)) is None:
        return None
    summary = _message_row(tx, head["id"])
    sequence = summary["sequence"]
    index = next((i for i, row in enumerate(rows) if row["sequence"] > sequence), len(rows))
    if index == len(rows) and rows[-1]["position"] != last:
        return None
    if index == 0:
        # Only the page containing the first subsequent entry owns this marker.
        order, query = _ordered_messages(tx, TranscriptRow)
        position = order.c.position
        previous = tx.one(query.where(position < rows[0]["position"]).order_by(position.desc()).limit(1))
        if previous and previous["sequence"] > sequence:
            return None
    return index, summary


def _assistant_arguments(tx: Read, identity: str, read_event) -> dict:
    assistant = _read_message(tx, identity, read_event)
    if isinstance(assistant, AssistantMessage):
        return {
            part.id: part.args for part in reversed(assistant.parts) if isinstance(part, ToolCall)
        }
    return {}


def _tool_arguments(tx: Read, message: ToolMessage, read_arguments) -> dict | None:
    result = tx.get(TranscriptRow, (message.id,))
    if result is None:
        return None
    owners, transcript = tx.relation(CallOwnerRow), tx.relation(TranscriptRow)
    row = tx.one(owners.select_from(owners.c.id).join(transcript, on=(owners.c.id == transcript.c.id)).where(
        owners.c.call_id == message.call.id, transcript.c.position < result["position"],
    ).order_by(transcript.c.position.desc()).limit(1))
    return read_arguments(row["id"]).get(message.call.id) if row is not None else None


def _transcript_bound(tx: Read, identity: str, edge: str) -> str:
    lineage = tx.get(LineageRow, (identity,))
    return lineage[edge] if lineage is not None else identity


def _rewrite_positions(
    tx: Write, model: type[Record], first_id: str, last_id: str, replacement: Sequence[str],
    *, source_ids: Sequence[str] | None = None,
) -> tuple[int, dict | None]:
    first_row = tx.get(model, (first_id,))
    last_row = first_row if first_id == last_id else tx.get(model, (last_id,))
    if first_row is None or last_row is None:
        raise HistoryRevisionConflict("History replacement source is missing")
    first, last = first_row["position"], last_row["position"]
    rows = tx.relation(model)
    position = rows.c.position
    stats = None
    if model is SurfaceRow:
        messages = tx.relation(MessageRow)
        sums = (fn.COALESCE(fn.SUM(getattr(messages.c, name)), 0).alias(name) for name in _STATS)
        stats = tx.one(rows.select_from(*sums).join(messages, on=(messages.c.id == rows.c.id)).where(
            position.between(first, last),
        ))
    ordered = rows.select_from(rows.c.id, position)
    positions = []
    count = 0
    for row in tx.scan(ordered.where(position.between(first, last)), _SCAN, order=("position",)):
        identity = row["id"]
        if source_ids is not None and (count >= len(source_ids) or identity != source_ids[count]):
            raise HistoryRevisionConflict("History replacement source is not contiguous")
        count += 1
        if len(positions) < len(replacement):
            positions.append(row["position"])
        tx.delete(model, (identity,))
    if not count or (source_ids is not None and count != len(source_ids)):
        raise HistoryRevisionConflict("History replacement source is not contiguous")
    if len(replacement) > count:
        suffix = ordered.where(position > last)
        following = tx.one(suffix.order_by(position).limit(1))
        bound = following["position"] if following else _MAX_POSITION
        if first + len(replacement) > bound:
            # An expansion larger than the reserved gap moves the suffix
            # backwards through its index so each new position is free.
            shift = first + len(replacement) - bound + _SPACING
            for row in tx.scan(suffix, _SCAN, order=("position",), descending=True):
                tx.update(model, (row["id"],), {"position": row["position"] + shift})
        positions = range(first, first + len(replacement))
    for identity, position in zip(replacement, positions):
        _append_position(tx, model, identity, position)
    return count, stats


def _append_messages(tx, messages, starts_turn, position, *, promoted=False):
    head = _head(tx)
    sequence = head[_SEQUENCE]
    surface = _edge(tx, SurfaceRow, last=True)
    transcript = _edge(tx, TranscriptRow, last=True)
    added = SessionStats()
    for index, message in enumerate(messages):
        sequence += 1
        surface += _SPACING
        transcript += _SPACING
        added = added.add(_insert_message(tx, message, position, -1 if promoted else index))
        _append_position(tx, SurfaceRow, message.id, surface)
        _append_position(tx, TranscriptRow, message.id, transcript)
        if isinstance(message, (HumanInputMessage, RuntimeNoticeMessage)):
            tx.update(InputRow, (message.id,), {"status": "consumed"}, {"status": "pending"})
        _record(tx, sequence, "message_appended", message_id=message.id)
    version = head[_VERSION] + len(messages)
    turns = head[_TURNS] + int(starts_turn)
    _set_head(
        tx,
        version=version,
        sequence=sequence,
        turns=turns,
        surface_count=head[_SURFACE_COUNT] + len(messages),
        transcript_count=head[_TRANSCRIPT_COUNT] + len(messages),
        **_summed_stats(head, added),
    )
    return version, turns


def _edit_history(tx, source_ids, messages, preserve_transcript, position):
    if preserve_transcript and len(messages) != 1:
        raise ValueError("Invalid history replacement")
    head = _head(tx)
    replacement = tuple(message.id for message in messages)
    added = SessionStats()
    for index, message in enumerate(messages):
        added = added.add(_insert_message(tx, message, position, index))
    _, removed = _rewrite_positions(
        tx, SurfaceRow, source_ids[0], source_ids[-1], replacement, source_ids=source_ids,
    )
    generation = head[_TRANSCRIPT_VERSION]
    transcript_count = head[_TRANSCRIPT_COUNT]
    first = _transcript_bound(tx, source_ids[0], "first_message")
    last = _transcript_bound(tx, source_ids[-1], "last_message")
    if preserve_transcript:
        tx.insert(LineageRow, {"id": replacement[0], "first_message": first, "last_message": last})
    else:
        count, _ = _rewrite_positions(tx, TranscriptRow, first, last, replacement)
        transcript_count += len(replacement) - count
        generation += 1
    sequence = head[_SEQUENCE] + 1
    _record(tx, sequence, "surface_replaced", event=position)
    version = head[_VERSION] + 1
    _set_head(
        tx,
        version=version,
        sequence=sequence,
        transcript_version=generation,
        surface_count=head[_SURFACE_COUNT] + len(replacement) - len(source_ids),
        transcript_count=transcript_count,
        **_summed_stats(head, added, removed),
    )
    return version


def _record_transaction(tx, event, position):
    sequence = _head(tx)[_SEQUENCE] + 1
    _record(tx, sequence, "durable_event_recorded", event=position)
    key = (event.transaction.kind, event.transaction.id)
    if isinstance(event, TransactionStarted):
        if tx.get(OpenTransactionRow, key) is None:
            tx.insert(OpenTransactionRow, {"kind": key[0], "id": key[1]})
    else:
        tx.delete(OpenTransactionRow, key)
    _set_head(tx, sequence=sequence)


def project_history(tx: Write, event, position: EventPosition, read_event):
    match event:
        case InputPromoted(input_id=input_id, starts_turn=starts_turn):
            item = pending_input(tx, input_id, read_event)
            if item is None:
                raise ValueError(f"Rollout promotion has no pending input: {input_id}")
            return _append_messages(tx, (message_from_input(item),), starts_turn, position, promoted=True)
        case MessagesCommitted():
            return _append_messages(tx, event.messages, event.starts_turn, position)
        case HistoryEdited():
            return _edit_history(
                tx, event.source_ids, event.messages, event.preserve_transcript, position,
            )
        case TurnEndedRecorded():
            transcript = tx.relation(TranscriptRow)
            last = tx.one(transcript.select_from(transcript.c.id).order_by(transcript.c.position.desc()).limit(1))
            if last is not None:
                tx.put(TurnEndRow, {"id": last["id"], **position.columns()})
        case TransactionRecorded():
            _record_transaction(tx, event.event, position)
        case RequestStarted():
            head = _head(tx)
            for component in event.context:
                if isinstance(component, HistorySpan):
                    if event.history_revision != head[_VERSION] or not (
                        component.start < component.stop <= head[_SURFACE_COUNT]
                    ):
                        raise HistoryRevisionConflict("Recorded model context does not match the working set.")
                elif isinstance(component, LiteralContext):
                    for part in component.message.parts:
                        if isinstance(part, ResolvedMediaPart):
                            remember_artifact(tx, part.artifact)
            index_literals(tx, event.context)
        case _:
            raise TypeError(f"Unsupported history event: {event.kind}")


class HistoryRepository:
    """An indexed working set with immutable message bodies and history records."""

    def __init__(self, data: Repository, scope: ThreadScope, journal: ThreadJournal, execution_inputs: type[Record]) -> None:
        self._data = data
        self._journal = journal
        self._scope = scope
        self._execution_inputs = execution_inputs

    def _revision(self, name: str, generation: int = 0) -> HistoryRevision:
        return HistoryRevision(
            json.dumps((self._scope.session_id, self._scope.thread_id, name, generation))
        )

    def _surface(self, tx: Read) -> tuple[tuple[ConversationMessage, ...], tuple[str, ...]]:
        order, query = _ordered_messages(tx, SurfaceRow)
        messages: list[ConversationMessage] = []
        first_inputs: dict[int, str] = {}
        starts: list[str] = []
        inputs = tx.relation(self._execution_inputs)
        execution = inputs.select_from(inputs.c.execution).where(
            inputs.c.input_id == order.c.id,
        ).order_by(inputs.c.execution.desc()).limit(1)
        query = query.select_extend(execution.alias("execution"))
        with self._journal.reader(tx) as read_event:
            for row in tx.scan(query, _SCAN, order=("position",)):
                message = _read_message_row(tx, row, read_event)
                messages.append(message)
                ordinal = row["execution"]
                first = first_inputs.setdefault(ordinal, message.id) if ordinal is not None else message.id
                if row["message_index"] <= 0 and isinstance(
                    event := read_event(EventPosition.from_row(row)), (InputPromoted, MessagesCommitted),
                ) and event.starts_turn:
                    starts.append(first)
        return tuple(messages), tuple(starts)

    async def load_working_set(self) -> tuple[int, int, tuple[ConversationMessage, ...], tuple[str, ...]]:
        def read(tx):
            head = _head(tx)
            return head[_VERSION], head[_TURNS], *self._surface(tx)

        return await run_file_io(self._data.read, read)

    async def surface_state(self, after_version: int | None = None):
        def read(tx):
            version = _head(tx)[_VERSION]
            if version == after_version:
                return None
            return version, *self._surface(tx)

        return await run_file_io(self._data.read, read)

    async def load_surface(self):
        return (await self.surface_state())[1]

    async def last_request_prefix(self):
        return await run_file_io(self._data.read, self._journal.request_prefix)

    async def message(self, message_id: str) -> ConversationMessage:
        def read(tx):
            with self._journal.reader(tx) as read_event:
                return _read_message(tx, message_id, read_event)

        return await run_file_io(self._data.read, read)

    async def execution_output(self, message_id: str | None):
        def read(tx):
            head = _head(tx)
            with self._journal.reader(tx) as read_event:
                message = _read_message(tx, message_id, read_event) if message_id else None
            return message, head[_TURNS], head[_TRANSCRIPT_COUNT]

        return await run_file_io(self._data.read, read)

    async def tool_arguments(self, message: ToolMessage) -> dict | None:
        def read(tx):
            with self._journal.reader(tx) as read_event:
                return _tool_arguments(tx, message, lambda identity: _assistant_arguments(tx, identity, read_event))

        return await run_file_io(self._data.read, read)

    async def count_turns(self) -> int:
        return await run_file_io(self._data.read, lambda tx: _head(tx)[_TURNS])

    async def sequence(self) -> int:
        return await run_file_io(self._data.read, lambda tx: _head(tx)[_SEQUENCE])

    async def transcript_version(self) -> int:
        return await run_file_io(self._data.read, lambda tx: _head(tx)[_TRANSCRIPT_VERSION])

    async def records(self, *, after=0, through=None, positions=None):
        newest = await self.sequence()
        if positions is not None:

            def by_position(tx, position):
                row = tx.get(TrajectoryRow, (position,))
                if row is None:
                    raise ValueError(f"Unknown trajectory position: {position}")
                with self._journal.reader(tx) as read_event:
                    entry, _ = _read_record(tx, row, read_event)
                    return entry

            for position in positions:
                if not 1 <= position <= newest:
                    raise ValueError(f"Unknown trajectory position: {position}")
                yield await run_file_io(self._data.read, lambda tx: by_position(tx, position))
            return
        if through is None:
            through = newest
        if not 0 <= after <= through <= newest:
            raise ValueError("Invalid trajectory range")
        def read_page(tx):
            rows, query = _trajectory(tx)
            return _read_trajectory_page(
                tx, query.where(rows.c.position > after, rows.c.position <= through), 16, self._journal,
            )

        while True:
            entries, more = await run_file_io(self._data.read, read_page)
            for entry in entries:
                yield entry
            if not more:
                return
            after = entries[-1].position

    async def size(self, *, transcript: bool = False) -> int:
        field = _TRANSCRIPT_COUNT if transcript else _SURFACE_COUNT
        return await run_file_io(self._data.read, lambda tx: _head(tx)[field])

    async def surface_stats(self) -> tuple[int, SessionStats]:
        def read(tx):
            row = _head(tx)
            return row[_SURFACE_COUNT], SessionStats(
                turns=row[_TURNS], **{name: row[name] for name in _STATS}
            )

        return await run_file_io(self._data.read, read)

    async def append(
        self, messages: Sequence[ConversationMessage], *, expected_version=None, starts_turn=False
    ) -> tuple[int, int]:
        if not messages:
            if starts_turn:
                raise ValueError("A turn requires an opening message")
            return await run_file_io(
                self._data.read, lambda tx: (_head(tx)[_VERSION], _head(tx)[_TURNS])
            )
        committed = MessagesCommitted(messages=tuple(messages), starts_turn=starts_turn)

        def prepare(tx: Write) -> InputPromoted | MessagesCommitted:
            if len(committed.messages) == 1 and isinstance(
                message := committed.messages[0], (HumanInputMessage, RuntimeNoticeMessage),
            ):
                with self._journal.reader(tx) as read_event:
                    item = pending_input(tx, message.id, read_event)
                if item is not None and message_from_input(item) == message:
                    return InputPromoted(input_id=message.id, starts_turn=starts_turn)
            return committed

        return await self._journal.commit(
            prepare,
            validate=lambda tx: _check_version(_head(tx), expected_version),
        )

    async def replace_surface(
        self, source_ids, messages, *, operation, preserve_transcript, expected_version=None,
        complete_transaction: TransactionRef | None = None,
    ) -> int:
        edit = HistoryEdited(
            source_ids=tuple(source_ids), messages=tuple(messages),
            operation=operation, preserve_transcript=preserve_transcript,
        )
        events = (edit,)
        if complete_transaction is not None:
            events += (TransactionRecorded(
                event=TransactionEnded(
                    transaction=complete_transaction, outcome=TransactionCommitted(),
                ),
                timestamp=datetime.now(timezone.utc),
            ),)

        def validate(tx):
            _check_version(_head(tx), expected_version)
            if complete_transaction is not None:
                key = (complete_transaction.kind, complete_transaction.id)
                if tx.get(OpenTransactionRow, key) is None:
                    raise HistoryRevisionConflict("History transaction is no longer open")

        version, *_ = await self._journal.commit_batch(events, validate=validate)
        return version

    async def record(
        self, event: DurableEvent, *, durable: bool = False, timestamp: datetime | None = None
    ) -> None:
        await self._journal.commit(TransactionRecorded(
            event=event, timestamp=timestamp or datetime.now(timezone.utc),
        ))

    async def open_transactions(self, transaction_kind: str) -> frozenset[str]:
        def read(tx):
            rows = tx.relation(OpenTransactionRow)
            query = rows.select_from(rows.c.id).where(rows.c.kind == transaction_kind)
            return frozenset(row["id"] for row in tx.scan(query, _SCAN, order=("id",)))

        return await run_file_io(self._data.read, read)

    async def page_transcript(self, *, limit, cursor=None, before_id=None, after_id=None, oldest=False):
        return await self._transcript_page(limit, cursor, before_id, after_id, oldest=oldest)

    async def display_page(self, project, *, limit, cursor=None, before_id=None, after_id=None):
        return await self._transcript_page(limit, cursor, before_id, after_id, project=project)

    async def _transcript_page(self, limit, cursor, before_id, after_id, *, project=None, oldest=False):
        if not 1 <= limit <= 500:
            raise ValueError("History page limit must be between 1 and 500")
        if sum((oldest, cursor is not None, before_id is not None, after_id is not None)) > 1:
            raise HistoryCursorInvalid("Pass only one history cursor or record anchor")

        def read_page(tx, read_event):
            active = None
            def page_result(items=(), older=None, newer=None):
                if project is not None:
                    return DisplayHistoryPage(
                        items=items, older_cursor=older, newer_cursor=newer, active_compaction=active,
                    )
                return HistoryPage(items, older, newer)

            revision = self._revision("transcript", _head(tx)[_TRANSCRIPT_VERSION])
            first = _edge(tx, TranscriptRow, last=False)
            last = _edge(tx, TranscriptRow, last=True)
            anchor = before_id if before_id is not None else after_id
            if anchor is not None:
                row = tx.get(TranscriptRow, (anchor,))
                if row is None:
                    raise HistoryCursorInvalid("History anchor is not in the transcript")
                boundary = row["position"] if before_id is not None else -row["position"]
            elif cursor is not None:
                boundary = decode_history_cursor(cursor, revision)
                if not first <= abs(boundary) <= last or not boundary:
                    raise HistoryCursorInvalid("Invalid history cursor range")
            elif oldest:
                boundary = 1 - first
            else:
                boundary = last + 1
            if not last:
                return page_result()
            forwards = oldest or boundary < 0
            ordered, query = _ordered_messages(tx, TranscriptRow)
            position = ordered.c.position
            condition = position > abs(boundary) if forwards else position < abs(boundary)
            page = tx.page(
                query.where(condition), PageRequest(limit, _PAGE_BYTES),
                order=("position",), descending=not forwards,
            )
            rows = page.rows
            budget = _PAGE_BYTES
            for index, row in enumerate(rows):
                budget -= row["body_bytes"]
                if index and budget < 0:
                    rows = rows[:index]
                    break
            @lru_cache(maxsize=1)
            def read_arguments(identity):
                return _assistant_arguments(tx, identity, read_event)

            def render(row):
                message = _read_message_row(tx, row, read_event)
                if project is None:
                    return message
                args = _tool_arguments(tx, message, read_arguments) if isinstance(message, ToolMessage) else None
                end = tx.get(TurnEndRow, (row["id"],))
                if end is None:
                    return project(message, args, None)
                event = read_event(EventPosition.from_row(end))
                if not isinstance(event, TurnEndedRecorded):
                    raise ValueError("Indexed turn ending refers to a different rollout event")
                return project(message, args, event.event)

            items = []
            for row in rows:
                try:
                    items.append(render(row))
                except RolloutPageFull:
                    break
                read_event.item_read()
            if not items:
                return page_result()
            first_position, last_position = rows[0]["position"], rows[len(items) - 1]["position"]
            left, right = (first_position, last_position) if forwards else (last_position, first_position)
            rows = rows[:len(items)]
            if not forwards:
                items.reverse()
                rows = rows[::-1]
            if project is not None and (marker := _compaction_on_page(tx, rows, last)):
                index, summary_row = marker
                with self._journal.page_reader(tx, _PAGE_BYTES) as read_summary:
                    summary = _read_message_row(tx, summary_row, read_summary)
                if isinstance(summary, CompactionSummaryMessage):
                    preview = project(summary, None, None)
                    if index == len(items):
                        active = preview
                    else:
                        items.insert(index, preview)
            return page_result(
                tuple(items),
                encode_history_cursor(revision, left) if left > first else None,
                encode_history_cursor(revision, -right) if right < last else None,
            )

        def read(tx):
            with self._journal.page_reader(tx, _PAGE_BYTES) as read_event:
                return read_page(tx, read_event)

        return await run_file_io(self._data.read, read)

    async def page_trajectory(self, *, limit, cursor=None, before=None) -> TrajectoryRead:
        if not 1 <= limit <= 500:
            raise ValueError("Trajectory page limit must be between 1 and 500")
        if cursor is not None and before is not None:
            raise HistoryCursorInvalid("Pass either cursor or before")

        def read(tx):
            revision = self._revision("trajectory")
            newest = _head(tx)[_SEQUENCE]
            bound = decode_history_cursor(cursor, revision) if cursor is not None else before
            if bound is None:
                bound = newest + 1
            if not 1 <= bound <= newest + 1:
                raise HistoryCursorInvalid("Invalid trajectory anchor")
            rows, query = _trajectory(tx)
            entries, more = _read_trajectory_page(
                tx, query.where(rows.c.position < bound), limit, self._journal, descending=True,
            )
            return TrajectoryRead(
                HistoryPage(
                    tuple(reversed(entries)),
                    encode_history_cursor(revision, entries[-1].position) if more else None,
                ),
                newest,
            )

        return await run_file_io(self._data.read, read)
