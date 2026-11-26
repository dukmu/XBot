import json
import os

import pytest

from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.goal_checkpoint import GoalCheckpoint, GoalCounters
from XBotv2.core.api.task_board import DependencyEdge, Task, TaskBoardChange
from XBotv2.persistence.api.shared_store import (
    SharedFileChange,
    SharedJob,
    SharedModelSelection,
    blob_path,
    init_store,
    open_session,
    publish_tool_text,
    read_tool_output,
    shared_session_catalog,
    upgrade_store,
    verify_store,
)
from XBotv2.persistence.api.shared_workset import decode_workset_message
from XBotv2.team.api.journal import TeamChange, TeamReceipt
from XBotv2.team.api.models import ByIds, Message, Team


def test_shared_session_picker_orders_by_journal_activity(tmp_path):
    init_store(tmp_path)
    for identity, modified in (("a-recent", 3), ("z-earlier", 2), ("b-earlier", 2)):
        with open_session(tmp_path, identity, create=True) as session:
            os.utime(session.path, ns=(modified, modified))
    assert tuple(
        entry.session_id for entry in shared_session_catalog(tmp_path)
    ) == ("a-recent", "z-earlier", "b-earlier")


def test_workset_reads_cpp_tool_failure_without_optional_details():
    raw = {
        "kind": "tool",
        "id": "tool-1",
        "call": {"id": "call-1", "name": "read"},
        "outcome": {
            "kind": "failed",
            "error": {
                "code": "tool_budget_exhausted",
                "message": "Tool call limit reached.",
                "details": None,
            },
            "output": {},
        },
        "timing": {"duration_ms": 0.1},
    }
    message = decode_workset_message(raw)
    assert message.call.id == "call-1"
    assert message.outcome.error.code == "tool_budget_exhausted"
    assert message.outcome.error.details == {}
    assert raw["outcome"]["error"]["details"] is None


def test_shared_task_board_rejects_invalid_edits_before_append_and_recovers(tmp_path):
    init_store(tmp_path)
    first = Task(id="verify", subject="核对附件", activeForm="Verifying")
    second = Task(id="ship", subject="Ship")
    dependency = DependencyEdge(prerequisite=first.id, dependent=second.id)
    with open_session(tmp_path, None) as session:
        identity = session.identity
        session.record_task_change(TaskBoardChange(expected_revision=0, create=True, task=first))
        session.record_task_change(TaskBoardChange(expected_revision=1, create=True, task=second))
        session.record_task_change(
            TaskBoardChange(expected_revision=2, task=second, additions=(dependency,))
        )
        original = session.path.read_bytes()
        with pytest.raises(ValueError, match="revision"):
            session.record_task_change(TaskBoardChange(expected_revision=2, remove=first.id))
        with pytest.raises(ValueError, match="blocked"):
            session.record_task_change(
                TaskBoardChange(
                    expected_revision=3, task=second.model_copy(update={"status": "completed"})
                )
            )
        assert session.path.read_bytes() == original

    with open_session(tmp_path, identity) as session:
        assert session.task_board.active() == ((first, second), (dependency,))
        done = first.model_copy(update={"status": "completed"})
        session.record_task_change(TaskBoardChange(expected_revision=3, task=done))
        assert session.task_board.active() == ((second,), ())
        assert session.task_board.completed_page(0, 1) == ((done,), 1)
    assert verify_store(tmp_path, identity).records == 4


