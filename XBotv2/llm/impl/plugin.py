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

import asyncio
from dataclasses import replace
import json
import logging

from xcore.api.context import Context
from xcore.api.services import ServiceKey
from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.agentloop.api.context import InlinePromptComponent
from XBotv2.agentloop.api.context_events import CONTEXT_COMPONENTS_BUILT
from XBotv2.llm.impl.service import LlmService, ModelService, ProviderPool
from XBotv2.llm.impl.config import MountLlmConfig
from XBotv2.core.api.operations import EmptyRequest
from XBotv2.core.api.tools import Tool, ToolOutcome, failed_text, succeeded_text
from XBotv2.llm.api.contracts import InvalidProviderConfig, LlmConfig, LIST_PROVIDERS, ProviderCatalog, LLM, MODEL
from XBotv2.loader.api.facets import facet

logger = logging.getLogger("xbotv2.llm")


async def mount_http(ctx: Context) -> None:
    from XBotv2.llm.api.protocol import ProviderSetupRequest
    from XBotv2.llm.impl.provider_setup import setup_provider
    from XBotv2.llm.impl.router import build_router
    from XBotv2.server.api.contracts import contribute_operations, contribute_router, operation

    await contribute_router(
        ctx,
        owner="xbot.llm.http",
        router=build_router(events=ctx, sessions=ctx.sessions),
    )
    await contribute_operations(
        ctx, operation("llm", "configuration.setup_provider", "llm.provider_setup", 1,
                       ProviderSetupRequest, setup_provider),
    )


def _create_openai(provider_config, model_config):
    from XBotv2.llm.impl.openai import create_openai_provider

    return create_openai_provider(provider_config, model_config)


def _create_responses(provider_config, model_config):
    from XBotv2.llm.impl.responses import create_responses_provider

    return create_responses_provider(provider_config, model_config)


def _create_anthropic(provider_config, model_config):
    from XBotv2.llm.impl.anthropic import create_anthropic_provider

    return create_anthropic_provider(provider_config, model_config)


def _create_llama_server(provider_config, model_config):
    from XBotv2.llm.impl.llama_server import create_provider

    return create_provider(provider_config, model_config)


async def _discover_llama_server(provider_config):
    from XBotv2.llm.impl.llama_server import discover

    return await discover(provider_config)


class ProviderDirectories:
    def __init__(self):
        from XBotv2.llm.impl.mock import create_mock_provider

        self._catalogs = {}
        self._factories = {
            "mock": create_mock_provider,
            "openai": _create_openai,
            "openai-responses": _create_responses,
            "anthropic": _create_anthropic,
            "llama-server": _create_llama_server,
        }
        self._pool = ProviderPool()
        self._discoverers = {"llama-server": _discover_llama_server}
        self._discovery = {}

    @staticmethod
    def _catalog_config(config: LlmConfig):
        valid, invalid, problem = (
            config.validated_catalog if isinstance(config, MountLlmConfig) else (config, {}, "")
        )
        key = (valid.model_dump_json(), tuple(sorted(invalid.items())), problem)
        return key, valid, invalid, problem

    def acquire(self, config, *, prepared=None):
        if self._pool.closing:
            raise RuntimeError("provider directories are closed")
        key, valid, invalid, catalog_error = prepared or self._catalog_config(config)
        item = self._catalogs.get(key)
        if item is None:
            for name, problem in invalid.items():
                logger.warning("Invalid provider %r: %s", name, problem)
            if catalog_error:
                logger.warning("%s", catalog_error)
            catalog = LlmService(
                valid,
                factories=self._factories,
                pool=self._pool,
                invalid_providers=invalid,
                catalog_error=catalog_error,
            )
            item = [catalog, 0]
            self._catalogs[key] = item
        item[1] += 1
        return item[0]

    async def acquire_live(self, config):
        key, valid, invalid, problem = self._catalog_config(config)
        pending = {name: provider for name, provider in valid.providers.items()
                   if provider.protocol in self._discoverers and not provider.models}
        if not pending or key in self._catalogs:
            return self.acquire(config, prepared=(key, valid, invalid, problem))
        async def resolve(provider):
            try:
                return await self._discoverers[provider.protocol](provider)
            except InvalidProviderConfig as error:
                return str(error)

        def probe(provider):
            identifier = provider.model_dump_json()
            if identifier not in self._discovery:
                task = asyncio.create_task(resolve(provider))
                self._discovery[identifier] = task
                task.add_done_callback(lambda _: self._discovery.pop(identifier, None))
            return self._discovery[identifier]

        results = await asyncio.gather(*(asyncio.shield(probe(provider)) for provider in pending.values()))
        providers, invalid = dict(valid.providers), dict(invalid)
        for name, result in zip(pending, results, strict=True):
            if isinstance(result, str):
                invalid[name] = result
                del providers[name]
            else:
                providers[name] = result
        return self.acquire(config, prepared=(key, valid.model_copy(update={"providers": providers}), invalid, problem))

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
        tasks = tuple(self._discovery.values())
        self._discovery.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._pool.close()


