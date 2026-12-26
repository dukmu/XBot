"""Behavior tests for explicit same-session goals."""

from __future__ import annotations
from XBotv2.tests.runtime import engine_of

import asyncio
from pathlib import Path
from types import SimpleNamespace
import pytest
from pydantic import TypeAdapter, ValidationError
from XBotv2.persistence.api.contracts import PERSISTENCE, ThreadScope
from XBotv2.session.api.contracts import SessionKey
from XBotv2.session.api.events import COLLECT_USAGE
from XBotv2.session.api.storage import SESSION_LEASE, THREAD_REPOSITORY
from XBotv2.agentloop.api.contracts import AGENT_LOOP, INBOX, TOOLS, HumanInput, InboxItem, RuntimeInput
from XBotv2.agentloop.api.events import (
    LoopFailure,
    OnTurnInput,
    RejectInput,
    SessionLifecycle,
    TurnEnded,
)
from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.agentloop.api.context import BuiltContext, RequestNote
from XBotv2.tests.runtime import thread_scope
from XBotv2.core.api.domain import InboxTarget, ProviderError, TokenCounters, UsageSnapshot
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.messages import RuntimeNoticeMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.providers import ProviderFailure
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.goal.api.models import ActiveGoal, GoalState
from XBotv2.goal.impl.plugin import GoalRecord, GoalService
from XBotv2.llm.impl.mock import MockLLM


class FakeEngine:
    def __init__(self) -> None:
        self.messages = []
        self.pending_inputs: list[InboxItem] = []

    async def submit_input(self, item: InboxItem, *, wake: bool) -> None:
        assert wake is True
        self.pending_inputs.append(item)

    async def update_pending_input(self, input_id: str, action: str):
        assert action == "remove"
        item = next((item for item in self.pending_inputs if item.id == input_id), None)
        if item is None:
            raise OperationError("queue_item_not_found", "input already claimed")
        self.pending_inputs.remove(item)
        return ()


class FakeEvents:
    def __init__(self, usage):
        self.usage = usage
        self.runtime_events = []

    async def emit(self, event, payload):
        if event is COLLECT_USAGE:
            payload.value = self.usage.snapshot()
        elif event is RUNTIME_EVENT:
            self.runtime_events.append(payload)


class FakeUsage:
    def __init__(self) -> None:
        self.counters = TokenCounters()

    def snapshot(self) -> UsageSnapshot:
        return UsageSnapshot(total_counters=self.counters)


@pytest.fixture
async def goal_storage(tmp_path):
    scope = await thread_scope(paths=RuntimePaths.from_data_dir(tmp_path / "data"),
                               session_id="goal-test", llm_override=MockLLM())
    try:
        domain = scope.root.require(PERSISTENCE).bind("goal", GoalRecord)
        store = domain.at(ThreadScope("goal-test", "main"), scope.require(SESSION_LEASE))
        yield store, scope.require(THREAD_REPOSITORY)
    finally:
        await scope.root.close()


def _service(storage, *, jobs=None, usage=None, interactive=True) -> tuple[GoalService, FakeEngine]:
    engine = FakeEngine()
    store, repository = storage
    return GoalService(
        store, engine, events=FakeEvents(usage or FakeUsage()), jobs=jobs,
        session=SessionKey("goal-test", "main"),
        thread_repository=repository, now=lambda: 10.0, interactive=interactive,
    ), engine


async def _checkpoint(service: GoalService) -> None:
    state = (await service.snapshot()).state
    assert isinstance(state, ActiveGoal)
    result = await service.goal(
        "checkpoint", goal_id=state.goal_id, revision=state.revision,
        progress="Verification passed", next_action="Review the result",
    )
    assert result.kind == "succeeded"


