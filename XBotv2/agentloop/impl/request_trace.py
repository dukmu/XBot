"""Record the context that actually reaches a model request."""

from collections import Counter
from collections.abc import Sequence

from XBotv2.agentloop.api.context import CompiledContext, RequestContext
from XBotv2.agentloop.api.rollout import HistoryContext, LiteralContext
from XBotv2.core.api.messages import CompactionSummaryMessage, ConversationMessage, RuntimeNoticeMessage
from XBotv2.core.api.provider import ModelRequest


def describe_request(
    request: ModelRequest, provenance: CompiledContext | None,
    history: Sequence[ConversationMessage], costs: Sequence[int], total: int, *,
    turn: int, step: int,
) -> RequestContext:
    roles: Counter[str] = Counter()
    buckets: Counter[str] = Counter()
    first = int(bool(request.messages) and request.messages[0].role == "system")
    history_count = provenance.canonical_history_count if provenance else 0
    for index, (message, cost) in enumerate(zip(request.messages, costs, strict=True)):
        roles[message.role] += 1
        if message.role == "system":
            bucket = "instructions"
        elif message.role == "tool":
            bucket = "tool_results"
        elif history_count and first <= index < first + history_count:
            original = history[index - first]
            if isinstance(original, CompactionSummaryMessage):
                bucket = "compaction"
            elif isinstance(original, RuntimeNoticeMessage):
                bucket = "injections"
            else:
                bucket = "conversation"
        elif provenance and index >= first + history_count and message.role == "user":
            bucket = "injections" if history_count else "conversation"
        else:
            bucket = "conversation"
        buckets[bucket] += cost
    buckets["tool_schemas"] = total - sum(costs)
    selection = request.selection
    return RequestContext(
        provider=selection.route.provider, model=selection.route.model, turn=turn, step=step,
        roles=dict(roles), tools=tuple(tool.name for tool in request.tools), estimated_tokens=total,
        context_window=selection.context_window, output_reservation=selection.generation.max_output_tokens,
        prompt_sources=provenance.prompt_sources if provenance else None,
        compaction_summaries=provenance.compaction_summaries if provenance else None,
        token_breakdown=dict(buckets),
    )


def request_context(
    request: ModelRequest, provenance: CompiledContext | None, revision: int | None
) -> tuple[HistoryContext | LiteralContext, ...]:
    messages = request.messages
    count = provenance.canonical_history_count if provenance is not None else 0
    if revision is None or not count:
        return tuple(LiteralContext(message=item) for item in messages)

    first = int(messages[0].role == "system")
    return (
        *(LiteralContext(message=item) for item in messages[:first]),
        HistoryContext(revision=revision, count=count),
        *(LiteralContext(message=item) for item in messages[first + count :]),
    )