PROVIDER_DIRECTORY = ServiceKey[ProviderDirectories]("llm.directory")


@facet(inject=('runtime_log',), provide=(LLM, PROVIDER_DIRECTORY), config=MountLlmConfig)
async def mount_process(ctx, config):
    directory = ProviderDirectories()
    ctx.dispose(directory.close)
    ctx.provide(PROVIDER_DIRECTORY, directory)
    service = await directory.acquire_live(config)
    ctx.provide(LLM, service)
    ctx.on(LIST_PROVIDERS.name, ProviderCatalogHandler(service).list_providers)
    ctx.inject(["server", "sessions"], mount_http)


@facet(
    inject=(PROVIDER_DIRECTORY,),
    provide=(LLM, MODEL),
    config=MountLlmConfig,
    supports_subagents=True,
)
async def mount_thread(ctx, config):
    directory = ctx.require(PROVIDER_DIRECTORY)
    service = await directory.acquire_live(config)
    model = ModelService()

    async def close():
        try:
            await model.close()
        finally:
            directory.release(config, service)

    ctx.dispose(close)
    ctx.provide(LLM, service)
    ctx.provide(MODEL, model)
    catalog = ProviderCatalogHandler(service)
    ctx.on(LIST_PROVIDERS.name, catalog.list_providers)

    def register_catalog(scope: Context) -> None:
        tools = scope.require(TOOLS)
        tools.register(replace(
            Tool.from_function(catalog.list_models), kind="search", disclosure_group="models",
        ))

        def contribute(event) -> None:
            if tools.resolve("list_models") and tools.resolve("discover_tools"):
                event.components.append(InlinePromptComponent(
                    stage="context_suffix",
                    source="xbot.llm.model_catalog",
                    text="To check configured providers and models, call discover_tools(group='models'), then list_models.",
                ))

        scope.on(CONTEXT_COMPONENTS_BUILT, contribute)

    ctx.inject((TOOLS,), register_catalog)


class ProviderCatalogHandler:
    def __init__(self, service: LlmService) -> None:
        self._service = service

    def list_providers(self, _request: EmptyRequest) -> ProviderCatalog:
        return self._service.catalog()

    def list_models(self, provider: str = "", model: str = "") -> ToolOutcome:
        """Look up configured model providers and their capabilities.

        Omit both fields to list provider names, default models, and local
        configuration problems such as missing credentials. Set provider
        to list its models, or set both to see one model and its reasoning tiers.
        """
        catalog = self._service.catalog()
        if not provider:
            if model:
                return failed_text("provider_required", "Specify the provider of the model.")
            return succeeded_text(json.dumps({
                "default": catalog.default,
                "providers": [entry.model_dump(mode="json", exclude={"models"})
                              for entry in catalog.providers],
                "warnings": catalog.warnings,
            }, ensure_ascii=False))
        name = catalog.default if provider == "default" else provider
        for entry in catalog.providers:
            if entry.name != name:
                continue
            if not model:
                return succeeded_text(entry.model_dump_json())
            for candidate in entry.models:
                if candidate.model == model:
                    return succeeded_text(candidate.model_dump_json())
            return failed_text("model_not_found", f"Unknown model {name}/{model}.")
        return failed_text("provider_not_found", f"Unknown configured provider {provider!r}.")
