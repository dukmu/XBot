"""Tool execution produces canonical messages and closed outcome variants."""

import asyncio
import pytest
from xcore.api.context import Context
from XBotv2.agentloop.api.events import Events
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.agentloop.impl.tool_runtime import execute_tools
from XBotv2.core.api.tools import (
    GuardDecision,
    Tool,
    ToolCall,
    ToolCancelled,
    ToolDenied,
    ToolFailed,
    ToolOutput,
    ToolSucceeded,
)


async def _execute(registry, call, **kwargs):
    return [item async for item in execute_tools([call], registry, **kwargs)][0]


@pytest.mark.asyncio
async def test_unregistered_and_invalid_calls_fail_at_dispatch_boundary():
    registry = ToolRegistry()
    missing = await _execute(registry, ToolCall(id="1", name="missing"))
    assert isinstance(missing.message.outcome, ToolFailed)
    assert missing.message.outcome.error.code == "not_registered"

    async def required(value: int) -> str:
        return str(value)

    registry.register(Tool.from_function(required))
    invalid = await _execute(registry, ToolCall(id="2", name="required", args={}))
    assert isinstance(invalid.message.outcome, ToolFailed)
    assert invalid.message.outcome.error.code == "invalid_arguments"


@pytest.mark.asyncio
async def test_returned_outcome_variants_are_preserved():
    for returned in (ToolDenied(reason="policy"), ToolCancelled(reason="cancelled")):

        async def probe():
            return returned

        registry = ToolRegistry()
        registry.register(Tool.from_function(probe))
        execution = await _execute(registry, ToolCall(id="1", name="probe"))
        assert execution.message.outcome == returned


@pytest.mark.asyncio
async def test_plain_return_value_is_wrapped_once_as_success():
    async def probe() -> dict[str, str]:
        return {"status": "ok"}

    registry = ToolRegistry()
    registry.register(Tool.from_function(probe))
    execution = await _execute(registry, ToolCall(id="1", name="probe"))
    assert isinstance(execution.message.outcome, ToolSucceeded)
    assert execution.message.outcome.output.parts[0].text == '{"status": "ok"}'


async def test_after_tool_hook_receives_structured_dispatch_result():
    from XBotv2.core.api.domain import StructuredToolOutput

    registry = ToolRegistry()
    structured = StructuredToolOutput(kind="custom_result")

    async def probe():
        return ToolOutput(structured=structured)

    registry.register(Tool.from_function(probe))
    root = Context()
    await root.start()
    try:
        results = []
        root.on(
            Events.AFTER_TOOL_CALL,
            lambda event: results.append(event.execution.message.outcome.output.structured),
        )
        execution = await _execute(registry, ToolCall(id="1", name="probe"), events=root)
        assert results == [structured]
        assert execution.message.outcome.output.structured == structured
    finally:
        await root.close()


async def test_tool_disabled_during_before_hook_is_no_longer_dispatched():
    async def probe():
        pytest.fail("Disabled tool was dispatched")

    registry = ToolRegistry()
    registry.register(Tool.from_function(probe))
    root = Context()
    await root.start()
    try:
        async def disable(_):
            registry.restrict(())

        root.on(Events.BEFORE_TOOL_CALL, disable)
        execution = await _execute(registry, ToolCall(id="1", name="probe"), events=root)
        assert execution.message.outcome.error.code == "not_registered"
    finally:
        await root.close()


@pytest.mark.asyncio
async def test_tool_message_identity_does_not_depend_on_wall_clock(monkeypatch):
    import XBotv2.agentloop.impl.tool_runtime as runtime

    async def probe() -> str:
        return "done"

    registry = ToolRegistry()
    registry.register(Tool.from_function(probe))
    monkeypatch.setattr(runtime.time, "time_ns", lambda: 1)
    first = await _execute(registry, ToolCall(id="same-call", name="probe"))
    second = await _execute(registry, ToolCall(id="same-call", name="probe"))
    assert first.message.id != second.message.id


@pytest.mark.asyncio
async def test_guard_denial_prevents_tool_invocation():
    invoked = False

    async def probe() -> str:
        nonlocal invoked
        invoked = True
        return "done"

    async def deny(_call, _registration):
        return GuardDecision(reason="blocked", source="test")

    registry = ToolRegistry()
    registry.register(Tool.from_function(probe))
    execution = await _execute(
        registry,
        ToolCall(id="1", name="probe"),
        guards=(deny,),
    )
    assert isinstance(execution.message.outcome, ToolDenied)
    assert not invoked


@pytest.mark.asyncio
async def test_timeout_cancels_running_tool_and_returns_typed_failure():
    cancelled = asyncio.Event()

    async def probe() -> str:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    registry = ToolRegistry()
    registry.register(Tool.from_function(probe), timeout_seconds=0.01)
    execution = await _execute(registry, ToolCall(id="1", name="probe"))
    assert isinstance(execution.message.outcome, ToolFailed)
    assert execution.message.outcome.error.code == "tool_timeout"
    assert cancelled.is_set()
