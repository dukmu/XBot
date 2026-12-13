"""Compose Agent catalog, runtime, and HTTP integration."""

from __future__ import annotations
from XBotv2.session.api.storage import THREAD_REPOSITORY

from XBotv2.agentloop.api.contracts import INBOX, TOOLS
from XBotv2.agentloop.api.state import LOOP_STATE
from pathlib import Path
from pydantic import BaseModel, ConfigDict
from XBotv2.agentloop.api.context_events import CONTEXT_COMPONENTS_BUILT
from xcore.api.context import Context
from xcore.api.services import ServiceKey
from XBotv2.agents.impl.builtins import BUILTIN_AGENT_DEFINITIONS
from XBotv2.agents.impl.catalog import AgentCatalog
from XBotv2.agents.api.contracts import (
    AGENT_CATALOG,
    AGENT_RUNTIME,
    AgentCatalog as AgentCatalogData,
    AgentCatalogPort,
    AgentSelection,
    LIST_AGENTS,
    SELECT_AGENT,
    SelectAgent,
)
from XBotv2.agents.impl.loader import AgentSources, load_definitions
from XBotv2.agents.impl.service import AgentsService
from XBotv2.agents.impl.instructions import WorkspaceInstructions
from XBotv2.core.api.operations import EmptyRequest
from XBotv2.config.api.contracts import SETTINGS
from XBotv2.config.api.resources import CONFIG_RESOURCES
from XBotv2.agents.impl.resources import AgentResources
from XBotv2.llm.api.contracts import LLM, MODEL
from XBotv2.llm.api.contracts import (
    EffortSelection,
    ProviderSelection,
    SELECT_EFFORT,
    SELECT_PROVIDER,
    SelectEffort,
    SelectProvider,
)
from XBotv2.loader.api.facets import facet


_AGENT_SOURCES: ServiceKey[AgentSources] = ServiceKey("agents.sources")


class AgentsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace_instructions: bool = True

_CATALOG_DEPENDENCIES = [
    _AGENT_SOURCES,
    "runtime_paths",
    "variables",
    "workspace_root",
    "no_plugins",
    "core_only",
]
_RUNTIME_DEPENDENCIES = [
    AGENT_CATALOG,
    SETTINGS,
    LLM,
    MODEL,
    TOOLS,
    "artifacts",
    LOOP_STATE,
    # The inbox is composed by agentloop after state restoration; requiring it
    # here builds the engine only after restored input is on hand, with no
    # reliance on plugin-tree order.
    INBOX,
    THREAD_REPOSITORY,
    "agent_options",
    "thread_info",
    "runtime_log",
]


def mount_catalog(ctx: Context) -> None:
    sources = ctx.require(_AGENT_SOURCES)
    paths = ctx.require("runtime_paths")
    catalog = AgentCatalog(sources=sources)
    definitions = {
        definition.name: definition for definition in BUILTIN_AGENT_DEFINITIONS
    }
    definitions.update(
        {
            definition.name: definition
            for definition in load_definitions(
                (paths.settings_root or paths.data_dir) / ".agents",
                ctx.variables,
                sources=sources,
            )
        }
    )
    for definition in definitions.values():
        catalog.register(definition)
    catalog.register_markdown(
        Path(ctx.workspace_root) / ".agents",
        variables=ctx.variables,
        overlay=True,
    )
    ctx.set(AGENT_CATALOG, catalog)


async def mount_runtime(ctx: Context) -> None:
    repository = ctx.require(THREAD_REPOSITORY)
    service = AgentsService(
        catalog=ctx.require(AGENT_CATALOG),
        events=ctx,
        state=ctx.require(LOOP_STATE),
        settings=ctx.require(SETTINGS),
        providers=ctx.require(LLM),
        model=ctx.require(MODEL),
        tools=ctx.require(TOOLS),
        runtime_log=ctx.runtime_log,
        stored_facts=await repository.load(),
        session_title=await repository.session_title(),
    )
    ctx.set(AGENT_RUNTIME, service)
    await service.bind(ctx.agent_options, ctx.thread_info)
    AgentRuntimeOperations(service, ctx.require(AGENT_CATALOG)).register(ctx)
    ctx.on("ready", service.announce_initialized)


async def mount_http(ctx: Context) -> None:
    from XBotv2.agents.impl.router import build_router
    from XBotv2.server.api.contracts import contribute_router

    await contribute_router(
        ctx,
        owner="xbot.agents.http",
        router=build_router(sessions=ctx.sessions),
    )


class AgentRuntimeOperations:
    """Bind typed operations and commands to one active Agent runtime."""

    def __init__(self, service: AgentsService, catalog: AgentCatalogPort) -> None:
        self._service = service
        self._catalog = catalog

    def list_agents(self, _request: EmptyRequest) -> AgentCatalogData:
        return AgentCatalogData(
            active=self._service.current_selection().active,
            agents=tuple(
                definition
                for definition in self._catalog.definitions()
                if not definition.hidden
            ),
        )

    async def select_agent(self, request: SelectAgent) -> AgentSelection:
        return await self._service.select(request.name)

    async def select_provider(self, request: SelectProvider) -> ProviderSelection:
        return await self._service.select_provider(request.name, model=request.model)

    async def select_effort(self, request: SelectEffort) -> EffortSelection:
        return await self._service.select_effort(request.effort)

    def register(self, ctx: Context) -> None:
        ctx.on(LIST_AGENTS.name, self.list_agents)
        ctx.on(SELECT_AGENT.name, self.select_agent)
        ctx.on(SELECT_PROVIDER.name, self.select_provider)
        ctx.on(SELECT_EFFORT.name, self.select_effort)


@facet(
    inject=tuple(_CATALOG_DEPENDENCIES),
    provide=(AGENT_CATALOG, AGENT_RUNTIME),
    config=AgentsConfig,
    supports_subagents=True,
)
def mount_thread(ctx: Context, config: AgentsConfig) -> None:
    mount_catalog(ctx)
    if config.workspace_instructions and not (ctx.no_plugins or ctx.core_only):
        instructions = WorkspaceInstructions(Path(ctx.workspace_root) / "AGENTS.md", ctx.variables)
        ctx.on(CONTEXT_COMPONENTS_BUILT, instructions.contribute)
    ctx.inject(_RUNTIME_DEPENDENCIES, mount_runtime)


def mount_resources(ctx: Context) -> None:
    resources = AgentResources(ctx.sessions)
    ctx.require(CONFIG_RESOURCES).register(
        "agent", resources, resolve=resources.resolve_resource, validate=resources.validate,
    )


@facet(provide=(_AGENT_SOURCES,))
def mount_process(ctx, config):
    sources = AgentSources()
    ctx.set(_AGENT_SOURCES, sources)
    ctx.dispose(sources.close)
    ctx.inject([CONFIG_RESOURCES, "sessions"], mount_resources)
    ctx.inject(["server", "sessions"], mount_http)
