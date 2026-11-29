"""Register subagent tools and prompt contributions."""

from __future__ import annotations
from dataclasses import replace
from XBotv2.agents.api.contracts import AGENT_CATALOG, AGENT_RUNTIME

from XBotv2.agentloop.api.contracts import TOOLS, INBOX
from XBotv2.agentloop.api.storage import ARCHIVE
from xcore.api.context import Context
from XBotv2.subagents.impl.service import SubagentCatalogPrompt, SubagentLauncher, SubagentTools
from XBotv2.agentloop.api.context_events import CONTEXT_COMPONENTS_BUILT
from XBotv2.core.api.tools import Tool
from XBotv2.subagents.api.contracts import SubagentsConfig, SUBAGENTS, SUBAGENT_CONTROL
from XBotv2.subagents.impl.control import ChildControl, mount_operations
from XBotv2.subagents.impl.service import SubagentCoordinator
from XBotv2.session.api.contracts import SESSION_INFO, SESSIONS


class SubagentsRuntimeComponent:
    inject = [
        SUBAGENTS,
        "thread_info",
        "sessions",
        AGENT_CATALOG,
        AGENT_RUNTIME,
        "no_plugins",
        ARCHIVE,
        INBOX,
        TOOLS,
    ]
    name = "xbot.subagents"
    provide = [SUBAGENT_CONTROL]

    def apply(
        self,
        ctx: Context,
        config: SubagentsConfig,
    ) -> None:
        timeout_seconds = config.timeout_seconds
        # The catalog is contributed per build (dynamic content), not as a
        # static prompt component registered from an out-of-apply listener.
        ctx.on(
            CONTEXT_COMPONENTS_BUILT,
            SubagentCatalogPrompt(ctx.require(AGENT_CATALOG), ctx.require(TOOLS)).contribute,
        )
        runtime = ctx.require(AGENT_RUNTIME)
        launcher = SubagentLauncher(
            catalog=ctx.require(AGENT_CATALOG),
            session=ctx.thread_info,
            sessions=ctx.sessions,
            coordinator=ctx.require(SUBAGENTS),
            current_model=runtime.current_selection,
            no_plugins=ctx.no_plugins,
            archive=ctx.require(ARCHIVE),
            inbox=ctx.require(INBOX),
            allowed_model_routes=config.allowed_model_routes,
        )
        handlers = SubagentTools(
            launcher=launcher,
        )
        control = ChildControl(
            launcher, lambda: runtime.current_selection().active, timeout_seconds
        )
        ctx.provide(SUBAGENT_CONTROL, control)
        ctx.pre_stop(launcher.close)
        tools = ctx.require(TOOLS)
        for name, handler in (("subagent", control.subagent), ("interact", control.interact_tool)):
            tools.register(
                replace(Tool.from_function(handler, name=name), disclosure_group="subagents")
            )
        ctx.require(TOOLS).register(
            replace(Tool.from_function(handlers.spawn_subagent), disclosure_group="subagents"),
            timeout_seconds=timeout_seconds or None,
        )
        for handler in (
            handlers.send_message,
            handlers.followup_task,
            handlers.list_subagents,
            handlers.wait_subagent,
            handlers.read_subagent,
            handlers.cancel_subagent,
            handlers.close_subagent,
        ):
            ctx.require(TOOLS).register(
                replace(
                    Tool.from_function(handler),
                    disclosure_group="subagents",
                )
            )


async def mount_thread(ctx, config):
    await ctx.plugin(SubagentsRuntimeComponent(), config)


mount_thread.supports_subagents = True
mount_thread.inject = ("thread_info",)
mount_thread.provide = (SUBAGENT_CONTROL,)
mount_thread.Config = SubagentsConfig


def mount_process(ctx, config):
    ctx.inject(["server", SESSIONS], mount_operations)


mount_process.inject = ()
mount_process.provide = ()
mount_process.Config = SubagentsConfig


def mount_session(ctx, config):
    session = ctx.require(SESSION_INFO)
    sessions = ctx.require(SESSIONS)
    sessions.set_child_limit(session.session_id, config.max_live_threads)
    ctx.provide(SUBAGENTS, SubagentCoordinator(session, sessions))


mount_session.inject = (SESSION_INFO, SESSIONS)
mount_session.provide = (SUBAGENTS,)
mount_session.Config = SubagentsConfig
