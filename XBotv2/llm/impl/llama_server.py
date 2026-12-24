"""llama-server model discovery and Messages request options."""

from __future__ import annotations

import asyncio

import httpx
from anthropic import omit
from pydantic import JsonValue

from XBotv2.core.api.domain import GenerationSettings
from XBotv2.llm.api.contracts import InvalidProviderConfig, ModelConfig, ProviderConfig
from XBotv2.llm.impl.anthropic import AnthropicProvider
from XBotv2.llm.impl.client import _provider_arguments, provider_api_key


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
            advertised = item.get("architecture", {}).get("input_modalities", ())
            supported = AnthropicProvider.supported_input_modalities.intersection(advertised)
            models.append(ModelConfig(
                model=name, max_context_tokens=capacity,
                input_modalities=["text", *sorted(supported - {"text"})],
                max_output_tokens=min(maximum, max(1, capacity // 4)),
            ))
    if not models:
        raise ValueError("llama-server did not report a text model with known context size; configure models explicitly")
    default = config.default_model or models[0].model
    if all(model.model != default for model in models):
        raise ValueError(f"llama-server did not report a context size for {default!r}")
    return config.model_copy(update={"default_model": default, "models": models})


class LlamaServerMessages(AnthropicProvider):
    supports_native_discovery = False
    supports_explicit_cache = False
    _OVERFLOW_TYPES = AnthropicProvider._OVERFLOW_TYPES | {"exceed_context_size_error"}

    def _generation_options(self, settings: GenerationSettings) -> dict[str, JsonValue]:
        reasoning = settings.mode.kind == "reasoning"
        options: dict[str, JsonValue] = {
            "chat_template_kwargs": {"enable_thinking": reasoning},
        }
        if reasoning:
            options["reasoning_effort"] = settings.mode.effort
        return {"extra_params": options}


def create_provider(config: ProviderConfig, model: ModelConfig) -> AnthropicProvider:
    args = _provider_arguments(config, model, api_key_required=False)
    headers = dict(config.headers)
    configured = {name.lower() for name in headers}
    if "authorization" not in configured:
        headers["Authorization"] = omit
    if not args["api_key"] and "x-api-key" not in configured:
        headers["X-Api-Key"] = omit
    return LlamaServerMessages(**args, extra_headers=headers)
