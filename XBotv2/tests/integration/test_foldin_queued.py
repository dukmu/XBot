"""Fold-in queued-message regression tests.

A queued user message that is accepted mid-turn (after a complete ToolResult
batch) must:

- emit a ``turn_started`` boundary on the queued request's stream so the TUI
  can append the user's text;
- deliver the post-fold events exactly once (no duplication across the active
  and the folded request streams);
- deliver each ``usage`` event exactly once so token counters stay accurate.
"""

from __future__ import annotations

from XBotv2.agentloop.impl.tools import invoke_tool_function
import asyncio
import json
from pathlib import Path
import pytest
import pytest_asyncio
import yaml
import httpx
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.artifacts import ArtifactKind
from XBotv2.jobs.impl.shell import ShellCommandError, ShellJobResult
from XBotv2.agentloop.api.contracts import AGENT_LOOP, INBOX, TOOLS, AllTools
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.session.api.contracts import OpenSession, THREAD_EVENTS
from XBotv2.session.api.snapshot import thread_snapshot
from XBotv2.permissions.api.models import PERMISSIONS
from XBotv2.jobs.api.contracts import JOBS, JobRegistryClosed
from XBotv2.core.api.tools import Tool, ToolSucceeded
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.runtime import open_runtime
from XBotv2.loader.api.contracts import PluginOverlay
from XBotv2.agentloop.api.outputs import (
    AssistantCompleted,
    AssistantTextDelta,
    LoopError,
    LoopTurnEnded,
    TurnCancelled,
    ToolCompleted,
)
from XBotv2.core.api.parts import TextPart
from XBotv2.jobs.api.protocol import JobCompletedEvent, JobUpdatedEvent
from XBotv2.session.api.events import MessagePublishedEvent
from XBotv2.usage.api.events import UsageUpdated


@pytest_asyncio.fixture
async def foldin_app(tmp_path: Path):
    data_dir = tmp_path / "data"
    (data_dir / "config").mkdir(parents=True)
    (data_dir / "config" / "plugins.yaml").write_text(
        yaml.safe_dump([
            {
                "id": "llm",
                "name": "llm",
                "config": {
                    "default_provider": "default",
                    "providers": {
                        "default": {
                            "protocol": "openai",
                            "base_url": "http://test",
                            "api_key": "test",
                            "default_model": "test",
                            "models": [
                                {
                                    "model": "test",
                                    "max_context_tokens": 4096,
                                    "max_output_tokens": 1024,
                                },
                            ],
                        },
                    },
                },
            },
            {
                "id": "config",
                "name": "config",
                "config": {
                    "user": {
                        "user_id": "test",
                        "user_name": "Tester",
                        "platform": "tui",
                        "session_type": "interactive",
                    },
                },
            },
        ], sort_keys=False),
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = await open_runtime(
        paths=RuntimePaths.from_data_dir(data_dir),
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "provider_name": "default", "workspace_root": str(workspace), "no_plugins": True,
        }}]),
    )
    server.server.state.manager = server.sessions
    server.server.state.paths = server.runtime_paths
    try:
        yield server.server
    finally:
        await server.close()


async def _open(manager, *, llm_override=None, mode="new", **kwargs):
    return await manager.open(OpenSession(mode=mode, model_override=llm_override, **kwargs))


async def _collect(stream):
    return [event async for event in stream]


def _runtime_command(runtime, content: str, request_id: str, *, delivery="steer"):
    """Issue a command while consuming the central session event stream."""
    async def stream():
        events = runtime.require(THREAD_EVENTS).subscribe()
        try:
            await runtime.require(AGENT_LOOP).send_message(content, request_id, delivery=delivery)
            async for frame in events:
                yield frame.event
                if isinstance(frame.event, LoopTurnEnded):
                    break
                if (
                    isinstance(frame.event, LoopError)
                    and frame.event.code == "turn_failed"
                ):
                    break
        finally:
            await events.aclose()
    return stream()


@pytest.mark.asyncio
async def test_thread_snapshot_without_optional_plugins(foldin_app):
    runtime = await _open(foldin_app.state.manager,
        session_id="snapshot",
        thread_id="t",
        provider_name="default",
        workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=MockLLM(responses=[{"content": "ok"}]),
    )

    snapshot = await asyncio.wait_for(thread_snapshot(runtime), timeout=2)
    assert snapshot.metadata.runtime_selection.agent_name


