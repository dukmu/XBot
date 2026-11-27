"""Explicit same-session goals driven by the working Agent."""

from __future__ import annotations
from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.commands.api.contracts import COMMANDS

from XBotv2.agentloop.api.contracts import TOOLS, AgentLoopPort, HumanInput, InboxItem, RuntimeInput
import asyncio
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Literal
from uuid import uuid4
from pydantic import BaseModel, ConfigDict, JsonValue
from xcore.api.context import Context
from XBotv2.persistence.api.contracts import (
    PERSISTENCE, Field, Model, OwnerSchema, ScopedStore, ThreadScope, ValueType,
)
from XBotv2.session.api.storage import SESSION_LEASE
from XBotv2.session.api.contracts import THREAD_INFO, SessionKey
from XBotv2.session.api.storage import THREAD_REPOSITORY
from XBotv2.agentloop.api.events import (
    Events,
    LoopFailure,
    OnTurnInput,
    RejectInput,
    SessionLifecycle,
    ToolMessageObserved,
    TurnEnded,
)
from XBotv2.session.api.events import COLLECT_STATUS_SLOTS, COLLECT_USAGE, CollectUsage, StatusSlots
from XBotv2.core.api.file_io import run_file_io
from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.agentloop.api.events import RuntimeEvent
from XBotv2.commands.api.contracts import Command, CommandEffect, CommandResult
from XBotv2.core.api.tools import (
    Tool,
    ToolFailed,
    ToolOutcome,
    ToolSucceeded,
    failed_text,
    succeeded_text,
)
from XBotv2.core.api.domain import InboxTarget, TokenCounters
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.providers import ProviderFailure
from XBotv2.agentloop.api.context import BuiltContext, RequestNote
from XBotv2.agentloop.api.context_events import CONTEXT_COMPONENTS_BUILT
from XBotv2.interactions.api.models import ClientNotice
from XBotv2.goal.api.models import (
    ActiveGoal,
    BlockedGoal,
    CompleteGoal,
    GoalSnapshot,
    GoalState,
    GoalStats,
    MAX_GOAL_CHECKPOINT_CHARS,
    MAX_GOAL_OBJECTIVE_CHARS,
    MAX_GOAL_ROUNDS,
    NoGoal,
    PausedGoal,
)
from XBotv2.jobs.api.contracts import JOBS, JOB_COMPLETED, JobView, JobsCommandPort

_GOAL_SNAPSHOT = Model(
    "snapshots", "thread", (Field("id", ValueType.TEXT), Field("document", ValueType.TEXT)), ("id",)
)
_GOAL_SCHEMA = OwnerSchema("goal", 1, (_GOAL_SNAPSHOT,))

_CLEAR_ALIASES = frozenset({"clear", "stop", "off", "reset", "none", "cancel"})


class _StoredGoal(BaseModel):
    state: GoalState
    usage_baseline: TokenCounters
    model_config = ConfigDict(extra="forbid", frozen=True)


