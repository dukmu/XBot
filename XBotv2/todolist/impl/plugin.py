"""Thread-scoped task board, tools, and reminders."""

from __future__ import annotations
from XBotv2.agentloop.api.contracts import AGENT_LOOP

from XBotv2.agentloop.api.contracts import TOOLS, AgentLoopPort, InboxItem, RuntimeInput
from XBotv2.agentloop.api.state import LOOP_STATE
import asyncio
import json
from dataclasses import replace
from typing import Literal
from xml.sax.saxutils import escape
from xcore.api.context import Context
from xcore.api.services import ServiceKey
from XBotv2.commands.api.contracts import COMMANDS, Command, CommandResult, command_usage
from XBotv2.persistence.api.contracts import Domain, PERSISTENCE, ThreadScope
from XBotv2.persistence.api.copy import copy_records
from XBotv2.session.api.storage import COPY_SESSION, SESSION_LEASE, THREAD_REPOSITORY, CopySession
from XBotv2.todolist.impl.storage import FORK_RECORDS, SCHEMA, TaskStorage
from XBotv2.agentloop.api.events import Events, TurnStarted
from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.agentloop.api.events import RuntimeEvent
from XBotv2.core.api.tools import Tool, ToolOutcome, failed_text, succeeded_text
from XBotv2.core.api.domain import InboxTarget
from XBotv2.core.api.operations import EmptyRequest
from XBotv2.server.api.contracts import contribute_operations, contribute_router
from XBotv2.session.api.contracts import HISTORY_CHANGED, HistoryChanged
from XBotv2.todolist.api.models import (
    DependencyEdge,
    Task,
    TaskConfig,
    TaskList,
    TaskStatus,
    TaskValidationError,
)
from XBotv2.todolist.api.events import TaskChanged
from XBotv2.todolist.api.service import (
    GET_TODOS,
    GET_COMPLETED_TODOS,
    CompletedTasksRequest,
    CompletedTasksPage,
)
from XBotv2.todolist.impl.parsing import (
    parse_task_id,
    parse_task_ids,
    parse_task_status,
    parse_task_text,
)
from XBotv2.todolist.impl.http import board_operation, build_router

_TASK_DATA = ServiceKey[Domain]("todolist.data")
_COMPACT_OPERATION = "compact:"
#: Nudge injected as a persisted turn when the list has not moved for a while.
_STALE_NAG = (
    "If the task list still applies to the current work, update it to reflect "
    "actual progress. Do not create tasks solely to acknowledge this reminder."
)
_VERIFICATION_NUDGE = (
    "The task list is complete. Confirm the requested outcome against the "
    "available evidence; reopen any unfinished task."
)


async def mount_http(ctx: Context) -> None:
    await contribute_operations(ctx, board_operation(ctx.sessions))
    await contribute_router(
        ctx,
        owner="xbot.todolist.http",
        router=build_router(sessions=ctx.sessions),
    )