def test_shared_team_record_keeps_message_and_receipt_atomic(tmp_path):
    init_store(tmp_path)
    team = Team(team_id="release", session_id="coordination", name="Release review",
                manager="main", members=("main",), revision=1)
    message = Message(message_id="post", team_id=team.team_id, author="main",
                      text="核对发布记录", published_at_ms=1)
    receipt = TeamReceipt(operation_id="publish-once", action="publish", fingerprint="b" * 64)
    publish = TeamChange(team_id=team.team_id, expected_revision=1, message=message, receipt=receipt)
    with open_session(tmp_path, "coordination", create=True) as session:
        session.record_team_change(TeamChange(team_id=team.team_id, expected_revision=0, team=team))
        session.record_team_change(publish)
        original = session.path.read_bytes()
        with pytest.raises(ValueError, match="revision"):
            session.record_team_change(publish.model_copy(update={"expected_revision": 2}))
        with pytest.raises(ValueError, match="receipt"):
            second = message.model_copy(update={"message_id": "duplicate"})
            session.record_team_change(publish.model_copy(update={"message": second}))
        assert session.path.read_bytes() == original

    with open_session(tmp_path, "coordination") as session:
        journal = session.teams
        assert journal.list("main").teams == (team,)
        assert journal.read(team.team_id, ByIds(ids=(message.message_id,))).messages == (message,)
        assert journal.receipt(receipt.operation_id).message_id == message.message_id
        session.record_team_change(TeamChange(team_id=team.team_id, expected_revision=1, dissolved=True))

    with open_session(tmp_path, "coordination") as session:
        assert not session.teams.list("main").teams
        assert session.teams.receipt(receipt.operation_id).message_id == message.message_id
    assert verify_store(tmp_path, "coordination").records == 3


def test_shared_child_records_hold_a_fixed_parent_on_reopen(tmp_path):
    init_store(tmp_path)
    with open_session(tmp_path, "child-test", create=True) as session:
        workset = {
            "format": "xbot.session-workset",
            "version": 1,
            "source_session": session.identity,
            "source_thread": "reviewer",
            "title": "Review",
            "provider": "mock",
            "model": "mock",
            "messages": [],
        }
        session.save_child("main", "reviewer", workset)
        session.save_child("main", "reviewer", workset)
        with pytest.raises(ValueError, match="child thread identity or parent"):
            session.save_child("missing", "reviewer", workset)
        with pytest.raises(ValueError, match="child thread identity or parent"):
            session.save_child("reviewer", "reviewer", workset)
        first = {"kind": "human_input", "id": "before", "parts": []}
        old = {"kind": "human_input", "id": "old", "parts": []}
        replacement = {"kind": "human_input", "id": "replacement", "parts": []}
        session.save_child("main", "reviewer", {**workset, "messages": [first, old]})
        session.save_child("main", "reviewer", {**workset, "messages": [first, replacement]})
        workset = {**workset, "messages": [first, replacement]}
    with open_session(tmp_path, "child-test") as session:
        parent, agent, archived = session.children["reviewer"]
        assert (parent, agent) == ("main", "reviewer")
        assert {**archived, "messages": list(archived["messages"])} == workset
        assert archived["messages"].position("before") == 0
        assert archived["messages"].position("replacement") == 1
        assert archived["messages"].position("old") is None
    assert verify_store(tmp_path, "child-test").records == 3


