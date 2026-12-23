"""Provider adapters translate canonical requests without owning conversation state."""

from types import SimpleNamespace
from anthropic.types import (
    RawContentBlockDeltaEvent,
    RawContentBlockStartEvent,
    RawContentBlockStopEvent,
    RawMessageDeltaEvent,
    RawMessageStartEvent,
)
from openai.types.chat import ChatCompletionChunk
from openai.types.completion_usage import CompletionUsage
import pytest
from XBotv2.core.api.domain import (
    GenerationSettings,
    MeasurementUnavailable,
    ModelRoute,
    ProviderMeasured,
    ReasoningGenerationMode,
    ResolvedModelSelection,
    StandardGenerationMode,
    ToolCallId,
)
from XBotv2.core.api.parts import ReasoningPart, TextPart
from XBotv2.core.api.provider import (
    ModelRequest,
    ProviderAssistant,
    ProviderSystem,
    ProviderUser,
    ProviderTool,
    ToolSchema,
)
from XBotv2.core.api.stream import ModelCompleted, ModelFailed, ReasoningDelta
from XBotv2.core.api.tools import ToolCall
from XBotv2.llm.impl.anthropic import (
    AnthropicProvider,
    anthropic_messages,
    anthropic_request_messages,
    anthropic_tool_schema,
)
from XBotv2.llm.impl.helpers import provider_usage
from XBotv2.llm.impl.client import ToolArgumentsError, _parse_tool_args, _provider_arguments
from XBotv2.llm.api.contracts import ModelConfig, ProviderConfig
from XBotv2.llm.impl.openai import (
    OpenAICompatibleProvider,
    normalize_openai_usage,
    openai_messages,
    openai_tool_call,
    openai_tool_schema,
)


def test_provider_usage_keeps_delta_and_observation_as_distinct_values():
    delta, observed = provider_usage(
        input_tokens=10,
        output_tokens=3,
        context_tokens=15,
        cache_read_input_tokens=5,
    )
    assert delta.counters.input == 10
    assert delta.counters.cache_read == 5
    assert observed == ProviderMeasured(tokens=15)

    _delta, unavailable = provider_usage(input_tokens=0, output_tokens=0)
    assert isinstance(unavailable, MeasurementUnavailable)


def test_openai_usage_normalizes_typed_sdk_fields_and_cache_counters():
    usage = CompletionUsage.model_validate({
        "prompt_tokens": 20,
        "completion_tokens": 4,
        "total_tokens": 24,
        "prompt_tokens_details": {"cached_tokens": 6},
        "cache_creation_input_tokens": 2,
        "prompt_cache_write_tokens": 3,
    })

    delta, observed = normalize_openai_usage(usage)

    assert delta.counters.input == 12
    assert delta.counters.output == 4
    assert delta.counters.cache_read == 6
    assert delta.counters.cache_create == 2
    assert delta.counters.prompt_cache_write == 3
    assert observed == ProviderMeasured(tokens=20)


def test_openai_usage_rejects_malformed_known_extension_counter():
    usage = CompletionUsage.model_validate({
        "prompt_tokens": 20,
        "completion_tokens": 4,
        "total_tokens": 24,
        "prompt_cache_hit_tokens": "six",
    })

    with pytest.raises(TypeError, match="prompt_cache_hit_tokens"):
        normalize_openai_usage(usage)


def test_openai_projection_preserves_roles_reasoning_and_tool_calls():
    call = ToolCall(id=ToolCallId("call-1"), name="lookup", args={"q": "x"})
    messages = (
        ProviderSystem(parts=(TextPart(text="system"),)),
        ProviderUser(parts=(TextPart(text="question"),)),
        ProviderAssistant(parts=(ReasoningPart(text="think"), call)),
        ProviderTool(call_id="call-1", parts=(TextPart(text="result"),)),
    )
    projected = openai_messages(messages)
    assert [item["role"] for item in projected] == ["system", "user", "assistant", "tool"]
    assert projected[2]["tool_calls"] == [openai_tool_call(call)]
    assert projected[3]["tool_call_id"] == "call-1"
    assert "reasoning_content" not in projected[2]
    assert openai_messages(messages, replay_reasoning=True)[2]["reasoning_content"] == "think"


