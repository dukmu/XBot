"""Execution isolation and network enforcement for the active thread."""

from __future__ import annotations
from XBotv2.commands.api.contracts import COMMANDS
from XBotv2.agents.api.contracts import AGENT_CATALOG
from XBotv2.agents.api.events import AGENT_CONFIGURED, COLLECT_AGENT_PLUGIN_SETTINGS
from XBotv2.agentloop.api.events import THREAD_INITIALIZED
from XBotv2.config.api.contracts import SETTINGS, SettingsPort

from xcore.api.context import Context
from XBotv2.config.api.events import PLUGIN_CONFIG_CHANGED, PluginConfigChanged
from XBotv2.agentloop.api.context import BuiltContext, InlinePromptComponent
from XBotv2.agentloop.api.context_events import CONTEXT_COMPONENTS_BUILT
from XBotv2.sandbox.impl.commands import build_sandbox_commands
from XBotv2.sandbox.api.models import SANDBOX, SandboxConfig
from XBotv2.permissions.api.paths import PATH_PERMISSIONS
from XBotv2.coretools.api.execution import (
    CHECK_NETWORK_ACCESS,
    SELECT_FILESYSTEM_EXECUTOR,
    SELECT_SHELL_EXECUTOR,
    NetworkAccess,
)
from XBotv2.sandbox.impl.executor import SandboxExecutor
from XBotv2.sandbox.impl.bwrap import SandboxScratch
from XBotv2.session.api.events import COLLECT_STATUS_SLOTS, StatusSlots
from XBotv2.session.api.contracts import SESSIONS
from XBotv2.loader.api.facets import facet


@facet(
    inject=(
        'thread_info',
        'variables',
        PATH_PERMISSIONS,
        SETTINGS,
        SESSIONS,
        AGENT_CATALOG,
        'sandbox_scratch',
    ),
    provide=('sandbox',),
    config=SandboxConfig,
    supports_subagents=True,
    required_in_subagents=True,
)
async def mount_thread(ctx: Context, config: SandboxConfig) -> None:
    info = ctx.thread_info
    parent_executor = None
    if info.parent_thread_id:
        parent = await ctx.require(SESSIONS).locate(info.session_id, info.parent_thread_id)
        parent_executor = parent.get(SANDBOX, strict=False)
    executor = SandboxExecutor(
        config,
        paths=ctx.require(PATH_PERMISSIONS),
        variables=ctx.variables,
        parent=parent_executor,
        scratch=ctx.require("sandbox_scratch"),
    )
    ctx.set(SANDBOX, executor)

    ctx.on(SELECT_FILESYSTEM_EXECUTOR, lambda _event: executor, prepend=True)
    ctx.on(SELECT_SHELL_EXECUTOR, lambda _event: executor)

    def check_egress(access: NetworkAccess) -> None:
        if executor.network:
            access.allow()
        else:
            access.deny("Sandbox network access is disabled")

    ctx.on(CHECK_NETWORK_ACCESS, check_egress)
    settings = ctx.require(SETTINGS)
    ctx.inject([COMMANDS], mount_commands)
    handlers = SandboxHandlers(executor, settings, config, ctx.require(AGENT_CATALOG))
    ctx.on(PLUGIN_CONFIG_CHANGED, handlers.update_config)
    ctx.on(COLLECT_AGENT_PLUGIN_SETTINGS,
           lambda support: support.validators.update(sandbox=SandboxConfig.model_validate))
    ctx.on(THREAD_INITIALIZED,
           lambda event: handlers.select_agent(event.metadata.runtime_selection.agent_name))
    ctx.on(AGENT_CONFIGURED,
           lambda event: handlers.select_agent(event.runtime_selection.agent_name))
    ctx.on(CONTEXT_COMPONENTS_BUILT, handlers.contribute_context)
    ctx.on(COLLECT_STATUS_SLOTS, handlers.contribute_status)


def mount_commands(ctx: Context) -> None:
    for command in build_sandbox_commands(ctx.require(SETTINGS), ctx.require(SANDBOX)):
        ctx.require(COMMANDS).register(command)


class SandboxHandlers:
    def __init__(self, executor: SandboxExecutor, settings: SettingsPort, config: SandboxConfig, catalog) -> None:
        self._executor = executor
        self._settings = settings
        self._config = config
        self._catalog = catalog
        self._agent = ""

    def select_agent(self, name: str) -> None:
        self._agent = name
        definition = self._catalog.get(name)
        overrides = definition.plugin_config.get("sandbox", {}) if definition else {}
        self._executor.replace_config(SandboxConfig.model_validate({**self._config.model_dump(), **overrides}))

    async def update_config(self, event: PluginConfigChanged) -> None:
        if event.plugin_id == "sandbox":
            effective = self._settings.plugin_config("sandbox").effective
            self._config = SandboxConfig.model_validate(effective)
            self.select_agent(self._agent)

    def contribute_context(self, context: BuiltContext) -> None:
        context.components.append(
            InlinePromptComponent("system_prefix", "sandbox", self._executor.describe())
        )

    def contribute_status(self, slots: StatusSlots) -> None:
        writable = {"allow", "readwrite"}
        workspace_write = self._executor.paths.default_access(workspace=True, write=True) in writable
        external_write = self._executor.paths.default_access(workspace=False, write=True) in writable
        if not self._executor.enabled:
            mode = "off"
        elif workspace_write and external_write and self._executor.network:
            mode = "danger-full-access"
        elif workspace_write and not external_write and self._executor.network:
            mode = "workspace-write"
        elif not workspace_write and not external_write and not self._executor.network:
            mode = "readonly"
        else:
            mode = "custom"
        slots.add("sandbox", mode)


@facet(provide=('sandbox_scratch',), config=SandboxConfig)
def mount_process(ctx: Context, config: SandboxConfig) -> None:
    scratch = SandboxScratch()
    ctx.set("sandbox_scratch", scratch)
    ctx.dispose(scratch.close)
