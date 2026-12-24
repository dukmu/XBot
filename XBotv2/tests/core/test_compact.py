from XBotv2.tests.runtime import engine_of
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.agentloop.impl.context_builder import ContextBuilder
"""Compaction preserves typed history boundaries and bounded summaries."""

import asyncio
from pathlib import Path
import pytest
from XBotv2.agentloop.api.contracts import HumanInput, InboxItem
from XBotv2.agentloop.api.outputs import LoopError, ToolCompleted
from XBotv2.agentloop.api.events import Events, ModelRequestReady
from XBotv2.tests.runtime import thread_scope
from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.commands.api.contracts import EXECUTE_COMMAND, ExecuteCommand
from XBotv2.compact.impl.history import compact_prefix_ends, compaction_cuts, history_chars, recent_user_inputs
from XBotv2.compact.api.events import PRE_COMPACT
from XBotv2.compact.api.protocol import COMPACTION_STATUS_SLOT, CompactionCompleted, CompactionFailed
from XBotv2.compact.impl.summary import compacted_message, normalize_summary, strip_summary_heading, summary_request
from XBotv2.core.api.artifacts import ArtifactKind, ArtifactRef
from XBotv2.core.api.domain import (
    InboxTarget,
    LengthLimitedStop,
    MessageId,
    ProviderMeasured,
    ProviderError,
    ToolCallId,
    ToolTiming,
    TransactionAborted,
    TransactionEnded,
    TransactionRef,
    TransactionStarted,
)
from XBotv2.core.api.tokens import (
    context_token_limit,
    estimate_messages_tokens,
    estimate_model_request_tokens,
)
from XBotv2.core.api.history import DurableEventRecorded
from XBotv2.core.api.messages import (
    AssistantMessage,
    CompactionSummaryMessage,
    HumanInputMessage,
    ToolMessage,
)
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import ProviderTool, ProviderUser
from XBotv2.core.api.stream import ModelFailed
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.tools import ToolCall, ToolCallRef, ToolOutput, ToolSucceeded
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.session.api.snapshot import thread_snapshot


async def _surface(scope):
    session = scope.require(LOOP_STATE).session
    return await scope.root.require(ARCHIVE).surface(session.session_id, session.thread_id)


async def _trajectory(scope):
    session = scope.require(LOOP_STATE).session
    return (await scope.root.require(ARCHIVE).trajectory_page(
        session.session_id, session.thread_id, limit=100
    )).page.items


def _is_summary_request(request):
    return any(
        isinstance(part, TextPart) and part.text.startswith("<summary_request>")
        for part in request.messages[-1].parts
    )


class MeasuredMockLLM(MockLLM):
    def to_response(self, response):
        result = super().to_response(response)
        if (tokens := response.get("context_tokens")) is not None:
            return result.model_copy(update={"observed_context": ProviderMeasured(tokens=tokens)})
        return result


def _human(index: int, text: str) -> HumanInputMessage:
    return HumanInputMessage(
        id=MessageId(f"message-{index}"),
        parts=(TextPart(text=text),),
    )


async def _externalized_tool_message(store, text: str = "bounded provider preview") -> ToolMessage:
    """One tool message whose complete result lives in the ArtifactStore."""
    ref = await store.put(
        ArtifactKind.TOOL_RESULT,
        b"the complete original tool result",
        media_type="text/plain; charset=utf-8",
        name="original-tool-result.txt",
        suffix=".txt",
    )
    return ToolMessage(
        id=MessageId("message-tool"),
        call=ToolCallRef(id=ToolCallId("call-1"), name="read"),
        outcome=ToolSucceeded(output=ToolOutput(
            parts=(TextPart(text=text),),
            artifacts=(ref,),
        )),
        timing=ToolTiming(duration_ms=1),
    )


def test_compaction_prefix_retains_requested_recent_turns():
    messages = tuple(_human(index, f"turn {index}") for index in range(4))
    starts = tuple(message.id for message in messages)
    assert compact_prefix_ends(messages, starts, keep_recent_turns=2) == {1, 2}
    assert not compact_prefix_ends(messages, starts, keep_recent_turns=4)
    assert history_chars(messages) == sum(len(f"turn {index}") for index in range(4))


def test_in_turn_steering_keeps_the_recent_turn_boundary():
    messages = (
        _human(0, "older work"),
        _human(1, "review the release"),
        _human(2, "exclude unknown owners").model_copy(update={"steering": True}),
    )
    assert compact_prefix_ends(messages, (messages[0].id, messages[1].id), keep_recent_turns=1) == {1}


def test_assistant_steps_do_not_count_as_user_turns():
    def assistant(step):
        return AssistantMessage.model_construct(id=MessageId(f"step-{step}"), parts=())

    messages = (
        _human(0, "first turn"),
        *(assistant(step) for step in range(4)),
        _human(1, "second turn"),
        assistant(4),
    )
    starts = (messages[0].id, messages[5].id)
    assert not compact_prefix_ends(messages, starts, keep_recent_turns=4)
    assert compact_prefix_ends(messages, starts, keep_recent_turns=1) == {5}


def test_compaction_prefix_requires_at_least_one_recent_turn():
    with pytest.raises(ValueError, match=">= 1"):
        compact_prefix_ends((_human(1, "one"),), (), keep_recent_turns=0)


def test_summary_normalization_removes_heading_and_keeps_full_text():
    assert strip_summary_heading("## Conversation Summary\nbody") == "body"
    # The summary is never truncated: an overlong answer is kept verbatim so
    # no evidence is lost, and length stays a prompt-level instruction.
    overlong = "## Conversation Summary\n" + "a" * 100
    assert normalize_summary(overlong) == "a" * 100
    with pytest.raises(RuntimeError, match="empty"):
        normalize_summary("  ")


def test_summary_request_is_provider_typed_and_does_not_mutate_history():
    message = _human(1, "important decision")
    request = summary_request((message,), max_chars=500, compiler=ContextBuilder())
    assert isinstance(request[0], ProviderUser)
    assert isinstance(request[-1], ProviderUser)
    assert request[-1].parts[0].text.startswith("<summary_request>")
    assert message.parts[0].text == "important decision"


def test_summary_request_compiles_only_the_prefix_that_can_fit(monkeypatch):
    compiler = ContextBuilder()
    compile_history = compiler.compile_history
    compiled = []

    def observe(message):
        compiled.append(message.id)
        return compile_history(message)

    monkeypatch.setattr(compiler, "compile_history", observe)
    entry = "a" * 30_000
    history = [_human(index, entry) for index in range(100)]
    request = summary_request(history, max_chars=500, compiler=compiler, max_input_tokens=447_232)

    assert 400_000 < estimate_messages_tokens(request) <= 447_232
    assert len(compiled) == len(request)
    assert len(compiled) < len(history) // 2


async def test_summary_request_resolves_tool_artifacts_through_the_store(artifact_store):
    message = await _externalized_tool_message(artifact_store)

    request = summary_request(
        (message,),
        max_chars=500,
        compiler=ContextBuilder(artifact_store),
    )

    tool = next(item for item in request if isinstance(item, ProviderTool))
    prompt = "".join(part.text for part in tool.parts if isinstance(part, TextPart))
    path = artifact_store.model_path(message.outcome.output.artifacts[0])
    assert path in prompt
    assert 'name="original-tool-result.txt"' in prompt
    assert "Use filesystem or shell tools" in prompt
    # The summary input keeps the bounded preview, never the full original.
    assert "the complete original tool result" not in prompt
    assert "bounded provider preview" in prompt


def test_summary_request_requires_a_store_for_artifact_bearing_history():
    ref = ArtifactRef(
        id="tool_results/unresolvable.txt",
        media_type="text/plain",
        name="original-tool-result.txt",
        kind=ArtifactKind.TOOL_RESULT,
        size=1,
    )
    message = ToolMessage(
        id=MessageId("message-tool"),
        call=ToolCallRef(id=ToolCallId("call-1"), name="read"),
        outcome=ToolSucceeded(output=ToolOutput(
            parts=(TextPart(text="preview"),),
            artifacts=(ref,),
        )),
        timing=ToolTiming(duration_ms=1),
    )

    with pytest.raises(RuntimeError, match="ArtifactStore for tool outputs"):
        summary_request((message,), max_chars=500, compiler=ContextBuilder())