def test_openai_tool_images_follow_all_parallel_replies(tmp_path):
    from XBotv2.core.api.artifacts import ArtifactRef
    from XBotv2.core.api.provider import ResolvedMediaPart

    image = tmp_path / "capture.png"
    image.write_bytes(b"abc")
    media = ResolvedMediaPart(
        artifact=ArtifactRef(id="capture", media_type="image/png"), absolute_path=str(image),
    )
    calls = tuple(ToolCall(id=ToolCallId(name), name=name, args={}) for name in ("capture", "read"))
    history = (
        ProviderAssistant(parts=calls),
        ProviderTool(call_id="capture", parts=(TextPart(text="done"), media)),
        ProviderTool(call_id="read", parts=(TextPart(text="contents"),)),
    )
    projected = openai_messages(history)
    assert [item["role"] for item in projected] == ["assistant", "tool", "tool", "user"]
    assert projected[1]["content"] == "done"
    assert projected[-1]["content"] == [
        {"type": "text", "text": "Media output from tool call capture"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}},
    ]
    followup = ProviderAssistant(parts=(TextPart(text="finished"),))
    assert openai_messages((*history, followup))[:-1] == projected


def test_anthropic_projection_separates_system_and_groups_user_tool_messages():
    messages = (
        ProviderSystem(parts=(TextPart(text="system"),)),
        ProviderUser(parts=(TextPart(text="question"),)),
        ProviderTool(call_id="call-1", parts=(TextPart(text="result"),)),
    )
    system, projected = anthropic_request_messages(messages)
    assert system == "system"
    assert len(projected) == 1
    assert projected[0]["role"] == "user"
    assert projected[0]["content"][1]["type"] == "tool_result"


def test_anthropic_projection_marks_failed_tool_results():
    messages = (
        ProviderTool(
            call_id="call-1",
            parts=(TextPart(text="Tool error [failed]: broken"),),
            is_error=True,
        ),
    )

    projected = anthropic_messages(messages)

    assert projected[0]["content"][0]["is_error"] is True


def test_tool_schemas_are_derived_from_one_provider_neutral_schema():
    schema = ToolSchema(
        name="lookup",
        description="Look up data",
        parameters={"type": "object", "properties": {"q": {"type": "string"}}},
    )
    assert openai_tool_schema(schema)["function"]["name"] == "lookup"
    assert anthropic_tool_schema(schema)["name"] == "lookup"


def test_tool_arguments_parser_rejects_non_object_json():
    assert _parse_tool_args('{"q":"x"}', tool_name="lookup") == {"q": "x"}
    with pytest.raises(ToolArgumentsError):
        _parse_tool_args('["x"]', tool_name="lookup")
    with pytest.raises(ToolArgumentsError):
        _parse_tool_args('{bad', tool_name="lookup")


class _FakeOpenAIStream:
    def __init__(self, chunks):
        self.chunks = chunks

    def __aiter__(self):
        return self.chunks

    async def close(self):
        await self.chunks.aclose()


@pytest.mark.asyncio
async def test_openai_stream_completes_with_a_typed_terminal_event():
    """The real adapter must turn a normal provider finish into ModelCompleted."""
    def chunk(delta, *, finish_reason=None):
        return ChatCompletionChunk.model_validate({
            "id": "completion-1",
            "choices": [{
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }],
            "created": 1,
            "model": "test-model",
            "object": "chat.completion.chunk",
        })

    class Completions:
        async def create(self, **_kwargs):
            async def chunks():
                yield chunk({"content": "hello"}, finish_reason="stop")

            return _FakeOpenAIStream(chunks())

    provider = OpenAICompatibleProvider(api_key="test", base_url=None)
    provider.client = SimpleNamespace(
        chat=SimpleNamespace(completions=Completions())
    )
    request = ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="hi"),)),),
        tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="test-model"),
            generation=GenerationSettings(
                mode=StandardGenerationMode(), max_output_tokens=128
            ),
            context_window=4096,
        ),
    )

    events = [event async for event in provider.astream(request)]

    assert isinstance(events[-1], ModelCompleted)
    assert "".join(part.text for part in events[-1].response.parts) == "hello"


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["response.failed", "error"])
@pytest.mark.parametrize("code,category", [
    ("context_length_exceeded", "context_overflow"),
    ("server_error", "provider"),
])
async def test_responses_stream_preserves_failure_code(event_type, code, category):
    import json
    import httpx
    from openai import AsyncOpenAI
    from XBotv2.llm.impl.responses import OpenAIResponsesProvider

    error = {"code": code, "message": "Generation failed"}
    event = {"type": event_type, "sequence_number": 0}
    if event_type == "response.failed":
        event["response"] = {"status": "failed", "error": error}
    else:
        event.update(error)
    provider = OpenAIResponsesProvider(api_key="test", base_url="https://api.example/v1", max_retries=0)
    await provider.client.close()
    provider.client = AsyncOpenAI(
        api_key="test", base_url="https://api.example/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, headers={"Content-Type": "text/event-stream"},
            text=f"data: {json.dumps(event)}\n\n",
        ))),
    )
    request = ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="test"),)),),
        tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="test-model"),
            generation=GenerationSettings(mode=StandardGenerationMode(), max_output_tokens=128),
            context_window=4096,
        ),
    )
    try:
        events = [item async for item in provider.astream(request)]
    finally:
        await provider.close()
    assert len(events) == 1
    assert isinstance(events[0], ModelFailed)
    assert events[0].error.code == code
    assert events[0].error.category == category