class GoalService:
    """Own one persisted goal and its process-local continuation authority."""

    def __init__(
        self,
        store: ScopedStore,
        engine: AgentLoopPort,
        *,
        events: Context,
        thread_repository,
        session: SessionKey,
        jobs: JobsCommandPort | None = None,
        interactive: bool = True,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._thread_repository = thread_repository
        self._engine = engine
        self._events = events
        self._jobs = jobs
        self._session = session
        self._interactive = interactive
        self._now = now
        self._armed = False
        self._turn_goal_id: str | None = None
        self._human_goal_turn = False
        self._lock = asyncio.Lock()

    async def snapshot(self) -> GoalSnapshot:
        state = await self._read_state()
        activation = (
            "armed"
            if isinstance(state, ActiveGoal) and self._armed
            else ("disarmed" if isinstance(state, ActiveGoal) else "none")
        )
        return GoalSnapshot(state=state, activation=activation)

    async def _read_state(self) -> GoalState:
        return (await self._read_record()).state

    async def _read_record(self) -> _StoredGoal:
        row = await run_file_io(self._store.read, lambda tx: tx.get(_GOAL_SNAPSHOT, ("snapshot",)))
        if row is None:
            return _StoredGoal(state=NoGoal(), usage_baseline=TokenCounters())
        return _StoredGoal.model_validate_json(row["document"])

    async def _write(self, state: GoalState, *, usage_baseline: TokenCounters) -> None:
        record = _StoredGoal(state=state, usage_baseline=usage_baseline)
        await self._thread_repository.ensure()
        document = record.model_dump_json()

        def save(tx):
            if tx.get(_GOAL_SNAPSHOT, ("snapshot",)) is None:
                tx.insert(_GOAL_SNAPSHOT, {"id": "snapshot", "document": document})
            else:
                tx.update(_GOAL_SNAPSHOT, ("snapshot",), {"document": document})

        await run_file_io(self._store.write, save)

    async def create_goal(self, objective: str, round_limit: int | None = None) -> ToolOutcome:
        """Create a goal only for an explicitly requested persistent task.

        Do not infer a goal merely because work is long. The goal continues in
        this session until you explicitly call update_goal with complete,
        blocked, or paused.

        Args:
            objective: The user's concrete completion objective.
            round_limit: Maximum total rounds when explicitly requested by the user.
        """
        return await self._create(objective, start_now=False, allow_replace=False, round_limit=round_limit)

    async def get_goal(self) -> ToolOutcome:
        """Read the exact current goal, revision, activation, and status."""
        return await self.status()

    async def goal(
        self,
        action: Literal["start", "checkpoint", "complete", "pause", "block", "snapshot"],
        objective: str = "",
        goal_id: str = "",
        revision: int = 0,
        progress: str = "",
        next_action: str = "",
        reason: str = "",
        round_limit: int | None = None,
    ) -> ToolOutcome:
        """Manage the durable goal for the current thread.

        Start only on an explicit user request; set a round limit only if
        requested. Snapshot reads the goal ID and revision. Checkpoint needs
        the current ID, revision, verified progress and one next action.
        Complete, pause and block need the current ID, revision and a reason.
        The user resumes a paused or restored goal.
        """
        if action == "start":
            return await self.create_goal(objective, round_limit)
        if action == "snapshot":
            return await self.status()
        if action == "checkpoint":
            return await self._checkpoint(goal_id, revision, progress, next_action)
        phase = {"complete": "complete", "pause": "paused", "block": "blocked"}[action]
        return await self._transition(goal_id, revision, phase, reason)

    async def update_goal(
        self,
        goal_id: str,
        revision: int,
        status: Literal["complete", "blocked", "paused", "checkpoint"],
        reason: str = "",
        progress: str = "",
        next_action: str = "",
    ) -> ToolOutcome:
        """Record verified progress or change the current goal's phase.

        Args:
            goal_id: Exact identifier returned by create_goal or get_goal.
            revision: Exact current revision returned by create_goal or get_goal.
            status: complete only after checking evidence; blocked only when
                progress cannot continue; paused only when the user explicitly
                asked to pause this goal; checkpoint when concrete new progress is verified.
            reason: Concise evidence or blocking explanation for a phase change.
            progress: What changed or was verified, required for checkpoint.
            next_action: One actionable next step, required for checkpoint.
        """
        if status == "checkpoint":
            return await self._checkpoint(goal_id, revision, progress, next_action)
        return await self._transition(goal_id, revision, status, reason)

    async def _checkpoint(self, goal_id: str, revision: int, progress: str, next_action: str) -> ToolOutcome:
        progress, next_action = progress.strip(), next_action.strip()
        if not progress or not next_action:
            return failed_text("invalid_checkpoint", "A checkpoint needs concrete progress and a next action")
        if max(len(progress), len(next_action)) > MAX_GOAL_CHECKPOINT_CHARS:
            return failed_text("invalid_checkpoint", f"Each checkpoint field must fit within {MAX_GOAL_CHECKPOINT_CHARS} characters")
        async with self._lock:
            current = await self._read_state()
            if not isinstance(current, ActiveGoal) or not self._armed:
                return failed_text("goal_not_active", "Resume the goal before recording progress")
            if current.goal_id != goal_id or current.revision != revision:
                return failed_text("stale_goal", "Goal id or revision is no longer current")
            if current.checkpoint == progress:
                return failed_text("unchanged_checkpoint", "The checkpoint already describes this progress")
            updated = current.model_copy(update={
                "revision": revision + 1,
                "checkpoint": progress,
                "next_action": next_action,
                "checkpoint_revision": revision + 1,
            })
            await self._write(updated, usage_baseline=await self._read_usage_baseline())
            await self._emit(updated)
        return succeeded_text(_format_snapshot(GoalSnapshot(state=updated, activation="armed")))

    async def _transition(self, goal_id: str, revision: int,
                          status: Literal["complete", "blocked", "paused"], reason: str,
                          *, user: bool = False) -> ToolOutcome:
        text = reason.strip()
        if not text:
            return failed_text("invalid_reason", "Goal reason must not be empty")
        async with self._lock:
            current = await self._read_state()
            if isinstance(current, NoGoal):
                return failed_text("no_goal", "No goal set")
            if current.goal_id != goal_id or current.revision != revision:
                return failed_text(
                    "stale_goal", "Goal id or revision is no longer current"
                )
            if not isinstance(current, ActiveGoal) and not (
                user and status == "complete" and isinstance(current, (PausedGoal, BlockedGoal))
            ):
                return failed_text("goal_not_active", f"Goal is already {current.kind}")
            current = await self._refresh_stats(current)
            updated = self._phase(current, status, text)
            await self._write(
                updated, usage_baseline=await self._usage_counters()
            )
            self._armed = False
            if isinstance(current, ActiveGoal):
                await self._remove_pending(current)
            await self._emit(updated)
        return succeeded_text(_format_snapshot(GoalSnapshot(state=updated)))

    def _phase(self, current: ActiveGoal | PausedGoal | BlockedGoal,
               status: Literal["complete", "blocked", "paused"], reason: str) -> GoalState:
        common = dict(
            goal_id=current.goal_id, revision=current.revision + 1, objective=current.objective,
            started_at=current.started_at, stats=current.stats, reason=reason,
            checkpoint=current.checkpoint, next_action=current.next_action,
            checkpoint_revision=current.checkpoint_revision, round_limit=current.round_limit,
        )
        now = self._now()
        if status == "complete":
            return CompleteGoal(finished_at=now, **common)
        if status == "blocked":
            return BlockedGoal(blocked_at=now, **common)
        return PausedGoal(paused_at=now, **common)

    async def command(self, raw_args: str) -> CommandResult:
        text = raw_args.strip()
        lowered = text.lower()
        if not text or lowered in {"get", "status"}:
            return _command_result(await self.status())
        if lowered in _CLEAR_ALIASES:
            return _command_result(await self.clear(), effects=("thread",))
        action, *words = text.split(maxsplit=1)
        detail = words[0] if words else ""
        if action.lower() in {"start", "resume", "continue"}:
            try:
                round_limit, detail = _rounds_option(detail)
            except ValueError as error:
                return _command_result(failed_text("invalid_round_limit", str(error)))
            if action.lower() == "start":
                result = await self._create(
                    detail, start_now=False, allow_replace=False,
                    from_tool=False, round_limit=round_limit,
                )
            elif detail:
                result = failed_text("invalid_goal_command", "Usage: /goal resume [--rounds N]")
            else:
                result = await self.resume(round_limit=round_limit)
            return _command_result(result, effects=("thread",))
        if action.lower() in {"pause", "complete"}:
            current = (await self.snapshot()).state
            if isinstance(current, NoGoal):
                return _command_result(failed_text("no_goal", "No goal set"))
            phase = "paused" if action.lower() == "pause" else "complete"
            return _command_result(await self._transition(
                current.goal_id, current.revision, phase,
                detail or ("Paused by user." if phase == "paused" else "Completed by user."),
                user=True,
            ), effects=("thread",))
        return _command_result(
            await self._create(text, start_now=True, allow_replace=True),
            effects=("thread",),
        )

    async def status(self) -> ToolOutcome:
        async with self._lock:
            state = await self._refresh_stats(await self._read_state())
            snapshot = GoalSnapshot(
                state=state,
                activation=(
                    "armed"
                    if isinstance(state, ActiveGoal) and self._armed
                    else "disarmed"
                    if isinstance(state, ActiveGoal)
                    else "none"
                ),
            )
        return succeeded_text(_format_snapshot(snapshot))

    async def _create(
        self, objective: str, *, start_now: bool, allow_replace: bool,
        from_tool: bool = True, round_limit: int | None = None,
    ) -> ToolOutcome:
        text = objective.strip()
        if not text:
            return failed_text("invalid_objective", "Goal objective must not be empty")
        if round_limit is not None and not 1 <= round_limit <= MAX_GOAL_ROUNDS:
            return failed_text("invalid_round_limit", "Round limit must be a positive integer")
        if len(text) > MAX_GOAL_OBJECTIVE_CHARS:
            return failed_text(
                "objective_too_long",
                f"Goal objective must not exceed {MAX_GOAL_OBJECTIVE_CHARS} characters",
            )
        async with self._lock:
            previous = await self._read_state()
            if isinstance(previous, (ActiveGoal, PausedGoal, BlockedGoal)) and not allow_replace:
                return failed_text(
                    "goal_already_active",
                    "This thread already has an unfinished goal",
                )
            state = ActiveGoal(
                goal_id=uuid4().hex,
                revision=1,
                objective=text,
                started_at=self._now(),
                stats=GoalStats(rounds_started=1 if from_tool and not start_now else 0),
                seed_pending=start_now,
                round_limit=round_limit,
            )
            await self._write(
                state, usage_baseline=await self._usage_counters()
            )
            self._armed = True
            if isinstance(previous, ActiveGoal):
                await self._remove_pending(previous)
            await self._emit(state)
            if from_tool and not start_now:
                self._turn_goal_id = state.goal_id
        if start_now:
            await self._queue_continuation()
        return succeeded_text(_format_snapshot(await self.snapshot()))

    async def resume(self, *, round_limit: int | None = None) -> ToolOutcome:
        async with self._lock:
            current = await self._read_state()
            if isinstance(current, NoGoal):
                return failed_text("no_goal", "No goal set")
            if isinstance(current, CompleteGoal):
                return failed_text("goal_complete", "A complete goal cannot be resumed")
            limit = current.round_limit if round_limit is None else round_limit
            if limit is not None and not 1 <= limit <= MAX_GOAL_ROUNDS:
                return failed_text("invalid_round_limit", "Round limit must be a positive integer")
            if limit is not None and limit <= current.stats.rounds_started:
                return failed_text("goal_budget_exhausted", "The round budget is exhausted. Set a higher limit with /goal resume --rounds N.")
            if isinstance(current, ActiveGoal):
                if self._armed:
                    return failed_text(
                        "goal_active", "Goal continuation is already armed"
                    )
                updated = current.model_copy(
                    update={
                        "revision": current.revision + 1,
                        "pending_input_id": None,
                        "seed_pending": True,
                        "round_limit": limit,
                    }
                )
            else:
                updated = ActiveGoal(
                    goal_id=current.goal_id,
                    revision=current.revision + 1,
                    objective=current.objective,
                    started_at=current.started_at,
                    stats=current.stats,
                    checkpoint=current.checkpoint,
                    next_action=current.next_action,
                    checkpoint_revision=current.checkpoint_revision,
                    seed_pending=True,
                    round_limit=limit,
                )
            await self._write(
                updated, usage_baseline=await self._usage_counters()
            )
            self._armed = True
            if isinstance(current, ActiveGoal):
                await self._remove_pending(current)
            await self._emit(updated)
        await self._queue_continuation()
        return succeeded_text(_format_snapshot(await self.snapshot()))

    async def clear(self) -> ToolOutcome:
        async with self._lock:
            current = await self._read_state()
            if isinstance(current, NoGoal):
                return succeeded_text("No goal set.")
            await self._write(
                NoGoal(), usage_baseline=await self._read_usage_baseline()
            )
            self._armed = False
            if isinstance(current, ActiveGoal):
                await self._remove_pending(current)
            await self._emit(NoGoal())
        return succeeded_text(f"Goal cleared: {current.objective}")

    async def on_turn_input(self, event: OnTurnInput):
        payload = event.input.input
        human = isinstance(payload, HumanInput)
        continuation = (
            isinstance(payload, RuntimeInput) and payload.source == "goal" and payload.event == "continue"
        )
        if not human and not continuation:
            return None
        async with self._lock:
            if human and not self._armed:
                return None
            current = await self._read_state()
            if not isinstance(current, ActiveGoal) or not self._armed:
                if human:
                    return None
                if (
                    isinstance(current, ActiveGoal)
                    and current.pending_input_id == event.input.id
                ):
                    await self._write(
                        current.model_copy(update={"pending_input_id": None}),
                        usage_baseline=await self._read_usage_baseline(),
                    )
                return RejectInput(error="Stale goal continuation")
            if continuation and current.pending_input_id != event.input.id:
                return RejectInput(error="Stale goal continuation")
            stats = current.stats.model_copy(
                update={
                    "rounds_started": current.stats.rounds_started + 1,
                }
            )
            updated = current.model_copy(
                update={"pending_input_id": None if continuation else current.pending_input_id, "stats": stats}
            )
            self._turn_goal_id = current.goal_id
            self._human_goal_turn = human
            await self._write(updated, usage_baseline=await self._read_usage_baseline())
        return None

    async def contribute_context(self, context: BuiltContext) -> None:
        if not self._human_goal_turn or not self._armed:
            return
        state = await self._read_state()
        if not isinstance(state, ActiveGoal) or state.goal_id != self._turn_goal_id:
            return
        text = (
            f"Active goal: {json.dumps(state.objective, ensure_ascii=False)}. "
            "Follow the user's immediate direction. Verify the current checkpoint before "
            "recording progress or changing the phase."
        )
        context.components.append(RequestNote(source="goal", text=text))

    async def on_tool_message(self, _event: ToolMessageObserved) -> None:
        async with self._lock:
            if self._turn_goal_id is None:
                return
            record = await self._read_record()
            current = record.state
            if isinstance(current, NoGoal) or current.goal_id != self._turn_goal_id:
                return
            updated = current.model_copy(
                update={
                    "stats": current.stats.model_copy(
                        update={
                            "tool_calls": current.stats.tool_calls + 1,
                        }
                    ),
                }
            )
            await self._write(updated, usage_baseline=record.usage_baseline)

    async def on_turn_end(self, event: TurnEnded) -> None:
        async with self._lock:
            self._human_goal_turn = False
            if self._turn_goal_id is None and not self._armed:
                return
            current = await self._read_state()
            if isinstance(current, NoGoal):
                self._turn_goal_id = None
                return
            owned = current.goal_id == self._turn_goal_id
            if not owned:
                if (
                    isinstance(current, ActiveGoal)
                    and event.stop_reason == "client_interrupt"
                    and self._armed
                ):
                    self._armed = False
                    await self._emit(current)
                self._turn_goal_id = None
                return
            current = await self._refresh_stats(current)
            if isinstance(current, ActiveGoal):
                reason = {
                    "max_tool_calls": "Agent tool call limit reached",
                    "max_iterations": "Agent model step limit reached",
                    "client_interrupt": "Goal input was interrupted",
                }.get(event.stop_reason)
                if event.stop_reason == "completed" and _rounds_exhausted(current):
                    reason = "Goal round budget reached"
                if reason or event.stop_reason != "completed":
                    self._armed = False
                    await self._remove_pending(current)
                    current = (
                        self._phase(current, "paused", reason)
                        if reason
                        else current.model_copy(
                            update={"pending_input_id": None, "seed_pending": False}
                        )
                    )
            self._turn_goal_id = None
            await self._write(
                current, usage_baseline=await self._usage_counters()
            )
            if event.stop_reason != "completed" or isinstance(current, PausedGoal):
                await self._emit(current)
            should_continue = (
                isinstance(current, ActiveGoal)
                and self._armed
                and event.stop_reason == "completed"
            )
        if should_continue:
            await self._queue_continuation()

    async def on_job_completed(self, _view: JobView) -> None:
        """Let the authoritative jobs event wake a deferred active goal once."""
        await self._queue_continuation()

    async def on_error(self, event: LoopFailure) -> None:
        async with self._lock:
            self._human_goal_turn = False
            owner, self._turn_goal_id = self._turn_goal_id, None
            if owner is None:
                return
            current = await self._read_state()
            if isinstance(current, NoGoal) or current.goal_id != owner:
                return
            current = await self._refresh_stats(current)
            pending_owner = None
            if isinstance(current, ActiveGoal):
                pending_owner = current
                self._armed = False
                reason = "Goal input failed. Review runtime diagnostics before resuming."
                if isinstance(event.error, ProviderFailure):
                    reason = f"Model request failed ({event.error.error.category}). Check the provider before resuming."
                current = self._phase(current, "blocked", reason)
            await self._write(current, usage_baseline=await self._usage_counters())
            if pending_owner is not None:
                await self._remove_pending(pending_owner)
            await self._emit(current)

    async def dispose(self) -> None:
        async with self._lock:
            current = await self._read_state()
            self._armed = False
            self._turn_goal_id = None
            self._human_goal_turn = False
            if not isinstance(current, ActiveGoal):
                return
            updated = current.model_copy(update={"pending_input_id": None, "seed_pending": False})
            await self._write(updated, usage_baseline=await self._read_usage_baseline())
            await self._remove_pending(current)

    async def on_session_resume(self, _event: SessionLifecycle) -> None:
        async with self._lock:
            current = await self._read_state()
            self._armed = False
            self._turn_goal_id = None
            self._human_goal_turn = False
            if isinstance(current, ActiveGoal):
                await self._remove_pending(current)
                updated = current.model_copy(update={"pending_input_id": None, "seed_pending": False})
                await self._write(
                    updated, usage_baseline=await self._read_usage_baseline()
                )
                await self._emit(updated)

    async def on_session_close(self, _event: SessionLifecycle) -> None:
        self._armed = False
        self._turn_goal_id = None
        self._human_goal_turn = False

    async def contribute_status(self, slots: StatusSlots) -> None:
        snapshot = await self.snapshot()
        state = snapshot.state
        if isinstance(state, NoGoal):
            return
        state = await self._refresh_stats(state)
        slots.add("goal", state.kind)
        slots.add("goal_activation", snapshot.activation)
        slots.add("goal_objective", _short(state.objective, 120))
        slots.add("goal_round", _rounds_label(state))
        if isinstance(state, (PausedGoal, BlockedGoal, CompleteGoal)):
            slots.add("goal_reason", _short(state.reason, 60))
        if _has_stats(state.stats):
            slots.add("goal_stats", _format_stats(state.stats))

    async def _queue_continuation(self) -> None:
        if not self._interactive:
            return
        async with self._lock:
            current = await self._read_state()
            if (
                not isinstance(current, ActiveGoal)
                or not self._armed
                or current.pending_input_id is not None
                or self._background_running()
                or _rounds_exhausted(current)
                or self._turn_goal_id == current.goal_id
                or (not current.seed_pending and (
                    current.checkpoint_revision != current.revision
                    or current.dispatched_revision == current.revision
                ))
            ):
                return
            item = InboxItem(
                id=f"goal-{current.goal_id}-{current.revision}",
                target=InboxTarget.NEXT_TURN,
                input=RuntimeInput(
                    source="goal",
                    event="continue",
                    content=_render_continuation(current),
                ),
            )
            reserved = current.model_copy(update={
                "pending_input_id": str(item.id), "dispatched_revision": current.revision,
                "seed_pending": False,
            })
            await self._write(
                reserved, usage_baseline=await self._read_usage_baseline()
            )
            try:
                await self._engine.submit_input(item, wake=True)
            except BaseException:
                await self._write(
                    current, usage_baseline=await self._read_usage_baseline()
                )
                raise

    async def _remove_pending(self, state: ActiveGoal) -> None:
        input_id = state.pending_input_id
        if input_id is None:
            return
        try:
            await self._engine.update_pending_input(input_id, "remove")
        except OperationError as error:
            if error.code != "queue_item_not_found":
                raise
            # It may already be claimed; ON_TURN_INPUT rejects it after this
            # control mutation changes or clears the owning reservation.
            pass

    def _background_running(self) -> bool:
        if self._jobs is None:
            return False
        return any(view.state in {"queued", "running"} for view in self._jobs.views())

    async def _usage_counters(self) -> TokenCounters:
        counter = CollectUsage(self._session.session_id, self._session.thread_id, live=True)
        await self._events.emit(COLLECT_USAGE, counter)
        return counter.value.total_counters

    async def _read_usage_baseline(self) -> TokenCounters:
        return (await self._read_record()).usage_baseline

    async def _refresh_stats(self, state: GoalState) -> GoalState:
        if isinstance(state, NoGoal):
            return state
        if state.goal_id != self._turn_goal_id:
            return state
        baseline = await self._read_usage_baseline()
        counters = await self._usage_counters()
        stats = state.stats.model_copy(
            update={
                "input_tokens": state.stats.input_tokens
                + max(0, counters.input - baseline.input),
                "output_tokens": state.stats.output_tokens
                + max(0, counters.output - baseline.output),
            }
        )
        return state.model_copy(update={"stats": stats})

    async def _emit(self, state: GoalState) -> None:
        if isinstance(state, NoGoal):
            message = "Goal cleared"
        else:
            status = "paused" if isinstance(state, ActiveGoal) and not self._armed else state.kind
            message = f"Goal {status} · {state.objective}"
            if reason := getattr(state, "reason", ""):
                message += f" — {reason}"
        await self._events.emit(
            RUNTIME_EVENT,
            RuntimeEvent(event=ClientNotice(message=message, source="goal")),
        )


def _render_continuation(goal: ActiveGoal) -> str:
    progress = ""
    if goal.checkpoint and goal.next_action:
        progress = (
            f"Progress: {json.dumps(goal.checkpoint, ensure_ascii=False)}\n"
            f"Next action: {json.dumps(goal.next_action, ensure_ascii=False)}\n"
        )
    return (
        '<system_reminder source="goal" event="continue">\n'
        f"Objective: {json.dumps(goal.objective, ensure_ascii=False)}\n"
        f"{progress}\n"
        f"Use goal with goal_id={json.dumps(goal.goal_id)}, revision={goal.revision}. "
        'Choose action="complete" after verifying the result or action="block" when work needs help. '
        'Record action="checkpoint" with verified progress and one next_action before continuing. '
        "If an earlier attempt stopped, inspect saved tool results or verify the workspace before "
        "repeating changes. "
        "A turn without a new checkpoint leaves the next step to the user.\n</system_reminder>"
    )


def _format_snapshot(snapshot: GoalSnapshot) -> str:
    state = snapshot.state
    if isinstance(state, NoGoal):
        return "No goal set."
    lines = [
        f"[{state.kind}] {state.objective}",
        f"Goal: {state.goal_id} revision {state.revision} · continuation {snapshot.activation}",
    ]
    if isinstance(state, (PausedGoal, BlockedGoal, CompleteGoal)):
        lines.append(f"Reason: {state.reason}")
    if snapshot.activation == "disarmed" or isinstance(state, (PausedGoal, BlockedGoal)):
        lines.append(
            "Use /goal resume --rounds N with a higher limit to continue."
            if _rounds_exhausted(state)
            else "Use /goal resume to continue."
        )
    if state.checkpoint:
        lines.append(f"Progress: {state.checkpoint}")
    if state.next_action:
        lines.append(f"Next: {state.next_action}")
    if state.stats.rounds_started or state.round_limit is not None:
        lines.append(f"Rounds: {_rounds_label(state)}")
    if state.stats.tool_calls or state.stats.total_tokens:
        lines.append(_format_stats(state.stats))
    return "\n".join(lines)


def _rounds_exhausted(goal: ActiveGoal | PausedGoal | BlockedGoal) -> bool:
    return goal.round_limit is not None and goal.stats.rounds_started >= goal.round_limit


def _rounds_label(goal: ActiveGoal | PausedGoal | BlockedGoal | CompleteGoal) -> str:
    used = str(goal.stats.rounds_started)
    return f"{used}/{goal.round_limit}" if goal.round_limit is not None else used


def _rounds_option(detail: str) -> tuple[int | None, str]:
    words = detail.split(maxsplit=2)
    if not words or words[0] != "--rounds":
        return None, detail
    if len(words) < 2 or not words[1].isascii() or not words[1].isdigit() or len(words[1]) > 19:
        raise ValueError("--rounds requires a positive integer")
    limit = int(words[1])
    if not 1 <= limit <= MAX_GOAL_ROUNDS:
        raise ValueError("--rounds requires a positive integer")
    return limit, words[2] if len(words) == 3 else ""


def _format_stats(stats: GoalStats) -> str:
    return f"{stats.total_tokens} tokens, {stats.tool_calls} tool calls"


def _has_stats(stats: GoalStats) -> bool:
    return bool(stats.rounds_started or stats.tool_calls or stats.total_tokens)


def _short(value: str, limit: int) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def _command_result(
    result: ToolOutcome, *, effects: tuple[CommandEffect, ...] = ()
) -> CommandResult:
    return CommandResult(
        message=_tool_outcome_text(result),
        status="ok" if isinstance(result, ToolSucceeded) else "error",
        effects=effects,
    )


def _tool_outcome_text(result: ToolOutcome) -> str:
    if isinstance(result, (ToolSucceeded, ToolFailed)):
        return "".join(
            part.text for part in result.output.parts if isinstance(part, TextPart)
        ) or (result.error.message if isinstance(result, ToolFailed) else "")
    return result.reason


class GoalPlugin:
    inject = {
        "required": [
            AGENT_LOOP,
            PERSISTENCE,
            SESSION_LEASE,
            TOOLS,
            THREAD_REPOSITORY,
            THREAD_INFO,
        ],
        "optional": [COMMANDS, JOBS, "interactive"],
    }
    name = "goal"

    def apply(self, ctx: Context, config: object | None = None) -> None:
        if config is not None and (not isinstance(config, Mapping) or bool(config)):
            raise ValueError("goal plugin does not accept configuration")
        info = ctx.require(THREAD_INFO)
        store = ctx.require(PERSISTENCE).bind(_GOAL_SCHEMA).at(
            ThreadScope(info.session_id, info.thread_id), ctx.require(SESSION_LEASE)
        )
        service = GoalService(
            store,
            ctx.require(AGENT_LOOP),
            thread_repository=ctx.require(THREAD_REPOSITORY),
            events=ctx,
            jobs=ctx.get(JOBS, strict=False),
            session=SessionKey(info.session_id, info.thread_id),
            interactive=ctx.get("interactive", strict=False) is not False,
        )
        ctx.set("goal", service)
        ctx.on(Events.ON_TURN_INPUT, service.on_turn_input)
        ctx.on(CONTEXT_COMPONENTS_BUILT, service.contribute_context)
        ctx.on(Events.TOOL_MESSAGE_OBSERVED, service.on_tool_message)
        ctx.on(Events.TURN_END, service.on_turn_end)
        ctx.on(JOB_COMPLETED, service.on_job_completed)
        ctx.on(Events.ON_ERROR, service.on_error)
        ctx.on(Events.SESSION_RESUME, service.on_session_resume)
        ctx.on(Events.SESSION_CLOSE, service.on_session_close)
        ctx.on(COLLECT_STATUS_SLOTS, service.contribute_status)
        tools = ctx.require(TOOLS)
        tools.register(replace(Tool.from_function(service.goal), kind="think"))
        for function in (service.create_goal, service.get_goal, service.update_goal):
            tools.register(
                replace(Tool.from_function(function), kind="think", disclosure_group="goals")
            )
        if commands := ctx.get(COMMANDS, strict=False):
            commands.register(
                Command(
                    name="goal",
                    description="Manage an explicit same-session goal.",
                    handler=service.command,
                    effects=("thread",),
                    usage="/goal [status|start [--rounds N] <objective>|pause|resume [--rounds N]|complete|clear]",
                    examples=(
                        "/goal start all tests pass",
                        "/goal pause",
                        "/goal resume",
                        "/goal complete Verified the release checklist",
                        "/goal clear",
                    ),
                    exclusive=False,
                )
            )
        ctx.dispose(service.dispose)

    def diagnostics(self) -> dict[str, JsonValue]:
        return {
            "status": "ready",
            "scope": "session",
            "goal_statuses": ["none", "active", "paused", "blocked", "complete"],
            "continuation": "same_session",
            "commands": [
                "/goal",
                "/goal start <objective>",
                "/goal pause",
                "/goal resume",
                "/goal complete",
                "/goal clear",
            ],
        }


def mount_thread(ctx, config):
    GoalPlugin().apply(ctx, config)


mount_thread.supports_subagents = True
mount_thread.inject = getattr(GoalPlugin, "inject", ())
mount_thread.provide = ("goal",)
mount_thread.Config = getattr(GoalPlugin, "Config", None)


def mount_process(ctx, config):
    from XBotv2.session.api.storage import COPY_SESSION

    ctx.on(COPY_SESSION, lambda event: event.completed.add(_GOAL_SCHEMA.owner))


mount_process.inject = ()
mount_process.provide = ()
