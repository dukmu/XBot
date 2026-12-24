"""Read one thread's rollout and explain structural changes without printing prompts."""

import argparse
import json
from collections.abc import Iterable, Iterator
from pathlib import Path

from XBotv2.agentloop.api.rollout import (
    HistoryEdited, HistorySpan, LiteralContext, MessagesCommitted, ModelRequestFailed,
    RequestHeaderChanged, RequestStarted, RolloutBatch, RolloutEvent, SystemPromptChanged,
)
from XBotv2.core.api.messages import AssistantMessage


def _extends(previous, current):
    """Compare runs of history or literal references without expanding each message."""
    for index, (kind, start, stop) in enumerate(previous):
        if index >= len(current):
            return False
        source, left, right = current[index]
        if kind != source or start != left or stop > right:
            return False
        if stop != right and index + 1 < len(previous):
            return False
    return True


def diagnose(events: Iterable[RolloutEvent]) -> Iterator[dict]:
    header = None
    previous = None
    literal = 0
    changes = set()
    pending = None
    for event in events:
        if isinstance(event, RequestHeaderChanged):
            if header is not None:
                if header.selection.route != event.selection.route:
                    changes.add("model_route")
                elif header.selection != event.selection:
                    changes.add("model_settings")
                if header.tools != event.tools:
                    changes.add("tool_schemas")
                if header.deferred_tools != event.deferred_tools:
                    changes.add("deferred_catalog")
            header = event
        elif isinstance(event, SystemPromptChanged):
            changes.add("system")
        elif isinstance(event, HistoryEdited):
            changes.add("compaction" if event.operation.partition(":")[0] == "compact" else "history_edit")
        elif isinstance(event, RequestStarted):
            if pending:
                yield pending
            spans = []
            for part in event.context:
                if isinstance(part, LiteralContext):
                    source, start, stop = "literal", literal, literal + 1
                    literal += 1
                else:
                    source = "history" if isinstance(part, HistorySpan) else "literal"
                    start, stop = part.start, part.stop
                if spans and spans[-1][0] == source and spans[-1][2] == start:
                    start = spans.pop()[1]
                spans.append((source, start, stop))
            if previous is None:
                changes = {"initial"}
            elif not _extends(previous, spans):
                changes.add("body_reordered_or_replaced")
            previous = spans
            pending = dict(turn=event.turn, step=event.step, changes=sorted(changes), status="incomplete")
            identity = event.response_id
            changes.clear()
        elif pending and isinstance(event, ModelRequestFailed) and event.response_id == identity:
            yield {**pending, "status": "failed"}
            pending = None
        elif pending and isinstance(event, MessagesCommitted):
            for message in event.messages:
                if isinstance(message, AssistantMessage) and message.id == identity:
                    counters = message.exchange.usage.counters
                    yield {**pending, "status": "completed", "input": counters.input,
                           "cache_read": counters.cache_read, "cache_create": counters.cache_create,
                           "output": counters.output}
                    pending = None
                    break
    if pending:
        yield pending


def read_events(path: Path):
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            try:
                batch = RolloutBatch.model_validate_json(line)
            except ValueError:
                raise SystemExit(f"Invalid rollout batch at line {number}") from None
            if batch.sequence != number:
                raise SystemExit(f"Unexpected sequence at line {number}")
            yield from batch.events


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rollout", type=Path)
    for report in diagnose(read_events(parser.parse_args().rollout)):
        print(json.dumps(report))
