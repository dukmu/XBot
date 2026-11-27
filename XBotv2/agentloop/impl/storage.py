"""The AgentLoop schema and its thread-scoped repositories."""

from __future__ import annotations

import json

from XBotv2.agentloop.api.storage import ExecutionRecord
from XBotv2.agentloop.impl.history_store import HISTORY_MODELS, HISTORY_QUERIES, HistoryRepository
from XBotv2.agentloop.impl.input_store import INPUT, INPUT_QUERIES, InputRepository
from XBotv2.core.api.errors import OperationError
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
    ValueType,
    WriteLease,
)
from XBotv2.persistence.api.copy import select_records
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
_COPY_INPUT = Query(
    "copy_inputs",
    "thread",
    f"SELECT {', '.join(field.name for field in INPUT.fields)} FROM inputs WHERE status <> 'pending'",
    INPUT.fields,
    order=INPUT.primary_key,
)
_COPY_EXECUTION = Query(
    "copy_executions",
    "thread",
    f"SELECT {', '.join(field.name for field in _EXECUTION.fields)} FROM executions WHERE status <> 'running'",
    _EXECUTION.fields,
    order=_EXECUTION.primary_key,
)
_COPY_EXECUTION_INPUT = Query(
    "copy_execution_inputs",
    "thread",
    "SELECT i.input_id, i.turn_id, i.ordinal FROM execution_inputs i "
    "JOIN executions e ON e.turn_id=i.turn_id WHERE e.status <> 'running'",
    _EXECUTION_INPUT.fields,
    order=_EXECUTION_INPUT.primary_key,
)
FORK_RECORDS = (
    (INPUT, _COPY_INPUT),
    *((model, select_records(model)) for model in HISTORY_MODELS),
    (_EXECUTION, _COPY_EXECUTION),
    (_EXECUTION_INPUT, _COPY_EXECUTION_INPUT),
)
SCHEMA = OwnerSchema(
    "agentloop",
    1,
    (INPUT, *HISTORY_MODELS, _EXECUTION, _EXECUTION_INPUT),
    (
        *INPUT_QUERIES,
        *HISTORY_QUERIES,
        _NEXT_EXECUTION,
        _LATEST_EXECUTION,
        _EXECUTION_FOR_INPUT,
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
    def __init__(self, data: ScopedStore, thread: ThreadRepository) -> None:
        self._data = data
        self._thread = thread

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

        def interrupt():
            while True:
                page = self._data.read(lambda tx: tx.page(_RUNNING, {}, PageRequest(32, 8192)))
                if not page.rows:
                    return

                def write(tx):
                    for row in page.rows:
                        tx.update(_EXECUTION, (row["turn_id"],), {"status": "interrupted"})

                self._data.write(write)
                if page.next is None:
                    return

        await run_file_io(interrupt)

    async def recovery_previews(self) -> tuple[tuple[str, str], ...]:
        page = await run_file_io(
            self._data.read, lambda tx: tx.page(_RECOVERABLE, {}, PageRequest(30, 32 * 1024))
        )
        return tuple((row["input_id"], row["preview"]) for row in page.rows)

    async def _query(self, query, params) -> ExecutionRecord | None:
        return _record(await run_file_io(self._data.read, lambda tx: tx.one(query, params)))

    async def write(self, record: ExecutionRecord) -> None:
        def write(tx):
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
                    return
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

        await self._thread.ensure()
        await run_file_io(self._data.write, write)


class ConversationStore:
    def __init__(
        self,
        domain: Domain,
        scope: ThreadScope,
        thread: ThreadRepository,
        lease: WriteLease | None = None,
    ) -> None:
        self.data = domain.at(scope, lease)
        self.history = HistoryRepository(self.data, scope, thread)
        self.inbox = InputRepository(self.data, thread)
        self.executions = ExecutionRepository(self.data, thread)