@pytest.mark.asyncio
async def test_responses_sse_round_trip_with_image_tool_and_reasoning(tmp_path):
    import json
    import httpx
    from openai import AsyncOpenAI
    from XBotv2.core.api.artifacts import ArtifactRef
    from XBotv2.core.api.provider import ResolvedMediaPart
    from XBotv2.core.api.stream import TextDelta, ToolCallDelta
    from XBotv2.llm.impl.responses import OpenAIResponsesProvider

    image = tmp_path / "image.png"
    image.write_bytes(b"image-fixture")
    media = ResolvedMediaPart(
        artifact=ArtifactRef(id="image", media_type="image/png"), absolute_path=str(image),
    )
    reasoning = {
        "type": "reasoning", "id": "rs_test", "encrypted_content": "opaque",
        "summary": [{"type": "summary_text", "text": "Inspecting the image."}],
    }
    call = {
        "type": "function_call", "id": "fc_test", "call_id": "call_test", "name": "describe",
        "status": "completed", "arguments": '{"label":"tree"}',
    }
    reply = {
        "type": "message", "id": "msg_test", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": "A tree.", "annotations": []}],
    }
    request_bodies = []

    def transport(request):
        assert request.method == "POST" and request.url.path == "/v1/responses"
        body = json.loads(request.content)
        request_bodies.append(body)
        events = (
            [
                {"type": "response.reasoning_summary_text.delta", "delta": "Inspecting"},
                {"type": "response.output_item.added", "output_index": 1, "item": {**call, "arguments": ""}},
                {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": call["arguments"]},
            ] if len(request_bodies) == 1 else [{"type": "response.output_text.delta", "delta": "A tree."}]
        )
        events.append({
            "type": "response.completed",
            "response": {
                "id": "resp_test", "status": "completed", "model": "test-model",
                "output": [reasoning, call] if len(request_bodies) == 1 else [reply],
                "usage": {
                    "input_tokens": 100, "input_tokens_details": {"cached_tokens": 65},
                    "output_tokens": 12, "output_tokens_details": {"reasoning_tokens": 5}, "total_tokens": 112,
                },
            },
        })
        frames = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=frames)

    provider = OpenAIResponsesProvider(
        api_key="test", base_url="https://api.example/v1", input_modalities=["text", "image"],
    )
    await provider.client.close()
    provider.client = AsyncOpenAI(
        api_key="test", base_url="https://api.example/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport)),
    )
    request = ModelRequest(
        messages=(ProviderSystem(parts=(TextPart(text="System"),)), ProviderUser(parts=(media,))),
        tools=(ToolSchema(name="describe", description="Describe image", parameters={"type": "object"}),),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="test-model"),
            generation=GenerationSettings(mode=ReasoningGenerationMode(effort="medium"), max_output_tokens=128),
            context_window=4096,
        ),
    )
    try:
        events = [event async for event in provider.astream(request)]
        assert isinstance(events[0], ReasoningDelta)
        assert isinstance(events[1], ToolCallDelta)
        assert isinstance(events[-1], ModelCompleted), events[-1]
        first = events[-1].response
        assert first.usage.counters.input == 35 and first.usage.counters.cache_read == 65
        assert first.observed_context == ProviderMeasured(tokens=100)
        assert first.parts[-1] == ToolCall(id="call_test", name="describe", args={"label": "tree"})
        follow_up = request.model_copy(update={"messages": (
            *request.messages, ProviderAssistant(parts=first.parts),
            ProviderTool(call_id="call_test", parts=(TextPart(text="A tree."),)),
        )})
        events = [event async for event in provider.astream(follow_up)]
        assert isinstance(events[0], TextDelta)
        assert isinstance(events[-1], ModelCompleted)
    finally:
        await provider.close()

    first_request, second_request = request_bodies
    assert first_request["store"] is False and first_request["include"] == ["reasoning.encrypted_content"]
    assert first_request["input"][0] == {"role": "developer", "content": "System"}
    assert first_request["input"][1]["content"][-1]["image_url"].startswith("data:image/png;base64,")
    assert first_request["tools"][0]["name"] == "describe"
    assert second_request["input"][-3]["encrypted_content"] == "opaque"
    assert second_request["input"][-2]["call_id"] == "call_test"
    assert second_request["input"][-1] == {
        "type": "function_call_output", "call_id": "call_test", "output": "A tree.",
    }


