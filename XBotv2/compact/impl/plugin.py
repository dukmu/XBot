"""Conversation history compaction plugin registration."""

from __future__ import annotations
from XBotv2.llm.api.contracts import LLM, MODEL

from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.api.context import CONTEXT_BUILDER
from xcore.api.context import Context
from XBotv2.commands.api.contracts import COMMANDS, Command
from XBotv2.agentloop.api.events import Events
from XBotv2.compact.api.contracts import CompactConfig
from XBotv2.compact.impl.service import CompactService
from XBotv2.compact.impl.tools import build_compact_tool
from XBotv2.session.api.events import COLLECT_STATUS_SLOTS


class CompactPlugin:
    inject = (TOOLS, LLM, MODEL, LOOP_STATE, "artifacts", CONTEXT_BUILDER)
    name = "compact"
    Config = CompactConfig

    def apply(self, ctx: Context, config: CompactConfig) -> None:
        service = CompactService(
            events=ctx,
            model=ctx.require(MODEL),
            providers=ctx.require(LLM),
            state=ctx.require(LOOP_STATE),
            config=config,
            artifacts=ctx.artifacts,
            compiler=ctx.require(CONTEXT_BUILDER),
        )

        ctx.dispose(service._dispose)
        ctx.on(Events.BEFORE_CONTEXT_BUILD, service._on_before_context)
        ctx.on(Events.MODEL_REQUEST_READY, service._on_model_request_ready)
        ctx.on(Events.MODEL_REQUEST_ERROR, service._on_model_request_error)
        ctx.on(Events.MODEL_RESPONSE_OBSERVED, service._on_after_model_response)
        ctx.on(Events.TURN_END, service._on_turn_end)
        ctx.on(COLLECT_STATUS_SLOTS, service.contribute_status)
        ctx.require(TOOLS).register(build_compact_tool(service))
        def register_command(scope: Context) -> None:
            scope.require(COMMANDS).register(Command(
                name="compact",
                effects=("history", "thread"),
                description="Compact conversation history immediately while idle.",
                handler=service._compact_command,
                usage="/compact",
                examples=("/compact",),
            ))

        ctx.inject((COMMANDS,), register_command)
        ctx.set("compact", service)


def mount_thread(ctx, config):
    CompactPlugin().apply(ctx, config)


mount_thread.supports_subagents = True
mount_thread.inject = getattr(CompactPlugin, "inject", ())
mount_thread.provide = ('compact',)
mount_thread.Config = getattr(CompactPlugin, "Config", None)