async def test_shared_child_history_is_prepared_only_for_selected_threads(tmp_path, monkeypatch):
    from XBotv2.agentloop.api.state import LOOP_STATE
    from XBotv2.agentloop.api.storage import ARCHIVE
    from XBotv2.core.api.artifacts import ArtifactKind, ArtifactRef
    from XBotv2.core.api.parts import TextPart
    from XBotv2.core.tests.test_timing import _assistant
    from XBotv2.persistence.api.shared_index import SharedJournalIndex
    from XBotv2.persistence.api.shared_workset import encode_workset_message
    from XBotv2.main import _open_shared_interactive, _parse_args
    from XBotv2.session.api.contracts import OpenThread, SESSIONS
    from XBotv2.core.api.tools import ToolCall

    root = tmp_path / "store"
    init_store(root)
    with open_session(root, "recovery", create=True) as shared:
        document = {
            "format": "xbot.session-workset",
            "version": 1,
            "source_session": shared.identity,
            "source_thread": "main",
            "title": "Recovery",
            "provider": "mock",
            "model": "mock",
            "messages": [{"kind": "human_input", "id": "main-old", "parts": []}],
        }
        shared.replace_history("import", document, tmp_path)
        saved_output = publish_tool_text(shared.objects, "archived file contents")
        ref = ArtifactRef(
            id=f"tool_results/{saved_output.sha256}",
            kind=ArtifactKind.TOOL_RESULT,
            name="output.txt",
            media_type="text/plain",
            size=saved_output.size,
            sha256=saved_output.sha256,
        )
        review = [
            encode_workset_message(
                _assistant().model_copy(
                    update={
                        "id": "review-call",
                        "parts": (
                            TextPart(text="Opening the file"),
                            ToolCall(id="read-notes", name="read", args={"path": "notes.md"}),
                        ),
                    }
                )
            ),
            {
                "kind": "tool",
                "id": "review-result",
                "call": {"id": "read-notes", "name": "read"},
                "outcome": {
                    "kind": "succeeded",
                    "output": {"artifacts": [ref.model_dump(mode="json")]},
                },
                "timing": {"duration_ms": 1},
            },
        ]
        for thread in ("review", "write", "waiting"):
            shared.save_child(
                "main",
                "default",
                {
                    **document,
                    "source_thread": thread,
                    "messages": [
                        {"kind": "human_input", "id": f"{thread}-old", "parts": []},
                        *(review if thread == "review" else []),
                    ],
                },
            )
        original = shared.path.read_bytes()
    args = _parse_args(["tui", "--data-dir", str(root), "--session", "recovery"])[1]

    async with _open_shared_interactive(args, root) as (host, key, paths, *_):
        sessions = host.require(SESSIONS)
        archive = host.require(ARCHIVE)
        session = paths.session(key.session_id)
        with monkeypatch.context() as scoped:
            def unexpected_message_read(*_):
                pytest.fail("Listing archived threads must read only their indexed metadata")

            scoped.setattr(SharedJournalIndex, "messages_at", unexpected_message_read)
            children = (await sessions.list_threads(key.session_id, kind="subagent")).items
        assert [(child.thread_id, child.status, child.message_count) for child in children] == [
            ("review", "inactive", 3),
            ("waiting", "inactive", 1),
            ("write", "inactive", 1),
        ]
        assert all(not session.thread(child.thread_id).rollout_file.exists() for child in children)
        assert children[0].session_stats.turns == 1
        assert children[0].session_stats.steps == 1
        assert children[0].session_stats.llm_ms == 1200
        assert children[0].session_stats.tool_ms == 1

        page = await archive.display_page(key.session_id, "review", limit=1)
        assert [message.id for message in page.items] == ["review-result"]
        assert json.loads(page.items[0].fields["args"].preview) == {"path": "notes.md"}
        older = await archive.message_page(
            key.session_id, "review", cursor=page.older_cursor, limit=1
        )
        assert [message.id for message in older.items] == ["review-call"]
        newer = await archive.display_page(key.session_id, "review", cursor=older.newer_cursor)
        assert [message.id for message in newer.items] == ["review-result"]
        earlier = await archive.display_page(key.session_id, "review", before_id="review-call")
        assert [message.id for message in earlier.items] == ["review-old"]
        args_page = await archive.display_body(
            key.session_id, "review", "review-result", field="args"
        )
        assert json.loads(args_page.content) == {"path": "notes.md"}
        output_page = await archive.display_body(
            key.session_id,
            "review",
            "review-result",
            field=f"artifact:{ref.id}",
            offset=9,
            limit=4,
        )
        assert output_page.content == "file"
        assert [message.id for message in await archive.surface(key.session_id, "review")] == [
            "review-old", "review-call", "review-result",
        ]
        assert not session.thread("review").rollout_file.exists()
        assert (key.session_id, "review") not in await sessions.active_threads()

        worker = await sessions.open_thread(
            OpenThread(key.session_id, "write", "main", None, None, "resume", False),
        )
        assert [message.id for message in worker.require(LOOP_STATE).history] == ["write-old"]
        assert session.thread("write").rollout_file.exists()
        assert not session.thread("waiting").rollout_file.exists()

    async with _open_shared_interactive(args, root) as (host, key, paths, *_):
        session = paths.session(key.session_id)
        assert session.thread("write").rollout_file.exists()
        assert not session.thread("review").rollout_file.exists()
        page = await host.require(ARCHIVE).display_page(
            key.session_id, "review", after_id="review-call"
        )
        assert [message.id for message in page.items] == ["review-result"]
    assert (root / "sessions/recovery/threads/main/rollout.jsonl").read_bytes() == original


