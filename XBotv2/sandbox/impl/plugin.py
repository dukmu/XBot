"""Sandbox component: the sandboxed execution policy as an XCore service.

The sandbox policy decides read/write/execute access for tool calls against
the workspace, data root, and session root.  Backends (bwrap today) and the
filesystem helpers stay inside this plugin package.  The policy registers
itself as a monotonic execution guard on ``ctx.tools`` — enforcement-only:
it denies paths outside the policy and never requests approval (human
approval belongs to the permission layer).

The plugin also exposes ``request_sandbox_access`` as an agent-facing tool
(the human-facing ``/sandbox add`` is still the way to widen the policy by
hand).  The Tool implementation and its apply-side policy mutation live in
:mod:`XBotv2.sandbox.impl.tools`; this module only wires dependencies and
registers the resulting Tool when the session is interactive.
"""

from __future__ import annotations
from XBotv2.commands.api.contracts import COMMANDS
from XBotv2.agents.api.contracts import AGENT_CATALOG
from XBotv2.agents.api.events import AGENT_CONFIGURED, COLLECT_AGENT_PLUGIN_SETTINGS
from XBotv2.agentloop.api.events import THREAD_INITIALIZED
from XBotv2.config.api.contracts import SETTINGS, SettingsPort

from XBotv2.agentloop.api.contracts import TOOLS
from xcore.api.context import Context
from XBotv2.config.api.events import PLUGIN_CONFIG_CHANGED, PluginConfigChanged
from XBotv2.agentloop.api.context import BuiltContext, InlinePromptComponent
from XBotv2.agentloop.api.context_events import CONTEXT_COMPONENTS_BUILT
from XBotv2.sandbox.impl.commands import build_sandbox_commands
from XBotv2.sandbox.api.models import SANDBOX, SandboxConfig
from XBotv2.permissions.api.models import APPROVAL
from XBotv2.coretools.api.execution import (
    CHECK_NETWORK_ACCESS,
    SELECT_FILESYSTEM_EXECUTOR,
    SELECT_SHELL_EXECUTOR,
    NetworkAccess,
)
from XBotv2.sandbox.impl.policy import SandboxPolicy
from XBotv2.sandbox.impl.bwrap import SandboxScratch
from XBotv2.session.api.events import COLLECT_STATUS_SLOTS, StatusSlots
from XBotv2.session.api.contracts import SESSIONS
from XBotv2.sandbox.impl.tools import (
    RequestSandboxAccessTool,
    build_apply_sandbox_access,
)


class SandboxComponent:
    inject = [
        "thread_paths",
        "artifacts",
        "thread_info",
        TOOLS,
        "data_root",
        "variables",
        "workspace_root",
        SETTINGS,
        "interactive",
        SESSIONS,
        AGENT_CATALOG,
        "sandbox_scratch",
    ]
    """Register the sandbox policy as ``ctx.sandbox`` and its guard."""

    name = "xbot.sandbox"
    Config = SandboxConfig

    async def apply(self, ctx: Context, config: SandboxConfig) -> None:
        info = ctx.thread_info
        parent_policy = None
        if info.parent_thread_id:
            parent = await ctx.require(SESSIONS).locate(info.session_id, info.parent_thread_id)
            parent_policy = parent.get(SANDBOX, strict=False)
        policy = SandboxPolicy(
            config,
            data_root=ctx.data_root,
            workspace_root=ctx.workspace_root,
            session_root=ctx.thread_paths.root,
            artifacts_root=ctx.thread_paths.artifacts_dir,
            variables=ctx.variables,
            artifacts=ctx.artifacts,
            parent=parent_policy,
            scratch=ctx.require("sandbox_scratch"),
        )
        ctx.set(SANDBOX, policy)
        ctx.require(TOOLS).guard(policy.make_guard())

        async def select_filesystem_executor(_event):
            return policy

        ctx.on(SELECT_FILESYSTEM_EXECUTOR, select_filesystem_executor)
        ctx.on(SELECT_SHELL_EXECUTOR, select_filesystem_executor)

        def check_egress(access: NetworkAccess) -> None:
            if policy.network:
                access.allow()
            else:
                access.deny("Sandbox network access is disabled")

        ctx.on(CHECK_NETWORK_ACCESS, check_egress)
        settings = ctx.require(SETTINGS)
        ctx.inject([COMMANDS], mount_commands)
        handlers = SandboxHandlers(policy, settings, config, ctx.require(AGENT_CATALOG))
        ctx.on(PLUGIN_CONFIG_CHANGED, handlers.update_policy)
        ctx.on(COLLECT_AGENT_PLUGIN_SETTINGS,
               lambda support: support.validators.update(sandbox=SandboxConfig.model_validate))
        ctx.on(THREAD_INITIALIZED,
               lambda event: handlers.select_agent(event.metadata.runtime_selection.agent_name))
        ctx.on(AGENT_CONFIGURED,
               lambda event: handlers.select_agent(event.runtime_selection.agent_name))
        ctx.on(CONTEXT_COMPONENTS_BUILT, handlers.contribute_context)
        ctx.on(COLLECT_STATUS_SLOTS, handlers.contribute_status)

        if ctx.interactive:
            ctx.inject([APPROVAL], mount_request_tool)


