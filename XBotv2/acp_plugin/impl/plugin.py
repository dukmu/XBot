"""XCore component for the ACP stdio carrier."""

from __future__ import annotations

from xcore.api.context import Context
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.acp_plugin.api.contracts import ACPConfig, ACP_SERVER
from XBotv2.acp_plugin.impl.xbot_agent import XBotACPAgent
from XBotv2.loader.api.facets import facet


@facet(inject=('sessions', 'runtime_log', ARCHIVE), provide=(ACP_SERVER,), config=ACPConfig)
def mount_process(ctx: Context, config: ACPConfig) -> None:
    agent = XBotACPAgent(
        sessions=ctx.sessions,
        archive=ctx.require(ARCHIVE),
        provider_name=config.provider_name,
        no_plugins=config.no_plugins,
        selected_agent=config.selected_agent,
        runtime_log=ctx.runtime_log,
    )
    ctx.provide(ACP_SERVER, agent)
    ctx.pre_stop(agent.close)
