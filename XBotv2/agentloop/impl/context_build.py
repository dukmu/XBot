"""Compose the model context and publish the component hook."""

from __future__ import annotations

from XBotv2.agentloop.api.context import (
    CONTEXT_BUILDER,
    CompiledContext,
    FilePromptComponent,
    HistoryComponent,
    InlinePromptComponent,
    RequestNote,
)
from xcore.api.context import Context
from xcore.api.events import EventDispatch
from XBotv2.agentloop.impl.context_builder import ContextBuilder
from XBotv2.agentloop.api.context_events import (
    BUILD_CONTEXT,
    CONTEXT_COMPONENTS_BUILT,
    ContextBuildRequest,
)
from XBotv2.core.api.runtime_logging import RuntimeLog
from XBotv2.core.api.messages import CompactionSummaryMessage


def mount_context(ctx: Context) -> None:
    builder = ContextBuilder(ctx.artifacts)
    ctx.provide(CONTEXT_BUILDER, builder)
    ctx.on(BUILD_CONTEXT, ContextBuildHandler(builder, ctx, ctx.runtime_log).build)


class ContextBuildHandler:
    def __init__(
        self,
        builder: ContextBuilder,
        events: EventDispatch,
        runtime_log: RuntimeLog,
    ) -> None:
        self._builder = builder
        self._events = events
        self._log = runtime_log.bind("context")

    async def build(self, event: ContextBuildRequest) -> CompiledContext:
        built_context = self._builder.build_components(
            history=event.history,
            runtime_selection=event.runtime_selection,
            user_identity=event.user_identity,
            memory=event.memory,
            runtime_paths=event.runtime_paths,
            turn=event.turn,
        )
        await self._events.emit(CONTEXT_COMPONENTS_BUILT, built_context)
        await self._builder.pin_components(
            built_context, event.resources, artifacts=self._builder.artifacts,
        )
        messages = self._builder.messages_from_components(
            built_context,
            artifacts=self._builder.artifacts,
        )
        sources: dict[str, int] = {}
        prompt_sources: dict[str, None] = {}
        compaction_summaries = 0
        history_sources = []
        canonical = True
        for component in built_context.components:
            if isinstance(component, (InlinePromptComponent, FilePromptComponent, RequestNote)):
                source = component.source
                prompt_sources[source] = None
            else:
                source = "history"
                if isinstance(component, HistoryComponent):
                    index = len(history_sources)
                    canonical = (
                        canonical and index < len(event.history)
                        and component.message is event.history[index]
                    )
                    history_sources.append(component.message)
                    if isinstance(component.message, CompactionSummaryMessage):
                        compaction_summaries += 1
            sources[source] = sources.get(source, 0) + 1
        self._log.debug(
            "context.components",
            sources=sources,
            plugin_components=sorted(
                component.source
                for component in built_context.components
                if isinstance(component, (InlinePromptComponent, FilePromptComponent, RequestNote))
                and component.source not in {
                    "core_instructions",
                    "runtime_environment",
                    "agent_identity",
                    "agent_instructions",
                    "memory",
                }
            ),
        )
        self._log.info(
            "context.built",
            turn=event.turn,
            history_messages=len(event.history),
            components=len(built_context.components),
            component_sources=sources,
            output_messages=len(messages),
            system_chars=(
                sum(len(part.text) for part in messages[0].parts)
                if messages
                and getattr(messages[0], "role", "") == "system"
                else 0
            ),
        )
        history_count = len(history_sources)
        return CompiledContext(
            tuple(messages), tuple(prompt_sources), compaction_summaries,
            history_count if canonical and history_count == len(event.history) else 0,
            tuple(history_sources),
        )
