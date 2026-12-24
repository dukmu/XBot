"""Pure compaction proposal construction and auxiliary model call."""

from __future__ import annotations
from contextlib import AsyncExitStack
from XBotv2.agentloop.api.context import BuiltContext, HistoryComponent
from XBotv2.agentloop.api.context import ContextCompiler
from collections.abc import Awaitable, Callable
from XBotv2.core.api.tokens import (
    estimate_messages_tokens,
    estimate_model_request_tokens,
)
from XBotv2.core.api.artifacts import ArtifactStorePort
from XBotv2.core.api.messages import ConversationMessage
from XBotv2.core.api.domain import (
    AuxiliaryRequest,
    RequestObservation,
    ResolvedModelSelection,
    TransactionAborted,
    TransactionEnded,
    TransactionRef,
    TransactionStarted,
    UsageDelta,
    HistoryRevision,
    MessageId,
)
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import ModelRequest
from XBotv2.core.api.providers import ProviderFailure
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG
from XBotv2.core.api.tools import ToolCall
from XBotv2.llm.api.contracts import ModelPort, ProviderUse
from XBotv2.agentloop.api.state import ThreadExecution
from XBotv2.compact.impl.history import history_chars, recent_user_inputs
from XBotv2.compact.api.contracts import CompactionPlan, CompactionSelection
from XBotv2.compact.api.protocol import (
    CompactionFailed,
    CompactionMetrics,
    CompactionReason,
    CompactionStarted,
    is_automatic_compaction,
)
from XBotv2.compact.impl.summary import (
    compacted_message,
    normalize_summary,
    summary_request,
    unload_tool_outputs,
)
from XBotv2.llm.api.invoke import invoke_llm

log = DEFAULT_RUNTIME_LOG.bind("compact")

RuntimePublisher = Callable[[object], Awaitable[None]]
UsageRecorder = Callable[[RequestObservation, UsageDelta], Awaitable[None]]
TrajectoryRecorder = Callable[[TransactionStarted | TransactionEnded], Awaitable[None]]