def test_compacted_message_has_its_own_canonical_kind_and_identity():
    message = compacted_message("kept facts", reason="manual")
    repeated = compacted_message("kept facts", reason="manual")
    assert isinstance(message, CompactionSummaryMessage)
    assert message.id.startswith("summary-")
    assert repeated.id != message.id
    assert message.summary == "kept facts"


async def _run_turn(engine, content: str) -> None:
    item = InboxItem(
        target=InboxTarget.NEXT_TURN,
        input=HumanInput(content=content),
    )
    [event async for event in engine.run_turn(item)]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_usage,fail_observer", [(False, False), (True, False), (True, True)])
async def test_compact_command_runs_through_application_and_persists_summary(
    temp_data_dir, temp_workspace, with_usage, fail_observer,
):
    from XBotv2.compact.api.events import POST_COMPACT
    from XBotv2.llm.api.contracts import AUXILIARY_USAGE_OBSERVED
    from XBotv2.session.api.contracts import HISTORY_CHANGED

    provider = MockLLM(responses=[
        {"content": "First answer"},
        {"content": "Second answer"},
        {
            "content": "The user is researching X. Keep decision Y.",
            "usage_metadata": {"input_tokens": 17},
        },
    ])
    options = dict(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[
            {"id": "usage", "disabled": not with_usage},
            {"id": "compact", "config": {"automatic": False, "keep_recent_turns": 1}},
        ],
    )
    application = await thread_scope(**options)
    compact_service = application.compact
    commands = application.commands
    tools = engine_of(application).tools
    runtime_events = []
    observations = []
    changes = []
    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        application.on(AUXILIARY_USAGE_OBSERVED, observations.append)
        assert application.has("usage") is with_usage
        assert application.commands.get("compact") is not None
        await _run_turn(engine_of(application), "Research X")
        await _run_turn(engine_of(application), "Remember decision Y")
        application.on(HISTORY_CHANGED, changes.append)
        if fail_observer:
            def fail_after_commit(_event):
                raise RuntimeError("compaction observer failed")

            application.on(POST_COMPACT, fail_after_commit)
        await application.require(LOOP_STATE).history.record(
            TransactionStarted(transaction=TransactionRef(
                kind="compaction", id="orphaned-compaction"
            )),
            durable=True,
        )

        result = await application.serial(
            EXECUTE_COMMAND.name,
            ExecuteCommand(command="compact", kind="server", raw_args=""),
        )

        assert result.status == "ok", result.message
        history = engine_of(application).messages
        summaries = [item for item in history if isinstance(item, CompactionSummaryMessage)]
        assert len(summaries) == 1
        assert "decision Y" in summaries[0].summary
        assert [item.parts[0].text for item in history if isinstance(item, HumanInputMessage)] == [
            "Remember decision Y",
        ]
        assert provider.call_count == 3
        previous, summary_request = provider.request_history[-2:]
        assert _is_summary_request(summary_request)
        assert summary_request.tools == previous.tools and previous.tools
        prefix = summary_request.messages[:-1]
        assert prefix == previous.messages[:len(prefix)]
        assert all(actual is expected for actual, expected in zip(prefix, previous.messages))
        assert [item.observation.purpose.owner for item in observations] == ["compact"]
        if with_usage:
            assert application.usage.snapshot().total_counters.input == 17
        assert await _surface(application) == tuple(history)
        assert any(event.operation.startswith("compact:") for event in changes)
        assert await application.require(LOOP_STATE).history.open_transactions("compaction") == frozenset()
    finally:
        await application.root.close()
    assert any(isinstance(event, CompactionCompleted) for event in runtime_events)
    assert compact_service.diagnostics()["compactions"] == 0
    assert commands.get("compact") is None
    assert "compact" not in tools.names()


@pytest.mark.asyncio
async def test_resumed_compact_reuses_the_committed_request_prefix(temp_data_dir, temp_workspace):
    options = dict(
        paths=RuntimePaths.from_data_dir(temp_data_dir), session_id="compact-reopened",
        workspace_root=temp_workspace, extra_plugins=[
            {"id": "compact", "config": {"automatic": False, "keep_recent_turns": 4}},
        ],
    )
    provider = MockLLM(responses=[{"content": "First"}, {"content": "Second"}])
    application = await thread_scope(**options, llm_override=provider)
    try:
        await _run_turn(engine_of(application), "Older decision and evidence")
        await _run_turn(engine_of(application), "Keep this recent turn")
        previous = provider.request_history[-1]
        assert previous.tools
    finally:
        await application.root.close()

    summary_model = MockLLM(responses=[{"content": "Keep the older decision."}])
    reopened = await thread_scope(**options, llm_override=summary_model, mode="resume")
    try:
        result = await reopened.serial(
            EXECUTE_COMMAND.name, ExecuteCommand(command="compact", kind="server", raw_args=""),
        )
        assert result.status == "ok", result.message
        assert result.message.startswith("Replaced 2 messages")
        summary_request = summary_model.request_history[0]
        assert _is_summary_request(summary_request)
        assert summary_request.tools == previous.tools
        assert summary_request.messages[:-1] == previous.messages[:len(summary_request.messages) - 1]
    finally:
        await reopened.root.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["provider_error", "incomplete_summary"])
