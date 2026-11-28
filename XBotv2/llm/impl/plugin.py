"""LLM component: provider route directory and tree provider config.

Aligns with DeepSeek Harness's ``dsh-llm``: ``ctx.llm`` is a provider
directory (``LlmService``); this plugin registers the built-in provider
adapters (openai-compatible / anthropic / mock) and loads the configured
provider definitions (``default`` + ``providers``) from its tree config —
there is no separate ``providers.yaml`` document. Application composition
acquires the model client through the provider directory and passes the
provider-neutral port to the loop.
"""

from __future__ import annotations

import logging

from xcore.api.context import Context
from xcore.api.services import ServiceKey
from XBotv2.llm.impl.service import LlmService, ModelService, ProviderPool
from XBotv2.llm.impl.config import MountLlmConfig
from XBotv2.core.api.operations import EmptyRequest
from XBotv2.llm.api.contracts import LlmConfig, LIST_PROVIDERS, ProviderCatalog, LLM, MODEL

logger = logging.getLogger("xbotv2.llm")


async def mount_http(ctx: Context) -> None:
    from XBotv2.llm.impl.router import build_router
    from XBotv2.server.api.contracts import contribute_router

    await contribute_router(
        ctx,
        owner="xbot.llm.http",
        router=build_router(events=ctx, sessions=ctx.sessions),
    )


def _create_openai(provider_config, model_config):
    from XBotv2.llm.impl.openai import create_openai_provider

    return create_openai_provider(provider_config, model_config)


def _create_anthropic(provider_config, model_config):
    from XBotv2.llm.impl.anthropic import create_anthropic_provider

    return create_anthropic_provider(provider_config, model_config)


def build_llm_service(
    config: LlmConfig | None = None,
    *,
    factories=None,
    pool: ProviderPool | None = None,
    invalid_providers: dict[str, str] | None = None,
    catalog_error: str = "",
) -> LlmService:
    """Create an ``LlmService`` with the built-in adapters and tree config.

    Used by the llm plugin's ``apply`` and by server-root / CLI code that
    needs the provider directory before a session mounts the plugin.
    """
    from XBotv2.llm.impl.mock import create_mock_provider

    if config is None:
        config = LlmConfig()
    service = LlmService(
        config,
        factories=factories,
        pool=pool,
        invalid_providers=invalid_providers,
        catalog_error=catalog_error,
    )
    if factories is None:
        service.register("mock", create_mock_provider)
        service.register("openai", _create_openai)
        service.register("anthropic", _create_anthropic)
    return service


class ProviderDirectories:
    def __init__(self):
        self._catalogs = {}
        self._factories = None
        self._pool = ProviderPool()

    @staticmethod
    def _catalog_config(config: LlmConfig):
        valid, invalid, problem = (
            config.validated_catalog if isinstance(config, MountLlmConfig) else (config, {}, "")
        )
        key = (valid.model_dump_json(), tuple(sorted(invalid.items())), problem)
        return key, valid, invalid, problem

    def acquire(self, config):
        if self._pool.closing:
            raise RuntimeError("provider directories are closed")
        key, valid, invalid, catalog_error = self._catalog_config(config)
        item = self._catalogs.get(key)
        if item is None:
            for name, problem in invalid.items():
                logger.warning("Invalid provider %r: %s", name, problem)
            if catalog_error:
                logger.warning("%s", catalog_error)
            catalog = build_llm_service(
                valid,
                factories=self._factories,
                pool=self._pool,
                invalid_providers=invalid,
                catalog_error=catalog_error,
            )
            self._factories = catalog._factories
            item = [catalog, 0]
            self._catalogs[key] = item
        item[1] += 1
        return item[0]

    def release(self, config, service):
        key, _, _, _ = self._catalog_config(config)
        item = self._catalogs.get(key)
        if item is None or item[0] is not service:
            return
        item[1] -= 1
        if item[1] == 0:
            del self._catalogs[key]

    async def close(self):
        self._catalogs.clear()
        await self._pool.close()


PROVIDER_DIRECTORY = ServiceKey[ProviderDirectories]("llm.directory")


def mount_process(ctx, config):
    directory = ProviderDirectories()
    ctx.dispose(directory.close)
    ctx.provide(PROVIDER_DIRECTORY, directory)
    service = directory.acquire(config)
    ctx.provide(LLM, service)
    ctx.on(LIST_PROVIDERS.name, ProviderCatalogHandler(service).list_providers)
    ctx.inject(["server", "sessions"], mount_http)

mount_process.inject = ("runtime_log",)
mount_process.provide = (LLM, PROVIDER_DIRECTORY)
mount_process.Config = MountLlmConfig


def mount_thread(ctx, config):
    directory = ctx.require(PROVIDER_DIRECTORY)
    service = directory.acquire(config)
    model = ModelService()

    async def close():
        try:
            await model.close()
        finally:
            directory.release(config, service)

    ctx.dispose(close)
    ctx.provide(LLM, service)
    ctx.provide(MODEL, model)
    ctx.on(LIST_PROVIDERS.name, ProviderCatalogHandler(service).list_providers)

mount_thread.supports_subagents = True
mount_thread.inject = (PROVIDER_DIRECTORY,)
mount_thread.provide = (LLM, MODEL)
mount_thread.Config = MountLlmConfig


class ProviderCatalogHandler:
    def __init__(self, service: LlmService) -> None:
        self._service = service

    def list_providers(self, _request: EmptyRequest) -> ProviderCatalog:
        return self._service.catalog()
