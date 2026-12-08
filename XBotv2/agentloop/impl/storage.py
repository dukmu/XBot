"""The AgentLoop schema and its thread-scoped repositories."""

from __future__ import annotations

from peewee import CompositeKey, IntegerField, Select, TextField, fn
from xcore.api.services import ServiceKey

from XBotv2.agentloop.api.contracts import InboxItem
from XBotv2.agentloop.api.rollout import (
    ExecutionFinished, ExecutionInputsAdded, ExecutionInterrupted, ExecutionStarted,
    ForkProjected, InboxUpdated, ModelRequestFailed, TurnEndedRecorded,
)
from XBotv2.agentloop.api.storage import ExecutionRecord, InputProgress
from XBotv2.agentloop.api.turns import LoopTurnEnded
from XBotv2.agentloop.impl.history_store import HISTORY_MODELS, HistoryHead, HistoryRepository, project_history
from XBotv2.agentloop.impl.input_store import InputRepository, InputRow, project_input, read_item
from XBotv2.agentloop.impl.journal import CheckpointRecord, ThreadJournal
from XBotv2.agentloop.impl.request_trace import LiteralRow
from XBotv2.core.api.domain import InboxTarget
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import PageRequest, ThreadScope, WriteLease
from XBotv2.persistence.api.log import OrderedLog
from XBotv2.persistence.api.orm import Models, Read, Record, Repository, Write, scoped_reference
from XBotv2.session.api.storage import ThreadRepository


class ExecutionRow(Record):
    turn_id = TextField()
    ordinal = IntegerField()
    status = TextField()
    final_message_id = TextField(null=True)

    class Meta:
        table_name = "data:agentloop:executions"
        primary_key = CompositeKey("scope", "ordinal")
        indexes = ((("scope", "turn_id"), True), (("scope", "status", "ordinal"), False))
        without_rowid = True


class ExecutionInputRow(Record):
    input_id = TextField()
    execution = IntegerField()
    input_position = IntegerField()

    class Meta:
        table_name = "data:agentloop:execution_inputs"
        primary_key = CompositeKey("scope", "input_id", "execution")
        indexes = ((("scope", "execution", "input_position"), True),)
        constraints = (scoped_reference(("execution",), ExecutionRow, cascade=True),)
        without_rowid = True


OWNER = "agentloop"
MODELS = (InputRow, *HISTORY_MODELS, ExecutionRow, ExecutionInputRow, LiteralRow, CheckpointRecord)


def bind_agentloop(store) -> Models:
    return store.bind(OWNER, *MODELS, catalog=(HistoryHead,))


def _execution(tx: Read):
    rows = tx.relation(ExecutionRow)
    return rows, rows.select_from(rows.c.turn_id, rows.c.ordinal, rows.c.status, rows.c.final_message_id)


def _by_turn(tx: Read, turn_id: str):
    executions, query = _execution(tx)
    return tx.one(query.where(executions.c.turn_id == turn_id))


def _by_input(tx: Read, input_id: str):
    links = tx.relation(ExecutionInputRow)
    query = links.select_from(links.c.execution).where(links.c.input_id == input_id)
    row = tx.one(query.order_by(links.c.execution.desc()).limit(1))
    return tx.get(ExecutionRow, (row["execution"],)) if row is not None else None


def _related_inputs(tx: Read, ordinal: int):
    links = tx.relation(ExecutionInputRow)
    return links, links.select_from(links.c.input_id, links.c.input_position).where(links.c.execution == ordinal)


def _running(tx: Read, limit: int):
    executions, query = _execution(tx)
    return tx.page(query.where(executions.c.status == "running"), PageRequest(limit, 32 * 1024), order=("ordinal",))


