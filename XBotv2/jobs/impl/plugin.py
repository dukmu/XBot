"""Jobs component: the background job registry as an XCore service.

The plugin owns registry limits, lifecycle notifications, cancellation, and
output storage. Domain adapters (subagents and shell) implement ``JobRunner``.
"""

from __future__ import annotations
from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.commands.api.contracts import COMMANDS

import logging
from functools import partial
from xcore.api.context import Context
from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.agentloop.api.events import RuntimeEvent
from XBotv2.core.api.errors import OperationError
from XBotv2.agentloop.api.contracts import TOOLS, AgentLoopPort, InboxItem, RuntimeInput
from xcore.api.events import EventDispatch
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
from XBotv2.jobs.impl.shell import shell_job_tool
from XBotv2.jobs.api.protocol import job_completed_event, job_updated_event
from XBotv2.jobs.impl.registry import JobRegistry
from XBotv2.jobs.impl.history import JobHistory, JobRecord
from XBotv2.persistence.api.contracts import PERSISTENCE, ThreadScope
from XBotv2.persistence.api.orm import Models
from XBotv2.session.api.storage import COPY_SESSION, SESSION_LEASE, THREAD_REPOSITORY
from xcore.api.services import ServiceKey

_log = logging.getLogger("xbotv2.jobs")
JOB_REGISTRY = ServiceKey[JobRegistry]("jobs.registry")
_HISTORY = ServiceKey[Models]("jobs.storage")
from XBotv2.core.api.operations import EmptyRequest
from XBotv2.session.api.contracts import PREPARE_FORK, PrepareFork
from XBotv2.session.api.events import DEFER_IDLE_UNLOAD
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.server.api.contracts import contribute_router
from XBotv2.loader.api.facets import facet


async def mount_http(ctx: Context) -> None:
    await contribute_router(
        ctx,
        owner="xbot.jobs.http",
        router=build_jobs_router(sessions=ctx.sessions),
    )


@facet(
    inject=(AGENT_LOOP, JOB_REGISTRY, LOOP_STATE, _HISTORY, SESSION_LEASE,
            THREAD_REPOSITORY, "artifacts", "workspace_root", TOOLS),
    optional=(COMMANDS,),
    provide=(JOBS,),
    config=JobsConfig,
    supports_subagents=True,
)
def mount_thread(ctx: Context, config: JobsConfig) -> None:
    registry = ctx.require(JOB_REGISTRY)
    budgets = {
        "completed_limit": registry.completed_limit,
        "completed_bytes": registry.completed_bytes,
    }
    for field, value in config.model_dump(exclude_unset=True).items():
        if value != budgets[field]:
            raise ValueError(f"jobs.{field} is process-scoped and cannot be overridden per thread")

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

    if commands := ctx.get(COMMANDS, strict=False):
        for command in build_jobs_commands(registry, review):
            commands.register(command)

    async def select_shell_executor():
        return await ctx.serial(SELECT_SHELL_EXECUTOR, SelectShellExecutor())

    tools = ctx.require(TOOLS)
    tools.register(build_job_tool(registry, artifacts, review))
    tools.register(shell_job_tool(
        registry, str(ctx.workspace_root), artifacts, select_shell_executor
    ))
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
        try:
            await self._engine.submit_input(
                InboxItem(
                    id=f"job-completed-{view.id}",
                    target=InboxTarget.NEXT_STEP,
                    input=RuntimeInput(
                        source=view.id,
                        event=JOB_COMPLETED.name,
                        content=prompt_container(
                            "runtime_event",
                            [prompt_element(
                                "payload", event.model_dump_json(), attributes={"encoding": "json"},
                            )],
                            attributes={"source": "jobs", "event": "completed"},
                        ),
                    ),
                ),
                wake=True,
            )
        except OperationError as error:
            _log.warning("job completion input was not queued job_id=%s code=%s", view.id, error.code)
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


@facet(inject=(PERSISTENCE,), provide=(JOB_REGISTRY, _HISTORY), config=JobsConfig)
def mount_process(ctx, config):
    registry = JobRegistry(
        completed_limit=config.completed_limit,
        completed_bytes=config.completed_bytes,
    )
    ctx.provide(JOB_REGISTRY, registry)
    ctx.provide(_HISTORY, ctx.require(PERSISTENCE).bind("jobs", JobRecord))
    ctx.on(COPY_SESSION, lambda event: event.completed.add("jobs"))
    ctx.dispose(registry.shutdown)
    ctx.inject(["server", "sessions"], mount_http)
