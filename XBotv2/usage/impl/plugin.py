"""Track provider usage through the model-response hook."""

from __future__ import annotations

import asyncio
from xcore.api.context import Context
from xcore.api.events import EventEmitter

from XBotv2.agentloop.api.events import Events, ModelResponseObserved, RUNTIME_EVENT, RuntimeEvent
from XBotv2.core.api.domain import RequestObservation, UsageDelta, UsageSnapshot
from XBotv2.llm.api.contracts import AUXILIARY_USAGE_OBSERVED, AuxiliaryUsageObserved
from XBotv2.persistence.api.contracts import PERSISTENCE, ThreadScope
from XBotv2.session.api.contracts import HISTORY_CHANGED, THREAD_INFO
from XBotv2.session.api.events import COLLECT_USAGE, CollectUsage
from XBotv2.session.api.storage import COPY_SESSION, SESSION_LEASE, THREAD_REPOSITORY
from XBotv2.usage.api.events import UsageUpdated
from XBotv2.usage.api.service import USAGE, USAGE_ARCHIVE
from XBotv2.usage.impl.storage import OWNER, UsageArchive, UsageRecord, UsageRepository
from XBotv2.loader.api.facets import facet


class UsageService:
    def __init__(
        self, store: UsageRepository, events: EventEmitter, snapshot: UsageSnapshot
    ) -> None:
        self._store, self._events, self._snapshot = store, events, snapshot
        self._lock = asyncio.Lock()

    def snapshot(self) -> UsageSnapshot:
        return self._snapshot

    async def record(self, observation: RequestObservation, usage: UsageDelta) -> UsageSnapshot:
        async with self._lock:
            self._snapshot = await self._store.add(observation, usage)
            await self._events.emit(
                RUNTIME_EVENT, RuntimeEvent(UsageUpdated(snapshot=self._snapshot))
            )
            return self._snapshot

    async def invalidate_context(self, _event) -> None:
        async with self._lock:
            if self._snapshot.latest_turn_observation is None:
                return
            self._snapshot = await self._store.clear_context()
            await self._events.emit(
                RUNTIME_EVENT, RuntimeEvent(UsageUpdated(snapshot=self._snapshot))
            )

    async def observe_response(self, event: ModelResponseObserved) -> None:
        await self.record(event.exchange.observation, event.exchange.usage)

    async def observe_auxiliary_usage(self, event: AuxiliaryUsageObserved) -> None:
        await self.record(event.observation, event.usage)

    def collect(self, event: CollectUsage) -> None:
        if event.live:
            event.value = self._snapshot


@facet(
    inject=(USAGE_ARCHIVE, THREAD_INFO, SESSION_LEASE, THREAD_REPOSITORY),
    provide=(USAGE,),
    supports_subagents=True,
)
async def mount_thread(ctx: Context, config) -> None:
    info = ctx.require(THREAD_INFO)
    archive = ctx.require(USAGE_ARCHIVE)
    store = archive.repository(
        ThreadScope(info.session_id, info.thread_id),
        ctx.require(SESSION_LEASE),
        ctx.require(THREAD_REPOSITORY),
    )
    service = UsageService(store, ctx, await store.read())
    ctx.provide(USAGE, service)
    ctx.on(COLLECT_USAGE, service.collect)
    ctx.on(HISTORY_CHANGED, service.invalidate_context)
    ctx.on(Events.MODEL_RESPONSE_OBSERVED, service.observe_response)
    ctx.on(AUXILIARY_USAGE_OBSERVED, service.observe_auxiliary_usage)


@facet(inject=(PERSISTENCE,), provide=(USAGE_ARCHIVE,))
def mount_process(ctx: Context, config) -> None:
    archive = UsageArchive(ctx.require(PERSISTENCE).bind(OWNER, UsageRecord))
    ctx.provide(USAGE_ARCHIVE, archive)

    async def collect(event: CollectUsage) -> None:
        if not event.live:
            event.value = await archive.read(event.session_id, event.thread_id)

    ctx.on(COLLECT_USAGE, collect)
    # The fork's usage starts with its own provider requests.
    ctx.on(COPY_SESSION, lambda event: event.completed.add(OWNER))