class TaskService:
    """Own the typed task list for one thread."""

    def __init__(
        self,
        storage: TaskStorage,
        *,
        agent_name: str,
        engine: AgentLoopPort,
        events: Context,
        config: TaskConfig,
    ) -> None:
        self._storage = storage
        self._agent_name = agent_name
        self._engine = engine
        self._events = events
        self._config = config
        self._mutation_lock = asyncio.Lock()

    async def snapshot(self) -> TaskList:
        return await self._storage.load()

    async def tasks_command(self, raw_args: str) -> CommandResult:
        if raw_args.strip():
            return command_usage("/tasks")
        current = await self.snapshot()
        return CommandResult(_format_task_list(current) if current.tasks else "No active tasks.")

    async def todo(
        self,
        action: Literal["add", "get", "update", "list", "remove", "depends", "stats"],
        id: str | None = None,
        subject: str | None = None,
        description: str | None = None,
        activeForm: str | None = None,
        owner: str | None = None,
        status: TaskStatus | None = None,
        prerequisite: str = "",
        dependent: str = "",
        add_blocks: list[str | int] | None = None,
        add_blocked_by: list[str | int] | None = None,
        remove_blocks: list[str | int] | None = None,
        remove_blocked_by: list[str | int] | None = None,
        completed: bool = False,
        after: int = 0,
        limit: int = 100,
    ) -> ToolOutcome:
        """Manage the current thread's task board for multi-step work.

        Add takes a subject and returns an id. Get reads a task and its
        dependencies by id. Update edits fields or adds/removes dependency IDs.
        Use depends with prerequisite and dependent to link two active tasks.
        List shows active work, or use completed=true and next_after to page
        through completed tasks. Remove deletes one task and its dependencies.
        Start and complete tasks only after prerequisites finish.
        """
        if action == "list":
            if not completed:
                return _json_outcome((await self.snapshot()).active_board().model_dump(by_alias=True))
            try:
                page = await self.completed_page(CompletedTasksRequest(after=after, limit=limit))
            except ValueError as error:
                return failed_text("invalid_task_page", str(error))
            return _json_outcome(page.model_dump(by_alias=True))

        if action == "stats":
            current = await self.snapshot()
            pending = sum(task.status == "pending" for task in current.tasks)
            return _json_outcome({
                "total": len(current.tasks) + current.completed_count,
                "pending": pending,
                "in_progress": len(current.tasks) - pending,
                "completed": current.completed_count,
                "edges": len(current.active_board().edges),
            })

        if action in {"get", "update", "remove"} and not id:
            return failed_text("task_id_required", f"todo {action} requires the task's top-level id field.")
        if action == "get":
            return await self._get(id)

        async with self._mutation_lock:
            if action == "add":
                return await self._create(subject or "", description, activeForm, id, owner)
            if action == "depends":
                return await self._link(prerequisite, dependent)
            if action == "remove":
                return await self._delete(id)
            if all(value is None for value in (
                status, subject, description, activeForm, owner, add_blocks,
                add_blocked_by, remove_blocks, remove_blocked_by,
            )):
                return await self._get(id)
            return await self._update(
                id, status=status, subject=subject, description=description,
                active_form=activeForm, owner=owner, add_blocks=add_blocks,
                add_blocked_by=add_blocked_by, remove_blocks=remove_blocks,
                remove_blocked_by=remove_blocked_by,
            )

    async def _link(self, prerequisite: str, dependent: str) -> ToolOutcome:
        current = await self.snapshot()
        for identity in (prerequisite, dependent):
            if current.find(identity) is None:
                return _unknown_task(identity)
        result = await self._update(dependent, add_blocked_by=[prerequisite])
        if result.kind != "succeeded":
            return result
        edges = current.active_board().edges
        edge = DependencyEdge(prerequisite=prerequisite, dependent=dependent)
        return _json_outcome({"edges": len(edges) + (edge not in edges)})

    def _text_fields(self, **fields: str | None) -> dict[str, str]:
        limits = {
            "subject": self._config.max_subject_chars,
            "description": self._config.max_description_chars,
            "active_form": self._config.max_active_form_chars,
            "owner": self._config.max_subject_chars,
        }
        return {
            name: parse_task_text(value, field=name, limit=limits[name], required=name == "subject")
            for name, value in fields.items() if value is not None
        }

    async def _create(
        self,
        subject: str,
        description: str | None,
        active_form: str | None,
        identity: str | None,
        owner: str | None,
    ) -> ToolOutcome:
        try:
            fields = self._text_fields(
                subject=subject, description=description, active_form=active_form, owner=owner,
            )
            task_id = parse_task_id(identity) if identity is not None else None
        except TaskValidationError as exc:
            return failed_text(exc.code, str(exc))

        task_id, version = await self._storage.creation_target(task_id)
        task = Task(id=task_id, **fields)
        try:
            await self._storage.change(
                expected_version=version,
                task=task,
                create=True,
                max_tasks=self._config.max_tasks,
            )
        except TaskValidationError as exc:
            return failed_text(exc.code, str(exc))
        await self._changed()
        return _json_outcome(task.model_dump(by_alias=True))

    async def _get(self, identity: str) -> ToolOutcome:
        try:
            identity = parse_task_id(identity)
        except TaskValidationError as error:
            return failed_text(error.code, str(error))
        found = await self._storage.get(identity)
        if found is None:
            return _unknown_task(identity)
        task, edges, _ = found
        return _json_outcome({
            **task.model_dump(by_alias=True),
            "edges": [edge.model_dump() for edge in edges],
        })

    async def _update(
        self,
        identity: str,
        status: TaskStatus | None = None,
        subject: str | None = None,
        description: str | None = None,
        active_form: str | None = None,
        owner: str | None = None,
        add_blocks: list[str | int] | None = None,
        add_blocked_by: list[str | int] | None = None,
        remove_blocks: list[str | int] | None = None,
        remove_blocked_by: list[str | int] | None = None,
    ) -> ToolOutcome:
        try:
            parsed_id = parse_task_id(identity)
        except TaskValidationError as exc:
            return failed_text(exc.code, str(exc))

        found = await self._storage.get(parsed_id)
        if found is None:
            return _unknown_task(parsed_id)
        task, existing_edges, version = found

        try:
            new_status = parse_task_status(status) if status is not None else None
            changes: dict[str, object] = self._text_fields(
                subject=subject, description=description, active_form=active_form, owner=owner,
            )
            blocks = parse_task_ids(add_blocks, field="add_blocks")
            blocked_by = parse_task_ids(
                add_blocked_by,
                field="add_blocked_by",
            )
            unblocks = parse_task_ids(remove_blocks, field="remove_blocks")
            unblocked_by = parse_task_ids(
                remove_blocked_by,
                field="remove_blocked_by",
            )
        except TaskValidationError as exc:
            return failed_text(exc.code, str(exc))

        if new_status is not None:
            changes["status"] = new_status
        if (
            new_status == "in_progress" and self._agent_name
            and not (changes.get("owner") or task.owner)
        ):
            changes["owner"] = self._agent_name

        if not (changes or blocks or blocked_by or unblocks or unblocked_by):
            return failed_text(
                "invalid_task_update",
                "Provide at least one field to update",
            )

        additions = (
            *(DependencyEdge(prerequisite=task.id, dependent=value) for value in blocks),
            *(DependencyEdge(prerequisite=value, dependent=task.id) for value in blocked_by),
        )
        removals = (
            *(DependencyEdge(prerequisite=task.id, dependent=value) for value in unblocks),
            *(DependencyEdge(prerequisite=value, dependent=task.id) for value in unblocked_by),
        )
        if set(additions).intersection(removals):
            return failed_text(
                "invalid_task_update",
                "Cannot add and remove the same dependency",
            )
        for value in (*blocks, *blocked_by, *unblocks, *unblocked_by):
            if await self._storage.get(value) is None:
                return _unknown_task(value)
        updated_task = task.model_copy(update=changes)
        if (
            updated_task == task
            and all(edge in existing_edges for edge in additions)
            and all(edge not in existing_edges for edge in removals)
        ):
            return _json_outcome(task.model_dump(by_alias=True))
        try:
            await self._storage.change(
                expected_version=version,
                task=updated_task,
                additions=additions,
                removals=removals,
                max_tasks=self._config.max_tasks,
            )
        except TaskValidationError as exc:
            return failed_text(exc.code, str(exc))
        updated = await self._changed()
        result = updated_task.model_dump(by_alias=True)
        if (
            self._config.verification_nudge
            and task.status != "completed" and updated_task.status == "completed"
            and not updated.tasks
        ):
            result["notice"] = _VERIFICATION_NUDGE
        return _json_outcome(result)

    async def _delete(self, task_id: str) -> ToolOutcome:
        try:
            parsed_id = parse_task_id(task_id)
        except TaskValidationError as exc:
            return failed_text(exc.code, str(exc))
        version = await self._storage.version()
        try:
            await self._storage.change(
                expected_version=version, delete=parsed_id, max_tasks=self._config.max_tasks
            )
        except TaskValidationError as exc:
            return failed_text(exc.code, str(exc))
        await self._changed()
        return _json_outcome({"removed": parsed_id})

    async def completed_page(self, request: CompletedTasksRequest) -> CompletedTasksPage:
        tasks, cursor = await self._storage.completed_page(request.after, request.limit)
        return CompletedTasksPage(tasks=tasks, next_after=cursor)

    async def get_snapshot(self, _request: EmptyRequest) -> TaskList:
        return await self.snapshot()

    async def on_turn_start(self, _event: TurnStarted) -> None:
        if await self._storage.tick_reminder(self._config.reminder_after_turns):
            await self._inject(_render_stale_reminder(), event="reminder")

    async def on_compaction(self, event: HistoryChanged) -> None:
        """Re-state the unfinished tasks once, after history is summarized.

        The summary replaces the tool calls that carried the list, so this is
        the one place the outstanding work is repeated. It is injected after
        the compacted history is committed and nothing else re-states it.
        """
        if not event.operation.startswith(_COMPACT_OPERATION):
            return
        current = await self.snapshot()
        unfinished = [task for task in current.tasks if task.status != "completed"]
        if not unfinished:
            return
        await self._inject(
            _render_compaction_reminder(current, unfinished),
            event="compaction",
        )

    async def _inject(self, content: str, *, event: str) -> None:
        """Deliver one persisted, attributed reminder without waking a turn."""
        await self._engine.submit_input(
            InboxItem(
                target=InboxTarget.NEXT_STEP,
                input=RuntimeInput(
                    source="todo",
                    event=event,
                    content=content,
                ),
            ),
            wake=False,
        )

    async def _changed(self) -> TaskList:
        tasks = await self.snapshot()
        await self._events.emit(
            RUNTIME_EVENT,
            RuntimeEvent(event=TaskChanged(snapshot=tasks)),
        )
        return tasks