@pytest.mark.asyncio
async def test_openai_tool_call_fragments_are_assembled_from_sdk_chunk_types():
    def chunk(tool_call, *, finish_reason=None):
        return ChatCompletionChunk.model_validate({
            "id": "completion-1",
            "choices": [{
                "index": 0,
                "delta": {"tool_calls": [tool_call]},
                "finish_reason": finish_reason,
            }],
            "created": 1,
            "model": "test-model",
            "object": "chat.completion.chunk",
        })

    class Completions:
        async def create(self, **_kwargs):
            async def chunks():
                yield chunk({
                    "index": 0,
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"q":'},
                })
                yield chunk({
                    "index": 0,
                    "function": {"arguments": '"x"}'},
                }, finish_reason="tool_calls")

            return _FakeOpenAIStream(chunks())

    provider = OpenAICompatibleProvider(api_key="test", base_url=None)
    provider.client = SimpleNamespace(
        chat=SimpleNamespace(completions=Completions())
    )
    request = ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="hi"),)),),
        tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="test-model"),
            generation=GenerationSettings(
                mode=StandardGenerationMode(), max_output_tokens=128
            ),
            context_window=4096,
        ),
    )

    events = [event async for event in provider.astream(request)]

    assert isinstance(events[-1], ModelCompleted)
    call = events[-1].response.parts[0]
    assert call.name == "lookup"
    assert call.args == {"q": "x"}


@pytest.mark.asyncio
async def test_openai_does_not_complete_a_tool_call_without_its_name():
    malformed = ChatCompletionChunk.model_validate({
        "id": "completion-1",
        "choices": [{
            "index": 0,
            "delta": {"tool_calls": [{
                "index": 0,
                "id": "call-1",
                "type": "function",
                "function": {"arguments": "{}"},
            }]},
            "finish_reason": "tool_calls",
        }],
        "created": 1,
        "model": "test-model",
        "object": "chat.completion.chunk",
    })

    class Completions:
        async def create(self, **_kwargs):
            async def chunks():
                yield malformed

            return _FakeOpenAIStream(chunks())

    provider = OpenAICompatibleProvider(api_key="test", base_url=None)
    provider.client = SimpleNamespace(
        chat=SimpleNamespace(completions=Completions())
    )
    request = ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="hi"),)),),
        tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="test-model"),
            generation=GenerationSettings(
                mode=StandardGenerationMode(), max_output_tokens=128
            ),
            context_window=4096,
        ),
    )

    events = [event async for event in provider.astream(request)]

    assert isinstance(events[-1], ModelFailed)
    assert all(not isinstance(event, ModelCompleted) for event in events)


@pytest.mark.asyncio
async def test_anthropic_stream_completes_with_a_typed_terminal_event():
    class MessageStream:
        async def __aiter__(self):
            yield RawMessageStartEvent.model_validate({
                "type": "message_start",
                "message": {
                    "id": "message-1",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": "test-model",
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            })
            yield RawContentBlockStartEvent.model_validate({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            })
            yield RawContentBlockDeltaEvent.model_validate({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "hello"},
            })
            yield RawMessageDeltaEvent.model_validate({
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 1},
            })

        async def close(self):
            pass

    class Messages:
        async def create(self, **_kwargs):
            return MessageStream()

    provider = AnthropicProvider(api_key="test", base_url=None)
    provider.client = SimpleNamespace(messages=Messages())
    request = ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="hi"),)),),
        tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="test-model"),
            generation=GenerationSettings(
                mode=StandardGenerationMode(), max_output_tokens=128
            ),
            context_window=4096,
        ),
    )

    events = [event async for event in provider.astream(request)]

    assert isinstance(events[-1], ModelCompleted)
    assert "".join(part.text for part in events[-1].response.parts) == "hello"


