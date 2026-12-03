"""Durable input queue owned by an agent loop."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import AsyncExitStack, suppress
from collections.abc import Callable, Iterable, Iterator, Sequence
from itertools import chain
from XBotv2.agentloop.api.contracts import (
    Claimed,
    Consumed,
    Discarded,
    Edited,
    HumanInput,
    InboxChange,
    InboxItem,
    InboxMutation,
    InboxSink,
    Inserted,
    Removed,
    Retargeted,
    RuntimeInput,
)
from xcore.api.events import EventDispatch
from XBotv2.agentloop.api.events import Events, ObserveInbox, PrepareInput
from XBotv2.core.api.domain import InboxTarget
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.messages import ConversationMessage, HumanInputMessage, RuntimeNoticeMessage
from XBotv2.core.api.parts import MediaPart, TextPart


def message_from_input(item: InboxItem) -> HumanInputMessage | RuntimeNoticeMessage:
    payload = item.input
    parts = (TextPart(text=payload.content), *(MediaPart(artifact=ref) for ref in payload.media))
    if isinstance(payload, RuntimeInput):
        return RuntimeNoticeMessage(id=item.id, source=payload.source, event=payload.event,
                                    parts=parts, artifacts=payload.artifacts)
    return HumanInputMessage(id=item.id, parts=parts, artifacts=payload.artifacts,
                             steering=item.target is not InboxTarget.NEXT_TURN)


def edited_input(item: InboxItem, change: Edited) -> InboxItem:
    payload = item.input.model_copy(update={
        "content": change.content,
        "artifacts": change.artifacts,
        "media": item.input.media if change.media is None else change.media,
    })
    return item.model_copy(update={"input": payload, "target": change.target or item.target})


class AgentInbox:
    """One FIFO per delivery target for model-visible inputs."""

    def __init__(
        self,
        *,
        events: EventDispatch,
        sink: InboxSink,
        items: Iterable[InboxItem] = (),
    ) -> None:
        self._next_turn: dict[str, InboxItem] = {}
        self._next_step: dict[str, InboxItem] = {}
        self._steer: dict[str, InboxItem] = {}
        self._queues = {
            InboxTarget.NEXT_STEP: self._next_step,
            InboxTarget.STEER: self._steer,
            InboxTarget.NEXT_TURN: self._next_turn,
        }
        self._claimed: dict[str, InboxItem] = {}
        self._observers: set[asyncio.Event] = set()
        self._lock = asyncio.Lock()
        self._needs_refresh = False
        self._sink = sink
        self._events = events
        for item in items:
            if self.get_pending(item.id) is not None:
                raise ValueError(f"Duplicate restored inbox id: {item.id}")
            self._queue(item.target)[item.id] = item

    async def _synchronize(self) -> set[str]:
        if not self._needs_refresh:
            return set()
        # Refresh pending delivery after an uncertain write. Claims still
        # belong to their turn, including an already committed body.
        pending = await self._sink.load()
        restored = {item.id for item in pending}
        for queue in self._queues.values():
            restored.difference_update(queue)
            queue.clear()
        pending_items = (item for item in pending if item.id not in self._claimed)
        for item in chain(self._claimed.values(), pending_items):
            self._queue(item.target)[item.id] = item
        self._needs_refresh = False
        await self._notify_restored()
        return restored

    async def _persist(self, change: InboxMutation) -> bool:
        try:
            return await self._sink.append(change)
        except asyncio.CancelledError:
            self._needs_refresh = True
            raise
        except OperationError as error:
            if error.code == "commit_unknown":
                self._needs_refresh = True
            raise

    async def _prepare(self, item, resources, *, editing=False):
        result = await self._events.serial(
            Events.PREPARE_INPUT,
            PrepareInput(item, resources, editing=editing),
        )
        if result is None:
            return item
        if not isinstance(result, PrepareInput):
            raise TypeError("PREPARE_INPUT must return PrepareInput or None")
        if result.resources is not resources:
            raise ValueError("PREPARE_INPUT cannot replace its resource scope")
        candidate = result.item
        original_payload = candidate.input.model_copy(
            update={
                "content": item.input.content,
                "artifacts": item.input.artifacts,
            }
        )
        if (
            candidate.model_copy(update={"input": item.input}) != item
            or original_payload != item.input
        ):
            raise ValueError("PREPARE_INPUT may only change content and artifacts")
        return candidate

    async def submit(
        self,
        item: InboxItem,
        *,
        wake: bool,
        resources: AsyncExitStack | None = None,
    ) -> bool:
        async with self._lock:
            restored = await self._synchronize()
            content_sha256 = content_digest(item.input.content)
            fingerprint = input_fingerprint(
                item.input,
                content_sha256=content_sha256,
            )
            if await self._sink.accepted(item.id, fingerprint):
                return item.id in restored
            uncertain = None
            async with (
                resources.pop_all() if resources is not None else AsyncExitStack() as resources
            ):
                item = await self._prepare(item, resources)
                change = Inserted(
                    item=item,
                    wake=wake,
                    request_fingerprint=fingerprint,
                    content_sha256=content_sha256,
                )
                try:
                    appended = await self._persist(change)
                    self._needs_refresh = appended
                except OperationError as error:
                    if error.code != "commit_unknown":
                        raise
                    # The input may already own the prepared artifacts.
                    uncertain = error
            if uncertain is not None:
                raise uncertain
            if not appended:
                return item.id in restored
            self._queue(item.target)[item.id] = item
            self._needs_refresh = False
            await self._record(change)
            return True

    async def claim_turn(self) -> list[InboxItem]:
        async with self._lock:
            await self._synchronize()
            items = list(self._step_items())
            next_turn = next(self._unclaimed(self._next_turn.values()), None)
            if next_turn is not None:
                items.append(next_turn)
            return await self._claim(items)

    async def claim_step(self) -> list[InboxItem]:
        async with self._lock:
            await self._synchronize()
            return await self._claim(list(self._step_items()))

    async def _claim(self, items: list[InboxItem]) -> list[InboxItem]:
        # Both callers hold the queue lock. A failed handoff must release only
        # this batch, not claims already owned by the running turn.
        if not items:
            return []
        self._claimed.update((item.id, item) for item in items)
        try:
            await self._record(Claimed(ids=tuple(item.id for item in items)))
        except BaseException:
            for item in items:
                del self._claimed[item.id]
            with suppress(Exception):
                await self._notify_restored()
            raise
        return items

    async def commit(self, input_ids: Sequence[str]) -> None:
        committed = set(input_ids)
        if not committed:
            return
        async with self._lock:
            unknown = committed - self._claimed.keys()
            if unknown:
                raise ValueError("Cannot commit unclaimed inbox ids: " + ", ".join(sorted(unknown)))
            await self._consume(tuple(item.id for item in self._claims() if item.id in committed))

    async def reconcile(self, find_message: Callable[[str], ConversationMessage | None]) -> None:
        """Release all outstanding claims at the end of the owning loop turn."""
        async with self._lock:
            consumed = tuple(
                item.id for item in self._claims()
                if isinstance(find_message(item.id), (HumanInputMessage, RuntimeNoticeMessage))
            )
            if consumed:
                await self._consume(consumed, release_remaining=True)
            elif self._claimed:
                self._claimed.clear()
                await self._notify_restored()

    async def _consume(self, ids: tuple[str, ...], *, release_remaining: bool = False) -> None:
        change = Consumed(ids=ids)
        await self._persist(change)
        for identity in ids:
            item = self._claimed.pop(identity)
            del self._queue(item.target)[identity]
        pending_changed = release_remaining and bool(self._claimed)
        if pending_changed:
            self._claimed.clear()
        await self._record(change, pending_changed=pending_changed)

    async def edit(self, input_id: str, content: str) -> InboxItem:
        if not content.strip():
            raise ValueError("Inbox input content cannot be empty")
        return await self._edit(input_id, content=content)

    async def replace(
        self,
        input_id: str,
        payload: HumanInput | None,
        target: InboxTarget | None,
    ) -> InboxItem:
        if payload is None:
            if target is not None:
                return await self.retarget(input_id, target)
            async with self._lock:
                await self._synchronize()
                return self._pending_item(input_id)
        if not (payload.content.strip() or payload.media or payload.artifacts):
            raise ValueError("Inbox input requires content or media")
        return await self._edit(input_id, payload=payload, target=target)

    async def _edit(
        self,
        input_id: str,
        *,
        content: str = "",
        payload: HumanInput | None = None,
        target: InboxTarget | None = None,
    ) -> InboxItem:
        async with self._lock:
            await self._synchronize()
            current = self._pending_item(input_id)
            if not isinstance(current.input, HumanInput):
                raise ValueError("Only human inputs can be edited")
            payload = payload or current.input.model_copy(update={"content": content})
            target = target or current.target
            digest = content_digest(payload.content)
            if (
                current.target == target
                and current.input.media == payload.media
                and current.input.artifacts == payload.artifacts
                and await self._sink.current_content_sha256(input_id) == digest
            ):
                return current
            updated = current.model_copy(update={"input": payload, "target": target})
            uncertain = None
            async with AsyncExitStack() as resources:
                updated = await self._prepare(updated, resources, editing=True)
                change = Edited(
                    id=current.id,
                    content=updated.input.content,
                    artifacts=updated.input.artifacts,
                    content_sha256=digest,
                    media=updated.input.media,
                    target=target if target != current.target else None,
                )
                try:
                    await self._persist(change)
                    self._needs_refresh = True
                except OperationError as error:
                    if error.code != "commit_unknown":
                        raise
                    uncertain = error
            if uncertain is not None:
                raise uncertain
            if target != current.target:
                del self._queue(current.target)[input_id]
            self._queue(target)[input_id] = updated
            self._needs_refresh = False
            await self._record(change)
            return updated

    async def remove(self, input_id: str) -> InboxItem:
        async with self._lock:
            await self._synchronize()
            current = self._pending_item(input_id)
            change = Removed(id=current.id)
            await self._persist(change)
            del self._queue(current.target)[input_id]
            await self._record(change)
            return current

    async def retarget(self, input_id: str, target: InboxTarget | str) -> InboxItem:
        target = InboxTarget(target)
        async with self._lock:
            await self._synchronize()
            current = self._pending_item(input_id)
            if current.target is target:
                return current
            updated = current.model_copy(update={"target": target})
            change = Retargeted(id=current.id, target=target)
            await self._persist(change)
            del self._queue(current.target)[input_id]
            self._queue(target)[input_id] = updated
            await self._record(change)
            return updated

    async def discard(self) -> list[InboxItem]:
        async with self._lock:
            await self._synchronize()
            items = list(self._items())
            if not items:
                return []
            change = Discarded(ids=tuple(item.id for item in items))
            await self._persist(change)
            for queue in self._queues.values():
                queue.clear()
            self._claimed.clear()
            await self._record(change)
            return items

    def _queue(self, target: InboxTarget) -> dict[str, InboxItem]:
        return self._queues[target]

    @property
    def has_steer(self) -> bool:
        return bool(self._steer) and any(identity not in self._claimed for identity in self._steer)

    def _step_items(self) -> Iterator[InboxItem]:
        return self._unclaimed(chain(self._next_step.values(), self._steer.values()))

    def _items(self) -> Iterator[InboxItem]:
        return chain.from_iterable(queue.values() for queue in self._queues.values())

    def _claims(self) -> Iterator[InboxItem]:
        # Claim order follows the FIFO within each target. Step inputs precede
        # turn inputs in consumption records even after additional step claims.
        return (
            item for target in self._queues
            for item in self._claimed.values() if item.target is target
        )

    def _unclaimed(self, items: Iterable[InboxItem]) -> Iterator[InboxItem]:
        return (item for item in items if item.id not in self._claimed)

    def get_pending(self, input_id: str) -> InboxItem | None:
        if input_id in self._claimed:
            return None
        return self._next_step.get(input_id) or self._steer.get(input_id) or self._next_turn.get(input_id)

    def _pending_item(self, input_id: str) -> InboxItem:
        item = self.get_pending(input_id)
        if item is None:
            raise KeyError(input_id)
        return item

    def _notify_observers(self) -> None:
        for observer in self._observers:
            observer.set()

    async def _notify_restored(self) -> None:
        self._notify_observers()
        await self._events.emit(Events.INBOX_RESTORED, None)

    async def _record(self, change: InboxChange, *, pending_changed: bool = True) -> None:
        self._notify_observers()
        await self._events.emit(Events.INBOX_CHANGED, ObserveInbox(change, pending_changed))

    def subscribe(self) -> asyncio.Event:
        observer = asyncio.Event()
        self._observers.add(observer)
        return observer

    def unsubscribe(self, observer: asyncio.Event) -> None:
        self._observers.discard(observer)

    def __len__(self) -> int:
        return len(self._next_step) + len(self._steer) + len(self._next_turn) - len(self._claimed)

    @property
    def pending(self) -> list[InboxItem]:
        return list(self._unclaimed(self._items()))


def content_digest(content: str) -> str:
    digest = hashlib.sha256()
    for offset in range(0, len(content), 65536):
        digest.update(content[offset : offset + 65536].encode("utf-8"))
    return digest.hexdigest()


def input_fingerprint(payload, *, content_sha256=None):
    """Fingerprint original request fields, independently of body projection policy."""
    metadata = payload.model_dump(mode="json", exclude={"content"})
    metadata["content_sha256"] = content_sha256 or content_digest(payload.content)
    encoded = json.dumps(
        metadata,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