def mount_commands(ctx: Context) -> None:
    for command in build_sandbox_commands(ctx.require(SETTINGS), ctx.require(SANDBOX)):
        ctx.require(COMMANDS).register(command)


def mount_request_tool(ctx: Context) -> None:
    thread_scoped = ctx.thread_info.is_subagent
    policy = ctx.require(SANDBOX)
    apply_decision = build_apply_sandbox_access(
        ctx.require(SETTINGS), policy, thread_scoped=thread_scoped,
    )
    tool = RequestSandboxAccessTool(
        ctx.require(APPROVAL),
        apply_decision=apply_decision,
        session_scope_label="Allow for this thread" if thread_scoped else "",
        policy=policy,
    )
    ctx.require(TOOLS).register(tool.as_tool())


class SandboxHandlers:
    def __init__(self, policy: SandboxPolicy, settings: SettingsPort, config: SandboxConfig, catalog) -> None:
        self._policy = policy
        self._settings = settings
        self._config = config
        self._catalog = catalog
        self._agent = ""

    def select_agent(self, name: str) -> None:
        self._agent = name
        definition = self._catalog.get(name)
        overrides = definition.plugin_config.get("sandbox", {}) if definition else {}
        self._policy.replace_config(SandboxConfig.model_validate({**self._config.model_dump(), **overrides}))

    async def update_policy(self, event: PluginConfigChanged) -> None:
        if event.plugin_id == "sandbox":
            effective = self._settings.plugin_config("sandbox").effective
            self._config = SandboxConfig.model_validate(effective)
            self.select_agent(self._agent)

    def contribute_context(self, context: BuiltContext) -> None:
        context.components.append(
            InlinePromptComponent("system_prefix", "sandbox", self._policy.describe())
        )

    def contribute_status(self, slots: StatusSlots) -> None:
        writable = {"allow", "readwrite"}
        workspace_write = self._policy.default_access(workspace=True, write=True) in writable
        external_write = self._policy.default_access(workspace=False, write=True) in writable
        if not self._policy.enabled:
            mode = "off"
        elif workspace_write and external_write and self._policy.network:
            mode = "danger-full-access"
        elif workspace_write and not external_write and self._policy.network:
            mode = "workspace-write"
        elif not workspace_write and not external_write and not self._policy.network:
            mode = "readonly"
        else:
            mode = "custom"
        slots.add("sandbox", mode)


async def mount_thread(ctx, config):
    await SandboxComponent().apply(ctx, config)


mount_thread.supports_subagents = True
mount_thread.required_in_subagents = True
mount_thread.inject = getattr(SandboxComponent, "inject", ())
mount_thread.provide = ("sandbox",)
mount_thread.Config = getattr(SandboxComponent, "Config", None)


def mount_process(ctx: Context, config: SandboxConfig) -> None:
    scratch = SandboxScratch()
    ctx.set("sandbox_scratch", scratch)
    ctx.dispose(scratch.close)


mount_process.provide = ("sandbox_scratch",)
mount_process.inject = ()
mount_process.Config = SandboxConfig