@pytest.mark.asyncio
@pytest.mark.parametrize(("model_name", "effort"), [
    ("MiniMax-M3", None), ("MiniMax-M3.1-Flash", "high"), ("claude-sonnet-5-5", "medium"),
])
async def test_anthropic_thinking_is_sent_and_streamed_as_reasoning(model_name, effort):
    model = ModelConfig(
        model=model_name,
        max_output_tokens=128,
        thinking="adaptive",
        reasoning_effort=effort,
    )
    configured_provider = ProviderConfig(
        protocol="anthropic",
        api_key="test",
        request_timeout_seconds=15,
        default_model=model.model,
        models=[model],
    )
    provider = AnthropicProvider(
        **_provider_arguments(configured_provider, model),
    )
    assert provider.request_timeout_seconds == 15
    sent: list[dict[str, object]] = []

    class MessageStream:
        async def __aiter__(self):
            yield RawMessageStartEvent.model_validate({
                "type": "message_start",
                "message": {
                    "id": "message-1",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": model.model,
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                },
            })
            yield RawContentBlockStartEvent.model_validate({
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "thinking",
                    "thinking": "",
                    "signature": "",
                },
            })
            yield RawContentBlockDeltaEvent.model_validate({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "reasoning"},
            })
            yield RawContentBlockStopEvent.model_validate({
                "type": "content_block_stop",
                "index": 0,
            })
            yield RawMessageDeltaEvent.model_validate({
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 1},
            })

        async def close(self):
            pass

    class Messages:
        async def create(self, **kwargs):
            sent.append(kwargs)
            return MessageStream()

    provider.client = SimpleNamespace(messages=Messages())
    request = ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="hi"),)),),
        tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model=model.model),
            generation=GenerationSettings(
                mode=ReasoningGenerationMode(effort=effort) if effort else StandardGenerationMode(),
                max_output_tokens=128,
            ),
            context_window=1_000_000,
        ),
    )

    events = [event async for event in provider.astream(request)]

    extras = {"thinking": {"type": "adaptive"}}
    if effort:
        extras["output_config"] = {"effort": effort}
    assert sent[0]["extra_body"] == extras
    assert any(isinstance(event, ReasoningDelta) for event in events)
    assert events[-1].response.parts[0].text == "reasoning"


@pytest.mark.asyncio
async def test_anthropic_normalizes_null_initial_stream_block_text() -> None:
    """Some Anthropic-compatible providers stream null before their deltas."""

    usage = SimpleNamespace(
        input_tokens=1,
        output_tokens=0,
        cache_read_input_tokens=None,
        cache_creation_input_tokens=None,
    )

    class MessageStream:
        async def __aiter__(self):
            yield SimpleNamespace(
                type="message_start",
                message=SimpleNamespace(model="test-model", usage=usage),
            )
            yield SimpleNamespace(
                type="content_block_start",
                index=0,
                content_block=SimpleNamespace(
                    type="thinking", thinking=None, signature=None
                ),
            )
            yield SimpleNamespace(
                type="content_block_delta",
                index=0,
                delta=SimpleNamespace(type="thinking_delta", thinking="reasoning"),
            )
            yield SimpleNamespace(
                type="content_block_start",
                index=1,
                content_block=SimpleNamespace(type="text", text=None),
            )
            yield SimpleNamespace(
                type="content_block_delta",
                index=1,
                delta=SimpleNamespace(type="text_delta", text="answer"),
            )
            yield SimpleNamespace(
                type="message_delta",
                delta=SimpleNamespace(stop_reason="end_turn"),
                usage=SimpleNamespace(**{**usage.__dict__, "output_tokens": 2}),
            )

        async def close(self):
            pass

    class Messages:
        async def create(self, **_kwargs):
            return MessageStream()

    provider = AnthropicProvider(api_key="test", base_url=None)
    provider.client = SimpleNamespace(messages=Messages())
    request = ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="hi"),)),),
        tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="test-model"),
            generation=GenerationSettings(
                mode=StandardGenerationMode(), max_output_tokens=128
            ),
            context_window=4096,
        ),
    )

    events = [event async for event in provider.astream(request)]

    assert isinstance(events[-1], ModelCompleted)
    assert [part.text for part in events[-1].response.parts] == [
        "reasoning",
        "answer",
    ]


