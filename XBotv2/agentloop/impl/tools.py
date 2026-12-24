"""Own the registered tool service, its guards, and its execution pipeline."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import aclosing
from functools import partial
from typing import Any, Literal
from uuid import uuid4

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from pydantic import JsonValue
from xcore.api.context import Context
from xcore.api.events import EventDispatch
from xcore.api.plugins import bound_effect, current_plugin_name

from XBotv2.agentloop.api.contracts import (
    AllTools, ToolCatalog, ToolDescription, ToolGuard, ToolRegistration, ToolSelection, ToolsPort,
)
from XBotv2.agentloop.api.events import (
    AfterToolExecution, BeforeToolCall, Events, KeepExecution, KeepToolCall,
    ReplaceExecution, ReplaceToolCall, ToolBatchObserved,
)
from XBotv2.agentloop.impl.tool_presentation import ToolPresentation
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.core.api.domain import MessageId, ToolTiming
from XBotv2.core.api.messages import ToolMessage
from XBotv2.core.api.operations import EmptyRequest
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import ToolSchema
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG, RuntimeLog
from XBotv2.core.api.tools import (
    ContinueTurn, GuardDecision, Tool, ToolCall, ToolCallRef, ToolCancelled, ToolDenied,
    ToolExecution, ToolFailed, ToolInvocation, ToolOutcome, ToolOutput, ToolSucceeded, failed_text,
)


class ToolsService(ToolsPort):
    """Plugin-facing tool registry with fiber-scoped auto-unregister.

    Holds the tool registry plus the execution-pipeline guards.  A guard
    receives the ``ToolCall`` and its registration and returns ``None`` to
    let the call through, or a final :class:`GuardDecision`. Enforcement guards
    run before approval guards, in registration order within each group.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        events: EventDispatch | None = None,
        runtime_log: RuntimeLog = DEFAULT_RUNTIME_LOG,
        ownership: Literal["fiber", "caller"] = "fiber",
        owner: Context | None = None,
    ) -> None:
        self._registry = registry
        self.presentation = ToolPresentation(registry)
        self.events = events
        self._log = runtime_log.bind("tools")
        # Composition-level default for registrations made outside a plugin
        # apply: "fiber" stays loud, "caller" says the composer owns release
        # (test harnesses, embedding hosts).
        self._ownership = ownership
        self._owner = owner
        self._guards: dict[object, ToolGuard] = {}
        self._approval_guards: dict[object, ToolGuard] = {}
        self._closing = False
        self._calls = Counter()

    def guard(
        self,
        guard: ToolGuard,
        *,
        approval: bool = False,
        owner: Context | None = None,
        cleanup: Literal["fiber", "caller"] | None = None,
    ) -> bool:
        """Register one monotonic execution guard.

        ``approval=True`` marks a guard that can approve sandbox-escape
        requests (an active approval layer). The execution pipeline fails
        closed: an escaped call without an approval-capable guard is denied
        before dispatch.

        Outside plugin ``apply``, pass the retained plugin context as ``owner``.
        Embedding callers can instead explicitly own cleanup.
        """
        if self._closing or (self._owner is not None and not self._owner.is_active):
            raise RuntimeError("tool registry is closing")
        token = object()
        guards = self._approval_guards if approval else self._guards
        remove = partial(guards.pop, token, None)
        if owner is not None:
            owner.effect(lambda: remove)
        elif bound_effect(remove) is False and (cleanup or self._ownership) != "caller":
            raise RuntimeError(
                "Tool guards must be registered from within a plugin "
                "apply() or with an owner; pass cleanup='caller' when the caller owns release"
            )
        guards[token] = guard
        self._log.debug(
            "tool.guard.registered",
            owner=owner.fiber.name if owner is not None else current_plugin_name(),
            guard=getattr(guard, "__qualname__", type(guard).__qualname__),
            approval=approval,
        )
        return True

    def guards(self) -> tuple[ToolGuard, ...]:
        return (*self._guards.values(), *self._approval_guards.values())

    def approval_layer_active(self) -> bool:
        return bool(self._approval_guards)

    def register(
        self,
        tool: Tool,
        *,
        model_visible: bool = True,
        timeout_seconds: float | None = None,
        namespace: str | None = None,
        owner: Context | None = None,
        cleanup: Literal["fiber", "caller"] | None = None,
    ) -> str:
        if self._closing or (self._owner is not None and not self._owner.is_active):
            raise RuntimeError("tool registry is closing")
        """Register one tool; undone automatically when the plugin unloads.

        ``namespace`` is only for functional name scoping (e.g. ``mcp:server``,
        ``skills:scope``); plugin ownership and cleanup are handled by the
        XCore fiber. Outside plugin ``apply``, pass the retained plugin context
        as ``owner``; embedding callers can explicitly own cleanup instead.
        """
        name = self._registry.register(
            tool,
            model_visible=model_visible,
            timeout_seconds=timeout_seconds,
            namespace=namespace,
        )
        entry = self._registry.get_registered(name)

        def remove() -> None:
            if self._registry.get_registered(name) is entry:
                self.unregister(name)

        try:
            if owner is not None:
                owner.effect(lambda: remove)
            elif bound_effect(remove) is False and (cleanup or self._ownership) != "caller":
                raise RuntimeError(
                    f"Tool {name!r} was registered outside a plugin apply(); "
                    "provide an owner or pass cleanup='caller' when the caller owns release"
                )
        except BaseException:
            remove()
            raise
        self._log.debug(
            "tool.registered",
            name=name,
            owner=owner.fiber.name if owner is not None else current_plugin_name(),
            model_visible=model_visible,
            timeout_seconds=timeout_seconds,
        )
        return name

    def unregister(self, name: str) -> bool:
        removed = self._registry.unregister(name)
        if removed:
            self._log.debug("tool.unregistered", name=name)
        return removed

    def enabled(self) -> tuple[Tool, ...]:
        return tuple(self._registry.get_all())

    def catalog(self, _request: EmptyRequest) -> ToolCatalog:
        return ToolCatalog(tools=tuple(
            ToolDescription(
                name=entry.tool.name, registered_name=entry.registered_name,
                namespace=entry.namespace, description=entry.tool.description,
                parameters=dict(entry.tool.parameters), timeout_seconds=entry.timeout_seconds,
            )
            for entry in self._registry.visible_entries()
        ))

    def schemas(self) -> tuple[ToolSchema, ...]:
        return self.presentation.schemas()

    def schema_groups(self) -> tuple[tuple[ToolSchema, ...], tuple[ToolSchema, ...]]:
        return self.presentation.schemas(), self.presentation.deferred

    def resolve(self, name: str, *, include_disabled: bool = False) -> Tool | None:
        entry = (
            self._registry.get_registered(name)
            if include_disabled
            else self._registry.get(name)
        )
        return entry.tool if entry is not None else None

    def names(self) -> tuple[str, ...]:
        return tuple(self._registry.names())

    def registered_names(self) -> tuple[str, ...]:
        return tuple(self._registry.registered_names())

    def registrations(self) -> tuple[ToolRegistration, ...]:
        return self._registry.registered_entries()

    def restrict(self, selection: ToolSelection) -> tuple[str, ...]:
        enabled = tuple(self._registry.restrict(selection))
        self._log.debug(
            "tool.selection.restricted",
            selectors=("*" if isinstance(selection, AllTools) else selection),
            enabled_count=len(enabled),
        )
        return enabled

    def exclude(self, selectors: list[str]) -> tuple[str, ...]:
        enabled = tuple(self._registry.exclude(selectors))
        self._log.debug(
            "tool.selection.excluded",
            selectors=selectors,
            enabled_count=len(enabled),
        )
        return enabled

    def narrow(self, selectors: tuple[str, ...]) -> tuple[str, ...]:
        return self._registry.narrow(selectors)

    def allows_tool(self, name: str) -> bool:
        return self._registry.registered(name)

    async def execute_all(
        self,
        tool_calls: list[ToolCall],
    ) -> list[ToolExecution]:
        """Run the full tool-execution guard pipeline.

        Pipeline per call: rewrite-only ``BEFORE_TOOL_CALL`` event, schema
        validation, monotonic guards, dispatch, and ``AFTER_TOOL_CALL``.
        Tool owners bind their runtime dependencies before registration; the
        agent loop only submits calls and receives their ordered results.
        """
        return [execution async for execution in self.execute_each(tool_calls)]

    async def execute_each(
        self,
        tool_calls: list[ToolCall],
        *,
        assistant_message_id: MessageId | None = None,
        max_calls: int | None = None,
    ) -> AsyncIterator[ToolExecution]:
        if self._closing or (self._owner is not None and not self._owner.is_active):
            raise RuntimeError("tool registry is closing")
        task = asyncio.current_task()
        self._calls[task] += 1
        try:
            async with aclosing(execute_tools(
                tool_calls, self._registry, events=self.events, guards=self.guards(),
                runtime_log=self._log, approval_layer_active=self.approval_layer_active(),
                assistant_message_id=assistant_message_id, max_calls=max_calls,
            )) as executions:
                async for execution in executions:
                    yield execution
        finally:
            self._calls[task] -= 1
            if self._calls[task] == 0:
                del self._calls[task]

    async def close(self):
        self._closing = True
        current = asyncio.current_task()
        calls = [task for task in self._calls if task is not current]
        for task in calls:
            task.cancel()
        if calls:
            await asyncio.gather(*calls, return_exceptions=True)


