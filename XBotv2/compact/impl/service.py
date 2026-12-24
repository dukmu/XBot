"""Compact plugin runtime service and history-commit ownership."""

from __future__ import annotations
from XBotv2.agentloop.api.context import ContextCompiler
from xcore.api.events import EventDispatch
import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from uuid import uuid4
from pydantic import JsonValue
from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.agentloop.api.events import RuntimeEvent
from XBotv2.core.api.providers import ProviderFailure
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.tokens import (
    context_token_limit,
    estimate_messages_tokens,
    estimate_model_request_tokens,
)
from XBotv2.core.api.messages import ConversationMessage
from XBotv2.core.api.provider import ModelRequest, ProviderSystem
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG
from XBotv2.core.api.domain import (
    ResolvedModelSelection,
    ModelRoute,
    ProviderMeasured,
    RequestObservation,
    TransactionAborted,
    TransactionEnded,
    TransactionFailed,
    TransactionOutcome,
    TransactionRef,
    UsageDelta,
)
from XBotv2.agentloop.api.events import (
    BeforeContextBuild,
    KeepContextRequest,
    ModelRequestReady,
    ModelResponseObserved,
    OnModelFailure,
    ReplaceContextRequest,
    RetryRequest,
    TurnEnded,
)
from XBotv2.agentloop.api.state import LoopState, ThreadExecution
from XBotv2.core.api.artifacts import ArtifactStorePort
from XBotv2.commands.api.contracts import CommandResult, command_usage
from XBotv2.llm.api.contracts import (
    AUXILIARY_USAGE_OBSERVED, AuxiliaryUsageObserved, LlmServicePort, ModelPort,
)
from XBotv2.llm.api.invoke import auxiliary_model
from XBotv2.session.api.contracts import HISTORY_CHANGED, HistoryChanged
from XBotv2.session.api.events import COLLECT_USAGE, CollectUsage
from XBotv2.session.api.events import StatusSlots
from XBotv2.compact.impl.compactor import build_compaction_plan
from XBotv2.compact.impl.history import compact_prefix_ends, compaction_cuts
from XBotv2.compact.api.contracts import (
    COMPACTION_OPERATION_PREFIX,
    CompactConfig,
    CompactionPlan,
)
from XBotv2.compact.api.protocol import (
    COMPACTION_STATUS_SLOT,
    CompactionMetrics,
    CompactionReason,
    is_automatic_compaction,
    CompactionCompleted,
    CompactionFailed,
    CompactionStarted,
)
from XBotv2.compact.api.events import (
    POST_COMPACT,
    PRE_COMPACT,
    AfterCompact,
    BeforeCompact,
)

log = DEFAULT_RUNTIME_LOG.bind("compact")