def test_interrupted_child_inputs_preserve_phase_and_latest_draft(tmp_path):
    init_store(tmp_path)
    with open_session(tmp_path, "child-test", create=True) as session:
        workset = {
            "format": "xbot.session-workset",
            "version": 1,
            "source_session": session.identity,
            "source_thread": "reviewer",
            "title": "Review",
            "provider": "mock",
            "model": "mock",
            "messages": [],
        }
        session.save_child("main", "reviewer", workset)
        for identity in ("done", "started", "queued"):
            session.record_child_input("reviewer", identity, "queued", identity)
        with pytest.raises(ValueError, match="child input completion"):
            session.save_child("main", "reviewer", workset, ("queued",))
        session.record_child_input("reviewer", "done", "started")
        session.save_child("main", "reviewer", workset, ("done",))
        session.record_child_input("reviewer", "started", "started")
        session.record_child_input("reviewer", "queued", "queued", "latest queued text")
        assert session.has_live_work()

    assert verify_store(tmp_path, "child-test").pending == 2
    with open_session(tmp_path, "child-test") as session:
        assert session.recovered_child_inputs == 2
        assert not session.has_live_work()
        assert {
            item.input_id: (item.phase, item.text, item.interrupted)
            for item in session.child_input_review()
        } == {
            "started": ("started", "started", True),
            "queued": ("queued", "latest queued text", True),
        }
        with pytest.raises(ValueError, match="child input has ended"):
            session.record_child_input("reviewer", "started", "queued", "duplicate")
    assert verify_store(tmp_path, "child-test").pending == 0
    with open_session(tmp_path, "child-test") as session:
        assert session.recovered_child_inputs == 0
        assert len(session.child_input_review()) == 2


def test_child_tools_keep_thread_scope_and_recover_verified_effects(tmp_path):
    init_store(tmp_path)
    with open_session(tmp_path, "child-tool-test", create=True) as session:
        document = {
            "format": "xbot.session-workset",
            "version": 1,
            "source_session": session.identity,
            "title": "",
            "provider": "mock",
            "model": "mock",
            "messages": [],
        }
        for thread in ("reviewer", "checker"):
            session.save_child("main", thread, {**document, "source_thread": thread})
            session.record_child_input(thread, "same-input", "queued", "Inspect the fixture")
            assert session.begin_tool("edit", "not-started", thread_id=thread) is None
            session.record_child_input(thread, "same-input", "started")
        edit = session.begin_tool("edit", "write", thread_id="reviewer")
        output = publish_tool_text(session.objects, "updated fixture")
        diff = publish_tool_text(session.objects, "+updated fixture\n")
        session.finish_tool(
            edit,
            "succeeded",
            None,
            output,
            SharedFileChange("review.txt", None, output.sha256, diff),
        )
        shell = session.begin_tool("shell", "known", thread_id="reviewer")
        session.finish_tool(shell, "failed", 7, output)
        session.begin_tool("shell", "unknown", thread_id="checker")
    with open_session(tmp_path, "child-tool-test") as session:
        assert {(item.call_id, item.thread_id) for item in session.tool_recovery()} == {
            ("write", "reviewer"),
            ("known", "reviewer"),
            ("unknown", "checker"),
        }
        [unknown] = session.tool_recovery("checker")
        assert unknown.outcome is None
        assert [(item.call_id, item.exit_code) for item in session.tool_history()] == [
            ("known", 7),
            ("write", None),
        ]
        [change] = session.file_changes()
        assert (change.thread_id, change.change.diff) == ("reviewer", diff)
    proof = verify_store(tmp_path, "child-tool-test")
    assert proof.objects == 2 and proof.pending == 0