_DEFAULT_TOOL_LOG = DEFAULT_RUNTIME_LOG.bind("tools")


class ToolDispatchTimeoutError(TimeoutError):
    """The dispatch deadline elapsed, as distinct from a timeout inside a tool."""


async def execute_tools(
    tool_calls: list[ToolCall],
    registry: ToolRegistry,
    *,
    events: EventDispatch | None = None,
    guards: tuple[ToolGuard, ...] = (),
    runtime_log: RuntimeLog = _DEFAULT_TOOL_LOG,
    approval_layer_active: bool = False,
    assistant_message_id: MessageId | None = None,
    max_calls: int | None = None,
) -> AsyncIterator[ToolExecution]:
    observed: list[ToolCall] = []
    executions: list[ToolExecution] = []
    for index, call in enumerate(tool_calls):
        started = time.perf_counter()
        if max_calls is not None and index >= max_calls:
            outcome = failed_text("tool_budget_exhausted", "Tool call limit reached before dispatch.")
        else:
            call, outcome = await _execute_one(
                call,
                registry,
                events,
                guards,
                runtime_log,
                approval_layer_active,
                assistant_message_id,
            )
        message = ToolMessage(
            id=MessageId(f"tool-{call.id}-{uuid4().hex}"),
            call=ToolCallRef(id=call.id, name=call.name),
            outcome=outcome,
            timing=ToolTiming(duration_ms=round((time.perf_counter() - started) * 1000, 3)),
        )
        execution = ToolExecution(
            message=message,
            directive=ContinueTurn(),
        )
        if events is not None:
            changed = await events.serial(
                Events.AFTER_TOOL_CALL,
                AfterToolExecution(execution),
            )
            if isinstance(changed, ReplaceExecution):
                execution = changed.execution
            elif changed is not None and not isinstance(changed, KeepExecution):
                raise TypeError(
                    "AFTER_TOOL_CALL must return KeepExecution, ReplaceExecution, or None"
                )
            observed.append(call)
            executions.append(execution)
        yield execution
    if events is not None:
        await events.emit(
            Events.TOOL_BATCH_OBSERVED,
            ToolBatchObserved(tuple(observed), tuple(executions)),
        )


