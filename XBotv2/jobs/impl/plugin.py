"""Jobs component: the background job registry as an XCore service.

The plugin owns registry limits, lifecycle notifications, cancellation, and
output storage. Domain adapters (subagents and shell) implement ``JobRunner``.
"""

from __future__ import annotations
from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.commands.api.contracts import COMMANDS

import json
from functools import partial
from dataclasses import replace
from xcore.api.context import Context
from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.agentloop.api.events import RuntimeEvent
from XBotv2.core.api.errors import OperationError
from XBotv2.agentloop.api.contracts import TOOLS, AgentLoopPort, InboxItem, RuntimeInput
from XBotv2.core.api.tools import Tool, ToolOutcome, failed_text, succeeded_text
from xcore.api.events import EventDispatch
from XBotv2.agentloop.api.events import SessionLifecycle
from XBotv2.core.api.domain import InboxTarget
from XBotv2.core.api.prompts import prompt_container, prompt_element
from XBotv2.coretools.api.execution import SELECT_SHELL_EXECUTOR, SelectShellExecutor
from XBotv2.jobs.impl.commands import build_jobs_commands
from XBotv2.jobs.api.contracts import (
    JOBS,
    JOB_COMPLETED,
    JOB_UPDATED,
    JobsConfig,
    LIST_JOBS,
    STOP_ALL_JOBS,
    STOP_JOB,
    StopJob,
    StoppedJobs,
    JobCatalog,
    JobView,
)
from XBotv2.jobs.impl.protocol import build_jobs_router
from XBotv2.jobs.impl.tools import build_job_tool
from XBotv2.jobs.impl.shell import shell_job_tools
from XBotv2.jobs.api.protocol import job_completed_event, job_updated_event
from XBotv2.jobs.impl.registry import JobRegistry
from XBotv2.jobs.impl.history import JobHistory, SCHEMA
from XBotv2.persistence.api.contracts import Domain, PERSISTENCE, ThreadScope
from XBotv2.session.api.storage import COPY_SESSION, SESSION_LEASE, THREAD_REPOSITORY
from xcore.api.services import ServiceKey

JOB_REGISTRY = ServiceKey[JobRegistry]("jobs.registry")
_HISTORY = ServiceKey[Domain]("jobs.storage")
from XBotv2.core.api.operations import EmptyRequest
from XBotv2.session.api.contracts import PREPARE_FORK, PrepareFork
from XBotv2.session.api.events import DEFER_IDLE_UNLOAD
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.server.api.contracts import contribute_router


async def mount_http(ctx: Context) -> None:
    await contribute_router(
        ctx,
        owner="xbot.jobs.http",
        router=build_jobs_router(sessions=ctx.sessions),
    )


class JobsRuntimeComponent:
    """Bind job lifecycle and tools to one thread."""

    inject = {
        "required": [
            AGENT_LOOP,
            JOB_REGISTRY,
            LOOP_STATE,
            _HISTORY,
            SESSION_LEASE,
            THREAD_REPOSITORY,
            "artifacts",
            "workspace_root",
            TOOLS,
        ],
        "optional": [COMMANDS],
    }

    name = "xbot.jobs"
    Config = JobsConfig

    def apply(self, ctx: Context, config: JobsConfig) -> None:
        scope = ctx.require(LOOP_STATE).session.key
        history = JobHistory(
            ctx.require(_HISTORY).at(
                ThreadScope(scope.session_id, scope.thread_id), ctx.require(SESSION_LEASE)
            ),
            ctx.require(THREAD_REPOSITORY),
        )
        registry = ctx.require(JOB_REGISTRY).bind(
            scope, ctx, ctx.require(AGENT_LOOP).inbox, history=history
        )
        ctx.set(JOBS, registry)
        artifacts = ctx.require("artifacts")
        review = partial(history.review, live=registry, artifacts=artifacts)

        async def job_history(id: str = "", offset: int = 0) -> ToolOutcome:
            """Inspect saved background jobs in this shared thread.

            Omit id to list saved outcomes. With id, read its output from the
            specified byte offset. Use the next offset shown to continue.
            A job interrupted while running can have unknown side effects.
            Check its workspace evidence before retrying.
            """
            if not 0 <= offset < 2**63 or (offset and not id):
                return failed_text(
                    "invalid_arguments",
                    "Use a non-negative byte offset; offsets above zero require a job ID",
                )
            message, ok = await review(id, offset)
            return succeeded_text(message) if ok else failed_text("job_not_found", message)

        if commands := ctx.get(COMMANDS, strict=False):
            for command in build_jobs_commands(registry, review):
                commands.register(command)

        async def select_shell_executor():
            return await ctx.serial(SELECT_SHELL_EXECUTOR, SelectShellExecutor())

        tools = ctx.require(TOOLS)
        tools.register(build_job_tool(registry))
        for tool in shell_job_tools(
            registry, str(ctx.workspace_root), artifacts, select_shell_executor
        ):
            tools.register(tool)
        tools.register(
            replace(Tool.from_function(job_history), kind="read", disclosure_group="planning")
        )
        handlers = JobHandlers(registry, ctx.require(AGENT_LOOP), ctx)
        ctx.on(JOB_UPDATED, handlers.publish_update)
        ctx.on(JOB_COMPLETED, handlers.publish_completion)
        ctx.on(LIST_JOBS.name, handlers.list_jobs)
        ctx.on(STOP_JOB.name, handlers.stop_job)
        ctx.on(STOP_ALL_JOBS.name, handlers.stop_all)
        ctx.on(PREPARE_FORK, handlers.prepare_fork)
        ctx.on(DEFER_IDLE_UNLOAD, handlers.defer_idle_unload)
        ctx.pre_stop(registry.shutdown)