def test_verify_store_reports_pending_and_rejects_damage_without_recovery(tmp_path):
    init_store(tmp_path)
    with open_session(tmp_path, None) as session:
        identity, journal = session.identity, session.path
        session.record_job(SharedJob("job", "shell", "queued"))
        output = publish_tool_text(session.objects, "kept output")
        session.record_job(SharedJob("job", "shell", "succeeded", exit_code=0, output=output))
        session.start_interaction("ask", "question", "ask_user")
        before = journal.read_bytes()
        with pytest.raises(OperationError, match="Active writer"):
            verify_store(tmp_path, identity)

    lock = tmp_path / "locks" / "sessions" / f"{identity}.lock"
    lock.unlink()  # Offline copies need not contain lock files.
    report = verify_store(tmp_path, identity)
    assert (report.sessions, report.records, report.objects, report.pending) == (1, 3, 1, 1)
    assert journal.read_bytes() == before
    assert not lock.exists()

    journal.write_bytes(before + b'{"seq"')
    with pytest.raises(ValueError, match="Line 5: incomplete journal tail"):
        verify_store(tmp_path)
    assert journal.read_bytes() == before + b'{"seq"'
    journal.write_bytes(before)

    obj = blob_path(tmp_path / "blobs" / "sha256", output.sha256)
    obj.write_bytes(b"Kept output")
    with pytest.raises(ValueError, match=rf"Line 3: Object {output.sha256}: .*checksum"):
        verify_store(tmp_path, identity)
    assert obj.read_bytes() == b"Kept output"


def test_shared_selection_updates_invalidate_foreign_projections_without_a_turn(
    tmp_path, monkeypatch
):
    init_store(tmp_path)
    with open_session(tmp_path, None) as session:
        identity = session.identity
        projection, _ = session.projection("cpp")
        projection.mkdir(parents=True)
        session.remember_projection(projection)
        session.save_selection(model=SharedModelSelection(provider="preview", model="draft"))
        session.save_selection(agent="review")
        session.save_selection(agent="review")
        assert session.sequence == 2 and session.workset is None

    with open_session(tmp_path, identity) as session:
        assert session.selection.agent == "review"
        assert session.selection.model.model == "draft"
        assert not session.projection("cpp")[1]
        assert session.committed_sequence == 0
        projection, _ = session.projection("python")
        projection.mkdir(parents=True)

        def disk_full(*args):
            raise OSError("disk full")

        monkeypatch.setattr(session, "_append", disk_full)
        with pytest.raises(OSError, match="disk full"):
            session.save_selection(agent="other")
        session.remember_projection(projection)
        assert not session.projection("python")[1]


def test_shared_goal_distinguishes_legacy_absence_and_explicit_clear(tmp_path):
    init_store(tmp_path)
    with open_session(tmp_path, None) as session:
        identity = session.identity
        assert not session.has_goal_checkpoint
        goal = GoalCheckpoint(
            phase="paused",
            goal_id="release",
            revision=4,
            objective="检查发行包",
            started_at=10.5,
            phase_at=11.0,
            reason="Goal round budget reached",
            round_limit=2,
            stats=GoalCounters(
                rounds_started=2,
                tool_calls=3,
                input_tokens=70,
                output_tokens=10,
            ),
            checkpoint="已检查版本号",
            next_action="运行发布检查",
            checkpoint_revision=3,
        )
        session.save_goal_checkpoint(goal)
        contents = session.path.read_bytes()
        session.save_goal_checkpoint(goal)
        assert session.path.read_bytes() == contents

    with open_session(tmp_path, identity) as session:
        assert session.goal_checkpoint == goal
        session.save_goal_checkpoint(None)

    with open_session(tmp_path, identity) as session:
        assert session.has_goal_checkpoint
        assert session.goal_checkpoint is None


def test_shared_interaction_recovers_open_request_and_keeps_recorded_decision(tmp_path):
    init_store(tmp_path)
    with open_session(tmp_path, None) as session:
        identity = session.identity
        session.start_interaction("permission", "permission", "shell")
        session.start_interaction("question", "question", "ask_user")
        with pytest.raises(ValueError, match="Invalid shared interaction update"):
            session.finish_interaction("question", "allowed_once")
        session.finish_interaction("permission", "allowed_once")
        session.finish_interaction("permission", "denied")

    with open_session(tmp_path, identity) as session:
        assert session.interrupted_interactions == 1
        assert [(item.id, item.state) for item in session.interaction_history()] == [
            ("question", "interrupted"),
            ("permission", "allowed_once"),
        ]
        facts = session.path.read_bytes()

    with open_session(tmp_path, identity) as session:
        assert session.interrupted_interactions == 0
        assert session.path.read_bytes() == facts