async def test_goal_mounts_without_commands_and_usage(tmp_path):
    from XBotv2.commands.api.contracts import COMMANDS
    from XBotv2.usage.api.service import USAGE

    scope = await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"),
        llm_override=MockLLM(),
        extra_plugins=[{"id": name, "disabled": True} for name in ("commands", "usage")],
    )
    try:
        assert scope.get(COMMANDS, strict=False) is None
        assert scope.get(USAGE, strict=False) is None
        assert scope.require(TOOLS).resolve("goal") is not None
        goal = scope.require("goal")
        started = await goal.goal(action="start", objective="Review the report")
        assert started.kind == "succeeded"
        assert (await goal.snapshot()).state.objective == "Review the report"
    finally:
        await scope.root.close()


def test_goal_state_is_closed_and_uses_canonical_status_names():
    adapter = TypeAdapter(GoalState)
    goal = adapter.validate_python({
        "kind": "active", "goal_id": "g1", "revision": 1,
        "objective": "tests pass", "started_at": 1.0,
    })
    assert isinstance(goal, ActiveGoal)
    with pytest.raises(ValidationError):
        adapter.validate_python({
            "kind": "achieved", "goal_id": "g1", "revision": 1,
            "objective": "tests pass", "started_at": 1.0,
        })


@pytest.mark.asyncio
async def test_command_goal_reserves_one_same_session_continuation(goal_storage):
    service, engine = _service(goal_storage)
    await service.command("tests pass")
    snapshot = await service.snapshot()
    assert snapshot.activation == "armed"
    assert isinstance(snapshot.state, ActiveGoal)
    assert snapshot.state.pending_input_id == engine.pending_inputs[0].id
    assert len(engine.pending_inputs) == 1
    queued = engine.pending_inputs[0]
    assert isinstance(queued.input, RuntimeInput)
    assert (queued.input.source, queued.input.event) == ("goal", "context_update")
    assert '<runtime_context source="goal">' in queued.input.content
    assert "Use goal with goal_id=" in queued.input.content


@pytest.mark.asyncio
async def test_checkpoint_updates_an_existing_continuation_note(goal_storage):
    service, engine = _service(goal_storage)
    await service.command("ship the API")
    queued = engine.pending_inputs.pop()
    await service.on_turn_input(OnTurnInput(queued, ()))
    await _checkpoint(service)
    context = BuiltContext([], {"goal": queued.input.content})
    await service.contribute_context(context)
    note, = context.components
    assert "revision=2" in note.text and "Review the result" in note.text


@pytest.mark.asyncio
async def test_goal_commands_acknowledge_once_without_duplicate_notices(goal_storage):
    service, engine = _service(goal_storage)
    created = await service.command("ship the API")
    assert created.status == "ok"
    assert created.message == "Goal set: ship the API"
    assert "\n" not in created.message
    assert service._events.runtime_events == []

    await service.on_turn_input(OnTurnInput(engine.pending_inputs.pop(), ()))
    await _checkpoint(service)
    assert service._events.runtime_events == []

    paused = await service.command("pause")
    assert paused.message == "Goal paused: ship the API"
    resumed = await service.command("resume")
    assert resumed.message == "Goal resumed: ship the API"
    assert service._events.runtime_events == []


@pytest.mark.asyncio
async def test_restored_disarmed_goal_declares_persisted_context(goal_storage):
    store, repository = goal_storage
    service, _ = _service(goal_storage)
    assert (await service.command("start inspect the release")).message == (
        "Goal started: inspect the release"
    )
    restarted = GoalService(
        store,
        FakeEngine(),
        events=FakeEvents(FakeUsage()),
        jobs=None,
        session=SessionKey("goal-test", "main"),
        thread_repository=repository,
        now=lambda: 10.0,
        interactive=True,
    )
    assert (await restarted.snapshot()).activation == "disarmed"
    context = BuiltContext([])
    await restarted.contribute_context(context)
    note = next(item for item in context.components if isinstance(item, RequestNote))
    state = (await restarted.snapshot()).state
    assert note.source == "goal"
    assert "inspect the release" in note.text
    assert state.goal_id in note.text
    assert "revision=1" in note.text
    assert "/goal resume" in note.text and "Use goal with" not in note.text
    await restarted.goal("complete", goal_id=state.goal_id, revision=state.revision, reason="done")
    assert (await restarted.snapshot()).state == state