async def test_compact_command_failure_preserves_live_and_persisted_history(
    temp_data_dir, temp_workspace, caplog, failure,
):
    class CompactResponseMock(MockLLM):
        def to_response(self, payload):
            response = super().to_response(payload)
            if payload.get("incomplete"):
                return response.model_copy(update={"stop": LengthLimitedStop(limit_kind="output_tokens")})
            return response

    responses = [
        {"content": "First answer"},
        {"content": "Second answer"},
    ]
    if failure == "incomplete_summary":
        responses.append({"content": "Partial summary", "incomplete": True})
    provider = CompactResponseMock(responses=responses)
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-failure-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[{
            "id": "compact",
            "config": {"automatic": False, "keep_recent_turns": 1},
        }],
    )
    try:
        await _run_turn(engine_of(application), "Research X")
        await _run_turn(engine_of(application), "Remember decision Y")
        before = tuple(engine_of(application).messages)
        durable_before = await _surface(application)

        result = await application.serial(
            EXECUTE_COMMAND.name,
            ExecuteCommand(command="compact", kind="server", raw_args=""),
        )

        assert result.status == "error"
        assert "compaction.failed" in caplog.text
        assert "compact-failure-e2e" in caplog.text
        if failure == "incomplete_summary":
            assert "length_limited" in result.message
        assert tuple(engine_of(application).messages) == before
        assert await _surface(application) == durable_before
        assert not any(
            isinstance(item, CompactionSummaryMessage)
            for item in engine_of(application).messages
        )
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_cancelled_compact_command_publishes_failure_and_aborts_transaction(
    temp_data_dir, temp_workspace
):
    provider = MockLLM(responses=[
        {"content": "First answer"},
        {"content": "Second answer"},
    ])
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-cancelled-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[{
            "id": "compact",
            "config": {"automatic": False, "keep_recent_turns": 1},
        }],
    )
    runtime_events = []
    summary_started = asyncio.Event()

    async def blocked_summary(_request):
        summary_started.set()
        await asyncio.Event().wait()
        yield  # Keep this an async iterator; cancellation must reach its await.

    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        await _run_turn(engine_of(application), "Research X")
        await _run_turn(engine_of(application), "Remember decision Y")
        history_before = tuple(engine_of(application).messages)
        durable_before = await _surface(application)
        provider.astream = blocked_summary

        command = asyncio.create_task(application.serial(
            EXECUTE_COMMAND.name,
            ExecuteCommand(command="compact", kind="server", raw_args=""),
        ))
        await asyncio.wait_for(summary_started.wait(), timeout=2)
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command

        assert tuple(engine_of(application).messages) == history_before
        assert await _surface(application) == durable_before
        assert await application.require(LOOP_STATE).history.open_transactions(
            "compaction"
        ) == frozenset()
        trajectory_items = await _trajectory(application)
        transaction_ends = [
            item.event
            for item in trajectory_items
            if isinstance(item, DurableEventRecorded)
            and isinstance(item.event, TransactionEnded)
            and item.event.transaction.kind == "compaction"
        ]
        assert transaction_ends
        assert isinstance(transaction_ends[-1].outcome, TransactionAborted)
        assert transaction_ends[-1].outcome.reason == "cancelled"
        assert any(isinstance(event, CompactionFailed) for event in runtime_events)
        failure = next(
            event for event in runtime_events if isinstance(event, CompactionFailed)
        )
        assert failure.message == "Compaction cancelled."
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_cancelled_precompact_listener_publishes_failure_and_aborts_transaction(
    temp_data_dir, temp_workspace
):
    provider = MockLLM(responses=[
        {"content": "First answer"},
        {"content": "Second answer"},
        {"content": "Summary ready for listener"},
    ])
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-precommit-cancelled-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[{
            "id": "compact",
            "config": {"automatic": False, "keep_recent_turns": 1},
        }],
    )
    runtime_events = []
    listener_started = asyncio.Event()

    async def wait_before_commit(_event):
        listener_started.set()
        await asyncio.Event().wait()

    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        application.on(PRE_COMPACT, wait_before_commit)
        await _run_turn(engine_of(application), "Research X")
        await _run_turn(engine_of(application), "Remember decision Y")
        live_before = tuple(engine_of(application).messages)
        durable_before = await _surface(application)

        command = asyncio.create_task(application.serial(
            EXECUTE_COMMAND.name,
            ExecuteCommand(command="compact", kind="server", raw_args=""),
        ))
        await asyncio.wait_for(listener_started.wait(), timeout=2)
        opened = await thread_snapshot(application, include_history=False)
        assert opened.status_slots[COMPACTION_STATUS_SLOT] == "running"
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
        opened = await thread_snapshot(application, include_history=False)
        assert COMPACTION_STATUS_SLOT not in opened.status_slots

        failures = [
            event for event in runtime_events
            if isinstance(event, CompactionFailed)
        ]
        assert len(failures) == 1
        assert failures[0].message == "Compaction cancelled."
        assert tuple(engine_of(application).messages) == live_before
        assert await _surface(application) == durable_before
        assert await application.require(LOOP_STATE).history.open_transactions(
            "compaction"
        ) == frozenset()
        trajectory_items = await _trajectory(application)
        transaction_ends = [
            item.event
            for item in trajectory_items
            if isinstance(item, DurableEventRecorded)
            and isinstance(item.event, TransactionEnded)
            and item.event.transaction.kind == "compaction"
        ]
        assert transaction_ends
        assert isinstance(transaction_ends[-1].outcome, TransactionAborted)
        assert transaction_ends[-1].outcome.reason == "cancelled"
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_cancelled_agent_compact_tool_preserves_history_and_aborts_transaction(
    temp_data_dir, temp_workspace
):
    provider = MockLLM(responses=[
        {"content": "First answer"},
        {
            "tool_calls": [{
                "id": "compact-call-before-cancel",
                "name": "compact",
                "args": {},
            }],
        },
    ])
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-tool-cancelled-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[{
            "id": "compact",
            "config": {"automatic": False, "keep_recent_turns": 1},
        }],
    )
    runtime_events = []
    summary_started = asyncio.Event()

    async def wait_on_summary(request):
        if _is_summary_request(request):
            summary_started.set()
            await asyncio.Event().wait()
        async for event in original_astream(request):
            yield event

    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        await _run_turn(engine_of(application), "Earlier work " + "x" * 100)
        original_astream = provider.astream
        provider.astream = wait_on_summary

        observed_events = []

        async def run_tool_turn():
            async for event in engine_of(application).run_turn(InboxItem(
                target=InboxTarget.NEXT_TURN,
                input=HumanInput(content="Compact this conversation"),
            )):
                observed_events.append(event)

        turn = asyncio.create_task(run_tool_turn())
        await asyncio.wait_for(summary_started.wait(), timeout=2)

        compact_result = next(
            event for event in observed_events
            if isinstance(event, ToolCompleted)
            and event.execution.message.call.name == "compact"
        )
        assert isinstance(compact_result.execution.message.outcome, ToolSucceeded)
        live_before_cancel = tuple(engine_of(application).messages)
        durable_before_cancel = (
            await _surface(application)
        )
        assert not any(
            isinstance(message, CompactionSummaryMessage)
            for message in live_before_cancel
        )

        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn

        assert tuple(engine_of(application).messages) == live_before_cancel
        assert (
            await _surface(application)
            == durable_before_cancel
        )
        assert await application.require(LOOP_STATE).history.open_transactions(
            "compaction"
        ) == frozenset()
        trajectory_items = await _trajectory(application)
        transaction_ends = [
            item.event
            for item in trajectory_items
            if isinstance(item, DurableEventRecorded)
            and isinstance(item.event, TransactionEnded)
            and item.event.transaction.kind == "compaction"
        ]
        assert transaction_ends
        assert isinstance(transaction_ends[-1].outcome, TransactionAborted)
        assert transaction_ends[-1].outcome.reason == "cancelled"
        failures = [
            event for event in runtime_events
            if isinstance(event, CompactionFailed)
        ]
        assert len(failures) == 1
        assert failures[0].message == "Compaction cancelled."
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_cancelled_automatic_compaction_preserves_history_and_aborts_transaction(
    temp_data_dir, temp_workspace
):
    paths = RuntimePaths.from_data_dir(temp_data_dir)
    provider = MeasuredMockLLM(responses=[
        {"content": "First answer"},
        {"content": "Second answer", "context_tokens": 7_000},
    ])
    plugin_overrides = [
        {
            "id": "llm",
            "config": {
                "default_provider": "test",
                "providers": {
                    "test": {
                        "protocol": "mock",
                        "default_model": "mock",
                        "models": [{
                            "model": "mock",
                            "max_context_tokens": 8192,
                            "max_output_tokens": 16,
                        }],
                    },
                },
            },
        },
        {
            "id": "compact",
            "config": {
                "automatic": True,
                "trigger_ratio": 0.01,
                "output_reservation": 1,
                "keep_recent_turns": 1,
            },
        },
    ]
    application = await thread_scope(
        paths=paths,
        session_id="compact-automatic-cancelled-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=plugin_overrides,
    )
    runtime_events = []
    summary_started = asyncio.Event()

    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        await _run_turn(engine_of(application), "Old context " + "x" * 150)
        await _run_turn(engine_of(application), "New context " + "y" * 150)

        original_astream = provider.astream

        async def wait_on_automatic_summary(request):
            if _is_summary_request(request):
                summary_started.set()
                await asyncio.Event().wait()
            async for event in original_astream(request):
                yield event

        provider.astream = wait_on_automatic_summary
        turn = asyncio.create_task(_run_turn(
            engine_of(application), "Cancel during automatic compaction"
        ))
        await asyncio.wait_for(summary_started.wait(), timeout=2)
        live_before_cancel = tuple(engine_of(application).messages)
        durable_before_cancel = (
            await _surface(application)
        )

        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn

        assert tuple(engine_of(application).messages) == live_before_cancel
        assert (
            await _surface(application)
            == durable_before_cancel
        )
        assert await application.require(LOOP_STATE).history.open_transactions(
            "compaction"
        ) == frozenset()
        trajectory_items = await _trajectory(application)
        transaction_ends = [
            item.event
            for item in trajectory_items
            if isinstance(item, DurableEventRecorded)
            and isinstance(item.event, TransactionEnded)
            and item.event.transaction.kind == "compaction"
        ]
        assert transaction_ends
        assert isinstance(transaction_ends[-1].outcome, TransactionAborted)
        assert transaction_ends[-1].outcome.reason == "cancelled"
        failures = [
            event for event in runtime_events
            if isinstance(event, CompactionFailed)
        ]
        assert len(failures) == 1
        assert failures[0].reason == "automatic"
        assert failures[0].automatic is True
        assert failures[0].message == "Compaction cancelled."
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_cancelled_context_overflow_compaction_preserves_history_and_aborts_transaction(
    temp_data_dir, temp_workspace
):
    class OverflowDuringSummaryMock(MockLLM):
        def __init__(self):
            super().__init__(responses=[
                {"content": "First answer"},
                {"content": "Second answer"},
            ])
            self.probe = {
                "agent_requests": 0,
                "block_summary": False,
                "summary_started": asyncio.Event(),
            }

        async def _astream_once(self, request):
            if not _is_summary_request(request):
                self.probe["agent_requests"] += 1
                if self.probe["agent_requests"] == 3:
                    yield ModelFailed(error=ProviderError(
                        code="context_length_exceeded",
                        message="The request exceeds the model context window.",
                        retryable=False,
                        category="context_overflow",
                    ))
                    return
            elif self.probe["block_summary"]:
                self.probe["summary_started"].set()
                await asyncio.Event().wait()
            async for event in super()._astream_once(request):
                yield event

    paths = RuntimePaths.from_data_dir(temp_data_dir)
    provider = OverflowDuringSummaryMock()
    plugin_overrides = [
        {
            "id": "llm",
            "config": {
                "default_provider": "test",
                "providers": {
                    "test": {
                        "protocol": "mock",
                        "default_model": "mock",
                        "models": [{
                            "model": "mock",
                            "max_context_tokens": 65536,
                            "max_output_tokens": 16,
                        }],
                    },
                },
            },
        },
        {
            "id": "compact",
            "config": {
                "automatic": True,
                "trigger_ratio": 1.0,
                "output_reservation": 0,
                "keep_recent_turns": 1,
            },
        },
    ]
    application = await thread_scope(
        paths=paths,
        session_id="compact-overflow-cancelled-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=plugin_overrides,
    )
    runtime_events = []

    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        await _run_turn(engine_of(application), "Old context " + "x" * 150)
        await _run_turn(engine_of(application), "New context " + "y" * 150)
        provider.probe["block_summary"] = True

        turn = asyncio.create_task(_run_turn(
            engine_of(application), "Cancel context-overflow recovery"
        ))
        await asyncio.wait_for(
            provider.probe["summary_started"].wait(), timeout=2
        )
        live_before_cancel = tuple(engine_of(application).messages)
        durable_before_cancel = (
            await _surface(application)
        )

        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn

        assert tuple(engine_of(application).messages) == live_before_cancel
        assert (
            await _surface(application)
            == durable_before_cancel
        )
        assert await application.require(LOOP_STATE).history.open_transactions(
            "compaction"
        ) == frozenset()
        trajectory_items = await _trajectory(application)
        transaction_ends = [
            item.event
            for item in trajectory_items
            if isinstance(item, DurableEventRecorded)
            and isinstance(item.event, TransactionEnded)
            and item.event.transaction.kind == "compaction"
        ]
        assert transaction_ends
        assert isinstance(transaction_ends[-1].outcome, TransactionAborted)
        assert transaction_ends[-1].outcome.reason == "cancelled"
        failures = [
            event for event in runtime_events
            if isinstance(event, CompactionFailed)
        ]
        assert len(failures) == 1
        assert failures[0].reason == "context-overflow"
        assert failures[0].automatic is True
        assert failures[0].message == "Compaction cancelled."
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_compact_listener_rejection_aborts_before_live_or_durable_commit(
    temp_data_dir, temp_workspace, tmp_path
):
    provider = MockLLM(responses=[
        {"content": "First answer"},
        {"content": "Second answer"},
        {"content": "This proposal should be rejected."},
    ])
    gate = tmp_path / "compact_gate"
    gate.mkdir()
    listener_marker = tmp_path / "compact-listener-called"
    (gate / "impl").mkdir()
    (gate / "impl" / "plugin.py").write_text(
        "from XBotv2.compact.api.events import PRE_COMPACT\n"
        "from pathlib import Path\n"
        "\n"
        "def mount_thread(ctx, config):\n"
        "    async def reject(_event):\n"
        f"        Path({str(listener_marker)!r}).write_text('called')\n"
        "        return 'policy denied compaction'\n"
        "    ctx.on(PRE_COMPACT, reject)\n"
        "mount_thread.inject = ()\n"
        "mount_thread.provide = ()\n"
        "mount_thread.Config = None\n",
        encoding="utf-8",
    )
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-rejected-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[tmp_path],
        llm_override=provider,
        extra_plugins=[{
            "id": "compact",
            "config": {"automatic": False, "keep_recent_turns": 1},
        }, {"id": "compact_gate", "name": "compact_gate.impl.plugin"}],
    )
    try:
        await _run_turn(engine_of(application), "Research X")
        await _run_turn(engine_of(application), "Remember decision Y")
        before = tuple(engine_of(application).messages)
        durable_before = await _surface(application)

        result = await application.serial(
            EXECUTE_COMMAND.name,
            ExecuteCommand(command="compact", kind="server", raw_args=""),
        )

        assert result.status == "error"
        assert listener_marker.read_text(encoding="utf-8") == "called"
        assert "rejected before commit" in result.message
        assert tuple(engine_of(application).messages) == before
        assert await _surface(application) == durable_before
        assert await application.require(LOOP_STATE).history.open_transactions(
            "compaction"
        ) == frozenset()
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_automatic_compaction_below_threshold_leaves_history_unchanged(
    temp_data_dir, temp_workspace, monkeypatch
):
    from XBotv2.agentloop.impl import engine as engine_module
    from XBotv2.core.api import tokens

    calls = []
    original_estimate = tokens.estimate_request_tokens

    def estimate(messages, tools=(), **kwargs):
        value = original_estimate(messages, tools, **kwargs)
        calls.append((messages, tools, value))
        return value

    monkeypatch.setattr(tokens, "estimate_request_tokens", estimate)
    monkeypatch.setattr(engine_module, "estimate_request_tokens", estimate)
    provider = MockLLM(responses=[
        {"content": "First answer"},
    ])
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-below-threshold-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[{
            "id": "compact",
            "config": {
                "automatic": True,
                "trigger_ratio": 1.0,
                "output_reservation": 0,
                "keep_recent_turns": 1,
            },
        }],
    )
    runtime_events = []
    estimates = []
    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        application.on(
            Events.MODEL_REQUEST_READY,
            lambda event: estimates.append(event.estimated_input_tokens),
        )
        await _run_turn(engine_of(application), "A short request")

        assert not any(
            isinstance(item, CompactionSummaryMessage)
            for item in engine_of(application).messages
        )
        assert not any(
            isinstance(event, (CompactionCompleted, CompactionFailed))
            for event in runtime_events
        )
        assert await _surface(application) == tuple(
            engine_of(application).messages
        )
        assert provider.call_count == 1
        request = provider.request_history[-1]
        main_calls = [call for call in calls if call[:2] == (request.messages, request.tools)]
        assert main_calls == [(request.messages, request.tools, original_estimate(request.messages, request.tools))]
        assert estimates == [main_calls[0][2]]
    finally:
        await application.root.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reported_tokens", [None, 70_565, 102_400])