def test_reopening_jobs_preserves_confirmed_results_and_distinguishes_queue_from_running(tmp_path):
    init_store(tmp_path)
    with open_session(tmp_path, None) as session:
        identity = session.identity
        for job_id in ("waiting", "started", "finished"):
            session.record_job(SharedJob(job_id, "shell", "queued"))
        session.record_job(SharedJob("started", "shell", "running"))
        session.record_job(SharedJob("finished", "shell", "running"))
        session.record_job(SharedJob("finished", "shell", "succeeded", exit_code=0))

    with open_session(tmp_path, identity) as session:
        assert session.interrupted_jobs == 2
        history = {job.id: job for job in session.job_history()}
        assert history == {
            "waiting": SharedJob("waiting", "shell", "interrupted_queued"),
            "started": SharedJob("started", "shell", "interrupted_running"),
            "finished": SharedJob("finished", "shell", "succeeded", exit_code=0),
        }
        recovered = session.path.read_bytes()

    with open_session(tmp_path, identity) as session:
        assert session.interrupted_jobs == 0
        assert session.path.read_bytes() == recovered


def test_upgrade_keeps_store_identity_and_recovers_uncommitted_queue(tmp_path):
    root = tmp_path / "data"
    init_store(root)
    manifest = root / "store.json"
    old = json.loads(manifest.read_text())
    old["features"] = ["text-worksets", "content-blobs"]
    manifest.write_text(json.dumps(old) + "\n")

    with open_session(root, None) as session:
        identity = session.identity
        projection, _ = session.projection("python")
        primary = session.accept("Initial", projection.name, "python")
        with pytest.raises(ValueError, match="conflicting pending inputs"):
            session.accept("Overlapping", projection.name, "python")
        session.finish(primary, "cancelled")

    upgrade_store(root)
    assert json.loads(manifest.read_text()) == {
        **old,
        "features": [
            *old["features"],
            "interactive-inputs",
            "history-edits",
            "input-checkpoints",
            "tool-checkpoints",
            "tool-output-references",
            "file-change-references",
            "job-history",
            "interaction-history",
            "goal-checkpoint",
            "thread-selection",
            "task-board",
            "child-threads",
            "child-input-checkpoints",
            "child-tool-checkpoints",
            "team-boards",
        ],
    }
    with open_session(root, identity) as session:
        projection, _ = session.projection("python")
        for input_id, target in (("turn", "next-turn"), ("queued", "next-turn"),
                                 ("steering", "next-step"), ("later", "next-turn")):
            session.accept(input_id, projection.name, "python", input_id=input_id, target=target)
        workset = {"format": "xbot.session-workset", "version": 1, "source_session": identity,
                   "source_thread": "main", "messages": [{"id": "turn"}, {"id": "steering"}]}
        with pytest.raises(ValueError, match="distinct accepted inputs"):
            session.commit_turn(("turn", "turn"), workset, tmp_path)
        session.commit_turn(("turn", "steering"), workset, tmp_path)
        assert session.pending_inputs() == ("queued", "later")
        session.replace_history("clear", {**workset, "messages": []}, tmp_path)
        assert session.pending_inputs() == ("queued", "later")

    with open_session(root, identity) as session:
        assert session.workset == {**workset, "messages": []}
        assert session.pending_inputs() == ()
        assert session.interrupted_inputs == ("queued", "later")
        receipt = session.input_receipt("steering")
        assert receipt is not None
        assert (receipt.status, receipt.turn_message_id, receipt.text, receipt.turn) == (
            "completed",
            "turn",
            "steering",
            1,
        )
        assert receipt.messages == ({"id": "turn"}, {"id": "steering"})
        assert session.input_receipt("queued").status == "interrupted"
        assert session.input_receipt(primary).status == "cancelled"
        assert session.input_receipt("unknown") is None
        with pytest.raises(OperationError, match="already accepted"):
            session.accept("Same identity", projection.name, "python", input_id="turn")
        facts = [json.loads(line) for line in session.path.read_text().splitlines()[1:]]
        assert [fact["payload"] for fact in facts[-2:]] == [
            {"input_id": "queued", "status": "interrupted"},
            {"input_id": "later", "status": "interrupted"},
        ]