@pytest.mark.asyncio
async def test_start_waits_for_human_direction_and_complete_accepts_paused_goal(goal_storage):
    service, engine = _service(goal_storage)
    assert (await service.command("start inspect the release")).status == "ok"
    assert (await service.command("start another task")).status == "error"
    assert engine.pending_inputs == []
    instruction = InboxItem(target=InboxTarget.NEXT_TURN, input=HumanInput(content="Review the test output"))
    await service.on_turn_input(OnTurnInput(instruction, ()))
    await _checkpoint(service)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    assert len(engine.pending_inputs) == 1
    assert (await service.command("pause review pending")).status == "ok"
    assert engine.pending_inputs == []
    assert (await service.command("complete user reviewed the result")).status == "ok"
    snapshot = await service.snapshot()
    assert snapshot.state.kind == "complete"
    assert snapshot.state.checkpoint == "Verification passed"
    assert snapshot.state.reason == "user reviewed the result"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "reason"),
    [
        ("max_tool_calls", "Agent tool call limit reached"),
        ("max_iterations", "Agent model step limit reached"),
        ("client_interrupt", "Goal input was interrupted"),
    ],
)
async def test_goal_pauses_with_checkpoint_when_agent_stops(goal_storage, stop_reason, reason):
    service, engine = _service(goal_storage)
    await service.command("start review the release")
    instruction = InboxItem(target=InboxTarget.NEXT_TURN, input=HumanInput(content="Verify output"))
    await service.on_turn_input(OnTurnInput(instruction, ()))
    await _checkpoint(service)
    await service.on_turn_end(TurnEnded(history=(), stop_reason=stop_reason))
    state = (await service.snapshot()).state
    assert state.kind == "paused"
    assert state.reason == reason
    assert state.checkpoint == "Verification passed"
    assert engine.pending_inputs == []
    assert "Use /goal resume to continue." in (await service.command("status")).message
    assert (await service.command("resume")).status == "ok"
    assert len(engine.pending_inputs) == 1


@pytest.mark.asyncio
async def test_provider_failure_blocks_owned_goal_and_preserves_checkpoint(goal_storage):
    service, engine = _service(goal_storage)
    await service.command("start review the release")
    instruction = InboxItem(target=InboxTarget.NEXT_TURN, input=HumanInput(content="Verify output"))
    await service.on_turn_input(OnTurnInput(instruction, ()))
    await _checkpoint(service)
    failure = ProviderFailure(
        ProviderError(
            code="http_401",
            category="authentication",
            message="Provider supplied diagnostic text",
            retryable=False,
        )
    )
    await service.on_error(LoopFailure((), failure))
    snapshot = await service.snapshot()
    assert snapshot.state.kind == "blocked"
    assert (
        snapshot.state.reason
        == "Model request failed (authentication). Check the provider before resuming."
    )
    assert snapshot.state.checkpoint == "Verification passed"
    assert engine.pending_inputs == []
    assert (await service.command("resume")).status == "ok"
    assert "verify the workspace before" in engine.pending_inputs[0].input.content


@pytest.mark.asyncio
async def test_round_budget_pauses_even_after_a_new_checkpoint(goal_storage):
    service, engine = _service(goal_storage)
    assert (await service.command("start --rounds 0 review the release")).status == "error"
    assert (await service.command("start --rounds 1 review the release")).status == "ok"
    instruction = InboxItem(target=InboxTarget.NEXT_TURN, input=HumanInput(content="Verify output"))
    await service.on_turn_input(OnTurnInput(instruction, ()))
    await _checkpoint(service)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    state = (await service.snapshot()).state
    assert state.kind == "paused"
    assert state.reason == "Goal round budget reached"
    assert state.stats.rounds_started == state.round_limit == 1
    assert engine.pending_inputs == []
    assert (await service.command("resume")).status == "error"
    assert (await service.command("resume --rounds 2")).status == "ok"
    assert len(engine.pending_inputs) == 1