async def test_automatic_compaction_uses_confirmed_context_at_the_configured_ratio(
    temp_data_dir,
    temp_workspace,
    reported_tokens,
    monkeypatch,
):
    from XBotv2.agentloop.impl import engine as engine_module

    estimate = engine_module.estimate_request_tokens

    def overestimate_follow_up(messages, tools, **kwargs):
        total = estimate(messages, tools, **kwargs)
        if any(
            isinstance(message, ProviderUser)
            and any(isinstance(part, TextPart) and part.text == "new turn content" for part in message.parts)
            for message in messages
        ):
            return 110_316
        return total

    monkeypatch.setattr(engine_module, "estimate_request_tokens", overestimate_follow_up)
    (Path(temp_workspace) / "AGENTS.md").write_text(
        "Follow this detailed workspace policy. " * 500,
        encoding="utf-8",
    )
    should_compact = reported_tokens == 102_400
    responses = [{"content": "first answer", "context_tokens": reported_tokens}]
    if should_compact:
        responses.append({"content": "summary of the first turn"})
    responses.append({"content": "second answer"})
    provider = MeasuredMockLLM(responses=responses)
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-built-request-budget",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[
            {
                "id": "llm",
                "config": {
                    "default_provider": "test",
                    "providers": {
                        "test": {
                            "protocol": "mock",
                            "default_model": "mock",
                            "models": [{
                                "model": "mock",
                                "max_context_tokens": 128_000,
                                "max_output_tokens": 32_768,
                            }],
                        },
                    },
                },
            },
            {
                "id": "caption",
                "config": {"auto": False, "allow_access": False},
            },
            {
                "id": "compact",
                "config": {
                    "automatic": True,
                    "trigger_ratio": 0.8,
                    "output_reservation": None,
                    "keep_recent_turns": 1,
                },
            },
        ],
    )
    ready_requests: list[ModelRequestReady] = []
    runtime_events = []
    try:
        application.on(
            Events.MODEL_REQUEST_READY,
            lambda event: ready_requests.append(event),
        )
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        await _run_turn(engine_of(application), "old turn " * 100)
        model = application.loop_state.metadata.value.runtime_selection.model
        context_limit = context_token_limit(
            model.context_window,
            trigger_ratio=0.8,
        )
        first_request_tokens = estimate_model_request_tokens(
            ready_requests[-1].request,
        )
        assert first_request_tokens < context_limit == 102_400

        next_input = _human(999, "new turn content")
        history_tokens = estimate_messages_tokens((
            *engine_of(application).messages,
            next_input,
        ))
        assert history_tokens < context_limit

        second_events = [event async for event in engine_of(application).run_turn(
            InboxItem(
                target=InboxTarget.NEXT_TURN,
                input=HumanInput(content="new turn content"),
            ),
        )]

        assert not [event for event in second_events if isinstance(event, LoopError)]
        compactions = [
            event for event in runtime_events
            if isinstance(event, CompactionCompleted)
        ]
        assert len(compactions) == int(should_compact)
        assert provider.call_count == 2 + int(should_compact)
        assert ready_requests[-1].estimated_input_tokens > context_limit
        if not should_compact:
            return
        metrics = compactions[0].metrics
        assert compactions[0].reason == "automatic"
        assert metrics.estimate_source == "provider_measured"
        assert metrics.context_tokens_before == context_limit == reported_tokens
        assert metrics.request_estimate > context_limit
        assert metrics.context_tokens_after_estimate < metrics.context_tokens_before
        assert len(ready_requests) == 3
        assert await _surface(application) == tuple(
            engine_of(application).messages
        )
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_automatic_compaction_is_triggered_before_request_and_survives_resume(
    temp_data_dir, temp_workspace
):
    paths = RuntimePaths.from_data_dir(temp_data_dir)
    provider = MeasuredMockLLM(responses=[
        {"content": "First answer"},
        {"content": "Second answer", "context_tokens": 7_000},
        {"content": "Keep the key decision: use the typed runtime boundary."},
        {"content": "Third answer"},
    ])
    plugin_overrides = [
        {
            "id": "llm",
            "config": {
                "default_provider": "test",
                "providers": {
                    "test": {
                        "protocol": "mock",
                        "default_model": "mock",
                        "models": [{
                            "model": "mock",
                            "max_context_tokens": 8192,
                            "max_output_tokens": 16,
                        }],
                    },
                },
            },
        },
        {
            "id": "compact",
            "config": {
                "automatic": True,
                "trigger_ratio": 0.01,
                "output_reservation": 1,
                "keep_recent_turns": 1,
            },
        },
    ]
    application = await thread_scope(
        paths=paths,
        session_id="compact-automatic-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=plugin_overrides,
    )
    try:
        await _run_turn(engine_of(application), "Old context " + "x" * 150)
        await _run_turn(engine_of(application), "New context " + "y" * 150)
        await _run_turn(engine_of(application), "Continue with the next request")

        summaries = [
            item for item in engine_of(application).messages
            if isinstance(item, CompactionSummaryMessage)
        ]
        assert len(summaries) == 1
        assert "typed runtime boundary" in summaries[0].summary
        assert provider.call_count == 4
        assert any(
            isinstance(part, TextPart)
            and "typed runtime boundary" in part.text
            for message in provider.request_history[-1].messages
            for part in message.parts
        )
        assert await _surface(application) == tuple(
            engine_of(application).messages
        )
    finally:
        await application.root.close()

    resumed = await thread_scope(
        paths=paths,
        mode="resume",
        session_id="compact-automatic-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=MockLLM(responses=[]),
        extra_plugins=plugin_overrides,
    )
    try:
        summaries = [
            item for item in engine_of(resumed).messages
            if isinstance(item, CompactionSummaryMessage)
        ]
        assert len(summaries) == 1
        assert "typed runtime boundary" in summaries[0].summary
    finally:
        await resumed.root.close()


