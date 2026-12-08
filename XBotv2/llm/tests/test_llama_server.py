import json

import httpx
from anthropic import AsyncAnthropic, BadRequestError

from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import (
    ModelRequest,
    ProviderAssistant,
    ProviderTool,
    ProviderUser,
    ToolSchema,
)
from XBotv2.core.api.stream import ModelCompleted, ToolCallDelta
from XBotv2.core.api.tools import ToolCall
from XBotv2.llm.api.contracts import LlmConfig, ProviderConfig
from XBotv2.llm.impl import llama_server
from XBotv2.llm.impl.plugin import ProviderDirectories


def test_native_context_limit_error_triggers_overflow_recovery():
    request = httpx.Request("POST", "http://local/v1/messages")
    body = {"type": "error", "error": {
        "type": "exceed_context_size_error",
        "message": "request (128001 tokens) exceeds the available context size (128000 tokens)",
    }}
    adapter = object.__new__(llama_server.LlamaServerMessages)
    error = BadRequestError(
        body["error"]["message"], response=httpx.Response(400, request=request), body=body,
    )
    assert adapter.normalize_provider_error(error).category == "context_overflow"

async def test_native_discovery_and_messages_tool_round_trip(monkeypatch):
    paths = []
    tool_id = "read-marker"

    def respond(request):
        path = request.url.path
        paths.append(path)
        assert "Authorization" not in request.headers
        assert "X-Api-Key" not in request.headers
        if path == "/models":
            return httpx.Response(
                200, json={"data": [
                    {"id": "hosted/model:q4", "status": {"value": "loaded"},
                     "architecture": {"input_modalities": ["text", "image", "audio"]}},
                    {"id": "unloaded", "status": {"value": "unloaded"}},
                ]},
            )
        if path == "/props":
            assert dict(request.url.params) == {"model": "hosted/model:q4", "autoload": "false"}
            return httpx.Response(200, json={"default_generation_settings": {
                "n_ctx": 12000, "params": {"n_predict": 2048},
            }})

        assert path == "/v1/messages"
        body = json.loads(request.content)
        assert body["model"] == "hosted/model:q4" and body["max_tokens"] == 2048
        assert body["extra_params"] == {"chat_template_kwargs": {"enable_thinking": False}}
        assert body["tools"][0]["name"] == "read"
        has_result = len(body["messages"]) > 1
        if has_result:
            result = body["messages"][-1]["content"][0]
            assert result["type"] == "tool_result" and result["tool_use_id"] == tool_id
            assert result["content"] == [{"type": "text", "text": "Marker value"}]
            block = {"type": "text", "text": "Marker value"}
            stop = "end_turn"
        else:
            block = {"type": "tool_use", "id": tool_id, "name": "read"}
            stop = "tool_use"

        events = [
            {"type": "message_start", "message": {
                "id": "message", "type": "message", "model": body["model"], "role": "assistant",
                "content": [], "usage": {"input_tokens": 3, "output_tokens": 0},
            }},
            {"type": "content_block_start", "index": 0, "content_block": block},
        ]
        if not has_result:
            events.extend({"type": "content_block_delta", "index": 0,
                           "delta": {"type": "input_json_delta", "partial_json": part}}
                          for part in ('{"path":', '"marker.txt"}'))
        events.extend([
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stop},
             "usage": {"output_tokens": 5, "cache_read_input_tokens": 9}},
            {"type": "message_stop"},
        ])
        stream = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, content=stream, headers={"Content-Type": "text/event-stream"})

    client = httpx.AsyncClient
    provider = ProviderConfig(protocol="llama-server", base_url="http://local")
    config = LlmConfig(default_provider="local", providers={"local": provider})
    directory = ProviderDirectories()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(llama_server.httpx, "AsyncClient",
                          lambda **options: client(transport=httpx.MockTransport(respond), **options))
            catalog = await directory.acquire_live(config)
            assert await directory.acquire_live(config) is catalog
        loaded = catalog.provider_config("local")
        model = loaded.resolve()
        assert [entry.model for entry in loaded.models] == ["hosted/model:q4"]
        assert model.input_modalities == ["text", "image"]
        selection = model.selection("local")
        assert selection.context_window == 12000
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "unrelated-process-credential")
        monkeypatch.setenv("XBOT_PROVIDER_MAX_RETRIES", "0")
        adapter = llama_server.create_provider(loaded, model)
        await adapter.client.close()
        adapter.client = AsyncAnthropic(api_key="", base_url="http://local", max_retries=0,
                                       http_client=client(transport=httpx.MockTransport(respond)))
        try:
            request = ModelRequest(messages=(ProviderUser(parts=(TextPart(text="Read the marker"),)),),
                                   selection=selection, tools=(
                ToolSchema(name="read", description="Read a file", parameters={"type": "object"}),
            ))
            delta, completed = [frame async for frame in adapter.astream(request)]
            assert isinstance(delta, ToolCallDelta)
            assert isinstance(completed, ModelCompleted)
            assert completed.response.stop.kind == "tool_calls_requested"
            assert completed.response.usage.counters.cache_read == 9
            assert completed.response.parts == (
                ToolCall(id=tool_id, name="read", args={"path": "marker.txt"}),
            )
            follow_up = request.model_copy(update={"messages": (
                *request.messages, ProviderAssistant(parts=completed.response.parts),
                ProviderTool(call_id=tool_id, parts=(TextPart(text="Marker value"),)),
            )})
            frames = [frame async for frame in adapter.astream(follow_up)]
            assert isinstance(frames[-1], ModelCompleted)
            assert frames[-1].response.parts == (TextPart(text="Marker value"),)
        finally:
            await adapter.close()
        assert paths == ["/models", "/props", "/v1/messages", "/v1/messages"]
    finally:
        await directory.close()
