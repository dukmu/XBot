"""The AgentLoop schema and its thread-scoped repositories."""

from __future__ import annotations

import json

from xcore.api.services import ServiceKey
from XBotv2.agentloop.api.contracts import InboxItem
from XBotv2.agentloop.api.turns import LoopTurnEnded
from XBotv2.agentloop.api.storage import ExecutionRecord, InputProgress
from XBotv2.agentloop.api.rollout import ExecutionInterrupted, ExecutionUpdated, ForkProjected, InboxUpdated, ModelRequestFailed, TurnEndedRecorded
from XBotv2.agentloop.impl.journal import CHECKPOINT, ThreadJournal
from XBotv2.agentloop.impl.history_store import HISTORY_MODELS, HISTORY_QUERIES, HistoryRepository, project_history
from XBotv2.agentloop.impl.input_store import INPUT, INPUT_QUERIES, PENDING_IDS, InputRepository, project_input
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.domain import InboxTarget
from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import (
    Domain,
    Field,
    Index,
    Model,
    PageRequest,
    OwnerSchema,
    Query,
    Reference,
    ScopedStore,
    ThreadScope,
    WriteTx,
    ValueType,
    WriteLease,
)
from XBotv2.persistence.api.copy import select_records
from XBotv2.persistence.api.log import OrderedLog
from XBotv2.session.api.storage import ThreadRepository

_TURN_ID = Field("turn_id", ValueType.TEXT)
_INPUT_ID = Field("input_id", ValueType.TEXT)
_ORDINAL = Field("ordinal", ValueType.INT)
_EXECUTION_FIELDS = (
    _TURN_ID,
    Field("status", ValueType.TEXT),
    Field("input_ids", ValueType.TEXT),
    Field("final_message_id", ValueType.TEXT, nullable=True),
)
_EXECUTION = Model(
    "executions",
    "thread",
    (*_EXECUTION_FIELDS, _ORDINAL),
    ("turn_id",),
    indexes=(Index(("ordinal",), unique=True), Index(("status", "ordinal"))),
)
_EXECUTION_INPUT = Model(
    "execution_inputs",
    "thread",
    (_INPUT_ID, _TURN_ID, _ORDINAL),
    ("input_id", "ordinal"),
    indexes=(Index(("turn_id", "input_id")),),
    references=(Reference(("turn_id",), _EXECUTION.name, on_delete="cascade"),),
)
_NEXT_EXECUTION = Query(
    "next_execution",
    "thread",
    "SELECT coalesce(max(ordinal), 0) + 1 AS ordinal FROM executions",
    (_ORDINAL,),
)
_LATEST_EXECUTION = Query(
    "latest_execution",
    "thread",
    "SELECT turn_id, status, input_ids, final_message_id FROM executions ORDER BY ordinal DESC LIMIT 1",
    _EXECUTION_FIELDS,
)
_EXECUTION_FOR_INPUT = Query(
    "execution_for_input",
    "thread",
    "SELECT e.turn_id, e.status, e.input_ids, e.final_message_id "
    "FROM execution_inputs i JOIN executions e ON e.turn_id = i.turn_id "
    "WHERE i.input_id = :input_id ORDER BY i.ordinal DESC LIMIT 1",
    _EXECUTION_FIELDS,
)
_LATEST_INPUT_EXECUTION = (
    " FROM inputs h LEFT JOIN execution_inputs i ON i.input_id = h.id "
    "LEFT JOIN executions e ON e.turn_id = i.turn_id "
    "WHERE h.id = :input_id ORDER BY i.ordinal DESC LIMIT 1"
)
_INPUT_PROGRESS = Query(
    "input_progress",
    "thread",
    "SELECT h.status, h.target, e.status AS execution_status, "
    "CASE WHEN e.status <> 'running' THEN json_extract(e.input_ids, '$[0]') END AS turn_message_id, "
    "e.final_message_id" + _LATEST_INPUT_EXECUTION,
    (
        Field("status", ValueType.TEXT),
        Field("target", ValueType.TEXT),
        Field("execution_status", ValueType.TEXT, nullable=True),
        Field("turn_message_id", ValueType.TEXT, nullable=True),
        _EXECUTION_FIELDS[-1],
    ),
)
_RECOVERY_INPUT = Query(
    "recovery_input",
    "thread",
    "SELECT CASE WHEN h.status = 'consumed' AND e.status = 'interrupted' "
    "THEN h.item END AS item, h.digest" + _LATEST_INPUT_EXECUTION,
    (Field("item", ValueType.TEXT, nullable=True), Field("digest", ValueType.TEXT)),
)
_RUNNING = Query(
    "running_execution",
    "thread",
    "SELECT turn_id, ordinal FROM executions WHERE status = 'running'",
    (_TURN_ID, _ORDINAL),
    order=("ordinal",),
)
_PREVIEW = Field("preview", ValueType.TEXT)
_RECOVERABLE = Query(
    "recoverable_inputs",
    "thread",
    "SELECT e.ordinal, i.input_id, substr(json_extract(h.item, '$.input.content'), 1, 160) "
    "AS preview FROM executions e JOIN execution_inputs i ON i.turn_id = e.turn_id "
    "JOIN inputs h ON h.id = i.input_id WHERE e.status = 'interrupted' "
    "AND h.status = 'consumed' AND h.source IS NULL "
    "AND json_extract(h.item, '$.input.content') <> '' "
    "AND NOT EXISTS (SELECT 1 FROM execution_inputs newer "
    "WHERE newer.input_id=i.input_id AND newer.ordinal>i.ordinal)",
    (_ORDINAL, _INPUT_ID, _PREVIEW),
    order=("ordinal", "input_id"),
    descending=True,
)
_MODELS = (INPUT, *HISTORY_MODELS, _EXECUTION, _EXECUTION_INPUT, CHECKPOINT)
FORK_RECORDS = tuple((model, select_records(model)) for model in _MODELS)
SCHEMA = OwnerSchema(
    "agentloop",
    2,
    _MODELS,
    (
        *INPUT_QUERIES,
        *HISTORY_QUERIES,
        _NEXT_EXECUTION,
        _LATEST_EXECUTION,
        _EXECUTION_FOR_INPUT,
        _INPUT_PROGRESS,
        _RECOVERY_INPUT,
        _RUNNING,
        _RECOVERABLE,
        *(query for _, query in FORK_RECORDS),
    ),
)


