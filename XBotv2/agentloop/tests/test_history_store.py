"""Verifies the owner schema against the real persistent backend."""

from contextlib import contextmanager

import pytest

from XBotv2.agentloop.api.contracts import HumanInput, InboxItem, Inserted
from XBotv2.agentloop.api.rollout import ExecutionInputsAdded, RolloutBatch
from XBotv2.agentloop.api.storage import ExecutionRecord
from XBotv2.agentloop.api.turns import LoopTurnEnded, TurnFinished
from XBotv2.agentloop.impl.archive import _display_record
from XBotv2.agentloop.impl.history_store import session_has_messages
from XBotv2.agentloop.impl.storage import ConversationStore, bind_agentloop
from XBotv2.core.api.domain import InboxTarget, TransactionRef, TransactionStarted
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.history import HistoryCursorInvalid, HistoryRevisionConflict
from XBotv2.core.api.messages import CompactionSummaryMessage, HumanInputMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.persistence.api.contracts import ThreadScope
from XBotv2.persistence.impl.jsonl import Jsonl
from XBotv2.persistence.impl.store import Store
from XBotv2.session.api.storage import ThreadFacts
from XBotv2.session.impl.storage import SessionRepository
from XBotv2.agentloop.impl.inbox import content_digest, input_fingerprint


def _inserted(item, *, wake):
    digest = content_digest(item.input.content)
    return Inserted(item, wake, input_fingerprint(item.input, content_sha256=digest), digest)


async def test_compact_reopen_and_read_transcript_by_key(tmp_path):
    scope = ThreadScope("session", "main")
    log_path = tmp_path / "sessions" / "session" / "threads" / "main" / "rollout.jsonl"
    item = InboxItem(id="first", target=InboxTarget.NEXT_TURN, input=HumanInput(content="Hello"))
    first = HumanInputMessage(id=item.id, parts=(TextPart(text="Hello"),))
    last = HumanInputMessage(id="last", parts=(TextPart(text="Next"),))
    summary = CompactionSummaryMessage(id="summary", summary="Opening")
    with Store.open(tmp_path) as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(scope.session_id)
        thread = sessions.thread(scope.session_id, scope.thread_id)
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path)))
        repositories = ConversationStore(bind_agentloop(store), scope, thread, Jsonl(log_path), lease)
        await repositories.journal.recover()
        history, inbox = repositories.history, repositories.inbox
        assert await inbox.append(_inserted(item, wake=False))
        assert not await inbox.append(_inserted(item, wake=False))
        assert await inbox.load() == [item]

        assert await history.append((first, last), expected_version=0, starts_turn=True) == (2, 1)
        assert (await inbox.input_for_id(item.id))[1].status == "consumed"
        assert not await inbox.load()
        assert await history.count_turns() == 1
        assert (await history.surface_stats())[0] == 2
        assert await session_has_messages(bind_agentloop(store), scope.session_id)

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
        repositories = ConversationStore(bind_agentloop(store), scope, thread, Jsonl(log_path), lease)
        await repositories.journal.recover()
        history, inbox = repositories.history, repositories.inbox
        assert await history.load_surface() == (summary, last)
        assert await history.size(transcript=True) == 2
        display = await history.display_page(_display_record, limit=1)
        assert [item.id for item in display.items] == [last.id]
        assert display.active_compaction.id == summary.id
        assert display.active_compaction.fields["summary"].preview == summary.summary
        prior_display = await history.display_page(_display_record, limit=1, cursor=display.older_cursor)
        assert [item.id for item in prior_display.items] == [first.id]
        assert prior_display.active_compaction is None
        older = await history.page_transcript(limit=1, cursor=latest.older_cursor)
        assert older.items == (first,)
        assert (await history.page_transcript(limit=1, cursor=older.newer_cursor)).items == (last,)
        assert (await history.page_trajectory(limit=10)).newest_position == 3
        assert not await inbox.append(_inserted(item, wake=True))
        conflicting = item.model_copy(update={"input": HumanInput(content="Different")})
        with pytest.raises(OperationError) as error:
            await inbox.append(_inserted(conflicting, wake=True))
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
        assert not await session_has_messages(bind_agentloop(store), scope.session_id)
        assert not (await history.page_transcript(limit=10)).items
        assert (await history.display_page(_display_record, limit=1)).active_compaction is None
        with pytest.raises(HistoryCursorInvalid):
            await history.page_transcript(limit=1, cursor=latest.older_cursor)
        assert (await history.page_trajectory(limit=10)).page.items[0].message == first
        sessions.release(scope.session_id, lease)


