"""Model and HTTP adapters for child-thread lifecycle operations."""

from collections.abc import Callable
import json
import math
from typing import Literal
from uuid import uuid4

from fastapi.responses import JSONResponse

from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.agentloop.api.wait import wait_for_targets
from XBotv2.core.api.domain import InboxTarget, InputDelivery
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.tools import failed_text, succeeded_text
from XBotv2.core.api.domain import OperationThreadScope
from XBotv2.server.api.contracts import contribute_operations, operation
from XBotv2.session.api.contracts import (
    SESSIONS,
    THREAD_INFO,
    SessionExists,
    SessionNotFound,
    ThreadNotActive,
)
from XBotv2.subagents.api.contracts import (
    SUBAGENT_CONTROL,
    ChildError,
    ChildInteraction,
    ChildList,
    ChildRead,
    ChildSpawn,
    ChildState,
    ChildWait,
)
from XBotv2.subagents.impl.service import _message_item


def thread_state(summary, status=None):
    state = "idle"
    if summary.status == "inactive":
        state = "closed"
    elif status in {"accepted", "started"} or summary.turn_status == "running":
        state = "running"
    elif status == "failed":
        state = "error"
    return ChildState(
        thread_id=summary.thread_id,
        agent=summary.agent,
        state=state,
        session_id=summary.session_id,
        parent_thread_id=summary.parent_thread_id,
        provider=summary.provider,
        model=summary.model,
        reasoning_effort=summary.model_mode,
        task_status=status or "",
    )


def running(loop):
    return loop.busy or loop.wakeup_pending


async def describe(sessions, summary):
    if summary.status == "active":
        try:
            scope = await sessions.locate(summary.session_id, summary.thread_id)
        except ThreadNotActive:
            summary = summary.model_copy(update={"status": "inactive"})
        else:
            return thread_state(summary, "started" if running(scope.require(AGENT_LOOP)) else None)
    return thread_state(summary)


async def child_page(sessions, session_id, parent_thread_id, *, limit=100, cursor=None):
    page = await sessions.list_threads(
        session_id, cursor=cursor, limit=limit,
        parent_thread_id=parent_thread_id, kind="subagent",
    )
    children = [await describe(sessions, child) for child in page.items]
    return children, page.previous_cursor, page.next_cursor


async def child_list(sessions, request: ChildList) -> list[ChildState]:
    async def read_session(session_id):
        cursor = None
        while True:
            children, _, cursor = await child_page(
                sessions, session_id, request.parent_thread_id, cursor=cursor,
            )
            for child in children:
                yield child
            if not cursor:
                break

    if request.session_id is not None:
        return [child async for child in read_session(request.session_id)]
    cursor = None
    result = []
    while True:
        page = await sessions.list_sessions(cursor=cursor)
        for session in page.items:
            result.extend([child async for child in read_session(session.session_id)])
        cursor = page.next_cursor
        if not cursor:
            return result