def _blocking_tasks(tasks: TaskList, task: Task) -> list[str]:
    """Prerequisite ids that are not completed."""
    return [
        value
        for value in tasks.prerequisites(task.id)
        if value not in tasks.completed_prerequisites
        and ((blocker := tasks.find(value)) is None or blocker.status != "completed")
    ]


def _unknown_task(task_id: str) -> ToolOutcome:
    return failed_text("task_not_found", f"Unknown task: #{task_id}")


def _json_outcome(value: dict) -> ToolOutcome:
    return succeeded_text(json.dumps(value, ensure_ascii=False))


def _format_task_list(tasks: TaskList) -> str:
    completed = tasks.completed_count
    lines = [f"Tasks ({completed}/{completed + len(tasks.tasks)} completed):"]
    lines.extend(_format_task_line(task, tasks) for task in tasks.tasks)
    return "\n".join(lines)


def _format_task_line(task: Task, tasks: TaskList, *, xml: bool = False) -> str:
    """Render one list row; ``xml`` escapes the model-authored fields."""

    def text(value: str) -> str:
        return escape(value) if xml else value

    marker = {
        "pending": " ",
        "in_progress": ">",
        "completed": "x",
    }[task.status]
    line = f"- #{task.id} [{marker}] {text(task.subject)}"
    if task.status == "in_progress":
        line += f" ({text(task.display_label())})"
    if task.owner:
        line += f" \u00b7 owner: {text(task.owner)}"
    blocking = _blocking_tasks(tasks, task)
    if blocking:
        line += " \u00b7 blocked by " + ", ".join(f"#{value}" for value in blocking)
    dependents = tasks.dependents(task.id)
    if dependents:
        line += " \u00b7 blocks " + ", ".join(f"#{value}" for value in dependents)
    return line


