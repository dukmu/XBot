"""OpenAI Responses API adapter with local conversation replay."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

from httpx import TransportError
from openai import APITimeoutError

from XBotv2.core.api.domain import (
    CompletedStop,
    LengthLimitedStop,
    MeasurementUnavailable,
    ProviderError,
    ProviderExtensions,
    TokenCounters,
    ToolCallsRequestedStop,
    UsageDelta,
)
from XBotv2.core.api.parts import ReasoningPart, TextPart
from XBotv2.core.api.provider import (
    ModelRequest,
    ProviderAssistant,
    ProviderMessage,
    ProviderSystem,
    ProviderTool,
    ResolvedMediaPart,
    ToolSchema,
)
from XBotv2.core.api.stream import (
    ModelCompleted,
    ModelFailed,
    ModelResponse,
    ModelStreamEvent,
    ReasoningDelta,
    TextDelta,
    ToolCallDelta,
)
from XBotv2.core.api.tools import DISCOVERY_TOOL, ToolCall
from XBotv2.llm.impl.client import _parse_tool_args, _provider_arguments
from XBotv2.llm.impl.discovery import discovered, wire_call
from XBotv2.llm.impl.helpers import (
    attachment_prompt,
    provider_usage,
    resolved_image_data,
    tool_content,
)
from XBotv2.llm.impl.openai import OpenAICompatibleProvider
from XBotv2.llm.impl.provider_errors import TRANSIENT_STREAM_CODES, OpenAITransportError

_PROTOCOL = "openai-responses"


def _image(part: ResolvedMediaPart) -> dict:
    return {
        "type": "input_image",
        "image_url": f"data:{part.artifact.media_type};base64,{resolved_image_data(part)}",
        "detail": "auto",
    }


def _function(tool: ToolSchema) -> dict:
    return {"type": "function", "name": tool.name, "description": tool.description,
            "parameters": tool.parameters, "strict": False}


def responses_input(
    messages: tuple[ProviderMessage, ...], deferred: dict[str, ToolSchema] | None = None,
    portable: frozenset[str] = frozenset(),
) -> list[dict]:
    searches = set()
    items: list[dict] = []
    for message in messages:
        if isinstance(message, ProviderSystem):
            items.append(
                {"role": "developer", "content": "\n\n".join(p.text for p in message.parts)}
            )
        elif isinstance(message, ProviderTool):
            text = tool_content(message)
            if deferred and message.call_id in searches:
                matches = [] if message.is_error else discovered(text, deferred)
                items.append({
                    "type": "tool_search_output", "execution": "client", "status": "completed",
                    "call_id": message.call_id, "tools": [_function(tool) for tool in matches],
                })
                if not matches:
                    items.append({"role": "user", "content": "Tool search result: " + text})
                continue
            images = [_image(p) for p in message.parts if isinstance(p, ResolvedMediaPart)]
            output = (
                ([{"type": "input_text", "text": text}] if text else []) + images
                if images
                else text
            )
            items.append(
                {"type": "function_call_output", "call_id": message.call_id, "output": output}
            )
        elif isinstance(message, ProviderAssistant):
            for part in message.parts:
                if isinstance(part, ReasoningPart):
                    extension = part.provider_extensions
                    if extension is not None and extension.provider == _PROTOCOL:
                        items.append(extension.payload)
                elif isinstance(part, ToolCall):
                    if deferred and part.name == DISCOVERY_TOOL:
                        searches.add(part.id)
                        items.append({
                            "type": "tool_search_call", "execution": "client", "status": "completed",
                            "call_id": part.id, "arguments": part.args,
                        })
                        continue
                    name, arguments = wire_call(part, portable)
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": part.id,
                            "name": name,
                            "arguments": json.dumps(arguments, ensure_ascii=False),
                        }
                    )
                else:
                    items.append({"role": "assistant", "content": part.text})
        else:
            text = "\n\n".join(
                filter(
                    None,
                    (
                        "".join(part.text for part in message.parts if isinstance(part, TextPart)),
                        attachment_prompt(message),
                    ),
                )
            )
            content = [{"type": "input_text", "text": text}] if text else []
            content.extend(
                _image(part) for part in message.parts if isinstance(part, ResolvedMediaPart)
            )
            if content:
                items.append({"role": "user", "content": content})
    return items


class OpenAIResponsesProvider(OpenAICompatibleProvider):
    """Use the same SDK client and lifecycle as Chat Completions."""

    supports_native_discovery = True

    async def _astream_once(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        selection = request.selection
        generation = selection.generation
        deferred = {t.name: t for t in request.deferred_tools if self.capabilities.tool_discovery == "native"}
        kwargs = {
            "model": selection.route.model,
            "input": responses_input(request.messages, deferred, self.portable_names(request)),
            "stream": True,
            "store": False,
        }
        if generation.max_output_tokens is not None:
            kwargs["max_output_tokens"] = generation.max_output_tokens
        if generation.temperature is not None:
            kwargs["temperature"] = generation.temperature
        if generation.mode.kind == "reasoning":
            kwargs["reasoning"] = {"effort": generation.mode.effort, "summary": "auto"}
            kwargs["include"] = ["reasoning.encrypted_content"]
        if request.tools:
            kwargs["tools"] = [
                {"type": "tool_search", "execution": "client",
                 "description": tool.description, "parameters": tool.parameters}
                if deferred and tool.name == DISCOVERY_TOOL else _function(tool)
                for tool in request.tools
            ]
        if self._extra_body:
            kwargs["extra_body"] = self._extra_body
        stream = await self.client.responses.create(**kwargs)
        call_ids = {}
        terminal = None
        try:
            async for event in stream:
                match event.type:
                    case "response.output_text.delta" | "response.refusal.delta":
                        yield TextDelta(text=event.delta)
                    case "response.reasoning_summary_text.delta":
                        yield ReasoningDelta(text=event.delta)
                    case "response.output_item.added" if event.item.type == "function_call":
                        item = event.item
                        call_ids[event.output_index] = item.call_id
                        yield ToolCallDelta(
                            call_id=item.call_id,
                            name_delta=item.name,
                            arguments_delta=item.arguments,
                        )
                    case "response.function_call_arguments.delta":
                        if call_id := call_ids.get(event.output_index):
                            yield ToolCallDelta(
                                call_id=call_id, name_delta="", arguments_delta=event.delta
                            )
                    case "response.completed" | "response.incomplete":
                        terminal = event.response
                        break
                    case "response.failed":
                        error = event.response.error
                        yield self._stream_failure(
                            error.code if error else None,
                            error.message if error else "Responses generation failed",
                        )
                        return
                    case "error":
                        yield self._stream_failure(event.code, event.message)
                        return
        except APITimeoutError as error:
            cause = error.__cause__
            if isinstance(cause, (TransportError, OpenAITransportError)):
                raise cause from None
            raise
        finally:
            await stream.close()
        if terminal is None:
            raise OpenAITransportError("Responses stream ended before the terminal event")
        yield ModelCompleted(response=_response(terminal))

    def _stream_failure(self, code: str | None, message: str) -> ModelFailed:
        return ModelFailed(error=ProviderError(
            code=code or "provider_error",
            message=message,
            retryable=code in TRANSIENT_STREAM_CODES,
            category="context_overflow" if code in self._OVERFLOW_CODES else "provider",
        ))


def _response(response) -> ModelResponse:
    parts = []
    incomplete = response.incomplete_details
    for item in response.output:
        match item.type:
            case "message":
                for content in item.content:
                    text = content.text if content.type == "output_text" else content.refusal
                    if text:
                        parts.append(TextPart(text=text))
            case "tool_search_call" if (
                incomplete is None and item.execution == "client" and item.call_id
                and item.status not in {"incomplete", "in_progress"}
            ):
                parts.append(ToolCall(id=item.call_id, name=DISCOVERY_TOOL, args=item.arguments))
            case "function_call" if incomplete is None and item.status not in {
                "incomplete",
                "in_progress",
            }:
                parts.append(
                    ToolCall(
                        id=item.call_id,
                        name=item.name,
                        args=_parse_tool_args(item.arguments, tool_name=item.name),
                    )
                )
            case "reasoning":
                text = "\n".join(summary.text for summary in item.summary)
                payload = item.model_dump(mode="json", exclude_none=True)
                if text or item.encrypted_content:
                    parts.append(
                        ReasoningPart(
                            text=text,
                            provider_extensions=ProviderExtensions(
                                provider=_PROTOCOL, payload=payload
                            ),
                        )
                    )
    usage = response.usage
    if usage is None:
        delta = UsageDelta(counters=TokenCounters())
        context = MeasurementUnavailable(reason="provider did not report input tokens")
    else:
        cached = (
            usage.input_tokens_details.cached_tokens
            if usage.input_tokens_details is not None
            else 0
        )
        delta, context = provider_usage(
            input_tokens=usage.input_tokens - cached,
            output_tokens=usage.output_tokens,
            context_tokens=usage.input_tokens,
            cache_read_input_tokens=cached,
        )
    if incomplete is not None and incomplete.reason == "max_output_tokens":
        stop = LengthLimitedStop(limit_kind="output_tokens")
    elif any(isinstance(part, ToolCall) for part in parts):
        stop = ToolCallsRequestedStop()
    else:
        stop = CompletedStop()
    return ModelResponse(
        parts=parts,
        usage=delta,
        observed_context=context,
        stop=stop,
        provider_extensions=ProviderExtensions(
            provider=_PROTOCOL, payload={"model": response.model}
        ),
    )


def create_responses_provider(provider_config, model_config):
    return OpenAIResponsesProvider(
        **_provider_arguments(provider_config, model_config),
        extra_headers=provider_config.headers or None,
    )
