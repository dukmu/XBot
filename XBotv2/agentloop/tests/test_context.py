"""Context compilation is the sole conversation-to-provider projection."""

import pytest
from XBotv2.core.api.artifacts import ArtifactKind
from XBotv2.core.api.domain import UserContext
from XBotv2.agentloop.impl.context_builder import ContextBuilder
from XBotv2.agentloop.api.context import (
    BuiltContext,
    HistoryComponent,
    InlinePromptComponent,
    RequestNote,
)
from XBotv2.core.api.domain import (
    AgentExecutionLimits,
    GenerationSettings,
    MessageId,
    ModelRoute,
    ResolvedModelSelection,
    ResolvedRuntimeSelection,
    StandardGenerationMode,
    ToolCallId,
    ToolTiming,
)
from XBotv2.core.api.messages import CompactionSummaryMessage, HumanInputMessage, ToolMessage
from XBotv2.core.api.parts import MediaPart, TextPart
from XBotv2.core.api.provider import ProviderSystem, ProviderTool, ProviderUser, ResolvedMediaPart
from XBotv2.core.api.tools import (
    ToolCallRef,
    ToolCancelled,
    ToolDenied,
    ToolError,
    ToolFailed,
    ToolOutput,
    ToolSucceeded,
    text_output,
)
from XBotv2.core.api.variables import RuntimeVariables


def _selection() -> ResolvedRuntimeSelection:
    return ResolvedRuntimeSelection(
        agent_name="default",
        prompt="Follow the task.",
        limits=AgentExecutionLimits(),
        enabled_tools=(),
        model=ResolvedModelSelection(
            route=ModelRoute(provider="mock", model="test"),
            generation=GenerationSettings(
                mode=StandardGenerationMode(), max_output_tokens=128,
            ),
            context_window=4096,
        ),
    )


def _human(text="hello") -> HumanInputMessage:
    return HumanInputMessage(
        id=MessageId("message-1"),
        parts=(TextPart(text=text),),
    )


def test_builder_orders_system_components_before_canonical_history():
    builder = ContextBuilder()
    context = builder.build_components(
        history=(_human(),),
        runtime_selection=_selection(),
        user_identity=UserContext(user_id="u1", user_name="Alice"),
        memory="remember this",
        runtime_paths=RuntimeVariables({"workspace": "/work"}),
        turn=1,
    )
    context.components.extend((
        InlinePromptComponent("system_rules", "policy", "Never invent results."),
        InlinePromptComponent("system_rules", "second-policy", "Keep it clear."),
        InlinePromptComponent("system_rules", "other-rule", "Check the result."),
        InlinePromptComponent("system_rules", "empty-rule", "  "),
    ))
    messages = builder.messages_from_components(context)

    assert isinstance(messages[0], ProviderSystem)
    system = messages[0].parts[0].text
    assert system.index("core_instructions") < system.index("agent_instructions")
    assert system.index("agent_instructions") < system.index("policy")
    assert system.index('name="policy"') < system.index('name="second-policy"')
    assert system.index('name="second-policy"') < system.index('name="other-rule"')
    assert "empty-rule" not in system
    assert isinstance(messages[1], ProviderUser)
    assert messages[1].parts == (TextPart(text="hello"),)


def test_tool_outcome_projection_preserves_every_terminal_semantic():
    call = ToolCallRef(id=ToolCallId("call-1"), name="probe")
    succeeded = ToolMessage(
        id=MessageId("tool-1"),
        call=call,
        outcome=ToolSucceeded(output=text_output("done")),
        timing=ToolTiming(duration_ms=1),
    )
    denied = ToolMessage(
        id=MessageId("tool-2"),
        call=call,
        outcome=ToolDenied(reason="policy"),
        timing=ToolTiming(duration_ms=1),
    )
    failed = ToolMessage(
        id=MessageId("tool-3"),
        call=call,
        outcome=ToolFailed(
            error=ToolError(code="stale_goal", message="Goal revision is stale"),
            output=ToolOutput(),
        ),
        timing=ToolTiming(duration_ms=1),
    )
    cancelled = ToolMessage(
        id=MessageId("tool-4"),
        call=call,
        outcome=ToolCancelled(reason="client interrupt"),
        timing=ToolTiming(duration_ms=1),
    )

    projected = ContextBuilder.messages_from_components(
        BuiltContext([
            HistoryComponent(succeeded),
            HistoryComponent(denied),
            HistoryComponent(failed),
            HistoryComponent(cancelled),
        ]),
    )

    assert all(isinstance(message, ProviderTool) for message in projected)
    assert projected[0].parts == (TextPart(text="done"),)
    assert projected[0].is_error is False
    assert projected[1].parts == (TextPart(text="Tool denied: policy"),)
    assert projected[1].is_error is True
    assert projected[2].parts == (
        TextPart(text="Tool error [stale_goal]: Goal revision is stale"),
    )
    assert projected[2].is_error is True
    assert projected[3].parts == (TextPart(text="Tool cancelled: client interrupt"),)
    assert projected[3].is_error is True


