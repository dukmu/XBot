"""Native llama-server catalog and generation endpoints."""

from __future__ import annotations

import asyncio
import json

import httpx

from XBotv2.core.api.domain import (
    CompletedStop,
    LengthLimitedStop,
    ProviderError,
    ProviderExtensions,
    ReasoningGenerationMode,
)
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import ModelRequest
from XBotv2.core.api.stream import ModelCompleted, ModelFailed, ModelResponse, TextDelta
from XBotv2.llm.api.contracts import InvalidProviderConfig, ModelConfig, ProviderConfig
from XBotv2.llm.impl.base import BaseProvider
from XBotv2.llm.impl.client import _retry_settings, provider_api_key
from XBotv2.llm.impl.helpers import provider_usage
from XBotv2.llm.impl.provider_errors import normalize_sdk_provider_error
from XBotv2.protocol.api.sse import SseDecoder


def _headers(config: ProviderConfig) -> httpx.Headers:
    headers = httpx.Headers()
    if key := provider_api_key(config, config.default_model, required=False):
        headers["Authorization"] = f"Bearer {key}"
    headers.update(config.headers)
    return headers


def _positive(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


async def discover(config: ProviderConfig) -> ProviderConfig:
    try:
        return await _discover(config)
    except (httpx.HTTPError, ValueError, TypeError, KeyError, OSError) as error:
        raise InvalidProviderConfig(f"llama-server discovery failed: {error or type(error).__name__}") from error


async def _discover(config: ProviderConfig) -> ProviderConfig:
    timeout = min(config.request_timeout_seconds or 3, 3)
    async with asyncio.timeout(timeout), httpx.AsyncClient(
        base_url=config.base_url, headers=_headers(config), timeout=timeout,
    ) as client:
        response = await client.get("models")
        response.raise_for_status()
        entries = {
            item["id"]: item for item in response.json()["data"]
            if item.get("id") and item.get("status", {}).get("value") not in {"incomplete", "downloading"}
            and "text" in item.get("architecture", {}).get("output_modalities", ["text"])
        }
        if not entries:
            raise ValueError("llama-server has no available text generation models")
        models = []
        for name, item in entries.items():
            settings = {}
            if item.get("status", {}).get("value") in {None, "loaded", "sleeping"}:
                response = await client.get("props", params={"model": name, "autoload": "false"})
                if response.status_code not in {400, 404, 503}:
                    response.raise_for_status()
                    settings = response.json().get("default_generation_settings", {})
            effective = item.get("memory", {}).get("effective") or {}
            capacity = _positive(settings.get("n_ctx")) or _positive(effective.get("n_ctx"))
            if capacity is None:
                continue
            maximum = _positive(settings.get("params", {}).get("n_predict")) or 4096
            models.append(ModelConfig(
                model=name, max_context_tokens=capacity,
                max_output_tokens=min(maximum, max(1, capacity // 4)),
            ))
    if not models:
        raise ValueError("llama-server did not report a text model with known context size; configure models explicitly")
    default = config.default_model or models[0].model
    if all(model.model != default for model in models):
        raise ValueError(f"llama-server did not report a context size for {default!r}")
    return config.model_copy(update={"default_model": default, "models": models})


def _error(status: int, payload: object) -> ProviderError:
    fields = payload if isinstance(payload, dict) else {}
    code = str(fields.get("type") or f"http_{status}")
    overflow = code == "exceed_context_size_error"
    return ProviderError(
        code=code, message=str(fields.get("message") or f"llama-server returned HTTP {status}"),
        retryable=not overflow and (status >= 500 or status in {408, 429}),
        category=("context_overflow" if overflow else "authentication" if status in {401, 403}
                  else "rate_limit" if status == 429 else "provider"),
    )


class LlamaServerProvider(BaseProvider):
    def __init__(self, config: ProviderConfig, model: ModelConfig):
        retries, backoff = _retry_settings()
        self._extra = model.extra_body
        super().__init__(max_retries=retries, retry_backoff_factor=backoff,
                         request_timeout_seconds=config.request_timeout_seconds,
                         input_modalities=model.input_modalities)
        self._http = httpx.AsyncClient(
            base_url=config.base_url, headers=_headers(config), timeout=self.request_timeout_seconds,
        )

    async def close(self) -> None:
        await self._http.aclose()

    def normalize_provider_error(self, error: Exception) -> ProviderError:
        if isinstance(error, httpx.HTTPStatusError):
            response = error.response
            try:
                payload = response.json().get("error")
            except (ValueError, AttributeError):
                payload = None
            return _error(response.status_code, payload)
        return normalize_sdk_provider_error(error)

    async def _astream_once(self, request: ModelRequest):
        route = request.selection.route
        generation = request.selection.generation
        messages = [
            {"role": "user" if message.role == "tool" else message.role, "content": content}
            for message in request.messages
            if (content := "".join(part.text for part in message.parts if isinstance(part, TextPart)))
        ]
        body = dict(self._extra)
        reasoning = isinstance(generation.mode, ReasoningGenerationMode)
        template_kwargs = {"enable_thinking": reasoning, **body.pop("chat_template_kwargs", {})}
        template = {"model": route.model, "messages": messages, "chat_template_kwargs": template_kwargs}
        if reasoning:
            template["reasoning_effort"] = generation.mode.effort
        response = await self._http.post("apply-template", json=template)
        response.raise_for_status()
        body.update(model=route.model, prompt=response.json()["prompt"], stream=True,
                    n_predict=generation.max_output_tokens, cache_prompt=True)
        if generation.temperature is not None:
            body["temperature"] = generation.temperature
        parts: list[str] = []
        decoder = SseDecoder()
        async with self._http.stream("POST", "completion", json=body) as stream:
            if stream.is_error:
                await stream.aread()
                stream.raise_for_status()
            async for line in stream.aiter_lines():
                frame = decoder.feed(line)
                if frame is None or frame.data == "[DONE]":
                    continue
                event = json.loads(frame.data)
                if error := event.get("error"):
                    yield ModelFailed(error=_error(error.get("code", 400), error))
                    return
                if text := event.get("content"):
                    parts.append(text)
                    yield TextDelta(text=text)
                if event.get("stop"):
                    prompt_tokens = event.get("tokens_evaluated")
                    usage, observed = provider_usage(
                        input_tokens=prompt_tokens or 0, output_tokens=event.get("tokens_predicted") or 0,
                        context_tokens=prompt_tokens,
                        cache_read_input_tokens=event.get("timings", {}).get("cache_n") or 0,
                    )
                    yield ModelCompleted(response=ModelResponse(
                        parts=(TextPart(text="".join(parts)),) if parts else (),
                        usage=usage, observed_context=observed,
                        stop=LengthLimitedStop(limit_kind="max_output_tokens")
                        if event.get("stop_type") == "limit" else CompletedStop(),
                        provider_extensions=ProviderExtensions(provider="llama-server"),
                    ))
                    return