async def test_recovers_synced_batch_after_projection_rollback_and_repairs_a_torn_tail(
    tmp_path, monkeypatch,
):
    scope = ThreadScope("session", "main")
    log_path = tmp_path / "sessions" / "session" / "threads" / "main" / "rollout.jsonl"
    message = HumanInputMessage(id="first", parts=(TextPart(text="Already synced"),))
    with Store.open(tmp_path) as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(scope.session_id)
        thread = sessions.thread(scope.session_id, scope.thread_id)
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path)))
        repositories = ConversationStore(bind_agentloop(store), scope, thread, Jsonl(log_path), lease)

        def fail_projection(*args):
            raise OSError("projection interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(repositories.journal, "_advance", fail_projection)
            with pytest.raises(OSError, match="projection interrupted"):
                await repositories.history.append((message,), starts_turn=True)
        assert await repositories.journal.committed_position() == (0, 0)
        prefix = log_path.read_bytes()
        with log_path.open("ab") as stream:
            stream.write(b'{"version":1')

        await repositories.journal.recover()
        assert await repositories.history.load_surface() == (message,)
        assert await repositories.journal.committed_position() == (len(prefix), 1)
        assert log_path.read_bytes() == prefix

        corrupt = b'{"unexpected":"complete line"}\n'
        with log_path.open("ab") as stream:
            stream.write(corrupt)
        with pytest.raises(OperationError, match=f"Invalid rollout batch at byte {len(prefix)}") as error:
            await repositories.journal.recover()
        assert error.value.code == "rollout_corrupt"
        assert log_path.read_bytes() == prefix + corrupt
        sessions.release(scope.session_id, lease)


async def test_span_edits_verify_and_replace_a_range_across_pages(tmp_path):
    scope = ThreadScope("session", "main")
    log = tmp_path / "rollout.jsonl"
    messages = tuple(
        HumanInputMessage(id=f"input-{index}", parts=(TextPart(text=str(index)),))
        for index in range(300)
    )
    ids = tuple(message.id for message in messages)
    summary = CompactionSummaryMessage(id="summary", summary="Earlier inputs")
    with Store.open(tmp_path) as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(scope.session_id)
        thread = sessions.thread(scope.session_id, scope.thread_id)
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path)))
        history = ConversationStore(bind_agentloop(store), scope, thread, Jsonl(log), lease).history
        await history.append(messages)

        with pytest.raises(HistoryRevisionConflict):
            await history.replace_surface(
                (*ids[:270], *ids[271:]), (summary,), operation="compact",
                preserve_transcript=True,
            )
        assert await history.load_surface() == messages

        await history.replace_surface(
            ids[:-1], (summary,), operation="compact", preserve_transcript=True,
        )
        assert await history.load_surface() == (summary, messages[-1])
        assert await history.size(transcript=True) == len(messages)

        await history.replace_surface(
            (summary.id,), (), operation="undo", preserve_transcript=False,
        )
        assert (await history.page_transcript(limit=10)).items == messages[-1:]
        assert await history.load_surface() == messages[-1:]
        sessions.release(scope.session_id, lease)