@pytest.mark.asyncio
async def test_automatic_summary_failure_preserves_the_full_live_and_durable_history(
    temp_data_dir, temp_workspace
):
    provider = MeasuredMockLLM(responses=[
        {"content": "First answer", "context_tokens": 7_000},
        {"content": ""},
    ])
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-automatic-failure-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[
            {
                "id": "llm",
                "config": {
                    "default_provider": "test",
                    "providers": {
                        "test": {
                            "protocol": "mock",
                            "default_model": "mock",
                            "models": [{
                                "model": "mock",
                                "max_context_tokens": 8192,
                                "max_output_tokens": 16,
                            }],
                        },
                    },
                },
            },
            {
                "id": "compact",
                "config": {
                    "automatic": True,
                    "trigger_ratio": 0.01,
                    "output_reservation": 1,
                    "keep_recent_turns": 1,
                },
            },
        ],
    )
    try:
        await _run_turn(engine_of(application), "Old context " + "x" * 150)
        before = tuple(engine_of(application).messages)
        durable_before = await _surface(application)

        events = [event async for event in engine_of(application).run_turn(InboxItem(
            target=InboxTarget.NEXT_TURN, input=HumanInput(content="Continue after summary failure"),
        ))]
        failure = next(event for event in events if isinstance(event, LoopError))
        assert failure.code == "compaction_failed" and "empty summary" in failure.message
        live = tuple(engine_of(application).messages)
        assert live[:-1] == before == durable_before
        assert await _surface(application) == live
        assert live[-1].parts[0].text == "Continue after summary failure"
        assert provider.call_count == 2
    finally:
        await application.root.close()


@pytest.mark.parametrize("overflow_count,output_started", [(1, False), (2, False), (1, True)])
@pytest.mark.asyncio
async def test_provider_context_overflow_recovery_retries_at_most_once(
    temp_data_dir, temp_workspace, overflow_count, output_started
):
    class OverflowMock(MockLLM):
        def __init__(self):
            super().__init__(responses=[
                {"content": "First answer"},
                {"content": "Second answer"},
                {"content": "Retain the key decision: typed boundaries."},
                {"content": "Recovered after context overflow"},
            ])
            self.probe = {"agent_request_count": 0, "overflow_request": None}

        async def _astream_once(self, request):
            if not _is_summary_request(request):
                self.probe["agent_request_count"] += 1
                if 3 <= self.probe["agent_request_count"] < 3 + overflow_count:
                    if self.probe["overflow_request"] is None:
                        self.probe["overflow_request"] = request
                    if output_started:
                        from XBotv2.core.api.stream import TextDelta

                        yield TextDelta(text="Partial answer")
                    yield ModelFailed(error=ProviderError(
                        code="context_length_exceeded",
                        message="The request exceeds the model context window.",
                        retryable=False,
                        category="context_overflow",
                    ))
                    return
            async for event in super()._astream_once(request):
                yield event

    paths = RuntimePaths.from_data_dir(temp_data_dir)
    provider = OverflowMock()
    plugin_overrides = [
        {
            "id": "llm",
            "config": {
                "default_provider": "test",
                "providers": {
                    "test": {
                        "protocol": "mock",
                        "default_model": "mock",
                        "models": [{
                            "model": "mock",
                            "max_context_tokens": 65536,
                            "max_output_tokens": 16,
                        }],
                    },
                },
            },
        },
        {
            "id": "compact",
            "config": {
                "automatic": True,
                "trigger_ratio": 1.0,
                "output_reservation": 0,
                "keep_recent_turns": 1,
            },
        },
    ]
    application = await thread_scope(
        paths=paths,
        session_id="compact-context-overflow-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=plugin_overrides,
    )
    runtime_events = []
    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        await _run_turn(engine_of(application), "Old context " + "x" * 150)
        await _run_turn(engine_of(application), "New context " + "y" * 150)
        recovered = overflow_count == 1 and not output_started
        if recovered:
            await _run_turn(engine_of(application), "Recover this request after overflow")
        else:
            events = [
                event async for event in engine_of(application).run_turn(InboxItem(
                    target=InboxTarget.NEXT_TURN,
                    input=HumanInput(content="Propagate a repeated context overflow"),
                ))
            ]
            failures = [event for event in events if isinstance(event, LoopError)]
            assert len(failures) == 1
            assert failures[0].exception_type == "ProviderFailure"
            assert failures[0].message == (
                "The request exceeds the model context window."
            )

        summaries = [
            item for item in engine_of(application).messages
            if isinstance(item, CompactionSummaryMessage)
        ]
        assert len(summaries) == (0 if output_started else 1)
        assert provider.probe["overflow_request"] is not None
        assert provider.probe["agent_request_count"] == (3 if output_started else 4)
        if recovered:
            assert any(
                isinstance(part, TextPart)
                and "typed boundaries" in part.text
                for message in provider.request_history[-1].messages
                for part in message.parts
            )
            assert any(
                isinstance(part, TextPart)
                and part.text == "Recovered after context overflow"
                for part in engine_of(application).messages[-1].parts
            )
        else:
            assert isinstance(engine_of(application).messages[-1], HumanInputMessage)
            assert engine_of(application).messages[-1].parts[0].text == (
                "Propagate a repeated context overflow"
            )
        completed = [
            event for event in runtime_events
            if isinstance(event, CompactionCompleted)
        ]
        if output_started:
            assert not completed
        else:
            assert len(completed) == 1
            assert completed[0].reason == "context-overflow"
            assert completed[0].metrics.request_estimate == estimate_model_request_tokens(
                provider.probe["overflow_request"]
            )
        assert await _surface(application) == tuple(
            engine_of(application).messages
        )
    finally:
        await application.root.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("another_step", [False, True])