class JobHandlers:
    def __init__(
        self,
        registry: JobRegistry,
        engine: AgentLoopPort,
        events: EventDispatch,
    ) -> None:
        self._registry = registry
        self._engine = engine
        self._events = events

    async def publish_update(self, view: JobView) -> None:
        await self._events.emit(
            RUNTIME_EVENT,
            RuntimeEvent(event=job_updated_event(view)),
        )

    async def publish_completion(self, view: JobView) -> None:
        event = job_completed_event(view)
        payload = event.model_dump(mode="json")
        await self._engine.submit_input(
            InboxItem(
                target=InboxTarget.NEXT_STEP,
                input=RuntimeInput(
                    source=view.id,
                    event="job/completed",
                    content=prompt_container(
                        "runtime_event",
                        [
                            prompt_element(
                                "payload",
                                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                                attributes={"encoding": "json"},
                            )
                        ],
                        attributes={"source": "jobs", "event": "completed"},
                    ),
                ),
            ),
            wake=False,
        )
        await self._events.emit(
            RUNTIME_EVENT,
            RuntimeEvent(event=event),
        )

    def list_jobs(self, _request: EmptyRequest) -> JobCatalog:
        return JobCatalog(tuple(self._registry.views()))

    async def stop_job(self, request: StopJob) -> StoppedJobs:
        job = self._registry.get_or_none(request.job_id)
        if job is None:
            raise OperationError("job_not_found", f"Unknown job: {request.job_id}")
        await self._registry.cancel(request.job_id)
        return StoppedJobs((self._registry.view(job),))

    async def stop_all(self, _request: EmptyRequest) -> StoppedJobs:
        return StoppedJobs(tuple(await self._registry.stop_all()))

    def prepare_fork(self, _request: PrepareFork) -> None:
        if self._registry.is_busy():
            raise OperationError(
                "thread_busy",
                "Cannot fork while a background task is active.",
                retryable=True,
            )

    def defer_idle_unload(self, _key) -> str | None:
        return "background work is still active" if self._registry.is_busy() else None

    async def close(self, _event: SessionLifecycle) -> None:
        await self._registry.shutdown()


async def mount_thread(ctx, config):
    registry = ctx.require(JOB_REGISTRY)
    for field in config.model_fields_set:
        if getattr(config, field) != getattr(registry, "_" + field):
            raise ValueError(f"jobs.{field} is process-scoped and cannot be overridden per thread")
    await ctx.plugin(JobsRuntimeComponent(), config)


mount_thread.supports_subagents = True
mount_thread.inject = (JOB_REGISTRY,)
mount_thread.provide = (JOBS,)
mount_thread.Config = JobsConfig


def mount_process(ctx, config):
    registry = JobRegistry(
        completed_limit=config.completed_limit,
        completed_bytes=config.completed_bytes,
    )
    ctx.provide(JOB_REGISTRY, registry)
    ctx.provide(_HISTORY, ctx.require(PERSISTENCE).bind(SCHEMA))
    ctx.on(COPY_SESSION, lambda event: event.completed.add(SCHEMA.owner))
    ctx.dispose(registry.shutdown)
    ctx.inject(["server", "sessions"], mount_http)


mount_process.inject = (PERSISTENCE,)
mount_process.provide = (JOB_REGISTRY, _HISTORY)
mount_process.Config = JobsConfig