class ChildControl:
    def __init__(self, launcher, agent: Callable[[], str], timeout: float):
        self._launcher = launcher
        self._agent = agent
        self._timeout = timeout
        self.scope = OperationThreadScope(
            session_id=launcher.session.session_id, thread_id=launcher.parent_thread_id
        )

    async def spawn(self, request: ChildSpawn):
        timeout = self._timeout if request.timeout_seconds is None else request.timeout_seconds
        if not math.isfinite(timeout) or timeout < 0:
            return ChildError(
                code="invalid_timeout", message="Timeout must be finite and nonnegative"
            )
        if not request.prompt.strip():
            return ChildError(code="invalid_spawn", message="Provide a prompt and parent scope")
        identity = request.thread_id
        try:
            definition = self._launcher.definition(
                request.agent or self._launcher.default_child(self._agent())
            )
            agent = definition.name
            selection = self._launcher.model_selection(
                definition, request.provider, request.model, request.reasoning_effort,
            )
            if identity:
                try:
                    await self._launcher.sessions.thread_summary(self.scope.session_id, identity)
                except SessionNotFound:
                    pass
                else:
                    return ChildError(
                        code="thread_exists",
                        message="Use interact to continue an existing thread",
                        thread_id=identity,
                    )
            else:
                identity = await self._launcher.coordinator.allocate(agent)
            await self._launcher.start(
                identity,
                agent,
                request.prompt,
                create=True,
                timeout_seconds=timeout,
                selection_override=selection,
            )
            if not request.background:
                await self._wait([identity], "any", None)
            return await describe(self._launcher.sessions, await self._launcher.resolve(identity))
        except (ValueError, RuntimeError, SessionNotFound) as error:
            return _failure(error, identity, "subagent_start_failed")

    async def interact(self, request: ChildInteraction):
        timeout = request.timeout_seconds
        if not math.isfinite(timeout) or timeout < 0:
            return ChildError(
                code="invalid_timeout", message="Timeout must be finite and nonnegative"
            )
        identity = request.thread_id
        try:
            if request.action == "wait":
                if identity:
                    return ChildError(
                        code="invalid_wait", message="Use thread_ids for wait targets"
                    )
                return await self._wait(request.thread_ids, request.mode, timeout or None)
            if identity == self.scope.thread_id:
                return ChildError(
                    code="self_interaction", message="Choose another thread", thread_id=identity
                )
            if request.action == "send":
                summary = await self._launcher.sessions.thread_summary(self.scope.session_id, identity)
                return await self._send(request, summary)
            summary = await self._launcher.resolve(identity)
            if request.action == "read":
                return await self._read(request)
            if request.action == "resume":
                await self._launcher.ensure_open(identity, summary.agent)
            elif request.action == "close":
                if summary.status == "active":
                    await self._launcher.close_thread(identity)
            elif summary.status == "active":
                turn = await self._launcher.current_turn(identity, summary)
                if not turn.done.is_set():
                    await self._launcher.interrupt(identity, turn)
            return await describe(self._launcher.sessions, await self._launcher.resolve(identity))
        except (ValueError, RuntimeError, SessionNotFound) as error:
            return _failure(error, identity, "interaction_failed")

    async def _wait(self, identities, mode, timeout):
        sessions = self._launcher.sessions
        if not identities:
            identities = [
                scope.require(THREAD_INFO).thread_id
                for scope in await sessions.scopes(self.scope.session_id)
                if scope.require(THREAD_INFO).parent_thread_id == self.scope.thread_id
                and running(scope.require(AGENT_LOOP))
            ]
        turns = {}
        for identity in dict.fromkeys(identities):
            summary = await self._launcher.resolve(identity)
            turns[identity] = await self._launcher.current_turn(identity, summary)
        reason = await wait_for_targets(
            {identity: (turn.done.is_set, turn.done) for identity, turn in turns.items()},
            mode=mode,
            timeout=timeout,
            inbox=self._launcher.inbox,
        )
        states = [
            thread_state(await self._launcher.resolve(identity), turn.status)
            for identity, turn in turns.items()
        ]
        return ChildWait(reason=reason, threads=tuple(states))

    async def _read(self, request: ChildInteraction) -> ChildRead | ChildError:
        page, status = await self._launcher.read(
            request.thread_id, offset=request.cursor or 0, limit=request.max_chars,
        )
        if page is None:
            if status in {"failed", "cancelled"}:
                return ChildError(
                    code="subagent_failed", message=status, thread_id=request.thread_id,
                )
            return ChildRead(status=status)
        return ChildRead(status=status, content=page.content, next_cursor=page.next_offset)

    async def _send(self, request, summary):
        identity = summary.thread_id
        owned = self._launcher.owns(summary)
        if not request.message.strip():
            return ChildError(
                code="invalid_message", message="Provide a message", thread_id=identity
            )
        if not request.wake and not owned:
            return ChildError(
                code="not_subagent", message="Only a direct child can hold a passive message",
                thread_id=identity,
            )
        if summary.status != "active":
            if not (owned and request.reopen):
                return ChildError(
                    code="scope_closed", message="Target thread is closed", thread_id=identity,
                )
            await self._launcher.ensure_open(identity, summary.agent)
        scope = await self._launcher.sessions.locate(self.scope.session_id, identity)
        loop = scope.require(AGENT_LOOP)
        if owned and request.wake and not running(loop):
            turn = await self._launcher.start(
                identity,
                summary.agent,
                request.message,
                reopen=False,
                timeout_seconds=self._timeout,
            )
            return thread_state(await self._launcher.resolve(identity), turn.status)
        delivery = (
            InboxTarget.NEXT_STEP
            if not request.wake
            else InboxTarget.for_delivery(request.delivery, busy=loop.busy)
        )
        item = _message_item(
            input_id=f"input-{uuid4().hex}",
            sender=self.scope.thread_id,
            content=request.message,
            event="task" if owned and delivery == InboxTarget.NEXT_TURN else "message",
            target=delivery,
            parent=owned,
        )
        await self._launcher.submit(identity, item, wake=request.wake)
        return thread_state(
            await self._launcher.sessions.thread_summary(self.scope.session_id, identity),
            "accepted" if request.wake else None,
        )

    async def subagent(
        self,
        action: Literal["spawn", "list", "agents", "inspect"],
        prompt: str = "",
        agent: str = "",
        thread_id: str = "",
        timeout_seconds: float | None = None,
        provider: str = "",
        model: str = "",
        reasoning_effort: str = "",
        limit: int = 100,
        cursor: str | None = None,
    ):
        """Create a child thread or inspect direct children and available agent definitions.

        Spawn takes a prompt and starts a fresh context in the session workspace.
        Omit the model fields to use the role policy and inherit the parent model.
        Explicit provider and model must be supplied together. Reasoning effort
        can also override the default for the selected route on its own.
        Spawn's timeout_seconds limits the child task. Omit it for the configured
        default or pass 0 to run without a child-task deadline.
        List pages direct children; pass next_cursor as cursor. Agents lists visible roles. Inspect with a
        thread_id shows the child's binding; with an agent name it shows the role
        policy and selectable routes. Inspect with neither lists selectable routes.
        """
        if action == "agents":
            return _tool_json(
                [
                    {"name": item.name, "description": item.description, "mode": item.mode}
                    for item in self._launcher.visible_roles()
                ]
            )
        if action == "list":
            try:
                children, previous, following = await child_page(
                    self._launcher.sessions, self.scope.session_id, self.scope.thread_id,
                    limit=limit, cursor=cursor,
                )
            except ValueError as error:
                return failed_text("invalid_page", str(error))
            return _tool_json({
                "items": [child.model_dump() for child in children],
                "previous_cursor": previous, "next_cursor": following,
            })
        if action == "inspect":
            try:
                if thread_id:
                    summary = await self._launcher.resolve(thread_id)
                    return _tool_json((await describe(self._launcher.sessions, summary)).model_dump())
                result = {"allowed_model_routes": [
                    route.model_dump() for route in self._launcher.allowed_model_routes()
                ], "default_task_timeout_seconds": self._timeout}
                if agent:
                    definition = self._launcher.definition(agent)
                    result["agent"] = definition.model_dump(
                        include={"name", "description", "mode", "model_policy", "tool_policy", "limits"},
                    )
                return _tool_json(result)
            except (ValueError, RuntimeError, SessionNotFound) as error:
                return _tool_reply(_failure(error, thread_id, "subagent_inspect_failed"))
        return _tool_reply(
            await self.spawn(
                ChildSpawn(
                    prompt=prompt,
                    agent=agent,
                    thread_id=thread_id,
                    session_id=self.scope.session_id,
                    parent_thread_id=self.scope.thread_id,
                    timeout_seconds=timeout_seconds,
                    provider=provider,
                    model=model,
                    reasoning_effort=reasoning_effort,
                )
            )
        )

    async def interact_tool(
        self,
        action: Literal["send", "wait", "read", "interrupt", "close", "resume"] = "wait",
        thread_id: str = "",
        message: str = "",
        delivery: InputDelivery = "steer",
        wake: bool = True,
        reopen: bool = False,
        timeout_seconds: float = 0,
        thread_ids: list[str] | None = None,
        mode: Literal["any", "all"] = "any",
        cursor: int | None = None,
        max_chars: int = 8000,
    ):
        """Send work, wait for children, or control a direct child thread.

        Send takes thread_id and message. Choose steer to redirect active model
        generation, next-step to finish the current step first, or queue to
        start a later turn. Set wake=false to leave a message without starting
        work, or reopen=true to reopen a closed direct child. Wait takes thread_ids
        and mode any or all. Omit thread_ids to wait for running children. A
        wait timeout returns without interrupting children. Zero waits without
        a deadline. Read pages the latest task reply by next_cursor.
        Interrupt stops the current task. Close releases the child slot.
        Resume reuses the saved thread and its context.
        """
        return _tool_reply(
            await self.interact(
                ChildInteraction(
                    sender=self.scope,
                    action=action,
                    thread_id=thread_id,
                    message=message,
                    delivery=delivery,
                    wake=wake,
                    reopen=reopen,
                    timeout_seconds=timeout_seconds,
                    thread_ids=tuple(thread_ids or ()),
                    mode=mode,
                    cursor=cursor,
                    max_chars=max_chars,
                )
            )
        )