async def test_display_page_counts_projected_message_bodies_in_both_directions(tmp_path, monkeypatch):
    from XBotv2.agentloop.impl import history_store

    scope = ThreadScope("session", "main")
    log_path = tmp_path / "sessions" / "session" / "threads" / "main" / "rollout.jsonl"
    messages = tuple(
        HumanInputMessage(id=identity, parts=(TextPart(text="x" * 800),))
        for identity in ("first", "second", "third")
    )
    with Store.open(tmp_path) as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(scope.session_id)
        thread = sessions.thread(scope.session_id, scope.thread_id)
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path)))
        history = ConversationStore(bind_agentloop(store), scope, thread, Jsonl(log_path), lease).history
        await history.append(messages, starts_turn=True)
        monkeypatch.setattr(history_store, "_PAGE_BYTES", 1500)

        last = await history.display_page(_display_record, limit=10)
        assert [item.id for item in last.items] == ["third"]
        middle = await history.display_page(_display_record, limit=10, cursor=last.older_cursor)
        assert [item.id for item in middle.items] == ["second"]
        forward = await history.display_page(_display_record, limit=10, cursor=middle.newer_cursor)
        assert [item.id for item in forward.items] == ["third"]

        recent = (await history.page_trajectory(limit=10)).page
        assert [entry.position for entry in recent.items] == [3]
        middle_trajectory = (await history.page_trajectory(limit=10, cursor=recent.older_cursor)).page
        assert [entry.position for entry in middle_trajectory.items] == [2]
        assert [entry.position async for entry in history.records(through=3)] == [1, 2, 3]

        monkeypatch.setattr(history_store, "_PAGE_BYTES", 500)
        oversized = await history.display_page(_display_record, limit=10)
        assert [item.id for item in oversized.items] == ["third"]
        older = await history.display_page(_display_record, limit=10, cursor=oversized.older_cursor)
        assert [item.id for item in older.items] == ["second"]
        sessions.release(scope.session_id, lease)