@pytest.mark.asyncio
async def test_anthropic_preserves_tool_input_from_content_block_start():
    class MessageStream:
        def __init__(self):
            self.events = [
                RawMessageStartEvent.model_validate({
                    "type": "message_start",
                    "message": {
                        "id": "message-1",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "test-model",
                        "usage": {"input_tokens": 2, "output_tokens": 0},
                    },
                }),
                RawContentBlockStartEvent.model_validate({
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "call-1",
                        "name": "lookup",
                        "input": {"q": "from-start"},
                    },
                }),
                RawContentBlockStopEvent.model_validate({
                    "type": "content_block_stop",
                    "index": 0,
                }),
                RawContentBlockStartEvent.model_validate({
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {
                        "type": "tool_use",
                        "id": "call-2",
                        "name": "lookup",
                        "input": {},
                    },
                }),
                RawContentBlockDeltaEvent.model_validate({
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": '{"q":'},
                }),
                RawContentBlockDeltaEvent.model_validate({
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": '"from-delta"}'},
                }),
                RawContentBlockStopEvent.model_validate({
                    "type": "content_block_stop",
                    "index": 1,
                }),
                RawMessageDeltaEvent.model_validate({
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                }),
            ]

        def __aiter__(self):
            return self._iterate()

        async def _iterate(self):
            for event in self.events:
                yield event

        async def close(self):
            pass

    class Messages:
        async def create(self, **_kwargs):
            return MessageStream()

    provider = AnthropicProvider(api_key="test", base_url=None)
    provider.client = SimpleNamespace(messages=Messages())
    request = ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="hi"),)),),
        tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="test-model"),
            generation=GenerationSettings(
                mode=StandardGenerationMode(), max_output_tokens=128
            ),
            context_window=4096,
        ),
    )

    events = [event async for event in provider.astream(request)]

    assert isinstance(events[-1], ModelCompleted)
    calls = events[-1].response.parts
    assert [call.args for call in calls] == [
        {"q": "from-start"},
        {"q": "from-delta"},
    ]


@pytest.mark.asyncio
async def test_anthropic_rejects_delta_without_its_content_block_start():
    class MessageStream:
        async def __aiter__(self):
            yield RawMessageStartEvent.model_validate({
                "type": "message_start",
                "message": {
                    "id": "message-1",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": "test-model",
                    "usage": {"input_tokens": 2, "output_tokens": 0},
                },
            })
            yield RawContentBlockDeltaEvent.model_validate({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "orphan"},
            })
            yield RawMessageDeltaEvent.model_validate({
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 1},
            })

        async def close(self):
            pass

    class Messages:
        async def create(self, **_kwargs):
            return MessageStream()

    provider = AnthropicProvider(api_key="test", base_url=None)
    provider.client = SimpleNamespace(messages=Messages())
    request = ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="hi"),)),),
        tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="test-model"),
            generation=GenerationSettings(
                mode=StandardGenerationMode(), max_output_tokens=128
            ),
            context_window=4096,
        ),
    )

    events = [event async for event in provider.astream(request)]

    assert isinstance(events[-1], ModelFailed)
    assert all(not isinstance(event, ModelCompleted) for event in events)


@pytest.mark.parametrize("parameter", ["max_tokens", "max_completion_tokens"])
async def test_openai_compatible_output_budget_uses_configured_wire_field(parameter):
    from XBotv2.llm.api.contracts import ModelConfig, ProviderConfig
    from XBotv2.llm.impl.openai import create_openai_provider

    model = ModelConfig(model="example", output_token_parameter=parameter)
    config = ProviderConfig(api_key="test", default_model="example", models=[model])
    provider = create_openai_provider(config, model)
    sent = []

    class Completions:
        async def create(self, **kwargs):
            sent.append(kwargs)
            async def chunks():
                yield ChatCompletionChunk.model_validate({
                    "id": "1", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "created": 1, "model": "example", "object": "chat.completion.chunk",
                })
            return _FakeOpenAIStream(chunks())

    await provider.client.close()
    provider.client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    request = ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="hi"),)),), tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="example"),
            generation=GenerationSettings(mode=StandardGenerationMode(), max_output_tokens=512),
            context_window=4096,
        ),
    )
    _ = [event async for event in provider.astream(request)]
    assert sent[0][parameter] == 512
    other = "max_completion_tokens" if parameter == "max_tokens" else "max_tokens"
    assert other not in sent[0]