@pytest.mark.asyncio
async def test_http_open_snapshot_without_optional_plugins(foldin_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=foldin_app),
        base_url="http://test",
    ) as client:
        response = await asyncio.wait_for(
            client.post("/sessions", json={"session_id": "snapshot-http", "thread_id": "t"}),
            timeout=2,
        )
    assert response.status_code == 200


async def _run_foldin(app, llm):
    ctx = await _open(app.state.manager,
        session_id="foldin",
        thread_id="t",
        provider_name="default",
        workspace_root=str(app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    ctx.require(PERMISSIONS).grant_once("wait_for_release", {})
    tool_started = asyncio.Event()
    release_tool = asyncio.Event()

    async def wait_for_release(value: str) -> str:
        tool_started.set()
        await release_tool.wait()
        return value

    ctx.require(TOOLS).register(Tool.from_function(wait_for_release), owner=ctx)
    ctx.require(TOOLS).restrict(AllTools())

    ev_stream = ctx.require(THREAD_EVENTS).subscribe()

    async def _collect_events(stream):
        return [event async for event in stream]

    first_task = asyncio.create_task(
        _collect_events(_runtime_command(ctx, "first request", "req-1"))
    )
    await asyncio.wait_for(tool_started.wait(), timeout=2)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        busy = await client.post(
            "/sessions/foldin/threads/t/history/regenerate",
            json={"request_id": "busy-regenerate"},
        )
    assert busy.status_code == 409
    assert busy.json()["code"] == "thread_busy"
    assert busy.json()["retryable"] is True
    second_task = asyncio.create_task(
        _collect_events(_runtime_command(ctx, "second queued", "req-2"))
    )
    async with asyncio.timeout(3):
        while ctx.require(AGENT_LOOP).pending_input_count != 1:
            await asyncio.sleep(0.001)
    assert ctx.require(AGENT_LOOP).pending_input_count == 1
    release_tool.set()
    first_events, second_events = await asyncio.gather(first_task, second_task)
    message_events = []
    try:
        async with asyncio.timeout(1):
            while True:
                event = (await anext(ev_stream)).event
                if isinstance(event, MessagePublishedEvent):
                    message_events.append(event)
    except TimeoutError:
        pass
    return first_events, second_events, message_events


@pytest.mark.asyncio
async def test_foldin_emits_turn_started_and_no_duplicate(foldin_app) -> None:
    llm = MockLLM(responses=[
        {
            "tool_calls": [{
                "id": "wait-1",
                "name": "wait_for_release",
                "args": {"value": "ready"},
            }],
            "usage_metadata": {
                "input_tokens": 100,
                "output_tokens": 50,
                "total_tokens": 150,
                "requests": 1,
            },
        },
        {
            "content": "handled both",
            "usage_metadata": {
                "input_tokens": 200,
                "output_tokens": 80,
                "total_tokens": 280,
                "requests": 1,
            },
        },
    ])
    first_events, second_events, message_events = await _run_foldin(foldin_app, llm)

    # The folded-in input is notified on the shared event stream with the
    # server-side id and content, so the client renders it from the event.
    assert any(
        event.record.root.kind == "human_input"
        and event.record.root.content == "second queued"
        and event.record.root.id
        for event in message_events
    ), "folded-in input must receive a message event with an id"

    # Both consumers are views of the one central stream, so each observes
    # the authoritative response exactly once.
    combined = [
        event
        for events in (first_events, second_events)
        for event in events
        if isinstance(event, AssistantCompleted)
    ]
    contents = [
        "".join(part.text for part in event.message.parts if isinstance(part, TextPart))
        for event in combined
    ]
    assert contents.count("handled both") == 2, (
        f"central response was not observed by both subscribers: {contents}"
    )

    # Each usage event must be applied exactly once.
    usage_totals = [
        event.snapshot.total_counters.output
        for events in (first_events, second_events)
        for event in events
        if isinstance(event, UsageUpdated)
    ]
    assert usage_totals.count(130) == 2, (
        f"central usage event was not observed by both subscribers: {usage_totals}"
    )

    assert llm.call_count == 2


@pytest.mark.asyncio
async def test_default_steer_is_wrapped_only_for_model_and_survives_resume(foldin_app):
    from XBotv2.core.api.messages import HumanInputMessage, ToolMessage
    from XBotv2.core.api.provider import ProviderUser
    from XBotv2.agentloop.api.outputs import TurnCancelled

    llm = MockLLM(responses=[
        {"tool_calls": [{"id": "wait-steer", "name": "wait_for_release", "args": {"value": "finished"}}]},
        {"content": "continued current task"},
    ])
    first_events, _, _ = await _run_foldin(foldin_app, llm)
    runtime = await foldin_app.state.manager.locate("foldin", "t")
    messages = runtime.require(LOOP_STATE).messages
    human = [message for message in messages if isinstance(message, HumanInputMessage)]
    assert [message.steering for message in human] == [False, True]
    assert [message.parts for message in human] == [
        (TextPart(text="first request"),), (TextPart(text="second queued"),),
    ]
    assert not any(isinstance(event, TurnCancelled) for event in first_events)
    assert all(isinstance(message.outcome, ToolSucceeded) for message in messages if isinstance(message, ToolMessage))

    def assert_model_input(request):
        ordinary = next(
            message for message in request.messages
            if isinstance(message, ProviderUser) and TextPart(text="first request") in message.parts
        )
        assert ordinary.parts == (TextPart(text="first request"),)
        steered = next(
            message for message in request.messages
            if isinstance(message, ProviderUser) and TextPart(text="second queued") in message.parts
        )
        instruction, text = steered.parts
        assert "temporary" in instruction.text.lower()
        assert text == TextPart(text="second queued")

    assert_model_input(llm.request_history[-1])
    await foldin_app.state.manager.close_session("foldin")
    resumed_llm = MockLLM(responses=[{"content": "resumed"}])
    resumed = await _open(foldin_app.state.manager,
        session_id="foldin", thread_id="t", mode="resume", llm_override=resumed_llm,
        provider_name="default", workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True,
    )
    resumed_events = await _collect(_runtime_command(resumed, "next request", "after-resume"))
    assert not any(isinstance(event, LoopError) for event in resumed_events)
    assert_model_input(resumed_llm.request_history[-1])
    assert [
        message.steering for message in resumed.require(LOOP_STATE).messages
        if isinstance(message, HumanInputMessage)
    ] == [False, True, False]


@pytest.mark.parametrize(("phase", "configured_delivery"), [
    ("reasoning", "steer"), ("reply", "steer"), ("reply", "queue"), ("reply", "next-step"),
])
async def test_steer_cancels_the_provider_read_in_the_same_turn(
    foldin_app, phase, configured_delivery,
):
    from XBotv2.core.api.domain import InboxTarget, InterruptedStop
    from XBotv2.core.api.messages import AssistantMessage, HumanInputMessage
    from XBotv2.core.api.stream import ReasoningDelta, TextDelta, ToolCallDelta

    waiting = asyncio.Event()
    closed = asyncio.Event()
    requests = []

    class PausedModel(MockLLM):
        async def _astream_once(self, request):
            requests.append(request)
            if len(requests) == 1:
                try:
                    if phase == "reasoning":
                        yield ReasoningDelta(text="Visible reasoning")
                    else:
                        yield TextDelta(text="Visible reply")
                    yield ToolCallDelta(call_id="partial", name_delta="unstarted_tool")
                    waiting.set()
                    await asyncio.Future()
                finally:
                    closed.set()
            else:
                assert closed.is_set()
                async for event in super()._astream_once(request):
                    yield event

    model = PausedModel(responses=[{"content": "Steered answer"}, {"content": "Queued answer"}])
    scope = await _open(
        foldin_app.state.manager,
        session_id="live-steer", thread_id="t", provider_name="default",
        workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True, llm_override=model,
        plugin_configs={"agentloop": {"default_delivery": configured_delivery}},
    )
    loop = scope.require(AGENT_LOOP)
    async with asyncio.timeout(5):
        await loop.send_message("Original task", "original")
        await waiting.wait()
        queued = await loop.send_message("Later task", "queued", delivery="queue")
        next_step = await loop.send_message("Step note", "step", delivery="next-step")
        assert queued.target is InboxTarget.NEXT_TURN
        assert next_step.target is InboxTarget.NEXT_STEP
        assert not closed.is_set()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=foldin_app), base_url="http://test",
        ) as client:
            submitted = await client.post(
                "/sessions/live-steer/threads/t/messages",
                json={"content": "Change direction", "request_id": "steer"},
            )
            assert submitted.status_code == 202
            if configured_delivery != "steer":
                items = {item.message_id: item for item in loop.pending_inputs()}
                assert items["steer"].target is InboxTarget.for_delivery(configured_delivery, busy=True)
                assert not closed.is_set()
                queue_url = "/sessions/live-steer/threads/t/queue/steer"
                if configured_delivery == "queue":
                    moved = await client.patch(queue_url, json={"action": "next-step"})
                    assert moved.status_code == 200
                    assert not closed.is_set()
                moved = await client.patch(queue_url, json={"action": "steer"})
                assert moved.status_code == 200
        while loop.busy or loop.pending_input_count:
            await asyncio.sleep(0.005)

    assert len(requests) == 3
    assert [message.parts[-1].text for message in requests[1].messages
            if message.role == "user"] == ["Original task", "Step note", "Change direction"]
    assert requests[2].messages[-1].parts == (TextPart(text="Later task"),)
    assert "Visible reasoning" not in str(requests[1].messages)
    history = scope.require(LOOP_STATE).messages
    assert [message.id for message in history if isinstance(message, HumanInputMessage)] == [
        "original", "step", "steer", "queued",
    ]
    interrupted = [message for message in history if isinstance(message, AssistantMessage)
                   and isinstance(message.exchange.stop, InterruptedStop)]
    assert [tuple(part.text for part in message.parts) for message in interrupted] == [
        ("Visible reasoning" if phase == "reasoning" else "Visible reply",),
    ]
    assert scope.require(LOOP_STATE).turn_count == 2