@pytest.mark.asyncio
async def test_headless_goal_records_progress_without_submitting_another_input(goal_storage):
    service, engine = _service(goal_storage, interactive=False)
    assert (await service.command("start --rounds 2 review the release")).status == "ok"
    instruction = InboxItem(target=InboxTarget.NEXT_TURN, input=HumanInput(content="Verify output"))
    await service.on_turn_input(OnTurnInput(instruction, ()))
    await _checkpoint(service)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    state = (await service.snapshot()).state
    assert isinstance(state, ActiveGoal)
    assert state.stats.rounds_started == 1
    assert state.checkpoint == "Verification passed"
    assert engine.pending_inputs == []


@pytest.mark.asyncio
async def test_admission_counts_round_and_turn_end_queues_only_one_successor(goal_storage):
    service, engine = _service(goal_storage)
    await service.command("tests pass")
    first = engine.pending_inputs.pop()
    assert await service.on_turn_input(OnTurnInput(first, ())) is None
    assert (await service.snapshot()).state.stats.rounds_started == 1
    await _checkpoint(service)
    event = TurnEnded(history=(), stop_reason="completed")
    await service.on_turn_end(event)
    await service.on_turn_end(event)
    assert len(engine.pending_inputs) == 1
    assert engine.pending_inputs[0].id != first.id
    assert await service.on_turn_input(OnTurnInput(engine.pending_inputs.pop(), ())) is None
    await service.on_turn_end(event)
    assert engine.pending_inputs == []


@pytest.mark.asyncio
async def test_control_update_is_cas_and_removes_queued_continuation(goal_storage):
    service, engine = _service(goal_storage)
    await service.command("tests pass")
    current = (await service.snapshot()).state
    assert isinstance(current, ActiveGoal)
    stale = await service.goal("complete", goal_id=current.goal_id, revision=99, reason="verified")
    assert stale.kind == "failed"
    assert len(engine.pending_inputs) == 1
    result = await service.goal(
        "complete", goal_id=current.goal_id, revision=current.revision, reason="pytest passed",
    )
    assert result.kind == "succeeded"
    snapshot = await service.snapshot()
    assert snapshot.state.kind == "complete"
    assert snapshot.state.revision == 2
    assert snapshot.state.reason == "pytest passed"
    assert engine.pending_inputs == []
    text = "".join(
        part.text for part in result.output.parts if isinstance(part, TextPart)
    )
    assert "Rounds:" not in text
    assert "tokens" not in text
    assert "tool calls" not in text


@pytest.mark.asyncio
async def test_claimed_continuation_is_rejected_after_goal_replacement(goal_storage):
    service, engine = _service(goal_storage)
    await service.command("old objective")
    claimed = engine.pending_inputs.pop()
    await service.command("new objective")
    rejection = await service.on_turn_input(OnTurnInput(claimed, ()))
    assert isinstance(rejection, RejectInput)
    assert (await service.snapshot()).state.objective == "new objective"


@pytest.mark.asyncio
async def test_resume_lifecycle_disarms_without_resetting_statistics(goal_storage):
    service, engine = _service(goal_storage)
    await service.command("tests pass")
    queued = engine.pending_inputs.pop()
    await service.on_turn_input(OnTurnInput(queued, ()))
    before = await service.snapshot()
    await service.on_session_resume(SessionLifecycle())
    after = await service.snapshot()
    assert after.activation == "disarmed"
    assert after.state.goal_id == before.state.goal_id
    assert after.state.revision == before.state.revision
    assert after.state.started_at == before.state.started_at
    assert after.state.stats == before.state.stats
    assert engine.pending_inputs == []


