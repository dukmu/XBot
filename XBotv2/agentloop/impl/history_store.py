"""AgentLoop-owned history, transcript order, and trajectory."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from functools import lru_cache

from pydantic import TypeAdapter

from XBotv2.agentloop.impl.artifacts import ARTIFACT_REFS, remember_artifact
from XBotv2.agentloop.impl.inbox import message_from_input
from XBotv2.agentloop.impl.input_store import INPUT, pending_input
from XBotv2.agentloop.api.rollout import (
    HistoryContext, HistoryEdited, HistorySpan, InputPromoted, MessagesCommitted, ModelRequested, RequestStarted,
    TransactionRecorded, TurnEndedRecorded,
)
from XBotv2.agentloop.impl.journal import ThreadJournal
from XBotv2.agentloop.api.turns import LoopTurnEnded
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
from XBotv2.core.api.tools import ToolCall
from XBotv2.core.api.provider import ResolvedMediaPart
from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import (
    Domain,
    Field,
    Global,
    Index,
    Model,
    PageRequest,
    Query,
    ReadTx,
    ScopedStore,
    ThreadScope,
    ValueType,
    WriteTx,
)
from XBotv2.session.api.records import DisplayHistoryPage

_MESSAGE = TypeAdapter(ConversationMessage)
_POSITION = Field("position", ValueType.INT)
_ID = Field("id", ValueType.TEXT)
_BODY = Field("body", ValueType.BYTES)
_KIND = Field("kind", ValueType.TEXT)
_STATS = (
    Field("steps", ValueType.INT),
    Field("llm_ms", ValueType.FLOAT),
    Field("tool_ms", ValueType.FLOAT),
    Field("ttft_ms", ValueType.FLOAT),
    Field("ttft_steps", ValueType.INT),
    Field("decode_ms", ValueType.FLOAT),
    Field("decode_tokens", ValueType.INT),
)
_VERSION = "version"
_TRANSCRIPT_VERSION = "transcript_version"
_TURNS = "turns"
_SEQUENCE = "sequence"
_SURFACE_COUNT = "surface_count"
_TRANSCRIPT_COUNT = "transcript_count"
_HEAD_FIELDS = (_VERSION, _TRANSCRIPT_VERSION, _TURNS, _SEQUENCE)
_COUNTS = (_SURFACE_COUNT, _TRANSCRIPT_COUNT)
_SESSION_ID = Field("session_id", ValueType.TEXT)
_HEAD_KEY = ("head",)
_HEAD = Model(
    "history_head",
    "thread",
    (
        _ID,
        _SESSION_ID,
        *(Field(name, ValueType.INT) for name in (*_HEAD_FIELDS, *_COUNTS)),
        *_STATS,
    ),
    ("id",),
    indexes=(Index(("session_id", _TRANSCRIPT_COUNT), across_scopes=True),),
)
_EMPTY_HEAD = {
    field.name: 0.0 if field.type == ValueType.FLOAT else 0 for field in _HEAD.fields[2:]
}
_MESSAGES = Model("messages", "thread", (_ID, _BODY, *_STATS), ("id",))
_SURFACE = Model(
    "surface", "thread", (_ID, _POSITION), ("id",), indexes=(Index(("position",), unique=True),)
)
_TRANSCRIPT = Model(
    "transcript", "thread", (_ID, _POSITION), ("id",), indexes=(Index(("position",), unique=True),)
)
_TURN_END = Model("turn_ends", "thread", (_ID, _BODY), ("id",))
_LINEAGE = Model(
    "lineage", "thread",
    (_ID, Field("first_message", ValueType.TEXT), Field("last_message", ValueType.TEXT)),
    ("id",),
)
_TRAJECTORY_ROWS = Model("trajectory", "thread", (_POSITION, _KIND, _BODY), ("position",))
_TRANSACTION = Model(
    "open_transactions", "thread", (Field("kind", ValueType.TEXT), _ID), ("kind", "id")
)
_CALL_OWNER = Model(
    "call_owners",
    "thread",
    (Field("call_id", ValueType.TEXT), _ID),
    ("call_id", "id"),
)
HISTORY_MODELS = (
    _HEAD,
    _MESSAGES,
    _SURFACE,
    _TRANSCRIPT,
    _TURN_END,
    _LINEAGE,
    _TRAJECTORY_ROWS,
    _TRANSACTION,
    _CALL_OWNER,
    ARTIFACT_REFS,
)

# Reserve positions between messages. Most replacements reuse the deleted
# span, so appending and compacting do not move the retained suffix.
_SPACING = 1024
_MAX_POSITION = 2**63 - 1
_PAGE_BYTES = 32 * 1024 * 1024


def _order_queries(model: Model) -> tuple[Query, ...]:
    name = model.name
    return (
        Query(
            f"{name}_first",
            "thread",
            f"SELECT id, position FROM {name} ORDER BY position LIMIT 1",
            (_ID, _POSITION),
        ),
        Query(
            f"{name}_last",
            "thread",
            f"SELECT id, position FROM {name} ORDER BY position DESC LIMIT 1",
            (_ID, _POSITION),
        ),
        Query(
            f"{name}_older",
            "thread",
            f"SELECT id, position FROM {name} WHERE position < :bound",
            (_ID, _POSITION),
            order=("position",),
            descending=True,
        ),
        Query(
            f"{name}_newer",
            "thread",
            f"SELECT id, position FROM {name} WHERE position > :bound",
            (_ID, _POSITION),
            order=("position",),
        ),
        Query(
            f"{name}_span",
            "thread",
            f"SELECT id, position FROM {name} WHERE position BETWEEN :first AND :last",
            (_ID, _POSITION),
            order=("position",),
        ),
    )


_ORDER = {model: _order_queries(model) for model in (_SURFACE, _TRANSCRIPT)}
_WORKSET = Query(
    "workset_messages",
    "thread",
    "SELECT s.position, m.body FROM surface s JOIN messages m ON m.id = s.id",
    (_POSITION, _BODY),
    order=("position",),
)
_TRANSCRIPT_MESSAGES = tuple(
    Query(
        f"transcript_messages_{direction}",
        "thread",
        "SELECT t.position AS position, m.body AS body "
        "FROM transcript t JOIN messages m ON m.id = t.id "
        f"WHERE t.position {operator} :bound",
        (_POSITION, _BODY),
        order=("position",),
        descending=operator == "<",
    )
    for direction, operator in (("older", "<"), ("newer", ">"))
)
_DISPLAY_MESSAGES = tuple(
    Query(
        f"display_messages_{direction}",
        "thread",
        "SELECT t.id AS id, t.position AS position, length(m.body) AS body_bytes "
        "FROM transcript t JOIN messages m ON m.id = t.id "
        f"WHERE t.position {operator} :bound",
        (_ID, _POSITION, Field("body_bytes", ValueType.INT)),
        order=("position",),
        descending=operator == "<",
    )
    for direction, operator in (("older", "<"), ("newer", ">"))
)
_SURFACE_SPAN_STATS = Query(
    "workset_span_stats",
    "thread",
    "SELECT " + ", ".join(f"coalesce(sum(m.{field.name}), 0) AS {field.name}" for field in _STATS)
    + " FROM surface s JOIN messages m ON m.id = s.id WHERE s.position BETWEEN :first AND :last",
    _STATS,
)
_SESSION_CONTENT = Query(
    "session_has_messages",
    "global",
    "SELECT id FROM history_head WHERE session_id=:session AND transcript_count>0 LIMIT 1",
    (_ID,),
    all_scopes=True,
)
_SESSIONS_WITH_CONTENT = Query(
    "sessions_with_content",
    "global",
    "WITH RECURSIVE requested(position, id) AS ("
    "SELECT 0, json_extract(:sessions, '$[0]') UNION ALL "
    "SELECT position + 1, json_extract(:sessions, '$[' || (position + 1) || ']') "
    "FROM requested WHERE position + 1 < json_array_length(:sessions)) "
    "SELECT DISTINCT session_id FROM history_head "
    "WHERE session_id IN (SELECT id FROM requested) AND transcript_count>0",
    (_SESSION_ID,),
    order=("session_id",),
    all_scopes=True,
)
_OPEN = Query(
    "open_by_kind",
    "thread",
    "SELECT id FROM open_transactions WHERE kind = :kind",
    (_ID,),
    order=("id",),
)
_TRAJECTORY_PAGE = Query(
    "trajectory_older",
    "thread",
    "SELECT position, kind, body FROM trajectory WHERE position < :bound",
    (_POSITION, _KIND, _BODY),
    order=("position",),
    descending=True,
)
_TRAJECTORY_RANGE = Query(
    "trajectory_range",
    "thread",
    "SELECT position, kind, body FROM trajectory WHERE position > :after AND position <= :through",
    (_POSITION, _KIND, _BODY),
    order=("position",),
)
_TOOL_OWNER = Query(
    "tool_call_owner",
    "thread",
    "SELECT assistant.id AS id FROM call_owners o "
    "JOIN transcript assistant ON assistant.id = o.id "
    "JOIN transcript result ON result.id = :result_id "
    "WHERE o.call_id = :call_id AND assistant.position < result.position "
    "ORDER BY assistant.position DESC LIMIT 1",
    (_ID,),
)
HISTORY_QUERIES = (
    *_ORDER[_SURFACE],
    *_ORDER[_TRANSCRIPT],
    _WORKSET,
    *_TRANSCRIPT_MESSAGES,
    *_DISPLAY_MESSAGES,
    _SURFACE_SPAN_STATS,
    _SESSION_CONTENT,
    _SESSIONS_WITH_CONTENT,
    _OPEN,
    _TRAJECTORY_PAGE,
    _TRAJECTORY_RANGE,
    _TOOL_OWNER,
)


def _rows(tx: ReadTx, query: Query, params: dict, rows: int = 256) -> Iterator[dict]:
    cursor = None
    while True:
        page = tx.page(query, params, PageRequest(rows, _PAGE_BYTES, cursor))
        yield from page.rows
        if page.next is None:
            return
        cursor = page.next


def _head(tx: ReadTx) -> dict:
    return tx.get(_HEAD, _HEAD_KEY) or _EMPTY_HEAD


def _set_head(tx: WriteTx, session_id: str, **changes) -> None:
    if tx.get(_HEAD, _HEAD_KEY) is None:
        tx.insert(_HEAD, {"id": _HEAD_KEY[0], "session_id": session_id, **_EMPTY_HEAD, **changes})
    else:
        tx.update(_HEAD, _HEAD_KEY, changes)


async def session_has_messages(domain: Domain, session_id: str) -> bool:
    row = await run_file_io(
        domain.at(Global()).read, lambda tx: tx.one(_SESSION_CONTENT, {"session": session_id})
    )
    return row is not None


async def sessions_with_messages(domain: Domain, session_ids: Sequence[str]) -> set[str]:
    if not session_ids:
        return set()
    params = {"sessions": json.dumps(session_ids)}
    page = await run_file_io(
        domain.at(Global()).read,
        lambda tx: tx.page(
            _SESSIONS_WITH_CONTENT, params, PageRequest(len(session_ids), _PAGE_BYTES),
        ),
    )
    return {row["session_id"] for row in page.rows}


async def reassign_copied_head(data: ScopedStore, session_id: str) -> None:
    await run_file_io(
        data.write, lambda tx: tx.update(_HEAD, _HEAD_KEY, {"session_id": session_id})
    )


def _summed_stats(head, added: SessionStats, removed=None) -> dict:
    values = {}
    for field in _STATS:
        name = field.name
        total = head[name] + getattr(added, name)
        values[name] = max(_EMPTY_HEAD[name], total - removed[name]) if removed else total
    return values


def _check_version(head: dict, expected: int | None) -> None:
    if expected is not None and head[_VERSION] != expected:
        raise HistoryRevisionConflict("Canonical working set changed before commit")


def _append_position(tx: WriteTx, model: Model, identity: str, position: int) -> None:
    tx.insert(model, {"id": identity, "position": position})


def _edge(tx: ReadTx, model: Model, *, last: bool) -> int:
    first, final, _, _, _ = _ORDER[model]
    row = tx.one(final if last else first, {})
    return row["position"] if row else 0


def _record(tx: WriteTx, position: int, kind: str, payload: dict) -> None:
    tx.insert(
        _TRAJECTORY_ROWS,
        {"position": position, "kind": kind, "body": json.dumps(payload).encode()},
    )


def _read_record(
    tx: ReadTx, row: dict, budget: int | None = None,
) -> tuple[TrajectoryEntry, int] | None:
    position, kind = row["position"], row["kind"]
    payload = json.loads(row["body"])
    identities = (
        (payload["id"],) if kind == "message_appended" else payload.pop("replacements", ())
    )
    bodies = []
    size = len(row["body"])
    for identity in identities:
        body = _message_body(tx, identity)
        size += len(body)
        if budget is not None and size > budget:
            return None
        bodies.append(body)
    if budget is not None and size > budget:
        return None
    if kind == "message_appended":
        record = MessageAppended(position=position, message=_MESSAGE.validate_json(bodies[0]))
    elif kind == "surface_replaced":
        record = SurfaceReplaced(
            position=position,
            replacements=tuple(_MESSAGE.validate_json(body) for body in bodies),
            **payload,
        )
    elif kind == "durable_event_recorded":
        record = DurableEventRecorded(position=position, **payload)
    else:
        raise ValueError(f"Unknown trajectory record kind: {kind}")
    return record, size


def _read_trajectory_page(tx: ReadTx, query: Query, params: dict, limit: int):
    page = tx.page(query, params, PageRequest(limit, _PAGE_BYTES))
    entries = []
    remaining = _PAGE_BYTES
    for row in page.rows:
        result = _read_record(tx, row, remaining if entries else None)
        if result is None:
            return entries, True
        entry, size = result
        entries.append(entry)
        remaining -= size
        if remaining <= 0:
            break
    return entries, len(entries) < len(page.rows) or page.next is not None


def _insert_message(tx: WriteTx, message: ConversationMessage) -> SessionStats:
    if tx.get(_MESSAGES, (message.id,)) is not None:
        raise ValueError(f"Conversation message identity already committed: {message.id}")
    stats = message_stats(message) or SessionStats()
    tx.insert(
        _MESSAGES,
        {
            "id": message.id,
            "body": _MESSAGE.dump_json(message),
            **{field.name: getattr(stats, field.name) for field in _STATS},
        },
    )
    for artifact in message_artifacts(message):
        remember_artifact(tx, artifact)
    if isinstance(message, AssistantMessage):
        for call_id in {part.id for part in message.parts if isinstance(part, ToolCall)}:
            tx.insert(_CALL_OWNER, {"call_id": call_id, "id": message.id})
    return stats


def _message_body(tx: ReadTx, identity: str) -> bytes:
    row = tx.get(_MESSAGES, (identity,))
    if row is None:
        raise KeyError(identity)
    return row["body"]


def _read_message(tx: ReadTx, identity: str) -> ConversationMessage:
    return _MESSAGE.validate_json(_message_body(tx, identity))


def _active_compaction(tx: ReadTx) -> CompactionSummaryMessage | None:
    head = tx.one(_ORDER[_SURFACE][0], {})
    if head is None or tx.get(_LINEAGE, (head["id"],)) is None:
        return None
    message = _read_message(tx, head["id"])
    return message if isinstance(message, CompactionSummaryMessage) else None


def _assistant_arguments(tx: ReadTx, identity: str) -> dict:
    assistant = _read_message(tx, identity)
    if isinstance(assistant, AssistantMessage):
        return {
            part.id: part.args for part in reversed(assistant.parts) if isinstance(part, ToolCall)
        }
    return {}


def _tool_arguments(tx: ReadTx, message: ToolMessage, read_arguments) -> dict | None:
    row = tx.one(_TOOL_OWNER, {"result_id": message.id, "call_id": message.call.id})
    return read_arguments(row["id"]).get(message.call.id) if row is not None else None


def _transcript_bound(tx: ReadTx, identity: str, edge: str) -> str:
    lineage = tx.get(_LINEAGE, (identity,))
    return lineage[edge] if lineage is not None else identity


def _rewrite_positions(
    tx: WriteTx, model: Model, first_id: str, last_id: str, replacement: Sequence[str],
    *, source_ids: Sequence[str] | None = None,
) -> tuple[int, dict | None]:
    first_row = tx.get(model, (first_id,))
    last_row = first_row if first_id == last_id else tx.get(model, (last_id,))
    if first_row is None or last_row is None:
        raise HistoryRevisionConflict("History replacement source is missing")
    first, last = first_row["position"], last_row["position"]
    params = {"first": first, "last": last}
    stats = tx.one(_SURFACE_SPAN_STATS, params) if model == _SURFACE else None
    _, _, older, newer, span = _ORDER[model]
    positions = []
    count = 0
    for row in _rows(tx, span, params):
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
        following = tx.page(newer, {"bound": last}, PageRequest(1, 1024)).rows
        bound = following[0]["position"] if following else _MAX_POSITION
        if first + len(replacement) > bound:
            # An expansion larger than the reserved gap moves the suffix
            # backwards through its index so each new position is free.
            shift = first + len(replacement) - bound + _SPACING
            for row in _rows(tx, older, {"bound": _MAX_POSITION}):
                if row["position"] <= last:
                    break
                tx.update(model, (row["id"],), {"position": row["position"] + shift})
        positions = range(first, first + len(replacement))
    for identity, position in zip(replacement, positions):
        _append_position(tx, model, identity, position)
    return count, stats


def _append_messages(tx, session_id, messages, starts_turn):
    head = _head(tx)
    sequence = head[_SEQUENCE]
    surface = _edge(tx, _SURFACE, last=True)
    transcript = _edge(tx, _TRANSCRIPT, last=True)
    added = SessionStats()
    for message in messages:
        sequence += 1
        surface += _SPACING
        transcript += _SPACING
        added = added.add(_insert_message(tx, message))
        _append_position(tx, _SURFACE, message.id, surface)
        _append_position(tx, _TRANSCRIPT, message.id, transcript)
        if isinstance(message, (HumanInputMessage, RuntimeNoticeMessage)):
            tx.update(INPUT, (message.id,), {"status": "consumed"}, {"status": "pending"})
        _record(tx, sequence, "message_appended", {"id": message.id})
    version = head[_VERSION] + len(messages)
    turns = head[_TURNS] + int(starts_turn)
    _set_head(
        tx,
        session_id,
        version=version,
        sequence=sequence,
        turns=turns,
        surface_count=head[_SURFACE_COUNT] + len(messages),
        transcript_count=head[_TRANSCRIPT_COUNT] + len(messages),
        **_summed_stats(head, added),
    )
    return version, turns


def _edit_history(tx, session_id, source_ids, messages, operation, preserve_transcript):
    if preserve_transcript and len(messages) != 1:
        raise ValueError("Invalid history replacement")
    head = _head(tx)
    replacement = tuple(message.id for message in messages)
    added = SessionStats()
    for message in messages:
        added = added.add(_insert_message(tx, message))
    _, removed = _rewrite_positions(
        tx, _SURFACE, source_ids[0], source_ids[-1], replacement, source_ids=source_ids,
    )
    generation = head[_TRANSCRIPT_VERSION]
    transcript_count = head[_TRANSCRIPT_COUNT]
    first = _transcript_bound(tx, source_ids[0], "first_message")
    last = _transcript_bound(tx, source_ids[-1], "last_message")
    if preserve_transcript:
        tx.insert(_LINEAGE, {"id": replacement[0], "first_message": first, "last_message": last})
    else:
        count, _ = _rewrite_positions(tx, _TRANSCRIPT, first, last, replacement)
        transcript_count += len(replacement) - count
        generation += 1
    sequence = head[_SEQUENCE] + 1
    _record(
        tx,
        sequence,
        "surface_replaced",
        {
            "operation": operation,
            "transcript_policy": "preserve" if preserve_transcript else "replace",
            "source_ids": tuple(source_ids),
            "replacements": replacement,
        },
    )
    version = head[_VERSION] + 1
    _set_head(
        tx,
        session_id,
        version=version,
        sequence=sequence,
        transcript_version=generation,
        surface_count=head[_SURFACE_COUNT] + len(replacement) - len(source_ids),
        transcript_count=transcript_count,
        **_summed_stats(head, added, removed),
    )
    return version


def _record_transaction(tx, session_id, event, timestamp):
    sequence = _head(tx)[_SEQUENCE] + 1
    _record(
        tx,
        sequence,
        "durable_event_recorded",
        {
            "timestamp": timestamp.isoformat(),
            "event": event.model_dump(mode="json"),
        },
    )
    key = (event.transaction.kind, event.transaction.id)
    if isinstance(event, TransactionStarted):
        if tx.get(_TRANSACTION, key) is None:
            tx.insert(_TRANSACTION, {"kind": key[0], "id": key[1]})
    else:
        tx.delete(_TRANSACTION, key)
    _set_head(tx, session_id, sequence=sequence)


def project_history(tx: WriteTx, session_id: str, event):
    match event:
        case InputPromoted(input_id=input_id, starts_turn=starts_turn):
            item = pending_input(tx, input_id)
            if item is None:
                raise ValueError(f"Rollout promotion has no pending input: {input_id}")
            return _append_messages(tx, session_id, (message_from_input(item),), starts_turn)
        case MessagesCommitted():
            return _append_messages(tx, session_id, event.messages, event.starts_turn)
        case HistoryEdited():
            return _edit_history(
                tx, session_id, event.source_ids, event.messages, event.operation, event.preserve_transcript,
            )
        case TurnEndedRecorded(event=end):
            last = tx.one(_ORDER[_TRANSCRIPT][1], {})
            if last is not None:
                identity = last["id"]
                entry = {"body": end.model_dump_json().encode()}
                if tx.get(_TURN_END, (identity,)) is None:
                    tx.insert(_TURN_END, {"id": identity, **entry})
                else:
                    tx.update(_TURN_END, (identity,), entry)
        case TransactionRecorded():
            _record_transaction(tx, session_id, event.event, event.timestamp)
        case ModelRequested() | RequestStarted():
            head = _head(tx)
            for component in event.context:
                if isinstance(component, HistoryContext):
                    if component.revision != head[_VERSION] or component.count != head[_SURFACE_COUNT]:
                        raise HistoryRevisionConflict("Recorded model context does not match the working set.")
                elif isinstance(component, HistorySpan):
                    if event.history_revision != head[_VERSION] or not (
                        component.start < component.stop <= head[_SURFACE_COUNT]
                    ):
                        raise HistoryRevisionConflict("Recorded model context does not match the working set.")
                else:
                    for part in component.message.parts:
                        if isinstance(part, ResolvedMediaPart):
                            remember_artifact(tx, part.artifact)
        case _:
            raise TypeError(f"Unsupported history event: {event.kind}")


class HistoryRepository:
    """An indexed working set with immutable message bodies and history records."""

    def __init__(self, data: ScopedStore, scope: ThreadScope, journal: ThreadJournal) -> None:
        self._data = data
        self._journal = journal
        self._scope = scope

    def _revision(self, name: str, generation: int = 0) -> HistoryRevision:
        return HistoryRevision(
            json.dumps((self._scope.session_id, self._scope.thread_id, name, generation))
        )

    @staticmethod
    def _surface(tx: ReadTx) -> tuple[ConversationMessage, ...]:
        return tuple(_MESSAGE.validate_json(row["body"]) for row in _rows(tx, _WORKSET, {}))

    async def load_working_set(self) -> tuple[int, int, tuple[ConversationMessage, ...]]:
        def read(tx):
            head = _head(tx)
            return head[_VERSION], head[_TURNS], self._surface(tx)

        return await run_file_io(self._data.read, read)

    async def surface_state(self, after_version: int | None = None):
        def read(tx):
            version = _head(tx)[_VERSION]
            if version == after_version:
                return None
            return version, self._surface(tx)

        return await run_file_io(self._data.read, read)

    async def load_surface(self):
        return (await self.surface_state())[1]

    async def message(self, message_id: str) -> ConversationMessage:
        return await run_file_io(self._data.read, lambda tx: _read_message(tx, message_id))

    async def execution_output(self, message_id: str | None):
        def read(tx):
            head = _head(tx)
            message = _read_message(tx, message_id) if message_id else None
            return message, head[_TURNS], head[_TRANSCRIPT_COUNT]

        return await run_file_io(self._data.read, read)

    async def tool_arguments(self, message: ToolMessage) -> dict | None:
        return await run_file_io(
            self._data.read,
            lambda tx: _tool_arguments(tx, message, lambda identity: _assistant_arguments(tx, identity)),
        )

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
                row = tx.get(_TRAJECTORY_ROWS, (position,))
                if row is None:
                    raise ValueError(f"Unknown trajectory position: {position}")
                entry, _ = _read_record(tx, row)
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
        while True:
            entries, more = await run_file_io(
                self._data.read,
                lambda tx: _read_trajectory_page(tx, _TRAJECTORY_RANGE, {"after": after, "through": through}, 16),
            )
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
                turns=row[_TURNS], **{field.name: row[field.name] for field in _STATS}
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

        def prepare(tx: WriteTx) -> InputPromoted | MessagesCommitted:
            if len(committed.messages) == 1 and isinstance(
                message := committed.messages[0], (HumanInputMessage, RuntimeNoticeMessage),
            ):
                item = pending_input(tx, message.id)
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
                if tx.get(_TRANSACTION, key) is None:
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
        return await run_file_io(
            self._data.read,
            lambda tx: frozenset(row["id"] for row in _rows(tx, _OPEN, {"kind": transaction_kind})),
        )

    async def page_transcript(self, *, limit, cursor=None, before_id=None, after_id=None, oldest=False):
        return await self._transcript_page(limit, cursor, before_id, after_id, oldest=oldest)

    async def display_page(self, project, *, limit, cursor=None, before_id=None, after_id=None):
        return await self._transcript_page(limit, cursor, before_id, after_id, project=project)

    async def _transcript_page(self, limit, cursor, before_id, after_id, *, project=None, oldest=False):
        if not 1 <= limit <= 500:
            raise ValueError("History page limit must be between 1 and 500")
        if sum((oldest, cursor is not None, before_id is not None, after_id is not None)) > 1:
            raise HistoryCursorInvalid("Pass only one history cursor or record anchor")

        def read(tx):
            active = None
            if project is not None and cursor is None and before_id is None and after_id is None:
                if summary := _active_compaction(tx):
                    active = project(summary, None, None)

            def page_result(items=(), older=None, newer=None):
                if project is not None:
                    return DisplayHistoryPage(
                        items=items, older_cursor=older, newer_cursor=newer, active_compaction=active,
                    )
                return HistoryPage(items, older, newer)

            revision = self._revision("transcript", _head(tx)[_TRANSCRIPT_VERSION])
            first = _edge(tx, _TRANSCRIPT, last=False)
            last = _edge(tx, _TRANSCRIPT, last=True)
            anchor = before_id if before_id is not None else after_id
            if anchor is not None:
                row = tx.get(_TRANSCRIPT, (anchor,))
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
            query = (_TRANSCRIPT_MESSAGES if project is None else _DISPLAY_MESSAGES)[forwards]
            page = tx.page(query, {"bound": abs(boundary)}, PageRequest(limit, _PAGE_BYTES))
            rows = page.rows
            if project is not None:
                budget = _PAGE_BYTES
                for index, row in enumerate(rows):
                    budget -= row["body_bytes"]
                    if index and budget < 0:
                        rows = rows[:index]
                        break
            if not forwards:
                rows = rows[::-1]
            if not rows:
                return page_result()

            @lru_cache(maxsize=1)
            def read_arguments(identity):
                return _assistant_arguments(tx, identity)

            def render(row):
                if project is None:
                    return _MESSAGE.validate_json(row["body"])
                message = _read_message(tx, row["id"])
                args = _tool_arguments(tx, message, read_arguments) if isinstance(message, ToolMessage) else None
                end = tx.get(_TURN_END, (row["id"],))
                return project(message, args, LoopTurnEnded.model_validate_json(end["body"]) if end else None)

            items = tuple(render(row) for row in rows)
            left, right = rows[0]["position"], rows[-1]["position"]
            return page_result(
                items,
                encode_history_cursor(revision, left) if left > first else None,
                encode_history_cursor(revision, -right) if right < last else None,
            )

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
            entries, more = _read_trajectory_page(tx, _TRAJECTORY_PAGE, {"bound": bound}, limit)
            return TrajectoryRead(
                HistoryPage(
                    tuple(reversed(entries)),
                    encode_history_cursor(revision, entries[-1].position) if more else None,
                ),
                newest,
            )

        return await run_file_io(self._data.read, read)