async def build_compaction_plan(
    *,
    compiler: ContextCompiler,
    request_prefix: ModelRequest | None,
    cuts: frozenset[int],
    compaction_id: str,
    model: ModelPort | ProviderUse,
    selection: ResolvedModelSelection,
    record_usage: UsageRecorder,
    publish_runtime_event: RuntimePublisher,
    session: ThreadExecution,
    resources: AsyncExitStack,
    messages: list[ConversationMessage],
    history_revision: HistoryRevision,
    source_ids: tuple[MessageId, ...],
    reason: CompactionReason,
    summary_max_chars: int,
    user_input_tokens: int,
    fixed_tokens: int,
    context_tokens_before: int,
    estimate_source: str,
    request_estimate: int | None = None,
    context_limit: int | None = None,
    max_context_tokens: int | None = None,
    output_reservation: int | None = None,
    record_trajectory: TrajectoryRecorder | None = None,
    artifacts: ArtifactStorePort | None = None,
) -> CompactionPlan | None:
    if len(source_ids) != len(messages):
        raise ValueError("Compaction source identities must match the input history")
    split = max(cuts)
    prefix_size = len(request_prefix.messages) if request_prefix is not None else 0
    input_budget = selection.context_window - selection.generation.max_output_tokens
    # Only the live measurement describes this working set. Earlier replies
    # can predate a history edit or a different system prompt.
    if (estimate_source == "provider_measured" and request_prefix is not None
            and context_tokens_before <= input_budget):
        input_budget = None
    candidate = summary_request(
        messages[:split], summary_max_chars, compiler=compiler, prefix=request_prefix,
        max_input_tokens=input_budget, cuts=cuts,
    )
    if len(candidate) == prefix_size + 1:
        candidate = summary_request(
            messages[:split], summary_max_chars, compiler=compiler, prefix=request_prefix,
            max_input_tokens=input_budget, omit_results=True, cuts=cuts,
        )
    if len(candidate) == prefix_size + 1:
        # The local budget can size the preferred batch. The provider decides
        # whether the smallest complete turn fits with the unchanged prefix.
        candidate = summary_request(
            messages[:min(cuts)], summary_max_chars, compiler=compiler, prefix=request_prefix,
        )
    split = len(candidate) - 1 - prefix_size
    if split == 0:
        raise RuntimeError("The summary model cannot fit a complete history segment in its context window")

    transaction = TransactionRef(kind="compaction", id=compaction_id)

    prefix_messages = messages[:split]
    await compiler.pin_components(
        BuiltContext([HistoryComponent(message) for message in prefix_messages]),
        resources, artifacts=artifacts,
    )
    removed_estimate = estimate_messages_tokens(prefix_messages)

    # Threshold compaction may be pointless; manual and context-overflow
    # compaction must still run even when the estimate says the summary will
    # not shrink the request.
    threshold_triggered = reason == "automatic"
    if threshold_triggered:
        minimum_summary_estimate = estimate_messages_tokens(
            [compacted_message("x", reason=reason)]
        )
        if removed_estimate <= minimum_summary_estimate:
            return None

    turn = int(session.turn_count or 0)
    chars_before = history_chars(messages)
    log.info(
        "compaction.started", compaction_id=compaction_id, reason=reason, turn=turn,
        session_id=session.session_id, thread_id=session.thread_id,
        messages=len(messages), history_chars=chars_before,
        provider_context_tokens=context_tokens_before if estimate_source == "provider_measured" else None,
        context_limit=context_limit,
        provider=selection.route.provider, model=selection.route.model,
    )
    await publish_runtime_event(
        CompactionStarted(
            reason=reason,
            messages_before=len(messages),
            history_chars_before=chars_before,
            context_tokens_before=context_tokens_before,
            context_limit=context_limit,
        )
    )
    if record_trajectory is not None:
        await record_trajectory(TransactionStarted(transaction=transaction))

    model_request = ModelRequest(
        messages=tuple(candidate),
        tools=request_prefix.tools if request_prefix is not None else (),
        deferred_tools=request_prefix.deferred_tools if request_prefix is not None else (),
        selection=selection,
    )
    for attempt in range(3):
        try:
            response = await invoke_llm(model, model_request)
            break
        except ProviderFailure as error:
            if error.error.category != "context_overflow" or attempt == 2:
                raise
            model_request, omitted = unload_tool_outputs(
                model_request, prefix_size, all_results=attempt == 1,
            )
            if not omitted:
                raise
            log.info("compaction.retry_without_tool_output", compaction_id=compaction_id,
                     attempt=attempt + 1, omitted_tool_results=omitted)
    await record_usage(
        RequestObservation(
            selection=selection,
            purpose=AuxiliaryRequest(owner="compact", operation_id=compaction_id),
            estimated_input_tokens=estimate_model_request_tokens(model_request),
            observed_context=response.observed_context,
        ),
        response.usage,
    )
    if any(isinstance(part, ToolCall) for part in response.parts):
        raise RuntimeError("Compaction model must not call tools")
    if response.stop.kind != "completed":
        raise RuntimeError(f"Compaction model did not complete its summary ({response.stop.kind})")
    summary = normalize_summary(
        "".join(part.text for part in response.parts if isinstance(part, TextPart)),
    )

    # Never let historical quotes crowd out the summary or make a previously
    # shrinking replacement larger than its input.
    compacted = compacted_message(summary, reason=reason)
    available = min(user_input_tokens, removed_estimate - estimate_messages_tokens([compacted]) - 1)
    if available > 0:
        quotes = recent_user_inputs(prefix_messages, available)
        compacted = compacted.model_copy(update={"user_excerpts": quotes})
    compacted_messages = [compacted, *messages[split:]]
    summary_estimate = estimate_messages_tokens([compacted])
    retained = estimate_messages_tokens(messages[split:])
    if estimate_source == "provider_measured" and context_tokens_before > fixed_tokens:
        retained = round(retained * (context_tokens_before - fixed_tokens) / (removed_estimate + retained))
    context_tokens_after = fixed_tokens + retained + summary_estimate
    if threshold_triggered and summary_estimate >= removed_estimate:
        message = (
            "Automatic compaction would not reduce the estimated context; "
            "the generated summary is not smaller than the removable prefix."
        )
        log.warning("compaction.unchanged", compaction_id=compaction_id, reason=message)
        await publish_runtime_event(
            CompactionFailed(
                reason=reason,
                message=message,
                automatic=is_automatic_compaction(reason),
            )
        )
        if record_trajectory is not None:
            await record_trajectory(
                TransactionEnded(
                    transaction=transaction,
                    outcome=TransactionAborted(reason=message),
                )
            )
        return None

    metrics = CompactionMetrics(
        context_tokens_before=context_tokens_before,
        context_tokens_after_estimate=context_tokens_after,
        context_tokens_released_estimate=max(
            0,
            context_tokens_before - context_tokens_after,
        ),
        context_limit=context_limit,
        max_context_tokens=max_context_tokens,
        output_reservation=output_reservation,
        request_estimate=request_estimate,
        estimate_source=estimate_source,
        history_chars_before=chars_before,
        history_chars_after=history_chars(compacted_messages),
        summary_chars=len(summary),
        messages_before=len(messages),
        messages_after=len(compacted_messages),
        messages_removed=len(messages) - len(compacted_messages),
        model_usage=response.usage.counters,
    )
    return CompactionPlan(
        id=compaction_id,
        reason=reason,
        selection=CompactionSelection(
            expected_revision=history_revision,
            source_ids=source_ids[:split],
        ),
        summary=compacted,
        metrics=metrics,
    )


__all__ = ["build_compaction_plan"]
