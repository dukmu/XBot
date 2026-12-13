"""Continuous child threads backed by the canonical session and AgentLoop."""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from XBotv2.agentloop.api.contracts import AGENT_LOOP, InboxItem, RuntimeInput, ToolsPort
from XBotv2.agentloop.api.outputs import ExecutionEnded
from XBotv2.agents.api.contracts import AgentDefinition, AgentSelection
from XBotv2.agentloop.api.context import BuiltContext, InlinePromptComponent
from XBotv2.core.api.domain import InboxTarget, ModelRoute
from XBotv2.core.api.prompts import prompt_container, prompt_element
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG
from XBotv2.llm.api.contracts import ModelSelectionOverride
from XBotv2.session.api.contracts import (
    OpenThread, THREAD_EVENTS, THREAD_INFO, SessionNotFound, ThreadNotActive,
    SessionEventCursorExpired,
)
from XBotv2.core.api.errors import OperationError
from XBotv2.session.api.events import InputClaimedEvent
from XBotv2.subagents.api.contracts import SubagentAgentError

_log = DEFAULT_RUNTIME_LOG.bind("subagents")


@dataclass(slots=True)
class _Turn:
    input_id: str
    done: asyncio.Event = field(default_factory=asyncio.Event)
    claimed: bool = False
    turn_id: str | None = None
    status: str = "accepted"


class SubagentCoordinator:
    """Session-scoped admission and current execution references."""
    def __init__(self, session_info, sessions):
        self._info = session_info
        self._sessions = sessions
        self._locks = WeakValueDictionary()
        self.turns: dict[str, _Turn] = {}
        self.observers: dict[str, asyncio.Task] = {}

    async def allocate(self, agent):
        return await self._sessions.new_thread_id(self._info.session_id, agent)

    def lock(self, thread_id):
        return self._locks.setdefault(thread_id, asyncio.Lock())


