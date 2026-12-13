"""Construction and mutation of the thread's loop runtime."""

from __future__ import annotations
from dataclasses import dataclass
from xcore.api.context import Context
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.core.api.domain import ResolvedRuntimeSelection
from XBotv2.core.api.metadata import (
    ThreadMetadata,
    ThreadMetadataLifecycle,
    MetadataReady,
    MetadataUninitialized,
    ThreadMetadataNotInitialized,
    ThreadMetadataChanged,
    ThreadMetadataInitialized,
    THREAD_METADATA_CHANGED,
    THREAD_METADATA_INITIALIZED,
)
from XBotv2.core.api.variables import RuntimeVariables
from XBotv2.agentloop.impl.history import ConversationHistory
from XBotv2.session.api.contracts import SessionKey


class LoopRuntimeState:
    """Mutable conversation state owned by the Agent loop.

    Constructing the state provides it on the context as ``loop_state`` (and
    constructs the thread's ``thread_metadata``) for the owning fiber's
    lifetime; nobody rebinds either afterwards. The durable inbox is composed
    separately and handed to the loop driver at construction.

    ``turn_count`` is a lifetime counter with one owner (the loop driver): it
    increments when a turn is accepted and is preserved across compaction and
    history edits, exactly like ``SessionStats``. History mutations never
    recompute it; hydration restores it explicitly from the append-only trace.
    """

    def __init__(
        self,
        ctx: Context,
        *,
        key: SessionKey,
        history: ConversationHistory,
        turn_count: int,
        resumed: bool,
        variables: RuntimeVariables,
    ) -> None:
        self.variables = variables
        self.history = history
        self.metadata = ThreadMetadataState(
            ctx,
            session_id=key.session_id,
            thread_id=key.thread_id,
        )
        self.session = SessionRuntimeState(key=key, metadata=self.metadata)
        self.turn_count = turn_count
        self.resumed = resumed
        ctx.provide(LOOP_STATE, self)

    @property
    def messages(self) -> ConversationHistory:
        return self.history

    @property
    def turn_count(self) -> int:
        return self.session.turn_count

    @turn_count.setter
    def turn_count(self, value: int) -> None:
        self.session.turn_count = value

@dataclass(slots=True)
class SessionRuntimeState:
    """Mutable runtime state for one Agent thread.

    Identity is carried by ``key``. Workspace and effective runtime selection
    are always read through the single thread-metadata owner.
    """

    key: SessionKey
    metadata: ThreadMetadataState
    status: str = "active"
    turn_count: int = 0
    event_cursor: int = 0

    @property
    def session_id(self) -> str:
        return self.key.session_id

    @property
    def thread_id(self) -> str:
        return self.key.thread_id

    @property
    def workspace_root(self) -> str:
        return self.metadata.value.workspace_root


class ThreadMetadataState:
    """Own one thread's metadata lifecycle and publish each state transition.

    A runtime starts without effective metadata. The Agent resolver or
    persistence hydration initializes it exactly once; subsequent replacements
    publish the complete previous and current values.
    """

    def __init__(
        self,
        ctx: Context,
        *,
        session_id: str,
        thread_id: str,
    ) -> None:
        self.ctx = ctx
        self._session_id = session_id
        self._thread_id = thread_id
        self._state: ThreadMetadataLifecycle = MetadataUninitialized()

    @property
    def value(self) -> ThreadMetadata:
        if isinstance(self._state, MetadataUninitialized):
            raise ThreadMetadataNotInitialized(
                f"Thread metadata is not initialized for "
                f"{self._session_id}/{self._thread_id}"
            )
        return self._state.metadata

    @property
    def lifecycle(self) -> ThreadMetadataLifecycle:
        return self._state

    async def initialize(self, value: ThreadMetadata) -> None:
        if not isinstance(self._state, MetadataUninitialized):
            raise RuntimeError(
                f"Thread metadata already initialized for "
                f"{self._session_id}/{self._thread_id}"
            )
        value = value.with_default_title(
            session_id=self._session_id,
            thread_id=self._thread_id,
        )
        self._state = MetadataReady(value)
        await self.ctx.emit(
            THREAD_METADATA_INITIALIZED,
            ThreadMetadataInitialized(
                session_id=self._session_id,
                thread_id=self._thread_id,
                current=value,
            ),
        )

    async def replace(self, value: ThreadMetadata) -> None:
        value = value.with_default_title(
            session_id=self._session_id,
            thread_id=self._thread_id,
        )
        previous = self.value
        if value == previous:
            return
        self._state = MetadataReady(value)
        await self.ctx.emit(
            THREAD_METADATA_CHANGED,
            ThreadMetadataChanged(
                session_id=self._session_id,
                thread_id=self._thread_id,
                previous=previous,
                current=value,
            ),
        )

    async def replace_runtime_selection(
        self,
        selection: ResolvedRuntimeSelection,
    ) -> None:
        await self.replace(
            self.value.model_copy(update={"runtime_selection": selection})
        )