async def _execute_one(
    call: ToolCall,
    registry: ToolRegistry,
    events: EventDispatch | None,
    guards: tuple[ToolGuard, ...],
    runtime_log: RuntimeLog,
    approval_layer_active: bool,
    assistant_message_id: MessageId | None,
) -> tuple[ToolCall, ToolOutcome]:
    entry = registry.get(call.name)
    if entry is None:
        return call, failed_text("not_registered", f"Tool not registered: {call.name}")
    invocation = (
        ToolInvocation(assistant_message_id, call.id) if assistant_message_id is not None else None
    )
    if events is not None:
        result = await events.serial(Events.BEFORE_TOOL_CALL, BeforeToolCall(call))
        if isinstance(result, ReplaceToolCall):
            call = result.call
        elif result is not None and not isinstance(result, KeepToolCall):
            raise TypeError("BEFORE_TOOL_CALL must return KeepToolCall, ReplaceToolCall, or None")
        # Eligibility can change while a hook is suspended.
        entry = registry.get(call.name)
        if entry is None:
            return call, failed_text("not_registered", f"Tool not registered: {call.name}")
    tool = entry.tool
    args = dict(call.args)
    try:
        Draft202012Validator(tool.parameters).validate(args)
    except ValidationError as exc:
        return call, failed_text("invalid_arguments", exc.message)
    escape = tool.sandbox_escape(args) if tool.sandbox_escape is not None else None
    if escape is not None and not approval_layer_active:
        return call, ToolDenied(reason="Sandbox escape requires an active approval layer")
    for guard in guards:
        decision = guard(call, entry)
        if inspect.isawaitable(decision):
            decision = await decision
        if decision is None:
            continue
        if not isinstance(decision, GuardDecision):
            raise TypeError("tool guards must return GuardDecision or None")
        return call, ToolDenied(reason=decision.reason or f"Tool denied: {call.name}")
    try:
        value = await _invoke_tool(tool, args, call, entry.timeout_seconds, invocation)
        if isinstance(value, (ToolSucceeded, ToolFailed, ToolDenied, ToolCancelled)):
            outcome: ToolOutcome = value
        else:
            outcome = ToolSucceeded(output=_coerce_output(value))
    except ToolDispatchTimeoutError as exc:
        outcome = failed_text("tool_timeout", str(exc))
    except Exception as exc:
        runtime_log.exception("tool.execute.failed", error_type=type(exc).__name__, tool=call.name)
        outcome = failed_text("tool_error", str(exc))
    return call, outcome