async def test_tool_image_is_resolved_only_for_the_provider_request(artifact_store):
    stored = (await artifact_store.put(
        ArtifactKind.MEDIA,
        b"png bytes",
        media_type="image/png",
        name="pixel.png",
    ))
    image = stored
    message = ToolMessage(
        id=MessageId("tool-image"),
        call=ToolCallRef(id=ToolCallId("call-image"), name="read"),
        outcome=ToolSucceeded(output=ToolOutput(parts=(
            TextPart(text="Image content loaded"),
            MediaPart(artifact=image),
        ))),
        timing=ToolTiming(duration_ms=1),
    )

    [projected] = ContextBuilder.messages_from_components(
        BuiltContext([HistoryComponent(message)]),
        artifacts=artifact_store,
    )

    assert isinstance(projected, ProviderTool)
    assert projected.parts[0] == TextPart(text="Image content loaded")
    assert projected.parts[1] == ResolvedMediaPart(
        artifact=image,
        absolute_path=artifact_store.model_path(stored),
    )
    assert isinstance(message.outcome.output.parts[1], MediaPart)


def test_compaction_summary_is_wrapped_only_for_the_provider_request():
    summary = CompactionSummaryMessage(
        id=MessageId("summary-1"), summary="Plain durable summary."
    )

    [projected] = ContextBuilder.messages_from_components(
        BuiltContext([HistoryComponent(summary)])
    )

    assert summary.summary == "Plain durable summary."
    assert isinstance(projected, ProviderUser)
    text = projected.parts[0].text
    assert '<historical_context source="compaction">' in text
    assert "<conversation_summary>" in text
    assert "Plain durable summary." in text
    assert "</conversation_summary>" in text


def test_runtime_note_preserves_the_system_and_history_prefix():
    components = [
        InlinePromptComponent("system_prefix", "base", "Always follow the user's instructions."),
        HistoryComponent(HumanInputMessage(id="user-1", parts=(TextPart(text="Review the report."),))),
    ]
    baseline = ContextBuilder.messages_from_components(BuiltContext(components))
    active = ContextBuilder.messages_from_components(BuiltContext([
        *components,
        RequestNote(source="goal", text="Review before releasing."),
    ]))

    assert active[:-1] == baseline
    assert isinstance(active[-1], ProviderUser)
    assert '<runtime_context source="goal">' in active[-1].parts[0].text


def test_builder_rejects_negative_turn():
    with pytest.raises(ValueError, match="non-negative"):
        ContextBuilder().build(
            history=(),
            runtime_selection=_selection(),
            user_identity=UserContext(),
            memory="",
            runtime_paths=RuntimeVariables(),
            turn=-1,
        )


async def test_user_attachments_resolve_logical_ids_to_request_local_paths(artifact_store):
    ref = (await artifact_store.put(
        ArtifactKind.ATTACHMENT,
        b"original attachment",
        media_type="text/plain",
        name="notes.txt",
    ))
    message = HumanInputMessage(
        id=MessageId("message-attachment"),
        parts=(TextPart(text="inspect this"),),
        artifacts=(ref,),
    )

    request = ContextBuilder(artifacts=artifact_store).build(
        history=(message,),
        runtime_selection=_selection(),
        user_identity=UserContext(),
        memory="",
        runtime_paths=RuntimeVariables(),
        turn=0,
    )
    user = next(item for item in request if isinstance(item, ProviderUser))
    prompt = "".join(part.text for part in user.parts if isinstance(part, TextPart))

    assert message.artifacts == (ref,)
    assert message.artifacts[0].id != artifact_store.model_path(ref)
    assert f'path="{artifact_store.model_path(ref)}"' in prompt
    assert 'name="notes.txt"' in prompt
    assert "Use filesystem or shell tools" in prompt


@pytest.mark.parametrize(
    ("limits", "expected"),
    [
        (AgentExecutionLimits(), ""),
        (AgentExecutionLimits(max_turns=8), "8 model steps"),
        (AgentExecutionLimits(max_tool_calls=12), "12 tool calls"),
        (AgentExecutionLimits(max_turns=8, max_tool_calls=12), "8 model steps, 12 tool calls"),
    ],
)
def test_turn_limits_are_stable_across_requests(limits, expected):
    builder = ContextBuilder()
    selection = _selection().model_copy(update={"limits": limits})
    prefixes = []
    for turn in (1, 2):
        context = builder.build_components(
            history=(_human(),),
            runtime_selection=selection,
            user_identity=UserContext(user_id="u1", user_name="Alice"),
            memory="",
            runtime_paths=RuntimeVariables({}),
            turn=turn,
        )
        prefixes.append(builder.messages_from_components(context)[0].parts[0].text)
    assert prefixes[0] == prefixes[1]
    if expected:
        assert f"Per user turn: at most {expected}." in prefixes[0]
    else:
        assert "Per user turn:" not in prefixes[0]
