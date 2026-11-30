"""Reconstruct model requests from ordered rollout facts and immutable objects."""

from collections.abc import Iterable, Iterator

from XBotv2.agentloop.api.context import BuiltContext, HistoryComponent
from XBotv2.agentloop.api.contracts import Consumed, Discarded, Edited, InboxItem, Inserted, Removed, Retargeted
from XBotv2.agentloop.api.rollout import (
    ForkProjected, HistoryContext, HistoryEdited, HistorySpan, InboxUpdated, InputPromoted,
    MessagesCommitted, ModelRequested, RequestHeaderChanged, RequestStarted, RolloutEvent, SystemPromptChanged,
)
from XBotv2.agentloop.impl.context_builder import ContextBuilder
from XBotv2.agentloop.impl.inbox import edited_input, message_from_input
from XBotv2.core.api.artifacts import ArtifactStorePort
from XBotv2.core.api.messages import ConversationMessage
from XBotv2.core.api.provider import ModelRequest, ProviderMessage, ProviderSystem


def replay_requests(
    events: Iterable[RolloutEvent], *, artifacts: ArtifactStorePort | None = None,
) -> Iterator[tuple[RequestStarted | ModelRequested, ModelRequest]]:
    """Yield each historical logical request without a running session or SQLite."""
    pending: dict[str, InboxItem] = {}
    history: list[ConversationMessage] = []
    system: ProviderSystem | None = None
    header: RequestHeaderChanged | None = None
    revision = 0
    for event in events:
        match event:
            case InboxUpdated(change=Inserted(item=item)):
                pending[item.id] = item
            case InboxUpdated(change=Edited(id=identity) as change):
                pending[identity] = edited_input(pending[identity], change)
            case InboxUpdated(change=Retargeted(id=identity, target=target)):
                pending[identity] = pending[identity].model_copy(update={"target": target})
            case InboxUpdated(change=Removed(id=identity)):
                pending.pop(identity, None)
            case InboxUpdated(change=Consumed(ids=ids) | Discarded(ids=ids)):
                for identity in ids:
                    pending.pop(identity, None)
            case ForkProjected():
                pending.clear()
            case InputPromoted(input_id=identity):
                history.append(message_from_input(pending.pop(identity)))
                revision += 1
            case MessagesCommitted(messages=messages):
                history.extend(messages)
                revision += len(messages)
                for message in messages:
                    pending.pop(message.id, None)
            case HistoryEdited(source_ids=ids, messages=messages):
                start = next((i for i, message in enumerate(history) if message.id == ids[0]), len(history))
                end = start + len(ids)
                if tuple(message.id for message in history[start:end]) != ids:
                    raise ValueError("Rollout history replacement has an invalid source range")
                history[start:end] = messages
                revision += 1
            case RequestHeaderChanged():
                header = event
            case SystemPromptChanged(message=system):
                pass
            case RequestStarted() | ModelRequested():
                request_header = event if isinstance(event, ModelRequested) else header
                if request_header is None:
                    raise ValueError("Rollout model request has no header")
                body: list[ProviderMessage] = [] if system is None or isinstance(event, ModelRequested) else [system]
                for component in event.context:
                    if isinstance(component, HistorySpan):
                        if event.history_revision != revision or not component.start < component.stop <= len(history):
                            raise ValueError("Rollout request refers to an invalid history span")
                        start, end = component.start, component.stop
                    elif isinstance(component, HistoryContext):
                        if component.revision != revision or component.count != len(history):
                            raise ValueError("Rollout request history does not match its revision")
                        start, end = 0, component.count
                    else:
                        body.append(component.message)
                        continue
                    body.extend(ContextBuilder.messages_from_components(
                        BuiltContext([HistoryComponent(message) for message in history[start:end]]), artifacts=artifacts,
                    ))
                yield event, ModelRequest(
                    messages=tuple(body), tools=request_header.tools, selection=request_header.selection,
                )