def _recoverable(tx: Read):
    executions = tx.relation(ExecutionRow)
    links = tx.relation(ExecutionInputRow)
    inputs = tx.relation(InputRow)
    newer = tx.relation(ExecutionInputRow, instance="newer")
    newer_link = Select((newer,), (newer.c.execution,)).where(
        newer.c.input_id == links.c.input_id, newer.c.execution > links.c.execution,
    )
    return (
        executions.select_from(executions.c.ordinal, links.c.input_id)
        .join(links, on=(links.c.execution == executions.c.ordinal))
        .join(inputs, on=(inputs.c.id == links.c.input_id))
        .where(
            executions.c.status == "interrupted",
            inputs.c.status == "consumed",
            inputs.c.source.is_null(),
            ~fn.EXISTS(newer_link),
        )
    )


def _record(tx, row) -> ExecutionRecord | None:
    if row is None:
        return None
    _, query = _related_inputs(tx, row["ordinal"])
    inputs = tx.scan(query, PageRequest(256, 32 * 1024), order=("input_position",))
    return ExecutionRecord(
        turn_id=row["turn_id"],
        input_ids=tuple(item["input_id"] for item in inputs),
        status=row["status"],
        final_message_id=row["final_message_id"],
    )


class ExecutionRepository:
    def __init__(self, data: Repository, journal: ThreadJournal) -> None:
        self._data = data
        self._journal = journal

    async def by_turn(self, turn_id: str) -> ExecutionRecord | None:
        return await run_file_io(self._data.read, lambda tx: _record(tx, _by_turn(tx, turn_id)))

    async def by_input(self, input_id: str) -> ExecutionRecord | None:
        return await run_file_io(self._data.read, lambda tx: _record(tx, _by_input(tx, input_id)))

    async def latest(self) -> ExecutionRecord | None:
        def read(tx):
            executions, query = _execution(tx)
            return _record(tx, tx.one(query.order_by(executions.c.ordinal.desc()).limit(1)))

        return await run_file_io(self._data.read, read)

    async def interrupt_abandoned(self) -> None:
        """Only called by the new thread owner before an execution can start."""

        while True:
            page = await run_file_io(
                self._data.read, lambda tx: _running(tx, 32),
            )
            if not page.rows:
                return
            await self._journal.commit(ExecutionInterrupted(
                turn_ids=tuple(row["turn_id"] for row in page.rows),
            ))
            if page.next is None:
                return

    async def recovery_previews(self) -> tuple[tuple[str, str], ...]:
        def read(tx):
            query = _recoverable(tx)
            previews = []
            rows = tx.scan(query, PageRequest(30, 32 * 1024), order=("ordinal", "input_id"), descending=True)
            with self._journal.reader(tx) as read_event:
                for row in rows:
                    identity = row["input_id"]
                    item = read_item(tx.get(InputRow, (identity,)), read_event)
                    if item.input.content:
                        previews.append((identity, item.input.content[:160]))
                        if len(previews) == 30:
                            break
            return tuple(previews)

        return await run_file_io(self._data.read, read)

    async def start(self, turn_id: str, input_ids: tuple[str, ...]) -> None:
        await self._journal.commit(ExecutionStarted(turn_id=turn_id, input_ids=input_ids))

    async def add_inputs(self, turn_id: str, input_ids: tuple[str, ...]) -> None:
        await self._journal.commit(ExecutionInputsAdded(turn_id=turn_id, input_ids=input_ids))

    async def finish(self, record: ExecutionRecord, *, end: LoopTurnEnded | None = None) -> None:
        updated = ExecutionFinished(
            turn_id=record.turn_id, status=record.status, final_message_id=record.final_message_id,
        )
        if end is None:
            await self._journal.commit(updated)
        else:
            await self._journal.commit_batch((updated, TurnEndedRecorded(event=end)))


def _running_execution(tx: Write, turn_id: str) -> dict:
    row = _by_turn(tx, turn_id)
    if row is None:
        raise OperationError("execution_missing", "Execution has no durable start.")
    if row["status"] != "running":
        raise OperationError("execution_conflict", "Execution already has a terminal record.")
    return row