class SubagentLauncher:
    def __init__(
        self, *, catalog, session, sessions, coordinator, current_model: Callable[[], AgentSelection],
        no_plugins, archive, inbox, allowed_model_routes: tuple[ModelRoute, ...] = (),
    ):
        self._catalog = catalog
        self.session = session
        self.sessions = sessions
        self.coordinator = coordinator
        self._current_model = current_model
        self._allowed_model_routes = allowed_model_routes
        self._no_plugins = no_plugins
        self._archive = archive
        self.inbox = inbox

    @property
    def parent_thread_id(self):
        return self.session.thread_id

    def definition(self, agent):
        definition = self._catalog.get(agent)
        if definition is None or not definition.supports_thread(subagent=True):
            raise SubagentAgentError(f"Unknown subagent: {agent}")
        return definition

    def visible_roles(self) -> Iterator[AgentDefinition]:
        return (
            definition for definition in self._catalog.definitions()
            if not definition.hidden and definition.supports_thread(subagent=True)
        )

    def default_child(self, preferred):
        names = tuple(definition.name for definition in self.visible_roles())
        if preferred in names:
            return preferred
        if names:
            return names[0]
        raise SubagentAgentError("No subagent role is available")

    def allowed_model_routes(self) -> tuple[ModelRoute, ...]:
        if self._allowed_model_routes:
            return self._allowed_model_routes
        parent = self._current_model()
        return (ModelRoute(provider=parent.provider, model=parent.model),)

    def model_selection(
        self, definition: AgentDefinition, provider: str, model: str, reasoning_effort: str,
    ) -> ModelSelectionOverride | None:
        provider, model, reasoning_effort = provider.strip(), model.strip(), reasoning_effort.strip()
        if not (provider or model or reasoning_effort):
            return None
        if bool(provider) != bool(model):
            raise SubagentAgentError("Specify provider and model together.", "invalid_model_route")
        route = ModelRoute(provider=provider, model=model) if provider else None
        role_route = definition.model_policy.route
        parent = self._current_model()
        effective = route or (
            role_route if isinstance(role_route, ModelRoute) else
            ModelRoute(provider=parent.provider, model=parent.model)
        )
        if route is not None and route not in self.allowed_model_routes():
            raise SubagentAgentError(
                f"The caller may not select {effective.provider}/{effective.model}. "
                "Use subagent(action='inspect') to inspect permitted routes.",
                "model_route_not_allowed",
            )
        return ModelSelectionOverride(route=effective, reasoning_effort=reasoning_effort or None)

    async def resolve(self, thread_id):
        try:
            summary = await self.sessions.thread_summary(self.session.session_id, thread_id)
        except SessionNotFound as exc:
            raise SubagentAgentError(
                f"Unknown child thread: {thread_id}", "thread_not_found", thread_id
            ) from exc
        if not self.owns(summary):
            raise SubagentAgentError(
                f"Control actions require your direct child thread: {thread_id}",
                "not_subagent",
                thread_id,
            )
        return summary

    def owns(self, summary) -> bool:
        return summary.kind == "subagent" and summary.parent_thread_id == self.parent_thread_id

    async def ensure_open(self, thread_id, agent, *, create=False, selection_override=None):
        definition = self.definition(agent)
        if not create:
            summary = await self.resolve(thread_id)
            if summary.status == "active":
                return
        await self.sessions.open_thread(OpenThread(
            session_id=self.session.session_id, thread_id=thread_id,
            parent_thread_id=self.parent_thread_id, workspace_root=self.session.workspace_root,
            provider_name=None, mode="new" if create else "resume",
            no_plugins=self._no_plugins, selected_agent=definition.name,
            selection_override=selection_override,
        ))

    async def submit(self, thread_id, item, *, wake):
        scope = await self.sessions.locate(self.session.session_id, thread_id)
        await scope.require(AGENT_LOOP).submit_input(item, wake=wake)

    async def start(
        self,
        thread_id,
        agent,
        message,
        *,
        create=False,
        reopen=True,
        timeout_seconds=0,
        selection_override=None,
    ):
        async with self.coordinator.lock(thread_id):
            if create or reopen:
                await self.ensure_open(thread_id, agent, create=create, selection_override=selection_override)
            scope = await self.sessions.locate(self.session.session_id, thread_id)
            loop = scope.require(AGENT_LOOP)
            current = self.coordinator.turns.get(thread_id)
            if loop.busy or (current and any(item.id == current.input_id for item in loop.inbox.pending)):
                raise RuntimeError("Child already has an active task")
            if current and not current.done.is_set():
                await current.done.wait()
            subscription = scope.require(THREAD_EVENTS).subscribe()
            turn = _Turn(input_id=f"input-{uuid.uuid4().hex}")
            self.coordinator.turns[thread_id] = turn
            try:
                await self.submit(thread_id, _message_item(input_id=turn.input_id, sender=self.parent_thread_id, content=message, event="task", target=InboxTarget.NEXT_TURN), wake=True)
            except BaseException:
                self.coordinator.turns.pop(thread_id, None)
                await subscription.aclose()
                if create:
                    await self.close_thread(thread_id)
                raise
            self._track(thread_id, turn, subscription, timeout_seconds=timeout_seconds)
            await asyncio.sleep(0)
            return turn

    def _track(self, thread_id, turn, subscription, *, timeout_seconds=0):
        task = asyncio.create_task(self._observe(thread_id, turn, subscription))
        self.coordinator.observers[thread_id] = task
        deadline = None
        if timeout_seconds:
            deadline = asyncio.get_running_loop().call_later(
                timeout_seconds, lambda: asyncio.create_task(self._expire(thread_id, turn, timeout_seconds))
            )

        def release(completed):
            if deadline is not None:
                deadline.cancel()
            if self.coordinator.observers.get(thread_id) is completed:
                self.coordinator.observers.pop(thread_id, None)
            if not completed.cancelled() and completed.exception() is not None:
                logging.getLogger("xbotv2.subagents").error("Child observer failed", exc_info=completed.exception())
        task.add_done_callback(release)

    async def _expire(self, thread_id, turn, timeout_seconds):
        if self.coordinator.turns.get(thread_id) is not turn or turn.done.is_set():
            return
        try:
            _log.info(
                "subagent.task.deadline_reached", session_id=self.session.session_id, thread_id=thread_id,
                input_id=turn.input_id, timeout_seconds=timeout_seconds,
            )
            await self.interrupt(thread_id, turn)
        except (SessionNotFound, ThreadNotActive):
            return
        except Exception:
            logging.getLogger("xbotv2.subagents").exception("Child deadline interruption failed")

    async def interrupt(self, thread_id, turn):
        scope = await self.sessions.locate(self.session.session_id, thread_id)
        loop = scope.require(AGENT_LOOP)
        if not turn.claimed:
            try:
                await loop.update_pending_input(turn.input_id, "remove")
            except OperationError as error:
                if error.code != "queue_item_not_found":
                    raise
            else:
                turn.status = "cancelled"
                observer = self.coordinator.observers.get(thread_id)
                if self.coordinator.turns.get(thread_id) is turn and observer is not None:
                    observer.cancel()
                    await asyncio.gather(observer, return_exceptions=True)
                turn.done.set()
                return
        execution_id = turn.turn_id
        if execution_id is None:
            record = await self._archive.execution_for_input(
                self.session.session_id, thread_id, turn.input_id
            )
            execution_id = record.turn_id if record else None
        if execution_id is not None:
            await loop.interrupt(expected_execution_id=execution_id)

    async def current_turn(self, thread_id, summary):
        async with self.coordinator.lock(thread_id):
            turn = self.coordinator.turns.get(thread_id)
            if turn is not None:
                return turn
            subscription = None
            if summary.status == "active":
                scope = await self.sessions.locate(self.session.session_id, thread_id)
                subscription = scope.require(THREAD_EVENTS).subscribe()
            try:
                item, record = await self._last_task(thread_id)
                if item is None:
                    turn = _Turn(input_id="", status="idle")
                    turn.done.set()
                    return turn
                if item.status in {"removed", "discarded"}:
                    turn = _Turn(input_id=item.input_id, status="cancelled")
                    turn.done.set()
                    return turn
                loop = scope.require(AGENT_LOOP) if subscription is not None else None
                executing = bool(loop and record and loop.execution_id == record.turn_id)
                pending = bool(loop and any(entry.id == item.input_id for entry in loop.inbox.pending))
                if record is not None and record.status != "running" and not executing:
                    turn = _Turn(input_id=item.input_id, status=record.status)
                    turn.done.set()
                    return turn
                if not executing and not (record is None and item.status == "pending" and pending):
                    turn = _Turn(input_id=item.input_id, status="interrupted")
                    turn.done.set()
                    return turn
                turn = _Turn(input_id=item.input_id, claimed=record is not None,
                             turn_id=record.turn_id if record else None,
                             status="started" if record else "accepted")
                self.coordinator.turns[thread_id] = turn
                self._track(thread_id, turn, subscription)
                subscription = None
                return turn
            finally:
                if subscription is not None:
                    await subscription.aclose()

    async def _observe(self, thread_id, turn, subscription):
        try:
            while True:
                try:
                    async for frame in subscription:
                        event = frame.event
                        if isinstance(event, InputClaimedEvent) and turn.input_id in event.message_ids:
                            turn.claimed = True
                            turn.status = "started"
                            turn.turn_id = frame.scope.turn_id
                        elif isinstance(event, ExecutionEnded) and turn.input_id in event.execution.input_ids:
                            if turn.turn_id is not None and event.execution.turn_id != turn.turn_id:
                                continue
                            turn.status = event.execution.status
                            return
                    turn.status = "interrupted"
                    return
                except SessionEventCursorExpired:
                    await subscription.aclose()
                    try:
                        scope = await self.sessions.locate(self.session.session_id, thread_id)
                    except (SessionNotFound, ThreadNotActive):
                        turn.status = "interrupted"
                        return
                    subscription = scope.require(THREAD_EVENTS).subscribe()
                    loop = scope.require(AGENT_LOOP)
                    if turn.turn_id is None:
                        record = await self._archive.execution_for_input(
                            self.session.session_id, thread_id, turn.input_id
                        )
                        if record is not None:
                            turn.turn_id = record.turn_id
                    else:
                        record = await self._archive.execution_for_turn(
                            self.session.session_id, thread_id, turn.turn_id
                        )
                    if record is not None and record.status != "running" and loop.execution_id != record.turn_id:
                        turn.status = record.status
                        return
                    if turn.turn_id is not None and loop.execution_id == turn.turn_id:
                        continue
                    if record is None and any(item.id == turn.input_id for item in loop.inbox.pending):
                        continue
                    turn.status = "interrupted"
                    return
        except Exception:
            turn.status = "failed"
            logging.getLogger("xbotv2.subagents").exception("Child observation failed")
        finally:
            await subscription.aclose()
            try:
                if turn.status not in {"accepted", "started"}:
                    notice = InboxItem(
                        id=f"subagent-completed-{turn.input_id}",
                        target=InboxTarget.NEXT_STEP,
                        input=RuntimeInput(
                            source=thread_id,
                            event="subagent/completed",
                            content=f"Subagent {thread_id} {turn.status}",
                        ),
                    )
                    await self.submit(self.parent_thread_id, notice, wake=True)
            except (SessionNotFound, ThreadNotActive):
                logging.getLogger("xbotv2.subagents").debug("Parent closed before child completion notice", exc_info=True)
            except OperationError as exc:
                if exc.code != "session_closing":
                    raise
                logging.getLogger("xbotv2.subagents").debug("Parent closing before child completion notice")
            finally:
                turn.done.set()
                if self.coordinator.turns.get(thread_id) is turn:
                    self.coordinator.turns.pop(thread_id, None)

    async def close_thread(self, thread_id):
        await self.sessions.close_thread(self.session.session_id, thread_id)
        observer = self.coordinator.observers.get(thread_id)
        if observer is not None:
            await observer
        self.coordinator.turns.pop(thread_id, None)

    async def close(self):
        errors = []
        scopes = await self.sessions.scopes(self.session.session_id)
        children = [scope.require(THREAD_INFO).thread_id for scope in scopes
                    if scope.require(THREAD_INFO).parent_thread_id == self.parent_thread_id]
        for thread_id in children:
            try:
                await self.close_thread(thread_id)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise ExceptionGroup("Failed to close child threads", errors)

    async def _last_task(self, thread_id):
        session_id = self.session.session_id
        item = await self._archive.latest_input(
            session_id, thread_id, source=f"subagent:{self.parent_thread_id}", event="task"
        )
        record = None if item is None else await self._archive.execution_for_input(
            session_id, thread_id, item.input_id
        )
        return item, record

    async def read(self, thread_id, *, offset, limit):
        item, record = await self._last_task(thread_id)
        if item is None:
            return None, "unavailable"
        if item.status in {"removed", "discarded"}:
            return None, "cancelled"
        if record is None or record.status == "running":
            try:
                scope = await self.sessions.locate(self.session.session_id, thread_id)
            except (SessionNotFound, ThreadNotActive):
                return None, "interrupted"
            loop = scope.require(AGENT_LOOP)
            if record is not None and loop.execution_id == record.turn_id:
                return None, "running"
            if record is None and item.status == "pending" and any(entry.id == item.input_id for entry in loop.inbox.pending):
                return None, "running"
            return None, "interrupted"
        if record.status != "completed" or record.final_message_id is None:
            return None, record.status
        page = await self._archive.display_body(
            self.session.session_id, thread_id, record.final_message_id,
            field="content", offset=offset, limit=limit,
        )
        return page, record.status