async def _run_multi_queue(app, llm):
    """First turn blocks on a tool; SECOND and THIRD are queued meanwhile."""
    ctx = await _open(app.state.manager,
        session_id="multi",
        thread_id="t",
        provider_name="default",
        workspace_root=str(app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    ctx.require(PERMISSIONS).grant_once("wait_for_release", {})
    tool_started = asyncio.Event()
    release_tool = asyncio.Event()

    async def wait_for_release(value: str) -> str:
        tool_started.set()
        await release_tool.wait()
        return value

    ctx.require(TOOLS).register(Tool.from_function(wait_for_release), owner=ctx)
    ctx.require(TOOLS).restrict(AllTools())

    async def collect(stream):
        events = []
        async for event in stream:
            events.append(event)
        return events

    ev_stream = ctx.require(THREAD_EVENTS).subscribe()
    first_task = asyncio.create_task(collect(_runtime_command(ctx, "first", "req-1")))
    await asyncio.wait_for(tool_started.wait(), timeout=3)
    second_task = asyncio.create_task(collect(_runtime_command(ctx, "second", "req-2")))
    third_task = asyncio.create_task(collect(_runtime_command(ctx, "third", "req-3")))
    async with asyncio.timeout(3):
        while ctx.require(AGENT_LOOP).pending_input_count != 2:
            await asyncio.sleep(0.001)
    assert ctx.require(AGENT_LOOP).pending_input_count == 2
    release_tool.set()
    first_events = await asyncio.wait_for(first_task, timeout=5)
    second_events = await asyncio.wait_for(second_task, timeout=5)
    third_events = await asyncio.wait_for(third_task, timeout=5)
    message_events = []
    try:
        async with asyncio.timeout(1):
            while True:
                event = (await anext(ev_stream)).event
                if isinstance(event, MessagePublishedEvent):
                    message_events.append(event.record.root.content)
    except TimeoutError:
        pass
    return first_events, second_events, third_events, message_events


@pytest.mark.asyncio
async def test_multiple_queued_messages_all_drain_in_order(foldin_app) -> None:
    """Every queued message must be injected at once, fused into one turn.

    While the agent is busy the mailbox holds the queue; at the tool
    boundary ALL pending messages are fused into the turn context (one LLM
    call), each queued stream receives a ``turn_started`` pop signal, and the
    all subscribers see the single merged reply.

    Regression: only one queued message was folded per boundary, so the
    second queued message never drained and the transcript did not update."""

    llm = MockLLM(responses=[
        {"tool_calls": [{"id": "w1", "name": "wait_for_release", "args": {"value": "x"}}]},
        {"content": "handled first second and third"},
    ])
    first_events, second_events, third_events, message_events = await _run_multi_queue(foldin_app, llm)

    # Every consumer follows the authoritative central stream.
    first_tool_results = [
        "".join(
            part.text
            for part in event.execution.message.outcome.output.parts
            if isinstance(part, TextPart)
        )
        for event in first_events
        if isinstance(event, ToolCompleted)
    ]
    assert first_tool_results == ["x"], (
        first_tool_results,
        [type(event).__name__ for event in first_events],
    )
    assert [
        "".join(
            part.text
            for part in event.execution.message.outcome.output.parts
            if isinstance(part, TextPart)
        )
        for event in second_events + third_events
        if isinstance(event, ToolCompleted)
    ] == ["x", "x"]

    # All inputs are notified in submission order on the shared stream.
    assert message_events == ["first", "second", "third"], message_events

    # The fused reply is delivered once to each central-stream subscriber.
    third_replies = [
        "".join(part.text for part in event.message.parts if isinstance(part, TextPart))
        for event in third_events
        if isinstance(event, AssistantCompleted)
    ]
    assert "handled first second and third" in third_replies, third_replies
    assert any(
        isinstance(event, AssistantCompleted)
        for event in second_events
    ), "central stream subscriber missed the merged reply"

    # Both queued messages were consumed by ONE model call after the fusion.
    assert llm.call_count == 2


@pytest.mark.asyncio
async def test_background_task_completion_reaches_tui_job_panel(foldin_app) -> None:
    """A completed background job must publish a terminal ``job_updated`` so
    the TUI task panel stops showing it as running.

    Regression: ``JobRegistry._finish`` only fired ``on_complete`` (a
    completion notice the TUI never applies); no terminal ``job_updated``
    reached live clients, so tasks stayed "running" forever."""

    ctx = await _open(foldin_app.state.manager,
        session_id="task-panel",
        thread_id="t",
        provider_name="default",
        workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=MockLLM(responses=[{"content": "hi"}]),
    )
    events = ctx.require(THREAD_EVENTS).subscribe()

    registry = ctx.require(JOBS)
    assert registry is not None
    start_shell = ctx.require(TOOLS).resolve("start_shell", include_disabled=True)
    assert start_shell is not None
    assert set(start_shell.parameters["properties"]) == {
        "command",
        "cwd",
        "name",
        "sandbox_permissions",
        "justification",
        "timeout_seconds",
    }
    started = await invoke_tool_function(start_shell, {"command": "echo done"})
    job_id = started.output.parts[0].text.removeprefix("Started ")
    await registry.wait([job_id])

    task_updates = []
    async with asyncio.timeout(1):
        while True:
            event = (await anext(events)).event
            if isinstance(event, JobUpdatedEvent):
                task_updates.append(event.view.state)
            if "succeeded" in task_updates:
                break
    assert "succeeded" in task_updates, task_updates
    assert "running" in task_updates, task_updates
    assert task_updates.index("running") < task_updates.index("succeeded"), task_updates


@pytest.mark.asyncio
async def test_background_job_failure_and_cancel_notices_are_consumed_once(
    foldin_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = MockLLM(responses=[
        {"content": "Failure acknowledged"}, {"content": "Cancellation acknowledged"},
        {"content": "Reviewed"}, {"content": "Done"},
    ])
    ctx = await _open(foldin_app.state.manager,
        session_id="job-terminal-states",
        thread_id="t",
        provider_name="default",
        workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    events = ctx.require(THREAD_EVENTS).subscribe()
    blocked_started = asyncio.Event()

    async def run(command: str, **_kwargs: object) -> ShellJobResult:
        if command == "fail":
            raise ShellCommandError("command failed", exit_code=7)
        if command == "block":
            blocked_started.set()
            await asyncio.Event().wait()
        ref = await _kwargs["artifacts"].put(ArtifactKind.TOOL_RESULT, b"completed")
        return ShellJobResult(ref, 0)

    monkeypatch.setattr("XBotv2.jobs.impl.shell.run_shell_command", run)
    start_shell = ctx.require(TOOLS).resolve("start_shell", include_disabled=True)
    assert start_shell is not None

    async def start(command: str) -> str:
        result = await invoke_tool_function(start_shell, {"command": command})
        return result.output.parts[0].text.removeprefix("Started ")

    async def wait_for_idle_turn(job_id: str):
        states = []
        completion = None
        ended = False
        async with asyncio.timeout(3):
            while not ended or completion is None:
                event = (await anext(events)).event
                if isinstance(event, JobUpdatedEvent) and event.view.id == job_id:
                    states.append(event.view.state)
                elif isinstance(event, JobCompletedEvent) and event.view.id == job_id:
                    completion = event.view.state
                elif isinstance(event, LoopTurnEnded):
                    ended = True
        return states, completion

    failed_id = await start("fail")
    failed, failure = await wait_for_idle_turn(failed_id)
    cancelled_id = await start("block")
    await asyncio.wait_for(blocked_started.wait(), timeout=3)
    await ctx.require(JOBS).cancel(cancelled_id)
    cancelled, cancellation = await wait_for_idle_turn(cancelled_id)

    assert failed[0] == cancelled[0] == "queued"
    assert failed[-1] == failure == "failed_running"
    assert cancelled[-1] == cancellation == "cancelled_running"
    assert failed.count("failed_running") == cancelled.count("cancelled_running") == 1
    assert len(ctx.require(INBOX)) == 0
    assert llm.call_count == 2
    assert [message.kind for message in ctx.require(LOOP_STATE).messages] == [
        "runtime_notice", "assistant", "runtime_notice", "assistant",
    ]

    await asyncio.wait_for(
        _collect(_runtime_command(ctx, "review jobs", "review-jobs")),
        timeout=3,
    )
    assert llm.call_count == 3
    await asyncio.wait_for(
        _collect(_runtime_command(ctx, "next turn", "next-turn")),
        timeout=3,
    )
    first, second = llm.request_history[-2:]
    assert second.messages[:len(first.messages)] == first.messages
    assert len(ctx.require(INBOX)) == 0
    assert [
        message.source for message in ctx.require(LOOP_STATE).messages
        if message.kind == "runtime_notice"
    ] == [failed_id, cancelled_id]


@pytest.mark.asyncio
async def test_shell_output_pages_are_continuable_through_shell_tools(
    foldin_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = await _open(foldin_app.state.manager,
        session_id="shell-output-pages",
        thread_id="t",
        provider_name="default",
        workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=MockLLM(responses=[{"content": "unused"}]),
    )
    jobs = ctx.require(JOBS)
    assert jobs is not None

    async def run(command: str, **_kwargs: object) -> ShellJobResult:
        payload = b"" if command == "emit empty" else b"abcdef"
        ref = await _kwargs["artifacts"].put(ArtifactKind.TOOL_RESULT, payload)
        return ShellJobResult(ref, 0)

    monkeypatch.setattr("XBotv2.jobs.impl.shell.run_shell_command", run)
    tools = ctx.require(TOOLS)
    start_shell = tools.resolve("start_shell", include_disabled=True)
    job_tool = tools.resolve("job", include_disabled=True)
    assert start_shell is not None and job_tool is not None

    started = await invoke_tool_function(start_shell, {"command": "emit output"})
    job_id = started.output.parts[0].text.removeprefix("Started ")
    empty_started = await invoke_tool_function(start_shell, {"command": "emit empty"})
    empty_id = empty_started.output.parts[0].text.removeprefix("Started ")
    waited = await jobs.wait([job_id, empty_id], mode="all", timeout=1)
    assert waited.reason == "ready" and not waited.pending
    job = jobs.get_or_none(job_id)
    assert job is not None and job.result is not None
    assert job.result.output_ref.kind.value == "tool_results"
    assert (await ctx.require("artifacts").read(job.result.output_ref)) == b"abcdef"

    first = await invoke_tool_function(job_tool,
        {"action": "read", "id": job_id, "max_bytes": 3},
    )
    second = await invoke_tool_function(job_tool,
        {"action": "read", "id": job_id, "cursor": 3, "max_bytes": 3},
    )
    assert isinstance(first, ToolSucceeded)
    assert isinstance(second, ToolSucceeded)
    assert json.loads(first.output.parts[0].text) == {
        "data": "abc",
        "next_cursor": 3,
        "eof": False,
        "truncated": True,
    }
    assert json.loads(second.output.parts[0].text) == {
        "data": "def",
        "next_cursor": None,
        "eof": True,
        "truncated": False,
    }

    empty_page = await invoke_tool_function(job_tool, {"action": "read", "id": empty_id})
    assert isinstance(empty_page, ToolSucceeded)
    assert json.loads(empty_page.output.parts[0].text) == {
        "data": "",
        "next_cursor": None,
        "eof": True,
        "truncated": False,
    }


@pytest.mark.asyncio
async def test_session_close_cancels_and_removes_owned_background_job(
    foldin_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = await _open(foldin_app.state.manager,
        session_id="job-session-close",
        thread_id="t",
        provider_name="default",
        workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=MockLLM(responses=[{"content": "unused"}]),
    )
    jobs = ctx.require(JOBS)
    assert jobs is not None
    command_started = asyncio.Event()
    command_cancelled = asyncio.Event()

    async def run(_command: str, **_kwargs: object) -> str:
        command_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            command_cancelled.set()
            raise

    monkeypatch.setattr("XBotv2.jobs.impl.shell.run_shell_command", run)
    start_shell = ctx.require(TOOLS).resolve("start_shell", include_disabled=True)
    assert start_shell is not None
    await invoke_tool_function(start_shell, {"command": "block"})
    await command_started.wait()

    await foldin_app.state.manager.close_session(
        "job-session-close",
    )

    assert command_cancelled.is_set()
    assert jobs.closing is True
    with pytest.raises(JobRegistryClosed):
        jobs.all()


@pytest.mark.asyncio
async def test_regenerate_publishes_the_replayed_input_once(foldin_app) -> None:
    from XBotv2.session.api.records import project_message

    runtime = await _open(foldin_app.state.manager,
        session_id="regenerate-events",
        thread_id="t",
        provider_name="default",
        workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=MockLLM(responses=[
            {"content": "first answer"},
            {"content": "replacement answer"},
        ]),
    )

    async def drain_turn(stream):
        events = []
        async for frame in stream:
            events.append(frame.event)
            if isinstance(frame.event, LoopTurnEnded):
                return events
        raise AssertionError("turn stream ended without a terminal event")

    first_stream = runtime.require(THREAD_EVENTS).subscribe()
    await runtime.require(AGENT_LOOP).send_message("original question", "original-request")
    await drain_turn(first_stream)
    await first_stream.aclose()

    replay_stream = runtime.require(THREAD_EVENTS).subscribe()
    await runtime.require(AGENT_LOOP).regenerate("regenerate-request")
    replay_events = await drain_turn(replay_stream)
    await replay_stream.aclose()

    published_inputs = [
        event.record.root
        for event in replay_events
        if isinstance(event, MessagePublishedEvent)
    ]
    assert [(record.id, record.content) for record in published_inputs] == [
        ("regenerate-request", "original question"),
    ]
    assert published_inputs == [
        project_message(message) for message in runtime.require(LOOP_STATE).messages
        if message.kind == "human_input"
    ]


@pytest.mark.asyncio
async def test_interrupted_turn_emits_one_cancel_terminal_and_runtime_recovers(
    foldin_app,
) -> None:
    runtime = await _open(foldin_app.state.manager,
        session_id="interrupt-recovery",
        thread_id="t",
        provider_name="default",
        workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=MockLLM(responses=[
            {
                "chunks": ["partial", " response"],
                "chunk_delay_ms": 500,
            },
            {"content": "recovered"},
        ]),
    )

    interrupted_stream = runtime.require(THREAD_EVENTS).subscribe()
    await runtime.require(AGENT_LOOP).send_message("interrupt me", "interrupt-request")
    async with asyncio.timeout(3):
        async for frame in interrupted_stream:
            if isinstance(frame.event, AssistantTextDelta):
                break
    assert await runtime.require(AGENT_LOOP).interrupt()
    interrupted = await asyncio.wait_for(drain(interrupted_stream), timeout=2)
    await interrupted_stream.aclose()

    terminals = [
        event.outcome
        for event in interrupted
        if isinstance(event, LoopTurnEnded)
    ]
    assert terminals == [TurnCancelled(reason="client_interrupt")]
    assert not runtime.require(AGENT_LOOP).busy
    assert runtime.require(AGENT_LOOP).pending_input_count == 0

    recovery_stream = runtime.require(THREAD_EVENTS).subscribe()
    await runtime.require(AGENT_LOOP).send_message("try again", "recovery-request")
    recovered = await asyncio.wait_for(drain(recovery_stream), timeout=2)
    await recovery_stream.aclose()
    assert any(
        isinstance(event, AssistantCompleted)
        and any(
            isinstance(part, TextPart) and part.text == "recovered"
            for part in event.message.parts
        )
        for event in recovered
    )


async def drain(stream):
    events = []
    async for frame in stream:
        events.append(frame.event)
        if isinstance(frame.event, LoopTurnEnded):
            return events
    raise AssertionError("turn stream ended without a terminal event")

@pytest.mark.asyncio
async def test_close_before_turn_start_preserves_runtime_input_without_terminal(foldin_app):
    from XBotv2.agentloop.api.contracts import InboxItem, InboxTarget, RuntimeInput
    from XBotv2.agentloop.api.events import Events
    from XBotv2.agentloop.api.storage import ARCHIVE
    from XBotv2.core.api.messages import RuntimeNoticeMessage

    manager = foldin_app.state.manager
    options = dict(
        session_id="pre-start-close", thread_id="t", provider_name="default",
        workspace_root=str(foldin_app.state.paths.data_dir), no_plugins=True,
        llm_override=MockLLM(responses=[{"content": "done"}]),
    )
    runtime = await _open(manager, **options)
    entered = asyncio.Event()

    async def block_input(event):
        entered.set()
        await asyncio.Event().wait()

    runtime.on(Events.ON_TURN_INPUT, block_input)
    stream = runtime.require(THREAD_EVENTS).subscribe()

    async def collect():
        return [frame.event async for frame in stream]

    frames = asyncio.create_task(collect())
    await runtime.require(AGENT_LOOP).submit_input(
        InboxItem(
            id="runtime-before-start", target=InboxTarget.NEXT_STEP,
            input=RuntimeInput(source="test", event="notice", content="preserved"),
        ),
        wake=True,
    )
    await asyncio.wait_for(entered.wait(), 3)
    await manager.close_session("pre-start-close", reason="client_disconnected")
    events = await asyncio.wait_for(frames, 3)
    assert not any(isinstance(event, LoopTurnEnded) for event in events)

    archive = runtime.root.require(ARCHIVE)
    item, state = await archive.input_for_id("pre-start-close", "t", "runtime-before-start")
    assert item.input.content == "preserved"
    assert state.status == "pending"

    options["llm_override"] = MockLLM(responses=[{"content": "done"}])
    resumed = await _open(manager, mode="resume", **options)
    async with asyncio.timeout(5):
        while resumed.require(AGENT_LOOP).busy or resumed.require(AGENT_LOOP).pending_inputs():
            await asyncio.sleep(0.001)
    messages = await resumed.require(ARCHIVE).surface("pre-start-close", "t")
    assert sum(
        isinstance(item, RuntimeNoticeMessage) and item.id == "runtime-before-start"
        for item in messages
    ) == 1


@pytest.mark.asyncio
async def test_queued_user_and_explicit_runtime_wakes_drain_in_order(foldin_app):
    """Explicit wake requests survive coalescing while a turn owns the lock."""
    from XBotv2.agentloop.api.contracts import InboxItem, RuntimeInput
    from XBotv2.agentloop.api.outputs import ExecutionEnded
    from XBotv2.core.api.domain import InboxTarget

    llm = MockLLM(responses=[
        {"tool_calls": [{"id": "wait", "name": "wait_for_release", "args": {"value": "x"}}]},
        *({"content": f"answer {index}"} for index in range(5)),
    ])
    ctx = await _open(
        foldin_app.state.manager, session_id="queue-wakes", thread_id="t",
        provider_name="default", workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True, llm_override=llm,
    )
    loop = ctx.require(AGENT_LOOP)
    started, release = asyncio.Event(), asyncio.Event()

    async def wait_for_release(value: str) -> str:
        started.set()
        await release.wait()
        return value

    ctx.require(PERMISSIONS).grant_once("wait_for_release", {})
    ctx.require(TOOLS).register(Tool.from_function(wait_for_release), owner=ctx)
    ctx.require(TOOLS).restrict(AllTools())
    stream = ctx.require(THREAD_EVENTS).subscribe()
    try:
        await loop.send_message("first", "first")
        await asyncio.wait_for(started.wait(), 5)
        await loop.send_message("queued one", "q1", delivery="queue")
        await loop.send_message("queued two", "q2", delivery="queue")
        for identity in ("runtime-1", "runtime-2"):
            await loop.submit_input(InboxItem(
                id=identity, target=InboxTarget.NEXT_TURN,
                input=RuntimeInput(source="test", event="task", content=identity),
            ), wake=True)
        release.set()
        completed = []
        async with asyncio.timeout(10):
            while len(completed) < 5:
                event = (await anext(stream)).event
                if isinstance(event, ExecutionEnded):
                    completed.append(event.execution.input_ids)
        assert completed == [("first",), ("q1",), ("q2",), ("runtime-1",), ("runtime-2",)]
        assert llm.call_count == 6
        assert loop.pending_input_count == 0
        boundaries = ("first", "q1", "q2", "runtime-1", "runtime-2")
        assert ctx.require(LOOP_STATE).history.turn_starts() == boundaries
    finally:
        release.set()
        await stream.aclose()

    manager = foldin_app.state.manager
    await manager.close_session("queue-wakes", reason="client_disconnected")
    reopened = await _open(
        manager, mode="resume", session_id="queue-wakes", thread_id="t",
        provider_name="default", workspace_root=str(foldin_app.state.paths.data_dir),
        no_plugins=True, llm_override=MockLLM(responses=[]),
    )
    assert reopened.require(LOOP_STATE).history.turn_starts() == boundaries