async def test_automatic_summary_provider_failure_continues_with_original_request(
    temp_data_dir, temp_workspace, another_step
):
    class SummaryFailureMock(MeasuredMockLLM):
        def __init__(self):
            super().__init__(responses=[
                {"content": "First answer"},
                {"content": "Second answer", "context_tokens": 7_000},
                *([{"tool_calls": [{"name": "discover_tools", "args": {}}], "context_tokens": 7000},
                   {"content": "Summary after recovery"}] if another_step else []),
                {"content": "Original request continued after failure"},
            ])
            self.probe = {"fail_next_summary": False, "summary_failure": None}

        async def _astream_once(self, request):
            if _is_summary_request(request) and self.probe["fail_next_summary"]:
                self.probe["fail_next_summary"] = False
                self.probe["summary_failure"] = request
                yield ModelFailed(error=ProviderError(
                    code="summary_unavailable",
                    message="The summary provider is unavailable.",
                    retryable=False,
                    category="transport",
                ))
                return
            async for event in super()._astream_once(request):
                yield event

    provider = SummaryFailureMock()
    runtime_events = []
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-summary-provider-failure-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[
            {
                "id": "llm",
                "config": {
                    "default_provider": "test",
                    "providers": {
                        "test": {
                            "protocol": "mock",
                            "default_model": "mock",
                            "models": [{
                                "model": "mock",
                                "max_context_tokens": 8192,
                                "max_output_tokens": 16,
                            }],
                        },
                    },
                },
            },
            {
                "id": "compact",
                "config": {
                    "automatic": True,
                    "trigger_ratio": 0.01,
                    "output_reservation": 1,
                    "keep_recent_turns": 1,
                },
            },
        ],
    )
    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        await _run_turn(engine_of(application), "Old context " + "x" * 150)
        await _run_turn(engine_of(application), "New context " + "y" * 150)
        before = tuple(engine_of(application).messages)
        durable_before = await _surface(application)
        completed_before = [
            event for event in runtime_events
            if isinstance(event, CompactionCompleted)
        ]
        provider.probe["fail_next_summary"] = True

        await _run_turn(engine_of(application), "Continue after provider failure")

        live = tuple(engine_of(application).messages)
        durable = await _surface(application)
        assert provider.probe["summary_failure"] is not None
        if another_step:
            assert isinstance(live[0], CompactionSummaryMessage)
            assert "Summary after recovery" in live[0].summary
            assert live == durable
            return
        assert live[:-2] == before
        assert durable[:-2] == durable_before
        assert isinstance(live[-2], HumanInputMessage)
        assert live[-2].parts[0].text == "Continue after provider failure"
        assert isinstance(live[-1], AssistantMessage)
        assert any(
            isinstance(part, TextPart)
            and part.text == "Original request continued after failure"
            for part in live[-1].parts
        )
        assert [
            event for event in runtime_events
            if isinstance(event, CompactionCompleted)
        ] == completed_before
        failures = [
            event for event in runtime_events
            if isinstance(event, CompactionFailed)
        ]
        assert len(failures) == 1
        assert failures[0].reason == "automatic"
        assert await _surface(application) == live
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_agent_compact_tool_runs_through_registry_and_continues_the_turn(
    temp_data_dir, temp_workspace
):
    provider = MockLLM(responses=[
        {"content": "First answer"},
        {
            "tool_calls": [{
                "id": "compact-call",
                "name": "compact",
                "args": {},
            }],
        },
        {"content": "Preserve the decision made earlier."},
        {"content": "The task continued after compaction."},
    ])
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-tool-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[{
            "id": "compact",
            "config": {"automatic": False, "keep_recent_turns": 1},
        }],
    )
    try:
        assert "compact" in engine_of(application).tools.names()
        await _run_turn(engine_of(application), "First task " + "a" * 100)
        events = [event async for event in engine_of(application).run_turn(
            InboxItem(
                target=InboxTarget.NEXT_TURN,
                input=HumanInput(content="Continue and retain the earlier decision."),
            ),
        )]

        completed = next(event for event in events if isinstance(event, ToolCompleted))
        assert isinstance(completed.execution.message.outcome, ToolSucceeded)
        assert any(
            isinstance(item, CompactionSummaryMessage)
            and "decision made earlier" in item.summary
            for item in engine_of(application).messages
        )
        retained_calls = {
            str(part.id)
            for item in engine_of(application).messages
            if isinstance(item, AssistantMessage)
            for part in item.parts
            if isinstance(part, ToolCall)
        }
        retained_results = {
            str(item.call.id)
            for item in engine_of(application).messages
            if isinstance(item, ToolMessage)
        }
        assert retained_calls & retained_results
        assert provider.call_count == 4
        assert any(
            isinstance(part, TextPart)
            and "task continued after compaction" in part.text
            for item in engine_of(application).messages
            if isinstance(item, AssistantMessage)
            for part in item.parts
        )
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_compact_command_resolves_externalized_tool_artifacts(
    temp_data_dir, temp_workspace
):
    """A real externalized tool result must not break the summary request."""
    (Path(temp_workspace) / "notes.txt").write_text(
        "original tool output " * 20,
        encoding="utf-8",
    )
    provider = MockLLM(responses=[
        {
            "tool_calls": [{
                "id": "read-notes",
                "name": "read",
                "args": {"path": "notes.txt"},
            }],
        },
        {"content": "First answer"},
        {"content": "Second answer"},
        {"content": "The user inspected notes.txt and chose decision Y."},
    ])
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-artifact-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[
            {"id": "caption", "config": {"auto": False, "allow_access": False}},
            {
                "id": "content_cache",
                "config": {
                    "threshold_chars": 10,
                    "preview_chars": 8,
                    "tail_chars": 3,
                },
            },
            {"id": "compact", "config": {"automatic": False, "keep_recent_turns": 1}},
        ],
    )
    runtime_events = []
    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        await _run_turn(engine_of(application), "Read notes.txt")

        externalized = [
            item
            for item in engine_of(application).messages
            if isinstance(item, ToolMessage)
            and isinstance(item.outcome, ToolSucceeded)
            and item.outcome.output.artifacts
        ]
        assert externalized, "the tool result was not externalized into an artifact"
        await _run_turn(engine_of(application), "Keep this turn")

        result = await application.serial(
            EXECUTE_COMMAND.name,
            ExecuteCommand(command="compact", kind="server", raw_args=""),
        )

        assert result.status == "ok", result.message
        summaries = [
            item
            for item in engine_of(application).messages
            if isinstance(item, CompactionSummaryMessage)
        ]
        assert len(summaries) == 1
        assert "decision Y" in summaries[0].summary
        assert any(
            isinstance(event, CompactionCompleted) for event in runtime_events
        )

        # The auxiliary summary request resolved the logical ref to a real path.
        summary_requests = [
            request
            for request in provider.request_history
            if _is_summary_request(request)
        ]
        assert summary_requests
        tool_parts = [
            part
            for request in summary_requests
            for message in request.messages
            if isinstance(message, ProviderTool)
            for part in message.parts
            if isinstance(part, TextPart)
        ]
        assert any(
            application.artifacts.model_path(ref) in part.text
            for ref in externalized[0].outcome.output.artifacts
            for part in tool_parts
        )
    finally:
        await application.root.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("summary_overflow", [False, True])