class CompactService:
    """Own compaction runtime state, proposal generation, and commit semantics."""

    def __init__(
        self,
        *,
        events: EventDispatch,
        model: ModelPort,
        providers: LlmServicePort,
        state: LoopState,
        config: CompactConfig,
        artifacts: ArtifactStorePort,
        compiler: ContextCompiler,
    ) -> None:
        self._events = events
        self.model = model
        self._providers = providers
        self._model_route = config.model_route
        self.state = state
        self._log = log.bind(session_id=state.session.session_id, thread_id=state.session.thread_id)
        self._artifacts = artifacts
        self._compiler = compiler
        self._automatic = config.automatic
        self._output_reservation = config.output_reservation
        self._trigger_ratio = config.trigger_ratio
        self._target_ratio = config.target_ratio
        self._user_input_tokens = config.user_input_tokens
        self._keep_recent_turns = config.keep_recent_turns
        self._summary_max_chars = config.summary_max_chars
        self._manual_requested = False
        self._compacting = False
        self._overflow_retries = 0
        self._overflow_owner: tuple[str, str] | None = None
        self._compactions = 0
        self._last_reason = ""
        self._last_compaction: CompactionMetrics | None = None
        self._awaiting_measurement: str | None = None
        self._request_prefix: ModelRequest | None = None
        self._last_observation: RequestObservation | None = None
        self._automatic_prefix: tuple[ModelRoute, str, str, int] | None = None

    async def _dispose(self) -> None:
        self._manual_requested = False
        self._compactions = 0
        self._last_reason = ""
        self._last_compaction = None
        self._awaiting_measurement = None
        self._request_prefix = None
        self._last_observation = None
        self._automatic_prefix = None
        self._overflow_retries = 0
        self._overflow_owner = None

    def request_manual_compaction(self) -> None:
        self._manual_requested = True

    def contribute_status(self, slots: StatusSlots) -> None:
        if self._compacting:
            slots.add(COMPACTION_STATUS_SLOT, "running")

    def _consume_manual_request(self) -> bool:
        if not self._manual_requested:
            return False
        self._manual_requested = False
        return True

    async def compact_command(self, raw_args: str) -> CommandResult:
        if raw_args.strip():
            return command_usage("/compact")
        try:
            proposal = await self._compact(
                None,
                reason="manual",
                selection=self.state.metadata.value.runtime_selection.model,
                context_tokens_before=None,
                estimate_source="estimated_history",
                raise_on_error=True,
            )
        except Exception as error:
            return CommandResult(f"Conversation compaction failed: {error}", status="error")
        if proposal is None:
            return CommandResult("No older turn or completed tool group can be summarized while keeping the latest work intact.")
        metrics = proposal.metrics
        usage = metrics.model_usage
        usage_text = "Summary request token usage was unavailable."
        if usage.input or usage.cache_read or usage.cache_create or usage.output:
            usage_text = (
                f"Summary request usage (tokens): {usage.input} input, {usage.cache_read} cache read, "
                f"{usage.cache_create} cache creation, {usage.output} output."
            )
        return CommandResult(
            f"Replaced {len(proposal.selection.source_ids)} messages with a summary "
            f"({metrics.summary_chars} characters). Kept {metrics.messages_after - 1} recent messages. "
            + usage_text,
            effects=("history", "thread"),
        )

    async def _on_before_context(self, event: BeforeContextBuild):
        manual = self._consume_manual_request()
        if not manual:
            return None
        request = event.request
        messages = list(self.state.messages)
        input_tokens = estimate_messages_tokens(messages)
        proposal = await self._compact(
            messages,
            reason="manual",
            selection=event.request.runtime_selection.model,
            context_tokens_before=input_tokens,
            estimate_source="estimated_history",
            request_estimate=input_tokens,
        )
        if proposal is None:
            return KeepContextRequest()
        return ReplaceContextRequest(
            replace(request, history=tuple(self.state.messages))
        )

    def _target(self, selection: ResolvedModelSelection) -> int:
        trigger = context_token_limit(
            selection.context_window, trigger_ratio=self._trigger_ratio,
            output_reservation=self._output_reservation or 0,
        )
        target = int(selection.context_window * self._target_ratio)
        return max(1, target if target < trigger else trigger // 2)

    def _cuts(
        self, messages, selection: ResolvedModelSelection, *,
        measured: int | None = None, overflow: bool = False,
    ) -> frozenset[int]:
        target = self._target(selection)
        starts = self.state.history.turn_starts()
        if not overflow and (measured is None or measured <= target) and len(starts) > self._keep_recent_turns:
            return compact_prefix_ends(messages, starts, self._keep_recent_turns)
        prefix = estimate_model_request_tokens(self._request_prefix) if self._request_prefix else 0
        reserved = min(target // 2, self._summary_max_chars + self._user_input_tokens)
        return compaction_cuts(
            messages, starts, 1 if overflow else self._keep_recent_turns,
            history_budget=max(0, target - prefix - reserved),
            measured_history=measured - prefix if measured and measured > prefix else None,
        )

    async def _restore_observation(self) -> None:
        if self._request_prefix is None and self._last_observation is None:
            session = self.state.session
            usage = CollectUsage(session.session_id, session.thread_id, live=True)
            await self._events.emit(COLLECT_USAGE, usage)
            self._last_observation = usage.value.latest_turn_observation

    async def _on_model_request_ready(self, event: ModelRequestReady) -> None:
        request = event.request
        if self._automatic:
            await self._restore_observation()
        self._request_prefix = request.model_copy(update={
            "messages": tuple(message for message in request.messages if isinstance(message, ProviderSystem)),
        })
        if not self._automatic:
            return
        selection = request.selection
        observation = self._last_observation
        if (
            observation is None
            or observation.selection.route != selection.route
            or not isinstance(observation.observed_context, ProviderMeasured)
        ):
            return
        context_tokens = observation.observed_context.tokens
        output_reservation = self._output_reservation or 0
        context_limit = context_token_limit(
            selection.context_window,
            trigger_ratio=self._trigger_ratio,
            output_reservation=output_reservation,
        )
        if context_tokens < context_limit:
            return
        exhausted = context_tokens >= selection.context_window
        history = self.state.messages
        cuts = self._cuts(history, selection, measured=context_tokens)
        if not cuts:
            self._log.info("compaction.no_safe_boundary", reason="automatic",
                           provider_context_tokens=context_tokens, context_limit=context_limit,
                           messages=len(history))
            if exhausted:
                raise OperationError(
                    "context_exhausted",
                    "Context is full and there is no safe compaction boundary. "
                    "History is intact. Switch to a larger context window or start a new thread.",
                )
            return
        split = max(cuts)
        prefix = (selection.route, history[0].id, history[split - 1].id, split)
        if not exhausted and prefix == self._automatic_prefix:
            return
        self._automatic_prefix = prefix
        proposal = await self._compact(
            list(history),
            reason="automatic",
            selection=selection,
            context_tokens_before=context_tokens,
            estimate_source="provider_measured",
            request_estimate=event.estimated_input_tokens,
            context_limit=context_limit,
            max_context_tokens=selection.context_window,
            output_reservation=output_reservation,
            cuts=cuts,
        )
        if proposal is None and exhausted:
            raise OperationError(
                "context_exhausted",
                "Context is full and automatic compaction did not free space. "
                "History is intact. Retry /compact or switch to a larger context window before continuing.",
            )
        # The engine observes the changed history revision after observers and
        # rebuilds this candidate request from the compacted surface.

    async def _on_model_request_error(self, event: OnModelFailure):
        """Recover one provider-confirmed context overflow from durable history."""
        session = self.state.session
        owner = (session.session_id, session.thread_id)
        if owner != self._overflow_owner:
            self._overflow_owner = owner
            self._overflow_retries = 0
        if (
            event.output_started
            or not isinstance(event.error, ProviderFailure)
            or event.error.error.category != "context_overflow"
            or self._overflow_retries >= 1
        ):
            return None
        messages = list(self.state.messages)
        request = event.request
        source_ids = self.state.history.ids()
        max_context = request.selection.context_window
        context_tokens = event.estimated_input_tokens
        request_estimate = context_tokens
        estimate_source = "estimated_request"
        # The request's bound model is the active route/model at this exact
        # step.  The plugin's startup injection may point at an old provider.
        try:
            proposal = await self._compact(
                messages,
                reason="context-overflow",
                selection=request.selection,
                context_tokens_before=context_tokens,
                estimate_source=estimate_source,
                request_estimate=request_estimate,
                context_limit=max_context,
                max_context_tokens=max_context,
                output_reservation=request.selection.generation.max_output_tokens,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            self._log.exception("compaction.overflow_recovery_failed")
            return None
        if proposal is not None and self.state.history.ids() != source_ids:
            self._overflow_retries += 1
            return RetryRequest(request)
        return None

    async def _on_after_model_response(self, event: ModelResponseObserved) -> None:
        self._overflow_retries = 0
        observation = event.exchange.observation
        measured = observation.observed_context
        self._last_observation = (
            observation if isinstance(measured, ProviderMeasured) and measured.tokens > 0 else None
        )
        if self._awaiting_measurement and self._last_observation:
            self._log.info(
                "compaction.next_request", compaction_id=self._awaiting_measurement,
                provider_context_tokens=measured.tokens, target=self._target(observation.selection),
                model=observation.selection.route.model, provider=observation.selection.route.provider,
            )
            self._awaiting_measurement = None

    def _on_history_changed(self, _event: HistoryChanged) -> None:
        self._last_observation = None
        self._automatic_prefix = None

    async def _on_turn_end(self, _ctx: TurnEnded) -> None:
        # Allow a new turn to retry after a temporary provider failure.
        self._automatic_prefix = None
        self._overflow_retries = 0

    async def _commit(
        self,
        proposal: CompactionPlan,
    ) -> None:
        """Commit one immutable plan at the history ownership boundary."""
        previous_count = len(self.state.messages)
        if proposal.selection.expected_revision != self.state.history.surface_revision:
            raise RuntimeError("Selected history changed while compacting")
        source_ids = tuple(str(value) for value in proposal.selection.source_ids)
        if self.state.history.ids()[: len(source_ids)] != source_ids:
            raise RuntimeError("Selected history changed while compacting")

        session = self.state.session
        pre = BeforeCompact(plan=proposal, session=session)
        pre_result = await self._events.serial(PRE_COMPACT, pre)
        if pre_result is not None:
            raise RuntimeError("Compaction was rejected before commit.")

        if (
            proposal.selection.expected_revision != self.state.history.surface_revision
            or self.state.history.ids()[: len(source_ids)] != source_ids
        ):
            raise RuntimeError("Selected history changed while compacting")
        metrics = proposal.metrics
        prefix_end = len(source_ids)
        await self.state.history.replace_range(
            0,
            prefix_end,
            [proposal.summary],
            operation=f"{COMPACTION_OPERATION_PREFIX}{proposal.id}",
            preserve_transcript=True,
            complete_transaction=TransactionRef(kind="compaction", id=proposal.id),
        )
        self._record_committed(proposal, session)
        self._compacting = False
        current_messages = tuple(self.state.messages)
        for event, payload in (
            (POST_COMPACT, AfterCompact(
                plan=proposal,
                messages=current_messages,
                session=session,
                previous_message_count=previous_count,
                current_message_count=len(current_messages),
            )),
            (HISTORY_CHANGED, HistoryChanged(
                current_messages,
                operation=f"{COMPACTION_OPERATION_PREFIX}{proposal.reason}",
                transcript_changed=False,
            )),
            (RUNTIME_EVENT, RuntimeEvent(event=CompactionCompleted(
                reason=proposal.reason,
                metrics=metrics,
                automatic=is_automatic_compaction(proposal.reason),
                # Historical user quotes belong to model history, not the display event.
                summary=proposal.summary.model_copy(update={"user_excerpts": ()}),
            ))),
        ):
            try:
                await self._events.emit(event, payload)
            except Exception:
                self._log.exception("compaction.notification_failed", compaction_id=proposal.id, event_name=str(event))

    async def _record_end(
        self,
        compaction_id: str,
        outcome: TransactionOutcome,
    ) -> None:
        transaction = TransactionRef(kind="compaction", id=compaction_id)
        await self.state.history.record(
            TransactionEnded(transaction=transaction, outcome=outcome),
            durable=True,
        )

    async def _close_stale_compactions(self) -> None:
        """Close durable transactions a crash left without an end marker.

        A committed replacement closes its transaction in the same batch.
        """
        for compaction_id in sorted(
            await self.state.history.open_transactions("compaction")
        ):
            self._log.warning("compaction.interrupted", compaction_id=compaction_id)
            await self._record_end(
                compaction_id, TransactionAborted(reason="the failed attempt recorded no end marker"),
            )

    async def _compact(
        self,
        messages: list[ConversationMessage] | None,
        *,
        reason: CompactionReason,
        selection: ResolvedModelSelection,
        context_tokens_before: int | None,
        estimate_source: str,
        request_estimate: int | None = None,
        context_limit: int | None = None,
        max_context_tokens: int | None = None,
        output_reservation: int | None = None,
        raise_on_error: bool = False,
        cuts: frozenset[int] | None = None,
    ) -> CompactionPlan | None:
        if self._compacting:
            raise RuntimeError("Compaction is already in progress.")
        self._compacting = True
        history_revision = self.state.history.surface_revision
        compaction_id = uuid4().hex
        self._log.info("compaction.attempt", compaction_id=compaction_id, reason=reason)
        try:
            await self._close_stale_compactions()
            if messages is None:
                await self.state.history.synchronize()
                messages = list(self.state.messages)
                history_revision = self.state.history.surface_revision
            if self._request_prefix is None and reason == "manual":
                await self._restore_observation()
                self._request_prefix = await self.state.history.last_request_prefix()
            if cuts is None:
                observation = self._last_observation
                measured = None
                if (observation is not None and observation.selection.route == selection.route
                        and isinstance(observation.observed_context, ProviderMeasured)):
                    measured = observation.observed_context.tokens
                    if reason == "manual":
                        context_tokens_before = measured
                        estimate_source = "provider_measured"
                cuts = self._cuts(messages, selection, measured=measured, overflow=reason == "context-overflow")
            if not cuts:
                self._log.info("compaction.no_safe_boundary", compaction_id=compaction_id,
                               reason=reason, messages=len(messages))
                return None
            if context_tokens_before is None:
                context_tokens_before = estimate_messages_tokens(messages)
            source_ids = tuple(message.id for message in messages)
            async with AsyncExitStack() as resources, auxiliary_model(
                self._providers, self.model, selection, self._model_route,
            ) as (model, summary_selection):
                candidate = self._request_prefix
                if candidate is not None and candidate.selection.route != summary_selection.route:
                    candidate = None
                proposal = await build_compaction_plan(
                    fixed_tokens=estimate_model_request_tokens(self._request_prefix) if self._request_prefix else 0,
                    compaction_id=compaction_id,
                    model=model,
                    selection=summary_selection,
                    record_usage=self._record_auxiliary_usage,
                    publish_runtime_event=self._publish_runtime_event,
                    session=self.state.session,
                    resources=resources,
                    messages=messages,
                    history_revision=history_revision,
                    source_ids=source_ids,
                    reason=reason,
                    summary_max_chars=self._summary_max_chars,
                    user_input_tokens=min(self._user_input_tokens, self._target(selection) // 4),
                    context_tokens_before=context_tokens_before,
                    estimate_source=estimate_source,
                    request_estimate=request_estimate,
                    context_limit=context_limit,
                    max_context_tokens=max_context_tokens,
                    output_reservation=output_reservation,
                    artifacts=self._artifacts,
                    compiler=self._compiler,
                    request_prefix=candidate,
                    cuts=cuts,
                    record_trajectory=lambda event: self.state.history.record(event, durable=True),
                )
            if proposal is not None:
                await self._commit(proposal)
            else:
                self._log.debug("compaction.skipped", compaction_id=compaction_id, reason=reason)
        except asyncio.CancelledError:
            if self._compacting:
                await self._report_failure(compaction_id, reason, "Compaction cancelled.", cancelled=True)
            raise
        except Exception as exc:
            await self._report_failure(compaction_id, reason, _exception_text(exc))
            if raise_on_error:
                raise
            temporary = isinstance(exc, ProviderFailure) and (
                exc.error.retryable or exc.error.category in {"transport", "rate_limit"}
            )
            if reason == "automatic" and temporary:
                # The next main request may still need exactly this range.
                self._automatic_prefix = None
            if reason == "automatic" and not temporary:
                exhausted = context_tokens_before is not None and context_tokens_before >= selection.context_window
                raise OperationError(
                    "context_exhausted" if exhausted else "compaction_failed",
                    f"Automatic compaction stopped: {_exception_text(exc)} "
                    "History is intact. Check the summary model and run /compact before continuing.",
                ) from exc
            return None
        finally:
            self._compacting = False
        return proposal

    async def _report_failure(
        self, compaction_id: str, reason: CompactionReason, message: str, *, cancelled: bool = False,
    ) -> None:
        self._log.warning("compaction.failed", compaction_id=compaction_id, reason=reason, detail=message)
        try:
            if compaction_id in await self.state.history.open_transactions("compaction"):
                outcome = TransactionAborted(reason="cancelled") if cancelled else TransactionFailed(error=message)
                await self._record_end(compaction_id, outcome)
        except Exception:
            self._log.exception("compaction.failure_record_failed", compaction_id=compaction_id)
        await self._publish_runtime_event(CompactionFailed(
            reason=reason, message=message, automatic=is_automatic_compaction(reason),
        ))

    async def _record_auxiliary_usage(
        self,
        observation: RequestObservation,
        usage: UsageDelta,
    ) -> None:
        await self._events.emit(AUXILIARY_USAGE_OBSERVED, AuxiliaryUsageObserved(observation, usage))

    async def _publish_runtime_event(self, event: CompactionStarted | CompactionFailed) -> None:
        self._compacting = isinstance(event, CompactionStarted)
        await self._events.emit(
            RUNTIME_EVENT,
            RuntimeEvent(event=event),
        )

    def _record_committed(
        self,
        proposal: CompactionPlan,
        session: ThreadExecution,
    ) -> None:
        reason, metrics = proposal.reason, proposal.metrics
        self._compactions += 1
        self._last_reason = reason
        self._last_compaction = metrics
        self._awaiting_measurement = proposal.id
        usage = metrics.model_usage
        self._log.info(
            "compaction.completed", compaction_id=proposal.id, reason=reason, turn=int(session.turn_count or 0),
            messages_before=metrics.messages_before, messages_after=metrics.messages_after,
            context_tokens_after_estimate=metrics.context_tokens_after_estimate,
            summary_chars=metrics.summary_chars, user_excerpts=len(proposal.summary.user_excerpts),
            input_tokens=usage.input, output_tokens=usage.output,
            cache_read_input_tokens=usage.cache_read,
            cache_creation_input_tokens=usage.cache_create,
            prompt_cache_write_tokens=usage.prompt_cache_write,
        )

    def diagnostics(self) -> dict[str, JsonValue]:
        return {
            "status": "ready",
            "automatic": self._automatic,
            "output_reservation": self._output_reservation,
            "trigger_ratio": self._trigger_ratio,
            "target_ratio": self._target_ratio,
            "user_input_tokens": self._user_input_tokens,
            "keep_recent_turns": self._keep_recent_turns,
            "compactions": self._compactions,
            "last_reason": self._last_reason,
            "last_compaction": (
                self._last_compaction.model_dump(mode="json")
                if self._last_compaction is not None
                else {}
            ),
        }


def _exception_text(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


__all__ = ["CompactService"]
