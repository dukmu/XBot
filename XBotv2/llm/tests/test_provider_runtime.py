"""Behavioral checks for provider retry and stream failure semantics."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
import pytest
from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.domain import (
    CompletedStop,
    GenerationSettings,
    MeasurementUnavailable,
    ModelRoute,
    ProviderExtensions,
    ResolvedModelSelection,
    StandardGenerationMode,
    TokenCounters,
    UsageDelta,
)
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import ModelRequest, ProviderUser, ResolvedMediaPart
from XBotv2.llm.impl.base import BaseProvider
from XBotv2.llm.impl.helpers import resolved_image_data
from XBotv2.llm.impl.provider_errors import normalize_sdk_provider_error
from XBotv2.core.api.stream import ModelCompleted, ModelFailed, ModelResponse, ModelStreamRestarted, TextDelta


def test_media_encoding_reuses_a_file_and_detects_replacement(tmp_path, monkeypatch):
    path = tmp_path / "image"
    path.write_bytes(b"abc")
    image = ResolvedMediaPart(
        artifact=ArtifactRef(id="image"), absolute_path=str(path),
    )
    reads = []
    read = Path.read_bytes

    def count(path):
        reads.append(path)
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", count)
    assert resolved_image_data(image) == resolved_image_data(image) == "YWJj"
    assert reads == [path]
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"def")
    replacement.replace(path)
    assert resolved_image_data(image) == "ZGVm"
    assert reads == [path, path]


def request() -> ModelRequest:
    return ModelRequest(
        messages=(ProviderUser(parts=(TextPart(text="hello"),)),),
        tools=(),
        selection=ResolvedModelSelection(
            route=ModelRoute(provider="test", model="test-model"),
            generation=GenerationSettings(
                mode=StandardGenerationMode(), max_output_tokens=32,
            ),
            context_window=1024,
        ),
    )


def completed(text: str = "answer") -> ModelCompleted:
    return ModelCompleted(response=ModelResponse(
        parts=(TextPart(text=text),),
        usage=UsageDelta(counters=TokenCounters()),
        observed_context=MeasurementUnavailable(reason="test provider"),
        stop=CompletedStop(),
        provider_extensions=ProviderExtensions(provider="test", payload={}),
    ))


class _RetryTestProvider(BaseProvider):
    def normalize_provider_error(self, error):
        return normalize_sdk_provider_error(error)


class TransientFailureThenSuccess(_RetryTestProvider):
    def __init__(self):
        super().__init__(max_retries=1, retry_backoff_factor=0)
        self.calls = 0

    async def _astream_once(self, _request):
        self.calls += 1
        if self.calls == 1:
            raise ConnectionError("temporary disconnect")
        yield completed()


class PartialThenFailure(_RetryTestProvider):
    def __init__(self):
        super().__init__(max_retries=3, retry_backoff_factor=0)
        self.calls = 0

    async def _astream_once(self, _request):
        self.calls += 1
        yield TextDelta(text="partial")
        raise ConnectionError("disconnect after output")


class AlwaysTransientFailure(_RetryTestProvider):
    def __init__(self):
        super().__init__(max_retries=1, retry_backoff_factor=0)
        self.calls = 0

    async def _astream_once(self, _request):
        self.calls += 1
        raise ConnectionError("still unavailable")
        yield  # Make this an async generator.


@pytest.mark.asyncio
async def test_transient_failure_before_output_retries_and_completes():
    provider = TransientFailureThenSuccess()

    events = [event async for event in provider.astream(request())]

    assert provider.calls == 2
    assert len(events) == 1
    assert isinstance(events[0], ModelCompleted)
    assert events[0].response.parts == (TextPart(text="answer"),)


@pytest.mark.asyncio
async def test_partial_failure_exhausts_one_shared_retry_count():
    provider = PartialThenFailure()

    events = [event async for event in provider.astream(request())]

    assert provider.calls == 4
    assert [e.retry for e in events if isinstance(e, ModelStreamRestarted)] == [1, 2, 3]
    assert events[-2] == TextDelta(text="partial")
    assert isinstance(events[-1], ModelFailed)
    assert events[-1].error.code == "retry_exhausted"
    assert events[-1].error.category == "transport"
    assert not events[-1].error.retryable


@pytest.mark.asyncio
async def test_retry_exhaustion_is_reported_as_non_retryable_failure():
    provider = AlwaysTransientFailure()

    events = [event async for event in provider.astream(request())]

    assert provider.calls == 2
    assert len(events) == 1
    assert isinstance(events[0], ModelFailed)
    assert events[0].error.code == "retry_exhausted"
    assert events[0].error.retryable is False
    assert events[0].error.provider_details["retries"] == 1


async def test_configured_attempts_survive_multiple_slow_requests(monkeypatch):
    # Simulate the observed connection loss followed by two 60s idle timeouts.
    loop = asyncio.get_running_loop()
    now = loop.time()

    class SlowRecovery(_RetryTestProvider):
        calls = 0

        async def _astream_once(self, _request):
            nonlocal now
            self.calls += 1
            if self.calls == 1:
                raise ConnectionError("temporary disconnect")
            if self.calls < 4:
                now += 60
                raise TimeoutError("read timed out")
            yield completed()

    provider = SlowRecovery(max_retries=3, retry_backoff_factor=0)
    with monkeypatch.context() as patch:
        patch.setattr(loop, "time", lambda: now)
        events = [event async for event in provider.astream(request())]
    assert provider.calls == 4
    assert events == [completed()]


async def test_cancellation_stops_unlimited_retries_during_backoff(monkeypatch):
    sleeping = asyncio.Event()

    async def wait(_delay):
        sleeping.set()
        await asyncio.Future()

    provider = AlwaysTransientFailure()
    provider.max_retries = None
    provider.retry_backoff_factor = 1
    monkeypatch.setattr(asyncio, "sleep", wait)
    task = asyncio.create_task(anext(provider.astream(request())))
    await asyncio.wait_for(sleeping.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert provider.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["openai", "anthropic"])
@pytest.mark.parametrize("mode, last_code", [("idle", "ReadTimeout"), ("headers", "APITimeoutError")])
async def test_sdk_idle_timeout_uses_shared_retry_policy(adapter, mode, last_code):
    async with streaming_provider(adapter, mode, timeout=0.05) as (provider, calls):
        events = [event async for event in provider.astream(request())]

    assert len(calls) == 2
    assert len(events) == 1
    assert isinstance(events[0], ModelFailed)
    assert events[0].error.code == "retry_exhausted"
    assert events[0].error.category == "transport"
    assert events[0].error.provider_details["last_code"] == last_code


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["recover", "gateway_400"])
async def test_sdk_retry_can_recover_and_complete(mode):
    async with streaming_provider("openai", mode, timeout=0.15) as (provider, calls):
        events = [event async for event in provider.astream(request())]

    assert len(calls) == 2
    assert isinstance(events[-1], ModelCompleted)
    assert not any(isinstance(event, ModelFailed) for event in events)


@pytest.mark.asyncio
async def test_live_reasoning_stream_can_outlast_transport_timeout():
    from XBotv2.core.api.stream import ReasoningDelta

    async with streaming_provider("openai", "live", timeout=0.15) as (provider, calls):
        events = [event async for event in provider.astream(request())]

    assert len(calls) == 1
    assert sum(isinstance(event, ReasoningDelta) for event in events) == 12
    assert isinstance(events[-1], ModelCompleted)


@pytest.mark.asyncio
async def test_sdk_timeout_after_output_respects_disabled_retries():
    async with streaming_provider("openai", "partial", timeout=0.05) as (provider, calls):
        provider.max_retries = 0
        events = [event async for event in provider.astream(request())]

    assert len(calls) == 1
    assert isinstance(events[0], TextDelta)
    assert isinstance(events[-1], ModelFailed)
    assert events[-1].error.category == "transport"


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["openai", "anthropic"])
async def test_null_timeout_disables_sdk_deadlines(adapter):
    async with streaming_provider(adapter, "idle", timeout=None) as (provider, _):
        assert provider.client.timeout is None


@asynccontextmanager
async def streaming_provider(adapter, mode, *, timeout):
    """Exercise real SDK HTTP/SSE reads, not a synthetic TimeoutError."""
    from XBotv2.llm.impl.anthropic import AnthropicProvider
    from XBotv2.llm.impl.openai import OpenAICompatibleProvider

    calls = []
    tasks = set()

    async def serve(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            calls.append(json.loads(await reader.readexactly(length)))
            if mode == "two_timeouts" and len(calls) <= 2:
                await reader.read()
                return
            if mode == "gateway_400" and len(calls) == 1:
                body = {"error": {
                    "type": "server_error",
                    "message": "Upstream request failed: [503001] invalid request error trace_id: fixture",
                }}
                writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n")
                writer.write(json.dumps(body).encode())
                await writer.drain()
                return
            if mode == "headers":
                await reader.read()
                return
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
            await writer.drain()
            stream_mode = ("live" if len(calls) > 1 else "idle") if mode == "recover" else mode
            if mode in {"two_timeouts", "gateway_400"}:
                stream_mode = "live"
            if mode == "empty":
                return
            if mode == "empty_then_live":
                if len(calls) == 1:
                    return
                stream_mode = "live"
            if mode in {"partial_timeout", "partial_eof"}:
                stream_mode = "partial" if len(calls) == 1 else "live"
            if mode == "lost_trailer":
                chunk = {"id": "test", "model": "test-model", "created": 0,
                         "object": "chat.completion.chunk",
                         "choices": [{"index": 0, "delta": {"content": "answer"}, "finish_reason": "stop"}]}
                writer.write(f"data: {json.dumps(chunk)}\n\n".encode())
                await writer.drain()
            if stream_mode in ("live", "partial"):
                for _ in range(12 if stream_mode == "live" else 1):
                    delta = {"reasoning_content": "thinking"} if stream_mode == "live" else {"content": "partial"}
                    chunk = {"id": "test", "model": "test-model", "created": 0,
                             "object": "chat.completion.chunk",
                             "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                    writer.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    await writer.drain()
                    await asyncio.sleep(0.03)
            if mode == "partial_eof" and len(calls) == 1:
                return
            if stream_mode == "live":
                chunk["choices"] = [{"index": 0, "delta": {"content": "new reply"}, "finish_reason": "stop"}]
                writer.write(f"data: {json.dumps(chunk)}\n\n".encode())
                writer.write(b"data: [DONE]\n\n")
                await writer.drain()
            else:
                await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            tasks.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    provider_type = OpenAICompatibleProvider if adapter == "openai" else AnthropicProvider
    provider = provider_type(
        api_key="local-test", base_url=f"http://127.0.0.1:{port}",
        request_timeout_seconds=timeout, max_retries=1, retry_backoff_factor=0,
    )
    try:
        yield provider, calls
    finally:
        await provider.client.close()
        server.close()
        await server.wait_closed()
        pending = list(tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_empty_sse_recovers_without_exposing_an_empty_turn():
    async with streaming_provider("openai", "empty_then_live", timeout=0.5) as (provider, calls):
        events = [event async for event in provider.astream(request())]
    assert len(calls) == 2
    assert isinstance(events[-1], ModelCompleted)


@pytest.mark.asyncio
async def test_typed_stream_failure_obeys_shared_retry_budget():
    from XBotv2.core.api.domain import ProviderError

    class RetryOnce(TransientFailureThenSuccess):
        async def _astream_once(self, request):
            self.calls += 1
            if self.calls == 1:
                yield ModelFailed(error=ProviderError(
                    code="server_error", message="unavailable", retryable=True, category="provider",
                ))
            else:
                yield completed()

    provider = RetryOnce()
    assert [event async for event in provider.astream(request())] == [completed()]
    assert provider.calls == 2


async def test_sdk_recovers_after_two_consecutive_header_timeouts():
    async with streaming_provider("openai", "two_timeouts", timeout=0.15) as (provider, calls):
        provider.max_retries = 2
        events = [event async for event in provider.astream(request())]
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]
    assert isinstance(events[-1], ModelCompleted)
    assert not any(isinstance(event, ModelFailed) for event in events)


async def test_anthropic_empty_stream_retries_as_disconnect():
    async with streaming_provider("anthropic", "empty", timeout=0.5) as (provider, calls):
        events = [event async for event in provider.astream(request())]
    assert len(calls) == 2
    assert events[0].error.code == "retry_exhausted"
    assert events[0].error.category == "transport"


async def test_timeout_after_finish_reason_keeps_completed_answer():
    async with streaming_provider("openai", "lost_trailer", timeout=0.1) as (provider, calls):
        events = [event async for event in provider.astream(request())]
    assert len(calls) == 1
    assert len(events) == 2
    assert events[0] == TextDelta(text="answer")
    assert isinstance(events[-1], ModelCompleted)
    assert events[-1].response.parts == (TextPart(text="answer"),)
    assert isinstance(events[-1].response.observed_context, MeasurementUnavailable)

@pytest.mark.parametrize("mode", ["partial_timeout", "partial_eof"])
async def test_sdk_restarts_after_partial_output(mode):
    async with streaming_provider("openai", mode, timeout=0.15) as (provider, calls):
        events = [event async for event in provider.astream(request())]
    assert len(calls) == 2 and calls[0] == calls[1]
    assert events[:2] == [TextDelta(text="partial"), ModelStreamRestarted(retry=1)]
    assert isinstance(events[-1], ModelCompleted)
    assert events[-1].response.parts[-1] == TextPart(text="new reply")


async def test_partial_tool_arguments_are_discarded_only_when_replacement_arrives():
    from XBotv2.core.api.stream import ToolCallDelta

    class Retry(_RetryTestProvider):
        calls = 0

        async def _astream_once(self, request):
            self.calls += 1
            if self.calls == 1:
                yield ToolCallDelta(call_id="abandoned", name_delta="write", arguments_delta="{")
                raise ConnectionError("cut off")
            if self.calls == 2:
                raise TimeoutError("still down")
            yield completed()

    provider = Retry(max_retries=2, retry_backoff_factor=0)
    events = [event async for event in provider.astream(request())]
    assert events[1:] == [ModelStreamRestarted(retry=2, discarded_call_ids=("abandoned",)), completed()]