@pytest.mark.asyncio
async def test_background_completion_wakes_deferred_goal_once(goal_storage):
    jobs = SimpleNamespace(is_busy=lambda: True)
    service, engine = _service(goal_storage, jobs=jobs)
    await service.goal("start", objective="background result verified")
    assert (await service.snapshot()).state.stats.rounds_started == 1
    await _checkpoint(service)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    assert engine.pending_inputs == []

    jobs.is_busy = lambda: False
    notice = InboxItem(
        target=InboxTarget.NEXT_STEP,
        input=RuntimeInput(source="worker", event="job/completed", content="done"),
    )
    assert await service.on_turn_input(OnTurnInput(notice, ())) is None
    assert (await service.snapshot()).state.stats.rounds_started == 2
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    assert engine.pending_inputs == []


@pytest.mark.asyncio
async def test_disarmed_goal_does_not_charge_unrelated_turn_usage(goal_storage):
    usage = FakeUsage()
    service, engine = _service(goal_storage, usage=usage)
    await service.command("tests pass")
    queued = engine.pending_inputs.pop()
    await service.on_turn_input(OnTurnInput(queued, ()))
    usage.counters = TokenCounters(input=10, output=2)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="client_interrupt"))
    frozen = (await service.snapshot()).state.stats

    usage.counters = TokenCounters(input=100, output=50)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    assert (await service.snapshot()).state.stats == frozen


@pytest.mark.asyncio
async def test_two_goal_rounds_advance_usage_baseline_without_double_counting(goal_storage):
    usage = FakeUsage()
    service, engine = _service(goal_storage, usage=usage)
    await service.command("tests pass")
    await service.on_turn_input(OnTurnInput(engine.pending_inputs.pop(), ()))
    usage.counters = TokenCounters(input=10)
    await _checkpoint(service)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    await service.on_turn_input(OnTurnInput(engine.pending_inputs.pop(), ()))
    usage.counters = TokenCounters(input=25)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    assert (await service.snapshot()).state.stats.input_tokens == 25


@pytest.mark.asyncio
async def test_replaced_goal_does_not_inherit_old_turn_tools_or_usage(goal_storage):
    usage = FakeUsage()
    service, engine = _service(goal_storage, usage=usage)
    await service.command("old")
    await service.on_turn_input(OnTurnInput(engine.pending_inputs.pop(), ()))
    await service.command("new")
    await service.on_tool_message(None)  # event payload is irrelevant to accounting
    usage.counters = TokenCounters(input=20)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    stats = (await service.snapshot()).state.stats
    assert stats.tool_calls == 0
    assert stats.input_tokens == 0


@pytest.mark.asyncio
async def test_terminal_update_tool_is_counted_at_standard_after_tool_boundary(goal_storage):
    usage = FakeUsage()
    service, engine = _service(goal_storage, usage=usage)
    await service.command("tests pass")
    await service.on_turn_input(OnTurnInput(engine.pending_inputs.pop(), ()))
    await service.on_tool_message(None)
    current = (await service.snapshot()).state
    await service.goal("complete", goal_id=current.goal_id, revision=current.revision, reason="verified")
    await service.on_tool_message(None)
    usage.counters = TokenCounters(input=12, output=3)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    stats = (await service.snapshot()).state.stats
    assert stats.tool_calls == 2
    assert stats.total_tokens == 15


@pytest.mark.asyncio
async def test_pause_command_and_dispose_clear_continuation_reservations(goal_storage):
    service, engine = _service(goal_storage)
    await service.command("tests pass")
    paused = await service.command("pause")
    assert paused.status == "ok"
    assert (await service.snapshot()).state.kind == "paused"
    assert engine.pending_inputs == []

    await service.command("another goal")
    await service.dispose()
    snapshot = await service.snapshot()
    assert snapshot.activation == "disarmed"
    assert snapshot.state.pending_input_id is None
    assert engine.pending_inputs == []


@pytest.mark.asyncio
async def test_pause_resume_accumulates_only_goal_owned_turns(goal_storage):
    usage = FakeUsage()
    service, engine = _service(goal_storage, usage=usage)
    await service.command("ship")
    await service.on_turn_input(OnTurnInput(engine.pending_inputs.pop(), ()))
    usage.counters = TokenCounters(input=10)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))

    await service.command("pause")
    usage.counters = TokenCounters(input=100)
    await service.command("resume")
    await service.on_turn_input(OnTurnInput(engine.pending_inputs.pop(), ()))
    usage.counters = TokenCounters(input=115)
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    assert (await service.snapshot()).state.stats.input_tokens == 25