async def test_automatic_compaction_commits_over_artifact_bearing_history(
    temp_data_dir, temp_workspace, summary_overflow
):
    """Automatic compaction must not silently skip artifact-bearing history."""
    (Path(temp_workspace) / "AGENTS.md").write_text(
        "Follow this detailed workspace policy. " * 500,
        encoding="utf-8",
    )
    (Path(temp_workspace) / "notes.txt").write_text(
        "original tool output " * 20,
        encoding="utf-8",
    )
    attempts = []

    class SummaryOverflowMock(MeasuredMockLLM):
        async def _astream_once(self, request):
            if _is_summary_request(request):
                attempts.append(request)
                if summary_overflow and len(attempts) == 1:
                    yield ModelFailed(error=ProviderError(
                        code="context_length_exceeded", message="Summary prompt exceeds the model window",
                        retryable=False, category="context_overflow",
                    ))
                    return
            async for event in super()._astream_once(request):
                yield event

    provider = SummaryOverflowMock(responses=[
        {
            "tool_calls": [{
                "id": "read-notes",
                "name": "read",
                "args": {"path": "notes.txt"},
            }],
        },
        {"content": "first answer", "context_tokens": 16_000},
        {"content": "summary retaining decision Y"},
        {"content": "second answer"},
    ])
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-artifact-automatic-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[
            {
                "id": "llm",
                "config": {
                    "default_provider": "test",
                    "providers": {
                        "test": {
                            "protocol": "mock",
                            "default_model": "mock",
                            "models": [{
                                "model": "mock",
                                "max_context_tokens": 32768,
                                "max_output_tokens": 1024,
                            }],
                        },
                    },
                },
            },
            {"id": "caption", "config": {"auto": False, "allow_access": False}},
            {
                "id": "content_cache",
                "config": {
                    "threshold_chars": 10,
                    "preview_chars": 8,
                    "tail_chars": 3,
                },
            },
            {
                "id": "compact",
                "config": {
                    "automatic": True,
                    "trigger_ratio": 0.1,
                    "output_reservation": 64,
                    "keep_recent_turns": 1,
                },
            },
        ],
    )
    runtime_events = []
    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        await _run_turn(engine_of(application), "Read notes.txt")

        externalized = [
            item
            for item in engine_of(application).messages
            if isinstance(item, ToolMessage)
            and isinstance(item.outcome, ToolSucceeded)
            and item.outcome.output.artifacts
        ]
        assert externalized, "the tool result was not externalized into an artifact"

        await _run_turn(engine_of(application), "Continue after reading notes")

        assert len(attempts) == (2 if summary_overflow else 1)
        if summary_overflow:
            first, retry = attempts
            assert first.tools == retry.tools
            for before, after in zip(first.messages, retry.messages, strict=True):
                if isinstance(before, ProviderTool):
                    assert after.call_id == before.call_id
                    assert after.is_error == before.is_error
                    assert "Tool output omitted" in after.parts[0].text
                else:
                    assert before == after
            artifact = externalized[0].outcome.output.artifacts[0]
            assert "original tool output" in Path(application.artifacts.model_path(artifact)).read_text()

        completions = [
            event for event in runtime_events
            if isinstance(event, CompactionCompleted)
        ]
        failures = [
            event for event in runtime_events
            if isinstance(event, CompactionFailed)
        ]
        assert completions, f"automatic compaction did not commit: {failures}"
        assert completions[0].reason == "automatic"
        assert not failures
        assert any(
            isinstance(item, CompactionSummaryMessage)
            and "decision Y" in item.summary
            for item in engine_of(application).messages
        )
        assert await _surface(application) == tuple(
            engine_of(application).messages
        )
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_compaction_summary_keeps_the_model_output_budget(
    temp_data_dir, temp_workspace
):
    """A thinking model must keep its full output budget for the summary.

    The auxiliary request previously narrowed ``max_output_tokens`` to a small
    compaction cap. A reasoning model then spent that whole budget thinking and
    returned no text, so compaction failed with an empty summary.
    """
    provider = MockLLM(responses=[
        {"content": "First answer"},
        {"content": "Second answer"},
        # A reasoning-only reply: the summary text is empty, which must stay a
        # real failure rather than being silently accepted.
        {"reasoning": "thinking only, no summary text"},
    ])
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="compact-output-budget-e2e",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[
            {"id": "caption", "config": {"auto": False, "allow_access": False}},
            {"id": "compact", "config": {"automatic": False, "keep_recent_turns": 1}},
        ],
    )
    try:
        await _run_turn(engine_of(application), "First task " + "a" * 100)
        await _run_turn(engine_of(application), "Second task")

        result = await application.serial(
            EXECUTE_COMMAND.name,
            ExecuteCommand(command="compact", kind="server", raw_args=""),
        )

        # A reasoning-only reply is still rejected: compaction never accepts an
        # empty summary.
        assert result.status == "error"
        assert "empty summary" in result.message

        # The auxiliary request reuses the runtime output budget unchanged.
        summary_requests = [r for r in provider.request_history if _is_summary_request(r)]
        assert summary_requests
        runtime_output = (
            application.loop_state.metadata.value
            .runtime_selection.model.generation.max_output_tokens
        )
        assert all(
            request.selection.generation.max_output_tokens == runtime_output
            for request in summary_requests
        )
    finally:
        await application.root.close()


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.asyncio
async def test_compaction_releases_context_and_the_session_continues(
    temp_data_dir, temp_workspace, automatic
):
    """Compaction over the threshold returns the session to low usage.

    Covers both operator paths over the same session shape: a manual /compact,
    and automatic compaction when the prepared request crosses the threshold.
    After either one the rebuilt request must be back under the threshold, so
    the following turns neither overflow nor compact again.
    """
    provider = MeasuredMockLLM(responses=[
        {"content": "answer one", "context_tokens": 16_000},
        *([{"content": "summary of the earlier work"}, {"content": "answer two"}] if automatic
          else [{"content": "answer two"}, {"content": "summary of the earlier work"}]),
        {"content": "answer three"},
        {"content": "answer four"},
        {"content": "answer five"},
        {"content": "answer six"},
    ])
    application = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id=f"compact-release-{'auto' if automatic else 'manual'}",
        thread_id="main",
        workspace_root=temp_workspace,
        plugin_dirs=[],
        llm_override=provider,
        extra_plugins=[
            {
                "id": "llm",
                "config": {
                    "default_provider": "test",
                    "providers": {
                        "test": {
                            "protocol": "mock",
                            "default_model": "mock",
                            "models": [{
                                "model": "mock",
                                "max_context_tokens": 65_536,
                                "max_output_tokens": 1024,
                            }],
                        },
                    },
                },
            },
            {"id": "caption", "config": {"auto": False, "allow_access": False}},
            {
                "id": "compact",
                "config": {
                    "automatic": automatic,
                    "trigger_ratio": 0.2,
                    "output_reservation": 64,
                    "keep_recent_turns": 1,
                },
            },
        ],
    )
    runtime_events = []
    ready_requests: list[ModelRequestReady] = []
    try:
        application.on(
            RUNTIME_EVENT,
            lambda event: runtime_events.append(event.event),
        )
        application.on(
            Events.MODEL_REQUEST_READY,
            lambda event: ready_requests.append(event),
        )
        model = application.loop_state.metadata.value.runtime_selection.model
        context_limit = context_token_limit(
            model.context_window,
            trigger_ratio=0.2,
            output_reservation=64,
        )

        # A large first turn plus a short second one push the request estimate
        # over the threshold, leaving a compactable prefix behind.
        await _run_turn(engine_of(application), "big " * 6_000)
        await _run_turn(engine_of(application), "short follow-up")

        if automatic:
            # The over-threshold request is compacted before it is sent, and
            # the engine rebuilds the candidate from the compacted surface.
            assert any(
                isinstance(event, CompactionCompleted)
                for event in runtime_events
            ), "automatic compaction did not run over the threshold"
        else:
            over = estimate_model_request_tokens(ready_requests[-1].request)
            assert over > context_limit
            result = await application.serial(
                EXECUTE_COMMAND.name,
                ExecuteCommand(command="compact", kind="server", raw_args=""),
            )
            assert result.status == "ok", result.message

        completions = [
            event for event in runtime_events
            if isinstance(event, CompactionCompleted)
        ]
        assert len(completions) == 1
        assert completions[0].reason == ("automatic" if automatic else "manual")
        assert (
            completions[0].metrics.context_tokens_after_estimate
            < completions[0].metrics.context_tokens_before
        )
        assert any(
            isinstance(item, CompactionSummaryMessage)
            for item in engine_of(application).messages
        )

        # Continue the session: the rebuilt request is back under the threshold.
        await _run_turn(engine_of(application), "continue after compaction")
        after_estimate = estimate_model_request_tokens(ready_requests[-1].request)
        assert after_estimate < context_limit, (
            f"request after compaction is {after_estimate}, still over {context_limit}"
        )

        # Later turns run normally and never compact again.
        for text in ("question two", "question three", "question four"):
            events = [
                event async for event in engine_of(application).run_turn(
                    InboxItem(target=InboxTarget.NEXT_TURN, input=HumanInput(content=text)),
                )
            ]
            assert not [event for event in events if isinstance(event, LoopError)]

        assert not [
            event for event in runtime_events
            if isinstance(event, CompactionFailed)
        ]
        assert len([
            event for event in runtime_events
            if isinstance(event, CompactionCompleted)
        ]) == 1, "compaction ran more than once"
        assert await _surface(application) == tuple(
            engine_of(application).messages
        )
    finally:
        await application.root.close()


