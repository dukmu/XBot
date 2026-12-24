"""Provider route directory and configured provider definitions (``ctx.llm``).

Aligns with DeepSeek Harness's ``dsh-llm``: the service is a provider
directory — adapter routes register their factories (``ctx.llm.register``)
and application composition acquires a client from the directory.
The
service also carries the *configured* providers from the ``llm`` plugin's
tree config (``default`` + ``providers``), so runtime code can resolve a
provider by name without reading a separate ``providers.yaml`` document.

Provider definitions are validated after the configuration loader expands
environment references. Concrete remote adapters validate their credential
when they are created.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Callable
from XBotv2.llm.impl.client import KEYED_PROTOCOLS, provider_api_key
from XBotv2.llm.api.contracts import (
    InvalidProviderConfig,
    LlmConfig,
    ModelConfig,
    ProviderConfig,
    UnknownProviderError,
    LlmServicePort,
    ModelDescription,
    ModelPort,
    ProviderCatalog,
    ProviderDescription,
    ProviderUse,
)
from XBotv2.core.api.providers import Provider, ProviderCapabilities
from XBotv2.core.api.provider import ModelRequest
from XBotv2.core.api.stream import ModelStreamEvent

ProviderFactory = Callable[..., Provider]


class LlmService(LlmServicePort):
    """Provider route directory with configured provider definitions."""

    def __init__(
        self,
        config: LlmConfig,
        *,
        factories: dict[str, ProviderFactory] | None = None,
        pool: ProviderPool | None = None,
        invalid_providers: dict[str, str] | None = None,
        catalog_error: str = "",
    ) -> None:
        self._factories: dict[str, ProviderFactory] = factories if factories is not None else {}
        self._config = config
        self._invalid_providers = invalid_providers or {}
        self._catalog_error = catalog_error
        self._pool = pool if pool is not None else ProviderPool()

    def register(self, provider: str, factory: ProviderFactory) -> None:
        if provider in self._factories:
            raise ValueError(f"Provider {provider!r} is already registered")
        self._factories[provider] = factory

    def unregister(self, provider: str) -> bool:
        return self._factories.pop(provider, None) is not None

    def providers(self) -> tuple[str, ...]:
        """Adapter route names (openai / anthropic / mock / ...)."""
        return tuple(self._factories)

    def has(self, provider: str) -> bool:
        return provider in self._factories

    def default_name(self) -> str:
        """Name of the provider used when no provider is selected."""
        return self._config.default_provider

    def names(self) -> tuple[str, ...]:
        """Configured provider names (minimax / deepseek / ...)."""
        return tuple(self._config.providers)

    def _unavailable_reason(self, provider: ProviderConfig) -> str:
        if not self.has(provider.protocol):
            return f"Unknown protocol implementation: {provider.protocol!r}"
        if provider.protocol in KEYED_PROTOCOLS:
            try:
                provider_api_key(provider, provider.default_model)
            except InvalidProviderConfig as error:
                return str(error)
        return ""

    def catalog(self) -> ProviderCatalog:
        warnings = [
            f"Invalid provider {name!r}: {problem}"
            for name, problem in self._invalid_providers.items()
        ]
        default = self.default_name()
        if self._catalog_error:
            warnings.append(self._catalog_error)
        elif default not in self._config.providers and default not in self._invalid_providers:
            warnings.append(f"Default provider is unavailable: {default}")
        return ProviderCatalog(
            default=default,
            warnings=tuple(warnings),
            providers=tuple(
                ProviderDescription(
                    name=name,
                    provider=provider.protocol,
                    default_model=provider.default_model,
                    unavailable_reason=self._unavailable_reason(provider),
                    models=tuple(
                        ModelDescription(
                            model=model.model,
                            max_context_tokens=model.max_context_tokens,
                            max_output_tokens=model.max_output_tokens,
                            reasoning_effort=model.reasoning_effort or "",
                            effort=tuple(model.effort or ()),
                            thinking=model.thinking or "",
                            input_modalities=tuple(model.input_modalities),
                            tool_discovery=model.tool_discovery, cache_control=model.cache_control,
                        )
                        for model in provider.models
                    ),
                )
                for name, provider in self._config.providers.items()
            ),
        )

    def provider_config(
        self,
        name: str,
    ) -> ProviderConfig:
        """Return one validated provider entry; ``default`` is an alias."""
        if name == "default":
            name = self._config.default_provider
        if self._catalog_error:
            raise InvalidProviderConfig(self._catalog_error)
        if problem := self._invalid_providers.get(name):
            raise InvalidProviderConfig(f"Invalid provider {name!r}: {problem}")
        provider = self._config.providers.get(name)
        if provider is None:
            available = ", ".join(self.names()) or "(none)"
            raise UnknownProviderError(
                f"Unknown provider config: {name}. "
                f"Configured providers: {available}."
            )
        return provider

    def acquire(
        self,
        provider_config: ProviderConfig,
        model_config: ModelConfig | None = None,
    ) -> "ProviderLease":
        model_config = model_config or provider_config.resolve()
        factory = self._factories.get(provider_config.protocol)
        if factory is None:
            raise InvalidProviderConfig(
                f"Unknown protocol implementation: {provider_config.protocol!r}"
            )
        return self._pool.acquire(factory, provider_config, model_config)


class ProviderPool:
    """Retain matching clients across catalogs until their last use ends."""

    def __init__(self) -> None:
        self._clients = {}
        self._close_task = None
        self._releasing = set()

    @property
    def closing(self) -> bool:
        return self._close_task is not None

    def acquire(self, factory: ProviderFactory, provider: ProviderConfig, model: ModelConfig) -> ProviderLease:
        if self.closing:
            raise RuntimeError("provider pool is closed")
        key = (provider.model_dump_json(), model.model_dump_json())
        entry = self._clients.get(key)
        if entry is None:
            entry = _Client(factory(provider, model))
            self._clients[key] = entry
        entry.references += 1
        return ProviderLease(self, key, entry)

    async def _release(self, key, entry):
        entry.references -= 1
        if not entry.references and self._clients.get(key) is entry:
            del self._clients[key]
            task = asyncio.create_task(entry.close())
            self._releasing.add(task)
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
            finally:
                self._releasing.discard(task)

    async def close(self):
        if self._close_task is None:
            entries = list(self._clients.values())
            releasing = list(self._releasing)
            self._clients.clear()

            async def close_entries():
                async def close_entry(entry):
                    await entry.drained.wait()
                    await entry.close()

                results = await asyncio.gather(*(close_entry(entry) for entry in entries), *releasing, return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result

            self._close_task = asyncio.create_task(close_entries())
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await self._close_task
            raise


class _Client:
    def __init__(self, provider: Provider):
        self.provider = provider
        self.references = 0
        self.streams = 0
        self.drained = asyncio.Event()
        self.drained.set()
        self.close_task = None

    async def close(self):
        if self.close_task is None:
            self.close_task = asyncio.create_task(self.provider.close())
        try:
            await asyncio.shield(self.close_task)
        except asyncio.CancelledError:
            await self.close_task
            raise


class ProviderLease:
    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._entry.provider.capabilities

    def __init__(self, pool: ProviderPool, key, entry):
        self._pool, self._key, self._entry = pool, key, entry
        self._released = False

    async def close(self):
        if not self._released:
            self._released = True
            await self._pool._release(self._key, self._entry)

    async def astream(self, request):
        if self._released or self._pool.closing:
            raise RuntimeError("provider lease is closed")
        entry = self._entry
        entry.references += 1
        entry.streams += 1
        entry.drained.clear()
        try:
            async with aclosing(entry.provider.astream(request)) as stream:
                async for chunk in stream:
                    yield chunk
        finally:
            entry.streams -= 1
            if not entry.streams:
                entry.drained.set()
            await self._pool._release(self._key, entry)


class ModelService(ModelPort):
    """Thread binding; active streams retain the selected client independently."""

    def __init__(self) -> None:
        self._provider = None
        self._use: ProviderUse | None = None
        self._closed = False

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._provider.capabilities

    async def replace(self, provider: ProviderUse) -> None:
        if self._closed:
            await provider.close()
            raise RuntimeError("model port is closed")
        previous, self._use = self._use, provider
        self._provider = provider
        if previous is not None:
            await previous.close()

    async def replace_override(self, provider: Provider) -> None:
        if self._closed:
            raise RuntimeError("model port is closed")
        previous, self._use = self._use, None
        self._provider = provider
        if previous is not None:
            await previous.close()

    async def close(self):
        self._closed = True
        previous, self._use = self._use, None
        self._provider = None
        if previous is not None:
            await previous.close()

    async def astream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        provider = self._provider
        if provider is None:
            raise RuntimeError("model port is not bound")
        async with aclosing(provider.astream(request)) as stream:
            async for chunk in stream:
                yield chunk


__all__ = ["LlmService", "ModelService"]