@pytest.mark.asyncio
async def test_hot_unload_removes_reserved_goal_input(tmp_path: Path):
    app = await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"),
        session_id="goal-unload",
        thread_id="main",
        workspace_root=tmp_path,
        llm_override=MockLLM(responses=[{"content": "must not run"}]),
    )
    try:
        # Keep the queued reservation in place until the plugin unloads.
        loop = app.require(AGENT_LOOP)
        async with loop._turn_lock:
            await app.goal.command("ship")
            assert loop.pending_input_count == 1
            handle = next(
                handle for handle in app.registry.handles() if handle.uid == app.goal._events.fiber.uid
            )
            await handle.dispose()
        for _ in range(100):
            if app.get("goal", strict=False) is None:
                break
            await asyncio.sleep(0.01)

        assert app.get("goal", strict=False) is None
        assert [event async for event in engine_of(app).run_pending()] == []
        assert not any(
            isinstance(message, RuntimeNoticeMessage) and message.source == "goal"
            for message in engine_of(app).messages
        )
    finally:
        await app.root.close()


@pytest.mark.asyncio
async def test_claimed_real_input_is_rejected_after_goal_replacement(tmp_path: Path, monkeypatch):
    app = await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"),
        session_id="goal-claimed", thread_id="main", workspace_root=tmp_path,
        llm_override=MockLLM(responses=[{"content": "unused"}]),
    )
    try:
        loop = app.require(AGENT_LOOP)
        submit = loop.submit_input
        async def queue_without_waking(item, *, wake):
            await submit(item, wake=False)
        monkeypatch.setattr(loop, "submit_input", queue_without_waking)
        await app.goal.command("old objective")
        [claimed] = await app.require(INBOX).claim_turn()
        await app.goal.command("new objective")
        assert isinstance(await app.goal.on_turn_input(OnTurnInput(claimed, ())), RejectInput)
        assert (await app.goal.snapshot()).state.objective == "new objective"
        assert app.require(AGENT_LOOP).pending_input_count == 1
    finally:
        await app.root.close()


@pytest.mark.asyncio
async def test_pending_removal_propagates_other_operation_errors(goal_storage):
    service, engine = _service(goal_storage)
    await service.command("tests pass")

    async def fail(_input_id, _action):
        raise OperationError("storage_error", "cannot remove input")

    engine.update_pending_input = fail
    with pytest.raises(OperationError, match="cannot remove input") as error:
        await service.command("pause")
    assert error.value.code == "storage_error"


async def test_detailed_goal_and_checkpoint_survive_reload(goal_storage):
    service, _ = _service(goal_storage)
    objective = "Verify the full release checklist. " * 160
    progress = "The previous release was restored successfully. " * 120
    assert (await service.command(objective)).status == "ok"
    state = (await service.snapshot()).state
    result = await service.goal(
        "checkpoint", goal_id=state.goal_id, revision=state.revision,
        progress=progress, next_action="Review the remaining failures",
    )
    assert result.kind == "succeeded"
    restored, _ = _service(goal_storage)
    saved = (await restored.snapshot()).state
    assert saved.objective == objective.strip()
    assert saved.checkpoint == progress.strip()


async def test_explicit_resume_after_turn_without_checkpoint_queues_exactly_once(goal_storage):
    service, engine = _service(goal_storage)
    await service.command("inspect the repository")
    assert (await service.command("resume")).status == "error"
    await service.on_turn_input(OnTurnInput(engine.pending_inputs.pop(), ()))
    assert (await service.command("resume")).status == "error"
    await service.on_turn_end(TurnEnded(history=(), stop_reason="completed"))
    assert not engine.pending_inputs
    assert (await service.command("resume")).status == "ok"
    assert (await service.command("resume")).status == "error"
    assert len(engine.pending_inputs) == 1
