"""Read a connected client's snapshot at the current thread event cursor."""

from xcore.api.context import Context
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.core.api.history import HistoryPage
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.session.api.contracts import OpenedThread, THREAD_EVENTS
from XBotv2.session.api.records import conversation_replay
from XBotv2.session.api.events import (COLLECT_USAGE, COLLECT_PENDING_INTERACTIONS, COLLECT_STATUS_SLOTS, CollectUsage, CollectPendingInteractions, StatusSlots)


async def thread_snapshot(
    scope: Context, *, include_history: bool = True, history_limit: int | None = None,
) -> OpenedThread:
    cursor = scope.require(THREAD_EVENTS).sequence
    state = scope.require(LOOP_STATE)
    usage = CollectUsage(state.session.session_id, state.session.thread_id, live=True)
    pending = CollectPendingInteractions()
    slots = StatusSlots()
    await scope.emit(COLLECT_USAGE, usage)
    await scope.emit(COLLECT_PENDING_INTERACTIONS, pending)
    await scope.emit(COLLECT_STATUS_SLOTS, slots)
    history = HistoryPage((), None)
    if include_history:
        page = await scope.require(ARCHIVE).message_page(
            state.session.session_id, state.session.thread_id, limit=history_limit,
        )
        history = HistoryPage(items=conversation_replay(page.items), older_cursor=page.older_cursor)
    return OpenedThread(
        key=state.session.key,
        metadata=state.metadata.value,
        usage=usage.value,
        status_slots=slots.values,
        event_cursor=cursor,
        history=history,
        pending_inputs=scope.require(AGENT_LOOP).pending_inputs(),
        pending_interactions=tuple(pending.values),
    )