@pytest.mark.asyncio
async def test_single_long_turn_compacts_between_complete_parallel_groups(temp_data_dir, temp_workspace):
    call = {"name": "discover_tools", "args": {}}
    provider = MeasuredMockLLM(responses=[
        {"tool_calls": [call, call], "context_tokens": 100},
        {"tool_calls": [call], "context_tokens": 647_223},
        {"content": "Keep working on the report."},
        {"content": "Done"},
    ])
    options = dict(
        paths=RuntimePaths.from_data_dir(temp_data_dir), session_id="long-single-turn",
        workspace_root=temp_workspace, extra_plugins=[
            {"id": "compact", "config": {"automatic": True, "keep_recent_turns": 4}},
            {"id": "caption", "config": {"auto": False}},
        ],
    )
    app = await thread_scope(**options, llm_override=provider)
    try:
        events = []
        app.on(RUNTIME_EVENT, lambda event: events.append(event.event))
        await _run_turn(engine_of(app), "Write a report. " * 100)
        completed, = (event for event in events if isinstance(event, CompactionCompleted))
        assert "user_excerpts" not in completed.model_dump()["summary"]
        assert [_is_summary_request(r) for r in provider.request_history] == [False, False, True, False]
        summary, continuation = provider.request_history[-2:]
        assert sum(isinstance(m, ProviderTool) for m in summary.messages) == 2
        assert sum(isinstance(m, ProviderTool) for m in continuation.messages) == 1
        live = tuple(engine_of(app).messages)
        assert isinstance(live[0], CompactionSummaryMessage)
        assert live[0].user_excerpts == ("Write a report. " * 100,)
        assert "prior_user_input" in str(continuation.messages)
        assert live == await _surface(app)
    finally:
        await app.root.close()
    reopened = await thread_scope(**options, llm_override=MockLLM(responses=[]), mode="resume")
    try:
        assert tuple(engine_of(reopened).messages) == live
    finally:
        await reopened.root.close()


@pytest.mark.asyncio
async def test_reopened_thread_uses_last_measurement_once(temp_data_dir, temp_workspace):
    options = dict(
        paths=RuntimePaths.from_data_dir(temp_data_dir), session_id="compact-resume-measured",
        workspace_root=temp_workspace, extra_plugins=[
            {"id": "compact", "config": {"automatic": True, "keep_recent_turns": 4}},
            {"id": "caption", "config": {"auto": False}},
        ],
    )
    first = MeasuredMockLLM(responses=[{"content": "First", "context_tokens": 405_697}])
    app = await thread_scope(**options, llm_override=first)
    try:
        await _run_turn(engine_of(app), "Long history " * 100)
    finally:
        await app.root.close()
    provider = MeasuredMockLLM(responses=[{"content": "Prior work"}, {"content": "Second"}])
    app = await thread_scope(**options, llm_override=provider, mode="resume")
    try:
        await _run_turn(engine_of(app), "Next turn")
        assert [_is_summary_request(r) for r in provider.request_history] == [True, False]
        assert isinstance(engine_of(app).messages[0], CompactionSummaryMessage)
    finally:
        await app.root.close()


@pytest.mark.asyncio
async def test_exhausted_context_stops_after_failed_summary_and_allows_manual_recovery(
    temp_data_dir, temp_workspace,
):
    provider = MeasuredMockLLM(responses=[
        {"content": "First", "context_tokens": 647_223},
        {"content": ""},
        {"content": "Prior work"},
        {"content": "Resumed"},
    ])
    app = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir), session_id="exhausted-context",
        workspace_root=temp_workspace, llm_override=provider, extra_plugins=[
            {"id": "compact", "config": {"automatic": True}},
            {"id": "caption", "config": {"auto": False}},
        ],
    )
    try:
        engine = engine_of(app)
        assert app.loop_state.metadata.value.runtime_selection.model.context_window < 647_223
        await _run_turn(engine, "Prior evidence " * 100)
        original = tuple(engine.messages)
        item = InboxItem(target=InboxTarget.NEXT_TURN, input=HumanInput(content="Continue"))
        events = [e async for e in engine.run_turn(item)]
        error = next(e for e in events if isinstance(e, LoopError))
        assert error.code == "context_exhausted" and "/compact" in error.message
        assert provider.call_count == 2
        assert tuple(engine.messages)[:-1] == original
        assert await _surface(app) == tuple(engine.messages)
        result = await app.serial(
            EXECUTE_COMMAND.name, ExecuteCommand(command="compact", kind="server", raw_args=""),
        )
        assert result.status == "ok" and isinstance(engine.messages[0], CompactionSummaryMessage)
        await _run_turn(engine, "Resume")
        assert [_is_summary_request(r) for r in provider.request_history] == [False, True, True, False]
    finally:
        await app.root.close()


def test_compaction_sizes_current_suffix_without_stale_measurements():
    history = [_human(i, "a" * 300) for i in range(5)]
    starts = tuple(m.id for m in history)
    assert compaction_cuts(history, starts, 4, history_budget=210, measured_history=None) == {3}
    assert compaction_cuts(history, starts, 4, history_budget=500, measured_history=None) == {1}


def test_user_quotes_survive_repeated_compaction_within_a_separate_budget():
    previous = compacted_message("prior", reason="manual").model_copy(
        update={"user_excerpts": ("superseded " * 500, "keep the patch local")},
    )
    history = [previous, _human(1, "do not push"), _human(2, "review <tests>")]
    assert recent_user_inputs(history, 20) == ("keep the patch local", "do not push", "review <tests>")
    assert recent_user_inputs(history, 0) == ()
    assert recent_user_inputs(history, 5) == ("review <tests>",)


def test_retention_calibrates_existing_history_but_charges_new_input_separately():
    # The last measured request ends before the assistant reply and latest user input.
    messages = [_human(i, "x" * 300) for i in range(4)]
    starts = [m.id for m in messages]
    messages.append(AssistantMessage.model_construct(id=MessageId("reply"), parts=()))
    messages.append(_human(4, "new " * 75))
    starts.append(messages[-1].id)
    assert compaction_cuts(messages, starts, 4, history_budget=160, measured_history=200) == {3}
    # Index 4 is the assistant reply. The final complete turn starts at index 5.
    assert compaction_cuts(messages, starts, 4, history_budget=160, measured_history=800) == {5}