def test_replay_rejects_duplicate_input_identity_after_terminal_result(tmp_path):
    init_store(tmp_path)
    with open_session(tmp_path, "duplicate", create=True) as session:
        identity = session.accept("Initial", "native", "python")
        session.finish(identity, "cancelled")
        path = session.path
    original = path.read_bytes()
    _, accepted, _ = original.splitlines()
    duplicate = json.loads(accepted)
    duplicate.update(seq=3, id="duplicate-record")
    damaged = original + json.dumps(duplicate).encode() + b"\n"
    path.write_bytes(damaged)

    with pytest.raises(ValueError, match="Line 4: Input identity was already accepted"):
        verify_store(tmp_path, "duplicate")
    with pytest.raises(ValueError, match="Line 4: Input identity was already accepted"):
        with open_session(tmp_path, "duplicate"):
            pytest.fail("An ambiguous receipt must stop recovery")
    assert path.read_bytes() == damaged


def test_interruption_distinguishes_execution_and_the_latest_queued_edit(tmp_path):
    root = tmp_path / "data"
    init_store(root)
    manifest_path = root / "store.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["features"].remove("input-checkpoints")
    manifest["features"].remove("tool-checkpoints")
    manifest["features"].remove("tool-output-references")
    manifest["features"].remove("file-change-references")
    manifest["features"].remove("job-history")
    manifest["features"].remove("interaction-history")
    manifest["features"].remove("goal-checkpoint")
    manifest["features"].remove("thread-selection")
    manifest["features"].remove("task-board")
    manifest["features"].remove("child-threads")
    manifest["features"].remove("child-input-checkpoints")
    manifest["features"].remove("child-tool-checkpoints")
    manifest["features"].remove("team-boards")
    manifest_path.write_text(json.dumps(manifest) + "\n")
    with open_session(root, None) as session:
        identity = session.identity
        session.accept("Old queue", "native", "python", input_id="old", target="next-turn")
        original = session.path.read_bytes()
    upgrade_store(root)
    assert session.path.read_bytes() == original

    with open_session(root, identity) as session:
        assert [(item.id, item.phase) for item in session.interrupted] == [("old", "unknown")]
        session.accept("Run report", "native", "python", input_id="active", target="next-turn")
        session.start_input("active")
        first = session.begin_tool("shell", "first")
        text = "a" * 4095 + "中\n\x1b tail"
        output = publish_tool_text(session.objects, text)
        session.finish_tool(first, "failed", 7, output)
        session.begin_tool("shell", "second")
        session.accept(
            "Draft", "native", "python", input_id="queued", target="next-turn", plain_text=True
        )
        session.update_input("queued", text="Edited draft", target="next-step")

    with open_session(root, identity) as session:
        assert [
            (item.id, item.phase, item.text, item.plain_text) for item in session.interrupted
        ] == [
            ("active", "started", "Run report", False),
            ("queued", "queued", "Edited draft", True),
        ]
        assert session.input_receipt("queued").text == "Draft"
        assert session.input_receipt("active").status == "interrupted"
        assert session.interrupted[0].tool_count == 2
        assert session.interrupted[0].unresolved_tools == 1

    with open_session(root, identity) as session:
        assert session.interrupted == ()
        assert session.recovery_drafts() == (("queued", "Edited draft"),)
        assert session.read_recovery_draft("queued") == "Edited draft"
        assert session.read_recovery_draft("active") is None
        assert session.read_recovery_draft("old") is None
        assert [
            (tool.call_id, tool.outcome, tool.exit_code) for tool in session.tool_recovery()
        ] == [("second", None, None), ("first", "failed", 7)]
        output = session.tool_recovery()[1].output
        assert output is not None
        first, cursor = read_tool_output(session.objects, output, 0)
        assert (first, cursor) == ("a" * 4095, 4095)
        tail, end = read_tool_output(session.objects, output, cursor)
        assert (tail, end) == ("中\n  tail", output.size)
        blob = blob_path(session.objects, output.sha256)
        blob.write_bytes(b"X" + blob.read_bytes()[1:])
        with pytest.raises(ValueError, match="checksum"):
            read_tool_output(session.objects, output, 0)
