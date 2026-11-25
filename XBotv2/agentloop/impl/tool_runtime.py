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
from XBotv2.agentloop.api.contracts import ToolGuard, ToolRegistration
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
from XBotv2.agentloop.api.storage import ToolDispatchObserver
from xcore.api.events import EventDispatch
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.core.api.domain import MessageId, ToolTiming
from XBotv2.core.api.messages import ToolMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG, RuntimeLog
from XBotv2.core.api.tools import (
    GuardDecision,
    FileChangeOutput,
    ShellExitOutput,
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
    def __init__(self, *, tool_name: str, timeout_seconds: float) -> None:
        self.tool_name = tool_name
        self.timeout_seconds = timeout_seconds
        super().__init__(f"Tool {tool_name} timed out after {timeout_seconds}s")


async def execute_tools(
    tool_calls: list[ToolCall],
    registry: ToolRegistry,
    *,
    events: EventDispatch | None = None,
    guards: tuple[ToolGuard, ...] = (),
    runtime_log: RuntimeLog = _DEFAULT_TOOL_LOG,
    approval_layer_active: bool = False,
    assistant_message_id: MessageId | None = None,
    observe_dispatch: ToolDispatchObserver | None = None,
    max_calls: int | None = None,
) -> AsyncIterator[ToolExecution]:
    observed: list[ToolCall] = []
    executions: list[ToolExecution] = []
    for index, call in enumerate(tool_calls):
        started = time.perf_counter()
        entry = registry.get(call.name)
        if max_calls is not None and index >= max_calls:
            outcome: ToolOutcome = ToolFailed(
                error=ToolError(
                    code="tool_budget_exhausted", message="Tool call limit reached before dispatch."
                ),
                output=ToolOutput(),
            )
        elif entry is None:
            outcome = ToolFailed(
                error=ToolError(code="not_registered", message=f"Tool not registered: {call.name}"),
                output=ToolOutput(),
            )
        else:
            invocation = (ToolInvocation(assistant_message_id, call.id)
                          if assistant_message_id is not None else None)
            call, outcome = await _execute_one(
                call,
                entry,
                registry,
                events,
                guards,
                runtime_log,
                approval_layer_active,
                invocation,
                observe_dispatch,
            )
        message = ToolMessage(
            id=MessageId(f"tool-{call.id}-{uuid4().hex}"),
            call=ToolCallRef(id=call.id, name=call.name),
            outcome=outcome,
            timing=ToolTiming(duration_ms=round((time.perf_counter() - started) * 1000, 3)),
        )
        observed.append(call)
        execution = ToolExecution(
            message=message,
            events=(),
            directive=ContinueTurn(),
        )
        if events is not None:
            changed = await events.serial(
                Events.AFTER_TOOL_CALL,
                AfterToolExecution(execution),
            )
            if changed is not None:
                if isinstance(changed, KeepExecution):
                    pass
                elif isinstance(changed, ReplaceExecution):
                    execution = changed.execution
                else:
                    raise TypeError(
                        "AFTER_TOOL_CALL must return KeepExecution, "
                        "ReplaceExecution, or None"
                    )
        executions.append(execution)
        yield execution
    if events is not None:
        await events.emit(
            Events.TOOL_BATCH_OBSERVED,
            ToolBatchObserved(tuple(observed), tuple(executions)),
        )


async def _execute_one(
    call: ToolCall,
    entry: ToolRegistration,
    registry: ToolRegistry,
    events: EventDispatch | None,
    guards: tuple[ToolGuard, ...],
    runtime_log: RuntimeLog,
    approval_layer_active: bool,
    invocation: ToolInvocation | None,
    observe_dispatch: ToolDispatchObserver | None,
) -> tuple[ToolCall, ToolOutcome]:
    tool = entry.tool
    args = dict(call.args)
    if events is not None:
        result = await events.serial(Events.BEFORE_TOOL_CALL, BeforeToolCall(call))
        if result is not None:
            if isinstance(result, KeepToolCall):
                pass
            elif isinstance(result, ReplaceToolCall):
                call = result.call
            else:
                raise TypeError(
                    "BEFORE_TOOL_CALL must return KeepToolCall, "
                    "ReplaceToolCall, or None"
                )
            replacement_entry = registry.get(call.name)
            if replacement_entry is None:
                return call, ToolFailed(
                    error=ToolError(
                        code="not_registered",
                        message=f"Tool not registered: {call.name}",
                    ),
                    output=ToolOutput(),
                )
            entry = replacement_entry
            tool = entry.tool
            args = dict(call.args)
    try:
        Draft202012Validator(tool_parameters_schema(tool)).validate(args)
    except ValidationError as exc:
        return call, ToolFailed(error=ToolError(code="invalid_arguments", message=exc.message), output=ToolOutput())
    escape = tool.sandbox_escape(args) if tool.sandbox_escape is not None else None
    if escape is not None and not approval_layer_active:
        return call, ToolDenied(reason="Sandbox escape requires an active approval layer")
    for guard in guards:
        decision = guard(call, entry)
        if inspect.isawaitable(decision):
            decision = await decision
        if decision is not None:
            if not isinstance(decision, GuardDecision):
                raise TypeError("tool guards must return GuardDecision or None")
            return call, ToolDenied(reason=decision.reason or f"Tool denied: {call.name}")
    record_outcome = observe_dispatch(call.name, str(call.id)) if observe_dispatch else None
    try:
        value = await _invoke_tool(tool, args, call, entry.timeout_seconds, invocation)
        if isinstance(value, (ToolSucceeded, ToolFailed, ToolDenied, ToolCancelled)):
            outcome: ToolOutcome = value
        else:
            outcome = ToolSucceeded(output=_coerce_output(value))
    except ToolDispatchTimeoutError as exc:
        outcome = ToolFailed(error=ToolError(code="tool_timeout", message=str(exc)), output=ToolOutput())
    except Exception as exc:
        runtime_log.exception("tool.execute.failed", error_type=type(exc).__name__, tool=call.name)
        outcome = ToolFailed(error=ToolError(code="tool_error", message=str(exc)), output=ToolOutput())
    if record_outcome is not None:
        await record_outcome(outcome)
    if isinstance(outcome, ToolSucceeded) and isinstance(
        outcome.output.structured, (FileChangeOutput, ShellExitOutput)
    ):
        outcome = ToolSucceeded(output=outcome.output.model_copy(update={"structured": None}))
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
        raise ToolDispatchTimeoutError(tool_name=tool.name, timeout_seconds=timeout_seconds)
    return task.result()