def _append_execution_inputs(tx: Write, ordinal: int, input_ids: tuple[str, ...]) -> bool:
    links = tx.relation(ExecutionInputRow)
    maximum = (fn.COALESCE(fn.MAX(links.c.input_position), 0) + 1).alias("position")
    position = tx.one(links.select_from(maximum).where(links.c.execution == ordinal))["position"]
    initial = position
    for identity in input_ids:
        if tx.get(ExecutionInputRow, (identity, ordinal)) is not None:
            continue
        tx.insert(ExecutionInputRow, {"input_id": identity, "execution": ordinal, "input_position": position})
        position += 1
    return position != initial


def _prepare_fork(tx: Write) -> None:
    tx.delete_matching(InputRow, {"status": "pending"})
    tx.delete_matching(ExecutionRow, {"status": "running"})


class ConversationStore:
    def __init__(
        self,
        domain: Models,
        scope: ThreadScope,
        thread: ThreadRepository,
        log: OrderedLog,
        lease: WriteLease | None = None,
    ) -> None:
        self.data = domain.at(scope, lease)

        def project(tx, event, position, read_event):
            match event:
                case InboxUpdated(change=change):
                    return project_input(tx, change, position)
                case ExecutionStarted(turn_id=turn_id, input_ids=input_ids):
                    executions = tx.relation(ExecutionRow)
                    maximum = (fn.COALESCE(fn.MAX(executions.c.ordinal), 0) + 1).alias("ordinal")
                    ordinal = tx.one(executions.select_from(maximum))["ordinal"]
                    tx.insert(ExecutionRow, {
                        "turn_id": turn_id, "ordinal": ordinal, "status": "running", "final_message_id": None,
                    })
                    if input_ids:
                        _append_execution_inputs(tx, ordinal, input_ids)
                case ExecutionInputsAdded(turn_id=turn_id, input_ids=input_ids):
                    now = _running_execution(tx, turn_id)
                    return _append_execution_inputs(tx, now["ordinal"], input_ids)
                case ExecutionFinished(turn_id=turn_id, status=status, final_message_id=final_message_id):
                    row = _running_execution(tx, turn_id)
                    tx.update(ExecutionRow, (row["ordinal"],), {"status": status, "final_message_id": final_message_id})
                case ExecutionInterrupted(turn_ids=turn_ids):
                    for identity in turn_ids:
                        row = _by_turn(tx, identity)
                        if row is not None and row["status"] == "running":
                            tx.update(ExecutionRow, (row["ordinal"],), {"status": "interrupted"})
                case ForkProjected():
                    _prepare_fork(tx)
                case ModelRequestFailed():
                    pass
                case _:
                    return project_history(tx, event, position, read_event)

        self.journal = ThreadJournal(self.data, thread, log, project)
        self.history = HistoryRepository(self.data, scope, self.journal, ExecutionInputRow)
        self.inbox = InputRepository(self.data, self.journal)
        self.executions = ExecutionRepository(self.data, self.journal)

    async def input_progress(self, identity: str) -> InputProgress | None:
        def read(tx):
            item = tx.get(InputRow, (identity,))
            if item is None:
                return None
            execution = _by_input(tx, identity)
            if execution is None:
                return InputProgress(item["status"], InboxTarget(item["target"]), None, None, None)
            status = execution["status"]
            first = None
            if status != "running":
                links, query = _related_inputs(tx, execution["ordinal"])
                first = tx.one(query.order_by(links.c.input_position).limit(1))
            return InputProgress(
                item["status"], InboxTarget(item["target"]), status,
                first["input_id"] if first is not None else None, execution["final_message_id"],
            )

        return await run_file_io(self.data.read, read)

    async def recovery_input(self, identity: str) -> tuple[InboxItem, str] | None:
        def read(tx):
            row = tx.get(InputRow, (identity,))
            if row is None or row["status"] != "consumed":
                return None
            execution = _by_input(tx, identity)
            if execution is None or execution["status"] != "interrupted":
                return None
            with self.journal.reader(tx) as read_event:
                return read_item(row, read_event), row["digest"]

        return await run_file_io(self.data.read, read)


THREAD_STORE = ServiceKey[ConversationStore]("agentloop.thread_store")
