"""Record the context that actually reaches a model request."""

from XBotv2.agentloop.api.context import CompiledContext
from XBotv2.agentloop.api.rollout import HistoryContext, LiteralContext
from XBotv2.core.api.provider import ModelRequest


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