class SubagentCatalogPrompt:
    def __init__(self, launcher: SubagentLauncher, tools: ToolsPort) -> None:
        self._launcher = launcher
        self._tools = tools

    def contribute(self, event: BuiltContext) -> None:
        launch = self._tools.resolve("subagent")
        interact = self._tools.resolve("interact")
        visible = tuple(self._launcher.visible_roles())
        if not (launch and visible) and interact is None:
            return
        lines = []
        if self._tools.resolve("discover_tools") is not None:
            lines.append("Use discover_tools(group='subagents') to load delegation tools.")
        if launch and visible:
            lines.append(
                "Give subagent(action='spawn') a bounded task and keep its returned thread_id. "
                "Omit provider and model to use the role's default selection. "
                "Use subagent(action='inspect') before choosing a different route."
            )
            lines.append("Available subagents:")
            lines.extend(f"- {definition.name}: {definition.description}" for definition in visible)
        if interact:
            lines.append(
                "Use interact(action='wait', thread_ids=[...]) until work is ready. "
                "A completion notice reports status. Use interact(action='read', thread_id=...) to get "
                "the reply, and interact(action='send', thread_id=..., message=...) for follow-up. "
                "Review the reply before relying on it."
            )
        event.components.append(
            InlinePromptComponent(
                stage="context_suffix",
                source="xbot.subagents",
                text="\n".join(lines),
            )
        )


def _message_item(
    *,
    input_id: str,
    sender: str,
    content: str,
    event: str,
    target: InboxTarget,
    parent: bool = True,
) -> InboxItem:
    guidance = (
        "Temporary input from your parent agent. Incorporate it into the "
        "current task; do not abandon that task unless explicitly directed."
        if event == "message"
        else "Task from your parent agent."
    )
    if not parent:
        guidance = "Message from another agent in this session."
    return InboxItem(
        id=input_id,
        target=target,
        input=RuntimeInput(
            source=f"subagent:{sender}",
            event=event,
            content=prompt_container(
                "subagent_message",
                [
                    prompt_element("guidance", guidance),
                    prompt_element("message", content),
                ],
                attributes={"sender": sender, "delivery": target.value},
            ),
        ),
    )