def _coerce_output(value: Any) -> ToolOutput:
    if isinstance(value, ToolOutput):
        return value
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, default=str)
    return ToolOutput(parts=(TextPart(text=text),))


async def invoke_tool_function(
    tool: Tool,
    args: dict[str, JsonValue],
    *,
    tool_call: ToolCall | None = None,
    invocation: ToolInvocation | None = None,
) -> Any:
    """Invoke one tool function; registry guards and timeout wrap this step."""
    kwargs = dict(args)
    if tool.tool_call_parameter is not None:
        if tool_call is None:
            raise TypeError(f"Tool {tool.name!r} requires its ToolCall")
        kwargs[tool.tool_call_parameter] = tool_call
    if tool.tool_invocation_parameter is not None:
        if invocation is None:
            raise TypeError(f"Tool {tool.name!r} requires a scoped ToolInvocation")
        kwargs[tool.tool_invocation_parameter] = invocation
    if inspect.iscoroutinefunction(tool.function):
        return await tool.function(**kwargs)
    worker = asyncio.create_task(asyncio.to_thread(tool.function, **kwargs))
    try:
        result = await asyncio.shield(worker)
    except asyncio.CancelledError as cancelled:
        # Cancelling a Future cannot stop an already running worker. Keep the
        # invocation owned until its real I/O has finished before unwinding.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled() and worker.exception() is not None:
            cancelled.add_note(f"Tool worker failed during cancellation: {worker.exception()!r}")
        raise
    return await result if inspect.isawaitable(result) else result


async def _invoke_tool(
    tool: Tool, args: dict[str, JsonValue], call: ToolCall,
    timeout_seconds: float | None, invocation: ToolInvocation | None,
) -> Any:
    if timeout_seconds is None:
        return await invoke_tool_function(tool, args, tool_call=call, invocation=invocation)
    task = asyncio.create_task(invoke_tool_function(tool, args, tool_call=call, invocation=invocation))
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout_seconds)
        if not done:
            raise ToolDispatchTimeoutError(f"Tool {tool.name} timed out after {timeout_seconds}s")
        return task.result()
    except (asyncio.CancelledError, ToolDispatchTimeoutError):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