def _record(row) -> ExecutionRecord | None:
    if row is None:
        return None
    return ExecutionRecord(
        turn_id=row["turn_id"],
        input_ids=tuple(json.loads(row["input_ids"])),
        status=row["status"],
        final_message_id=row["final_message_id"],
    )


class ExecutionRepository:
    def __init__(self, data: ScopedStore, journal: ThreadJournal) -> None:
        self._data = data
        self._journal = journal

    async def by_turn(self, turn_id: str) -> ExecutionRecord | None:
        return _record(
            await run_file_io(self._data.read, lambda tx: tx.get(_EXECUTION, (turn_id,)))
        )

    async def by_input(self, input_id: str) -> ExecutionRecord | None:
        return await self._query(_EXECUTION_FOR_INPUT, {"input_id": input_id})

    async def latest(self) -> ExecutionRecord | None:
        return await self._query(_LATEST_EXECUTION, {})

    async def interrupt_abandoned(self) -> None:
        """Only called by the new thread owner before an execution can start."""

        while True:
            page = await run_file_io(
                self._data.read, lambda tx: tx.page(_RUNNING, {}, PageRequest(32, 8192)),
            )
            if not page.rows:
                return
            await self._journal.commit(ExecutionInterrupted(
                turn_ids=tuple(row["turn_id"] for row in page.rows),
            ))
            if page.next is None:
                return

    async def recovery_previews(self) -> tuple[tuple[str, str], ...]:
        page = await run_file_io(
            self._data.read, lambda tx: tx.page(_RECOVERABLE, {}, PageRequest(30, 32 * 1024))
        )
        return tuple((row["input_id"], row["preview"]) for row in page.rows)

    async def _query(self, query, params) -> ExecutionRecord | None:
        return _record(await run_file_io(self._data.read, lambda tx: tx.one(query, params)))

    async def write(self, record: ExecutionRecord, *, end: LoopTurnEnded | None = None) -> None:
        updated = ExecutionUpdated(execution=record)
        if end is None:
            await self._journal.commit(updated)
        else:
            await self._journal.commit_batch((updated, TurnEndedRecorded(event=end)))