async def test_replay_recovers_history_replacement_and_commit_together(tmp_path, monkeypatch):
    scope = ThreadScope("session", "main")
    log_path = tmp_path / "sessions" / "session" / "threads" / "main" / "rollout.jsonl"
    original = HumanInputMessage(id="original", parts=(TextPart(text="Original"),))
    summary = CompactionSummaryMessage(id="summary", summary="Kept summary")
    transaction = TransactionRef(kind="compaction", id="interrupted")
    with Store.open(tmp_path) as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(scope.session_id)
        thread = sessions.thread(scope.session_id, scope.thread_id)
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path)))
        repositories = ConversationStore(bind_agentloop(store), scope, thread, Jsonl(log_path), lease)
        history, journal = repositories.history, repositories.journal
        await history.append((original,), starts_turn=True)
        await history.record(TransactionStarted(transaction=transaction), durable=True)
        checkpoint = await journal.committed_position()

        def interrupt(*_args):
            raise OSError("projection interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(journal, "_advance", interrupt)
            with pytest.raises(OSError, match="projection interrupted"):
                await history.replace_surface(
                    (original.id,), (summary,), operation="compact:interrupted",
                    preserve_transcript=True, complete_transaction=transaction,
                )

        assert await journal.committed_position() == checkpoint
        assert await history.load_surface() == (original,)
        assert await history.open_transactions("compaction") == {transaction.id}
        await journal.recover()
        assert await history.load_surface() == (summary,)
        assert (await history.page_transcript(limit=2)).items == (original,)
        assert not await history.open_transactions("compaction")
        assert (await journal.committed_position())[1] == checkpoint[1] + 1
        entry = (await history.page_trajectory(limit=1)).page.items[0]
        assert entry.event.outcome.kind == "committed"
        sessions.release(scope.session_id, lease)


async def test_rebuilds_projection_and_seeks_a_page_from_rollout_alone(tmp_path):
    scope = ThreadScope("session", "main")
    path = tmp_path / "rollout.jsonl"
    messages = []
    ending = LoopTurnEnded(turn=1, outcome=TurnFinished(stop_reason="end_turn"))

    with Store.open(tmp_path / "source") as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(scope.session_id)
        thread = sessions.thread(scope.session_id, scope.thread_id)
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path)))
        source = ConversationStore(bind_agentloop(store), scope, thread, Jsonl(path), lease)
        await source.executions.start("turn", ())
        for index in range(64):
            content = f"Input {index} stored only in the journal"
            item = InboxItem(id=f"input-{index}", target=InboxTarget.NEXT_TURN, input=HumanInput(content=content))
            message = HumanInputMessage(id=item.id, parts=(TextPart(text=content),))
            await source.inbox.append(_inserted(item, wake=False))
            await source.executions.add_inputs("turn", (item.id,))
            await source.history.append((message,), starts_turn=index == 0)
            messages.append(message)
        execution = ExecutionRecord(
            turn_id="turn", input_ids=tuple(message.id for message in messages),
            status="completed", final_message_id=messages[-1].id,
        )
        await source.executions.finish(execution, end=ending)
        summary = CompactionSummaryMessage(id="summary", summary="Archived input")
        await source.history.replace_surface(
            tuple(message.id for message in messages[:-1]), (summary,),
            operation="compact", preserve_transcript=True,
        )
        sessions.release(scope.session_id, lease)

    lines = path.read_bytes().splitlines()
    additions = [
        event.input_ids for line in lines for event in RolloutBatch.model_validate_json(line).events
        if isinstance(event, ExecutionInputsAdded)
    ]
    assert additions == [(message.id,) for message in messages]
    assert path.read_bytes().count(b"Input 0 stored only in the journal") == 1

    class CountingLog(Jsonl):
        reads: list[tuple[int, int]]

        @contextmanager
        def indexed_reader(self, through_offset: int):
            with super().indexed_reader(through_offset) as get:
                def read(before: int, after: int):
                    self.reads.append((before, after))
                    return get(before, after)

                yield read

    with Store.open(tmp_path / "rebuilt") as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(scope.session_id)
        thread = sessions.thread(scope.session_id, scope.thread_id)
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path)))
        await thread.ensure()
        log = CountingLog(path)
        log.reads = []
        restored = ConversationStore(bind_agentloop(store), scope, thread, log, lease)
        assert await restored.journal.committed_position() == (0, 0)
        await restored.journal.recover()
        assert await restored.history.load_surface() == (summary, messages[-1])
        assert await restored.executions.latest() == execution
        assert await restored.history.size(transcript=True) == len(messages)
        log.reads.clear()
        page = await restored.history.display_page(_display_record, limit=3)
        assert [item.id for item in page.items] == [message.id for message in messages[-3:]]
        assert page.items[-1].turn_end == ending
        assert page.active_compaction.id == summary.id
        assert len(log.reads) == len(set(log.reads)) == 5
        assert all(before > path.stat().st_size // 2 for before, _ in log.reads)

        later = tuple(HumanInputMessage(id=f"later-{i}", parts=(TextPart(text="continue"),))
                      for i in range(3))
        await restored.history.append(later, starts_turn=True)
        tail = await restored.history.display_page(_display_record, limit=2)
        assert tail.active_compaction is None
        assert [item.id for item in tail.items] == ["later-1", "later-2"]
        middle = await restored.history.display_page(_display_record, limit=2, cursor=tail.older_cursor)
        assert [item.id for item in middle.items] == [messages[-1].id, summary.id, "later-0"]
        boundary = await restored.history.display_page(_display_record, limit=1, after_id=messages[-1].id)
        assert [item.id for item in boundary.items] == [summary.id, "later-0"]

        newest = CompactionSummaryMessage(id="newest", summary="Second summary")
        await restored.history.replace_surface(
            (summary.id, messages[-1].id), (newest,), operation="compact", preserve_transcript=True,
        )
        await restored.history.append((HumanInputMessage(id="next", parts=(TextPart(text="next"),)),))
        page = await restored.history.display_page(_display_record, limit=5)
        assert [item.id for item in page.items] == [
            messages[-1].id, "later-0", "later-1", "later-2", newest.id, "next",
        ]
        assert page.active_compaction is None
        sessions.release(scope.session_id, lease)
