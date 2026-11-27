"""Verifies the owner schema against the real persistent backend."""

import pytest

from XBotv2.agentloop.api.contracts import HumanInput, InboxItem, Inserted
from XBotv2.agentloop.impl.history_store import (
    HISTORY_MODELS,
    HISTORY_QUERIES,
    HistoryRepository,
    session_has_messages,
)
from XBotv2.agentloop.impl.input_store import INPUT, INPUT_QUERIES, InputRepository
from XBotv2.core.api.domain import InboxTarget
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.history import HistoryCursorInvalid, HistoryRevisionConflict
from XBotv2.core.api.messages import CompactionSummaryMessage, HumanInputMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.persistence.api.contracts import OwnerSchema, ThreadScope
from XBotv2.persistence.impl.store import Store
from XBotv2.session.api.storage import ThreadFacts
from XBotv2.session.impl.storage import SessionRepository


async def test_compact_reopen_and_read_transcript_by_key(tmp_path):
    scope = ThreadScope("session", "main")
    schema = OwnerSchema(
        "agentloop", 1, (INPUT, *HISTORY_MODELS), (*INPUT_QUERIES, *HISTORY_QUERIES)
    )
    item = InboxItem(id="first", target=InboxTarget.NEXT_TURN, input=HumanInput(content="Hello"))
    first = HumanInputMessage(id=item.id, parts=(TextPart(text="Hello"),))
    last = HumanInputMessage(id="last", parts=(TextPart(text="Next"),))
    summary = CompactionSummaryMessage(id="summary", summary="Opening")
    with Store.open(tmp_path) as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(scope.session_id)
        thread = sessions.thread(scope.session_id, scope.thread_id)
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path)))
        data = store.bind(schema).at(scope, lease)
        history = HistoryRepository(data, scope, thread)
        inbox = InputRepository(data, thread)
        assert await inbox.append(Inserted(item, wake=False))
        assert not await inbox.append(Inserted(item, wake=False))
        assert await inbox.load() == [item]

        assert await history.append((first, last), expected_version=0, starts_turn=True) == (2, 1)
        assert (await inbox.input_for_id(item.id))[1].status == "consumed"
        assert not await inbox.load()
        assert await history.count_turns() == 1
        assert (await history.surface_stats())[0] == 2
        assert await session_has_messages(store.bind(schema), scope.session_id)

        latest = await history.page_transcript(limit=1)
        assert latest.items == (last,)
        with pytest.raises(HistoryRevisionConflict):
            await history.replace_surface(
                (first.id,),
                (summary,),
                operation="compact",
                preserve_transcript=True,
                expected_version=1,
            )
        assert await history.message(first.id) == first
        await history.replace_surface(
            (first.id,),
            (summary,),
            operation="compact",
            preserve_transcript=True,
            expected_version=2,
        )
        sessions.release(scope.session_id, lease)

    with Store.open(tmp_path) as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(scope.session_id)
        thread = sessions.thread(scope.session_id, scope.thread_id)
        data = store.bind(schema).at(scope, lease)
        history = HistoryRepository(data, scope, thread)
        inbox = InputRepository(data, thread)
        assert await history.load_surface() == (summary, last)
        assert await history.size(transcript=True) == 2
        older = await history.page_transcript(limit=1, cursor=latest.older_cursor)
        assert older.items == (first,)
        assert (await history.page_transcript(limit=1, cursor=older.newer_cursor)).items == (last,)
        assert (await history.page_trajectory(limit=10)).newest_position == 3
        assert not await inbox.append(Inserted(item, wake=True))
        conflicting = item.model_copy(update={"input": HumanInput(content="Different")})
        with pytest.raises(OperationError) as error:
            await inbox.append(Inserted(conflicting, wake=True))
        assert error.value.code == "input_id_conflict"

        await history.replace_surface(
            (summary.id, last.id),
            (),
            operation="clear",
            preserve_transcript=False,
            expected_version=3,
        )
        assert not await history.load_surface()
        assert await history.size(transcript=True) == 0
        assert not await session_has_messages(store.bind(schema), scope.session_id)
        assert not (await history.page_transcript(limit=10)).items
        with pytest.raises(HistoryCursorInvalid):
            await history.page_transcript(limit=1, cursor=latest.older_cursor)
        assert (await history.page_trajectory(limit=10)).page.items[0].message == first
        sessions.release(scope.session_id, lease)