def _task_tool(function, config: TaskConfig) -> Tool:
    """Register one task tool with the configured bounds advertised.

    The model must be able to see the limits it is validated against, so the
    derived schema carries ``maxLength`` per text field instead of the bounds
    living only in the validator.
    """
    tool = replace(Tool.from_function(function), kind="think", disclosure_group="planning")
    properties = tool.parameters.get("properties", {})
    bounds = {
        "subject": config.max_subject_chars,
        "description": config.max_description_chars,
        "activeForm": config.max_active_form_chars,
        "owner": config.max_subject_chars,
    }
    for name, limit in bounds.items():
        _bound_text(properties.get(name), limit)
    return tool


def _bound_text(schema: object, limit: int) -> None:
    """Add ``maxLength`` to a string schema, including an ``anyOf`` branch."""
    if not isinstance(schema, dict):
        return
    if schema.get("type") == "string":
        schema["maxLength"] = limit
        return
    for branch in schema.get("anyOf", []):
        if isinstance(branch, dict) and branch.get("type") == "string":
            branch["maxLength"] = limit


def _render_stale_reminder() -> str:
    return (
        '<system_reminder source="todo" event="reminder">\n' + _STALE_NAG + "\n</system_reminder>"
    )


def _render_compaction_reminder(tasks: TaskList, unfinished: list[Task]) -> str:
    lines = ["Unfinished tasks (use todo to update):"]
    lines.extend(_format_task_line(task, tasks, xml=True) for task in unfinished)
    return (
        '<system_reminder source="todo" event="compaction">\n'
        + "\n".join(lines)
        + "\n</system_reminder>"
    )


