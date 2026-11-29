"""Canonical tool execution pipeline owned by the agent loop."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from uuid import uuid4
from collections.abc import AsyncIterator
from typing import Any
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from pydantic import JsonValue
from XBotv2.agentloop.api.contracts import ToolGuard
from XBotv2.agentloop.api.events import (
    AfterToolExecution,
    BeforeToolCall,
    Events,
    KeepExecution,
    KeepToolCall,
    ReplaceExecution,
    ReplaceToolCall,
    ToolBatchObserved,
)
from xcore.api.events import EventDispatch
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.core.api.domain import MessageId, ToolTiming
from XBotv2.core.api.messages import ToolMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG, RuntimeLog
from XBotv2.core.api.tools import (
    GuardDecision,
    Tool,
    ToolCall,
    ToolCallRef,
    ToolInvocation,
    ToolCancelled,
    ToolDenied,
    ToolError,
    ToolFailed,
    ToolOutput,
    ToolExecution,
    ContinueTurn,
    ToolSucceeded,
    ToolOutcome,
    tool_parameters_schema,
)

_DEFAULT_TOOL_LOG = DEFAULT_RUNTIME_LOG.bind("tools")


class ToolDispatchTimeoutError(TimeoutError):
    """The dispatch deadline elapsed, as distinct from a timeout inside a tool."""


def _failure(code: str, message: str) -> ToolFailed:
    return ToolFailed(error=ToolError(code=code, message=message), output=ToolOutput())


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
            outcome = _failure("tool_budget_exhausted", "Tool call limit reached before dispatch.")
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
        return call, _failure("not_registered", f"Tool not registered: {call.name}")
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
            return call, _failure("not_registered", f"Tool not registered: {call.name}")
    tool = entry.tool
    args = dict(call.args)
    try:
        Draft202012Validator(tool_parameters_schema(tool)).validate(args)
    except ValidationError as exc:
        return call, _failure("invalid_arguments", exc.message)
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
        outcome = _failure("tool_timeout", str(exc))
    except Exception as exc:
        runtime_log.exception("tool.execute.failed", error_type=type(exc).__name__, tool=call.name)
        outcome = _failure("tool_error", str(exc))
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


async def _invoke_tool(tool: Tool, args: dict[str, JsonValue], call: ToolCall,
                       timeout_seconds: float | None, invocation: ToolInvocation | None) -> Any:
    if timeout_seconds is None:
        return await invoke_tool_function(tool, args, tool_call=call, invocation=invocation)
    task = asyncio.create_task(invoke_tool_function(tool, args, tool_call=call, invocation=invocation))
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout_seconds)
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    if not done:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise ToolDispatchTimeoutError(f"Tool {tool.name} timed out after {timeout_seconds}s")
    return task.result()