def project_execution(tx: WriteTx, record: ExecutionRecord) -> bool:
    key = (record.turn_id,)
    previous = tx.get(_EXECUTION, key)
    attributes = {
        "input_ids": json.dumps(record.input_ids),
        "status": record.status,
        "final_message_id": record.final_message_id,
    }
    if previous is None:
        if record.status != "running":
            raise OperationError("execution_missing", "Execution has no durable start.")
        ordinal = tx.one(_NEXT_EXECUTION, {})["ordinal"]
        tx.insert(_EXECUTION, {"turn_id": record.turn_id, "ordinal": ordinal, **attributes})
        known = set()
    else:
        if _record(previous) == record:
            return False
        if previous["status"] != "running":
            raise OperationError(
                "execution_conflict", "Execution already has a durable record."
            )
        known = set(json.loads(previous["input_ids"]))
        if not known.issubset(record.input_ids):
            raise OperationError("execution_conflict", "Execution lost accepted input IDs.")
        ordinal = previous["ordinal"]
        tx.update(_EXECUTION, key, attributes)
    for input_id in dict.fromkeys(record.input_ids):
        if input_id not in known:
            tx.insert(
                _EXECUTION_INPUT,
                {
                    "input_id": input_id,
                    "turn_id": record.turn_id,
                    "ordinal": ordinal,
                },
            )

    return True


def _prepare_fork(tx: WriteTx) -> None:
    for model, query, key in ((INPUT, PENDING_IDS, "id"), (_EXECUTION, _RUNNING, "turn_id")):
        while rows := tx.page(query, {}, PageRequest(128, 32 * 1024)).rows:
            for row in rows:
                tx.delete(model, (row[key],))


class ConversationStore:
    def __init__(
        self,
        domain: Domain,
        scope: ThreadScope,
        thread: ThreadRepository,
        log: OrderedLog,
        lease: WriteLease | None = None,
    ) -> None:
        self.data = domain.at(scope, lease)

        def project(tx, event):
            match event:
                case InboxUpdated(change=change):
                    return project_input(tx, change)
                case ExecutionUpdated(execution=execution):
                    return project_execution(tx, execution)
                case ExecutionInterrupted(turn_ids=turn_ids):
                    for identity in turn_ids:
                        tx.update(_EXECUTION, (identity,), {"status": "interrupted"}, {"status": "running"})
                case ForkProjected():
                    _prepare_fork(tx)
                case ModelRequestFailed():
                    pass
                case _:
                    return project_history(tx, scope.session_id, event)

        self.journal = ThreadJournal(self.data, thread, log, project)
        self.history = HistoryRepository(self.data, scope, self.journal)
        self.inbox = InputRepository(self.data, self.journal)
        self.executions = ExecutionRepository(self.data, self.journal)

    async def input_progress(self, identity: str) -> InputProgress | None:
        row = await run_file_io(self.data.read, lambda tx: tx.one(_INPUT_PROGRESS, {"input_id": identity}))
        return InputProgress(
            row["status"], InboxTarget(row["target"]), row["execution_status"],
            row["turn_message_id"], row["final_message_id"],
        ) if row is not None else None

    async def recovery_input(self, identity: str) -> tuple[InboxItem, str] | None:
        row = await run_file_io(
            self.data.read, lambda tx: tx.one(_RECOVERY_INPUT, {"input_id": identity}),
        )
        if row is None or row["item"] is None:
            return None
        return InboxItem.model_validate_json(row["item"]), row["digest"]


THREAD_STORE = ServiceKey[ConversationStore]("agentloop.thread_store")