def _failure(error, identity, fallback):
    if isinstance(error, (SessionNotFound, ThreadNotActive)):
        code = "thread_not_found" if isinstance(error, SessionNotFound) else "scope_closed"
    elif isinstance(error, SessionExists):
        code = "thread_exists"
    else:
        code = getattr(error, "code", fallback)
    if code == "child_limit_reached":
        code = "subagent_limit"
    return ChildError(
        code=code, message=str(error), thread_id=getattr(error, "thread_id", "") or identity
    )


def _tool_json(value):
    return succeeded_text(json.dumps(value, ensure_ascii=False))


def _tool_reply(reply):
    if isinstance(reply, ChildError):
        return failed_text(reply.code, reply.message)
    return _tool_json(reply.model_dump(mode="json"))


async def mount_operations(ctx):
    sessions = ctx.require(SESSIONS)

    async def control(scope):
        if not scope.session_id or not scope.thread_id:
            raise OperationError("invalid_scope", "Provide a parent thread scope")
        return (await sessions.locate(scope.session_id, scope.thread_id)).require(SUBAGENT_CONTROL)

    async def spawn(request: ChildSpawn):
        try:
            owner = await control(
                OperationThreadScope(
                    session_id=request.session_id, thread_id=request.parent_thread_id
                )
            )
        except (ValueError, RuntimeError, SessionNotFound) as error:
            return _failure(error, request.thread_id, "subagent_start_failed")
        return await owner.spawn(request)

    async def listing(request: ChildList):
        try:
            return JSONResponse(
                [child.model_dump(mode="json") for child in await child_list(sessions, request)]
            )
        except SessionNotFound:
            return JSONResponse([])

    async def interact(request: ChildInteraction):
        try:
            owner = await control(request.sender)
        except (ValueError, RuntimeError, SessionNotFound) as error:
            return _failure(error, request.thread_id, "interaction_failed")
        return await owner.interact(request)

    await contribute_operations(
        ctx,
        *(
            operation("subagents", name, "subagents", 8, request, handler)
            for name, request, handler in (
                ("subagent.spawn", ChildSpawn, spawn),
                ("subagent.list", ChildList, listing),
                ("subagent.interact", ChildInteraction, interact),
            )
        ),
    )
