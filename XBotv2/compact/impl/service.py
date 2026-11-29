"""Compact plugin runtime service and history-commit ownership."""

from __future__ import annotations
from XBotv2.agentloop.api.context import ContextCompiler
from xcore.api.events import EventDispatch
import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import replace
from pydantic import JsonValue
from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.agentloop.api.events import RuntimeEvent
from XBotv2.core.api.providers import ProviderFailure
from XBotv2.core.api.tokens import (
    context_token_limit,
    estimate_messages_tokens,
)
from XBotv2.core.api.messages import ConversationMessage
from XBotv2.core.api.domain import (
    ResolvedModelSelection,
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
    AUXILIARY_USAGE_OBSERVED, AuxiliaryUsageObserved, LlmSelectionError, LlmServicePort, ModelPort,
)
from XBotv2.llm.api.invoke import auxiliary_model
from XBotv2.session.api.contracts import HISTORY_CHANGED, HistoryChanged
from XBotv2.session.api.events import StatusSlots
from XBotv2.compact.impl.compactor import build_compaction_plan
from XBotv2.compact.api.contracts import CompactConfig, CompactionPlan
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

logger = logging.getLogger("xbotv2.compact")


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
        self._artifacts = artifacts
        self._compiler = compiler
        self._automatic = config.automatic
        self._output_reservation = config.output_reservation
        self._trigger_ratio = config.trigger_ratio
        self._keep_recent_turns = config.keep_recent_turns
        self._summary_max_chars = config.summary_max_chars
        self._manual_requested = False
        self._compacting = False
        self._overflow_retries = 0
        self._overflow_owner: tuple[str, str] | None = None
        self._compactions = 0
        self._last_reason = ""
        self._last_compaction: CompactionMetrics | None = None

    async def _dispose(self) -> None:
        self._manual_requested = False
        self._compactions = 0
        self._last_reason = ""
        self._last_compaction = None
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
            await self.state.history.synchronize()
            messages = list(self.state.messages)
            proposal = await self._compact(
                messages,
                reason="manual",
                selection=self.state.metadata.value.runtime_selection.model,
                context_tokens_before=estimate_messages_tokens(messages),
                estimate_source="estimated_history",
            )
        except Exception as error:
            return CommandResult(f"Conversation compaction failed: {error}", status="error")
        if proposal is None:
            return CommandResult("Conversation history is too short to compact.")
        metrics = proposal.metrics
        return CommandResult(
            "Conversation history compacted "
            f"from about {metrics.context_tokens_before} to "
            f"{metrics.context_tokens_after_estimate} context tokens; "
            f"summary model used {metrics.model_usage.input} input and "
            f"{metrics.model_usage.output} output tokens.",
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

    async def _on_model_request_ready(self, event: ModelRequestReady):
        if not self._automatic:
            return None
        request = event.request
        selection = request.selection
        context_tokens = event.estimated_input_tokens
        output_reservation = (
            self._output_reservation
            if self._output_reservation is not None
            else max(0, int(selection.generation.max_output_tokens))
        )
        context_limit = context_token_limit(
            selection.context_window,
            trigger_ratio=self._trigger_ratio,
            output_reservation=output_reservation,
        )
        if context_tokens < context_limit:
            return None
        await self._compact(
            list(self.state.messages),
            reason="automatic",
            selection=selection,
            context_tokens_before=context_tokens,
            estimate_source="estimated_request",
            request_estimate=context_tokens,
            context_limit=context_limit,
            max_context_tokens=selection.context_window,
            output_reservation=output_reservation,
        )
        # The engine observes the changed history revision after observers and
        # rebuilds this candidate request from the compacted surface.
        return None

    async def _on_model_request_error(self, event: OnModelFailure):
        """Recover one provider-confirmed context overflow from durable history."""
        session = self.state.session
        owner = (session.session_id, session.thread_id)
        if owner != self._overflow_owner:
            self._overflow_owner = owner
            self._overflow_retries = 0
        if (
            not self._automatic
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
            logger.exception(
                "context-overflow compaction failed; preserving provider error"
            )
            return None
        if proposal is not None and self.state.history.ids() != source_ids:
            self._overflow_retries += 1
            return RetryRequest(request)
        return None

    async def _on_after_model_response(self, _ctx: ModelResponseObserved) -> None:
        self._overflow_retries = 0

    async def _on_turn_end(self, _ctx: TurnEnded) -> None:
        # A completed turn is the idle boundary for overflow recovery budget.
        self._overflow_retries = 0

    async def _commit(
        self,
        proposal: CompactionPlan,
    ) -> None:
        """Commit one immutable plan at the history ownership boundary."""
        previous_count = len(self.state.messages)
        if proposal.selection.expected_revision != self.state.history.surface_revision:
            message = "Selected history changed while compacting"
            await self._record_end(proposal, TransactionFailed(error=message))
            raise RuntimeError(message)
        source_ids = tuple(str(value) for value in proposal.selection.source_ids)
        if self.state.history.ids()[: len(source_ids)] != source_ids:
            message = "Selected history changed while compacting"
            await self._record_end(proposal, TransactionFailed(error=message))
            raise RuntimeError(message)

        session = self.state.session
        pre = BeforeCompact(plan=proposal, session=session)
        try:
            pre_result = await self._events.serial(PRE_COMPACT, pre)
        except asyncio.CancelledError:
            message = "Compaction cancelled."
            await self._record_end(proposal, TransactionAborted(reason="cancelled"))
            await self._publish_runtime_event(
                CompactionFailed(
                    reason=proposal.reason,
                    message=message,
                    automatic=is_automatic_compaction(proposal.reason),
                )
            )
            raise
        except BaseException as exc:
            await self._record_end(
                proposal,
                TransactionFailed(error=_exception_text(exc)),
            )
            raise

        if pre_result is not None:
            message = "Compaction was rejected before commit."
            await self._record_end(proposal, TransactionFailed(error=message))
            await self._publish_runtime_event(
                CompactionFailed(
                    reason=proposal.reason,
                    message=message,
                    automatic=is_automatic_compaction(proposal.reason),
                )
            )
            raise RuntimeError(message)

        if (
            proposal.selection.expected_revision != self.state.history.surface_revision
            or self.state.history.ids()[: len(source_ids)] != source_ids
        ):
            message = "Selected history changed while compacting"
            await self._record_end(proposal, TransactionFailed(error=message))
            raise RuntimeError(message)
        metrics = proposal.metrics
        prefix_end = len(source_ids)
        await self.state.history.replace_range(
            0,
            prefix_end,
            [proposal.summary],
            operation=f"compact:{proposal.id}",
            preserve_transcript=True,
            complete_transaction=TransactionRef(kind="compaction", id=proposal.id),
        )
        self._record_committed(proposal.reason, metrics, session)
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
                current_messages, operation=f"compact:{proposal.reason}",
            )),
            (RUNTIME_EVENT, RuntimeEvent(event=CompactionCompleted(
                reason=proposal.reason,
                metrics=metrics,
                automatic=is_automatic_compaction(proposal.reason),
                summary=proposal.summary,
            ))),
        ):
            try:
                await self._events.emit(event, payload)
            except Exception:
                logger.exception("compaction notification failed event=%s", event)

    async def _record_end(
        self,
        proposal: CompactionPlan,
        outcome: TransactionOutcome,
    ) -> None:
        transaction = TransactionRef(kind="compaction", id=proposal.id)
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
            logger.warning(
                "compaction transaction %s has no end marker; closing it as aborted",
                compaction_id,
            )
            await self.state.history.record(
                TransactionEnded(
                    transaction=TransactionRef(kind="compaction", id=compaction_id),
                    outcome=TransactionAborted(
                        reason="the failed attempt recorded no end marker"
                    ),
                ),
                durable=True,
            )

    async def _compact(
        self,
        messages: list[ConversationMessage],
        *,
        reason: CompactionReason,
        selection: ResolvedModelSelection,
        context_tokens_before: int,
        estimate_source: str,
        request_estimate: int | None = None,
        context_limit: int | None = None,
        max_context_tokens: int | None = None,
        output_reservation: int | None = None,
    ) -> CompactionPlan | None:
        await self._close_stale_compactions()
        source_ids = self.state.history.ids()
        try:
            async with AsyncExitStack() as resources, auxiliary_model(
                self._providers, self.model, selection, self._model_route,
            ) as (model, summary_selection):
                proposal = await build_compaction_plan(
                    model=model,
                    selection=summary_selection,
                    record_usage=self._record_auxiliary_usage,
                    publish_runtime_event=self._publish_runtime_event,
                    session=self.state.session,
                    resources=resources,
                    messages=messages,
                    history_revision=self.state.history.surface_revision,
                    source_ids=source_ids,
                    reason=reason,
                    keep_recent_turns=self._keep_recent_turns,
                    summary_max_chars=self._summary_max_chars,
                    context_tokens_before=context_tokens_before,
                    estimate_source=estimate_source,
                    request_estimate=request_estimate,
                    context_limit=context_limit,
                    max_context_tokens=max_context_tokens,
                    output_reservation=output_reservation,
                    artifacts=self._artifacts,
                    compiler=self._compiler,
                    record_trajectory=lambda event: self.state.history.record(event, durable=True),
                )
            if proposal is not None:
                await self._commit(proposal)
        except LlmSelectionError as exc:
            if reason == "manual":
                raise
            logger.warning("Compaction model unavailable: %s", exc)
            await self._publish_runtime_event(CompactionFailed(
                reason=reason, message=str(exc), automatic=is_automatic_compaction(reason),
            ))
            return None
        finally:
            self._compacting = False
        return proposal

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
        reason: CompactionReason,
        metrics: CompactionMetrics,
        session: ThreadExecution,
    ) -> None:
        self._compactions += 1
        self._last_reason = reason
        self._last_compaction = metrics
        usage = metrics.model_usage
        logger.info(
            "compaction completed reason=%s turn=%d messages_before=%d "
            "messages_after=%d history_chars_before=%d history_chars_after=%d "
            "context_tokens_before=%d context_tokens_after_estimate=%d "
            "summary_chars=%d input_tokens=%d output_tokens=%d total_tokens=%d",
            reason,
            int(session.turn_count or 0),
            metrics.messages_before,
            metrics.messages_after,
            metrics.history_chars_before,
            metrics.history_chars_after,
            metrics.context_tokens_before,
            metrics.context_tokens_after_estimate,
            metrics.summary_chars,
            usage.input,
            usage.output,
            usage.input + usage.output,
        )

    def diagnostics(self) -> dict[str, JsonValue]:
        return {
            "status": "ready",
            "automatic": self._automatic,
            "output_reservation": self._output_reservation,
            "trigger_ratio": self._trigger_ratio,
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