class TodolistRuntimeComponent:
    inject = {
        "required": [TOOLS, AGENT_LOOP, LOOP_STATE, THREAD_REPOSITORY, SESSION_LEASE, _TASK_DATA],
        "optional": [COMMANDS],
    }
    name = "todolist"
    Config = TaskConfig

    def apply(self, ctx: Context, config: TaskConfig | None = None) -> None:
        engine: AgentLoopPort = ctx.require(AGENT_LOOP)
        resolved = config or TaskConfig()
        state = ctx.require(LOOP_STATE)
        storage = TaskStorage(
            ctx.require(_TASK_DATA).at(
                ThreadScope(state.session.session_id, state.session.thread_id),
                ctx.require(SESSION_LEASE),
            ),
            ctx.require(THREAD_REPOSITORY),
        )
        service = TaskService(
            storage,
            agent_name=state.metadata.value.runtime_selection.agent_name,
            engine=engine,
            events=ctx,
            config=resolved,
        )
        ctx.set("todolist", service)
        ctx.on(GET_TODOS.name, service.get_snapshot)
        ctx.on(GET_COMPLETED_TODOS.name, service.completed_page)
        ctx.on(Events.TURN_START, service.on_turn_start)
        ctx.on(HISTORY_CHANGED, service.on_compaction)
        if commands := ctx.get(COMMANDS, strict=False):
            commands.register(
                Command(
                    name="tasks",
                    description="Show active tasks and blockers",
                    handler=service.tasks_command,
                    usage="/tasks",
                    exclusive=False,
                )
            )
        ctx.require(TOOLS).register(_task_tool(service.todo, resolved))


async def mount_thread(ctx, config):
    await ctx.plugin(TodolistRuntimeComponent(), config)


mount_thread.supports_subagents = True
mount_thread.inject = ()
mount_thread.provide = ("todolist",)
mount_thread.Config = TaskConfig


def mount_process(ctx, config):
    domain = ctx.require(PERSISTENCE).bind(SCHEMA)
    ctx.provide(_TASK_DATA, domain)

    async def copy_session(event: CopySession) -> None:
        if SCHEMA.owner not in event.owners:
            return
        for thread in event.thread_ids:
            source = domain.at(ThreadScope(event.source_session_id, thread))
            target = domain.at(ThreadScope(event.target_session_id, thread), event.target_lease)
            await copy_records(source, target, FORK_RECORDS)
        event.completed.add(SCHEMA.owner)

    ctx.on(COPY_SESSION, copy_session)
    ctx.inject(["server", "sessions"], mount_http)


mount_process.inject = (PERSISTENCE,)
mount_process.provide = (_TASK_DATA,)
