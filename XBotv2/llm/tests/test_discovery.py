"""Three wire formats share one discovery result, identity and history."""

import json

import httpx
import pytest
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import (
    ModelRequest,
    ProviderAssistant,
    ProviderSystem,
    ProviderTool,
    ProviderUser,
    ToolSchema,
)
from XBotv2.core.api.stream import ModelCompleted
from XBotv2.core.api.tools import ToolCall
from XBotv2.llm.api.contracts import ModelConfig, ProviderConfig
from XBotv2.llm.api.discovery import bind_tools
from XBotv2.llm.impl.anthropic import AnthropicProvider
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.llm.impl.openai import OpenAICompatibleProvider
from XBotv2.llm.impl.responses import OpenAIResponsesProvider

SEARCH = ToolSchema(name="discover_tools", description="Search", parameters={"type": "object"})
LOOKUP = ToolSchema(name="lookup", description="Look up", parameters={"type": "object"})
CALL = ToolCall(id="search", name="discover_tools", args={"query": "lookup"})
RESULT = ProviderTool(
    call_id="search",
    parts=(
        TextPart(
            text=json.dumps(
                {
                    "tools": [
                        LOOKUP.model_dump(),
                        {"name": "revoked"},
                    ]
                }
            )
        ),
    ),
)


def request(mode):
    tools, deferred = bind_tools((SEARCH,), (LOOKUP,), mode)
    return ModelRequest(
        selection=ModelConfig(model="test", max_output_tokens=128).selection("provider"),
        tools=tools,
        deferred_tools=deferred,
        messages=(
            ProviderSystem(parts=(TextPart(text="stable"),)),
            ProviderUser(parts=(TextPart(text="go"),)),
        ),
    )


async def complete(client, prompt):
    events = [event async for event in client.astream(prompt)]
    assert isinstance(events[-1], ModelCompleted), events
    return events[-1].response


@pytest.mark.parametrize("adapter", ["anthropic", "responses"])
async def test_native_search_preserves_wire_prefix_and_filters_revoked_tools(adapter):
    bodies = []

    def transport(req):
        bodies.append(json.loads(req.content))
        if adapter == "anthropic":
            events = [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg",
                        "type": "message",
                        "role": "assistant",
                        "model": "test",
                        "content": [],
                        "usage": {"input_tokens": 10, "output_tokens": 0},
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": CALL.id,
                        "name": CALL.name,
                        "input": CALL.args,
                    },
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 1},
                },
                {"type": "message_stop"},
            ]
        else:
            events = [
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp",
                        "status": "completed",
                        "model": "test",
                        "output": [
                            {
                                "type": "tool_search_call",
                                "execution": "client",
                                "status": "completed",
                                "call_id": CALL.id,
                                "arguments": CALL.args,
                            }
                        ],
                    },
                }
            ]
        data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=data)

    options = dict(
        api_key="test", base_url="https://example.test", tool_discovery="native", max_retries=0
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    if adapter == "anthropic":
        provider = AnthropicProvider(**options, cache_control="explicit")
        sdk = AsyncAnthropic(api_key="test", http_client=http)
    else:
        provider = OpenAIResponsesProvider(**options)
        sdk = AsyncOpenAI(api_key="test", http_client=http)
    await provider.client.close()
    provider.client = sdk
    prompt = request("native")
    try:
        response = await complete(provider, prompt)
        assert response.parts == (CALL,)
        await complete(
            provider,
            prompt.model_copy(
                update={
                    "messages": (*prompt.messages, ProviderAssistant(parts=response.parts), RESULT),
                }
            ),
        )
    finally:
        await provider.close()
    first, second = bodies
    assert first["tools"] == second["tools"]
    if adapter == "anthropic":
        assert first["system"] == second["system"] == "stable"
        assert first["cache_control"] == {"type": "ephemeral"}
        assert first["tools"][1]["defer_loading"] is True
        assert second["messages"][:1] == first["messages"]
        result = second["messages"][-1]["content"][0]
        assert result["tool_use_id"] == "search"
        assert result["content"] == [{"type": "tool_reference", "tool_name": "lookup"}]
    else:
        assert first["tools"][0]["type"] == "tool_search"
        assert second["input"][:-2] == first["input"]
        search, result = second["input"][-2:]
        assert search["type"] == "tool_search_call" and result["type"] == "tool_search_output"
        assert search["call_id"] == result["call_id"] == "search"
        assert [tool["name"] for tool in result["tools"]] == ["lookup"]


async def test_portable_call_round_trip_and_invalid_envelopes():
    def reply(args):
        return {"tool_calls": [{"id": "lookup-1", "name": "call_tool", "args": args}]}

    envelope = {"name": "lookup", "arguments": {"index": 17}}
    model = MockLLM(
        [
            reply(envelope),
            reply({"name": "revoked", "arguments": {}}),
            reply({"name": "lookup", "arguments": []}),
        ]
    )
    prompt = request("portable")
    result = await complete(model, prompt)
    assert result.parts == (ToolCall(id="lookup-1", name="lookup", args={"index": 17}),)
    follow = prompt.model_copy(
        update={"messages": (*prompt.messages, ProviderAssistant(parts=result.parts))}
    )
    assert (await complete(model, follow)).parts[0].name == "call_tool"
    from XBotv2.llm.impl.anthropic import anthropic_messages
    from XBotv2.llm.impl.openai import openai_messages
    from XBotv2.llm.impl.responses import responses_input

    names = model.portable_names(follow)
    chat = openai_messages(follow.messages, portable=names)[-1]["tool_calls"][0]["function"]
    anthropic = anthropic_messages(follow.messages, portable=names)[-1]["content"][0]
    responses = responses_input(follow.messages, portable=names)[-1]
    assert chat["name"] == anthropic["name"] == responses["name"] == "call_tool"
    assert (
        json.loads(chat["arguments"])
        == anthropic["input"]
        == json.loads(responses["arguments"])
        == envelope
    )
    assert (await complete(model, prompt)).parts[0].name == "call_tool"
    assert follow.messages[-1].parts[0].name == "lookup"


def test_static_and_incompatible_routes():
    assert request("static").tools == (SEARCH, LOOKUP)
    assert not request("static").deferred_tools
    assert bind_tools((LOOKUP,), (), "portable") == ((LOOKUP,), ())
    for options in ({"tool_discovery": "native"}, {"cache_control": "explicit"}):
        ProviderConfig(
            protocol="external", default_model="test", models=[ModelConfig(model="test", **options)]
        )
        with pytest.raises(ValueError, match="does not support"):
            OpenAICompatibleProvider(api_key="test", base_url=None, **options)
