"""The transport: one place that talks to the server and reports what happened.

It owns four things the rest of the client must not worry about:

* **sequence continuity** -- frames are applied once, in order. A gap is reported
  to the user and the frame is still applied; a replayed frame (which recovery
  produces on purpose) is not applied twice.
* **recovery** -- an evicted cursor resubscribes from the oldest retained frame,
  and a rebuild re-opens the session for a fresh baseline. Both are bounded, and
  running out of budget is reported instead of looping.
* **the watchdog** -- the thread summary is the server's own answer for whether a
  turn is running. The session descriptor has no such field, so this read is what
  keeps the status honest after a lost terminal frame or a mid-turn attach.
* **writes** -- submission and interrupt. A submission carries a client-generated
  id, so the client can recognise its own message instead of matching on content.

Everything it produces is a ``UiEvent``; it never touches the reducer or the DOM.
The backend is a structural port, so the real ``XBotClient`` is used unchanged and
tests can script the server without re-implementing the client.
"""

from __future__ import annotations

from XBotv2.config.api.resources import ConfigurationCatalog, ConfigurationDocument

import asyncio
import httpx
import uuid
from dataclasses import dataclass
from collections.abc import Awaitable
from typing import TYPE_CHECKING, AsyncGenerator, Callable, Literal, Protocol, Sequence
from XBotv2.agents.api.protocol import AgentListResponse, AgentSelectionResponse
from XBotv2.agentloop.api.outputs import LoopError
from XBotv2.agentloop.api.protocol import RecoveryDraft, RecoveryDraftList
from XBotv2.commands.api.contracts import CommandDescription, CommandExecution
from XBotv2.commands.api.protocol import CommandListResponse, CommandResponse
from XBotv2.client import XBotClientError
from XBotv2.core.api.domain import Cursor
from XBotv2.core.api.history import HistoryPage
from XBotv2.interactions.api.protocol import InteractionResponse, PendingSessionInteractions
from XBotv2.jobs.api.protocol import JobListResponse
from XBotv2.llm.api.protocol import EffortSelectionResponse, ProviderSelectionResponse
from XBotv2.llm.api.contracts import MODEL_SELECTION_ERROR_CODES, ProviderCatalog
from XBotv2.protocol.api.models import ServerEvent, HelloResponse
from XBotv2.agentloop.api.models import AttachmentInput, MediaInput
from XBotv2.agentloop.api.protocol import ImportedConversation
from pathlib import Path
from XBotv2.session.api.contracts import SessionMode, SessionSummary, ThreadSummary
from XBotv2.session.api.protocol import (
    OpenSessionResponse,
    SessionListResponse,
    ThreadListResponse,
    InterruptResponse,
)
from XBotv2.session.api.records import ConversationRecord, DisplayRecord, DisplayBodyPage
from XBotv2.tui.impl.events import (
    ArchivedThreadOpened,
    ConnectionChanged,
    DisplayHistoryLoaded,
    InterruptAsked,
    InterruptSettled,
    LocalNotice,
    StreamGapDetected,
    UiEvent,
    UserInputFailed,
    UserInputSubmitted,
    UserInputAccepted,
)
from XBotv2.tui.impl.protocol import (
    FrameRejected,
    FrameTranslator,
    replay_pending_interactions,
    translate_delegated_approvals,
)
from XBotv2.tui.impl.status import Connection
from XBotv2.tui.impl.config import DEFAULT_HISTORY_WINDOW, DEFAULT_HISTORY_RETENTION

if TYPE_CHECKING:
    from XBotv2.config.api.contracts import PatchPluginConfig, PluginConfigCatalog, PluginConfigScope
    from XBotv2.session.api.protocol import ScopeInfo

CURSOR_EXPIRED = "session_event_cursor_expired"


class SessionBackend(Protocol):
    """The slice of the HTTP client the transport uses.

    ``XBotClient`` satisfies this structurally, so production passes it directly
    and a test can script the server without re-implementing the client.
    """

    async def list_recovery_drafts(self, session_id: str, thread_id: str) -> RecoveryDraftList: ...

    async def export_conversation(self, session_id: str, thread_id: str, destination: Path) -> None: ...
    async def import_conversation(self, source: Path, *, workspace_root: str | None) -> ImportedConversation: ...

    async def read_recovery_draft(
        self, session_id: str, thread_id: str, message_id: str
    ) -> RecoveryDraft: ...

    async def inspect_scope(self, session_id: str, thread_id: str) -> ScopeInfo: ...

    async def hello(
        self,
        *,
        client_name: str,
        session_id: str | None,
        thread_id: str,
    ) -> HelloResponse: ...

    async def open_session(
        self,
        *,
        session_id: str | None,
        thread_id: str,
        workspace_root: str | None,
        mode: SessionMode,
        agent: str | None,
        history_limit: int | None,
        include_history: bool,
    ) -> OpenSessionResponse: ...

    async def open_thread(
        self,
        session_id: str,
        *,
        thread_id: str,
        parent_thread_id: str,
        workspace_root: str | None,
        mode: SessionMode,
        agent: str | None,
        history_limit: int | None,
        include_history: bool,
    ) -> OpenSessionResponse: ...

    async def list_configuration(
        self, session_id: str, thread_id: str, *, overlay_only: bool = False
    ) -> ConfigurationCatalog: ...
    async def get_configuration(
        self,
        session_id: str,
        thread_id: str,
        resource_id: str,
        *,
        scope: PluginConfigScope,
        overlay_only: bool = False,
    ) -> ConfigurationDocument: ...
    async def save_configuration(
        self,
        session_id: str,
        thread_id: str,
        document: ConfigurationDocument,
        *,
        overlay_only: bool = False,
    ) -> ConfigurationDocument: ...


    async def list_plugin_config(
        self,
        session_id: str,
        thread_id: str,
        *,
        scope: PluginConfigScope = "workspace",
    ) -> PluginConfigCatalog: ...

    async def update_plugin_config(
        self,
        session_id: str,
        thread_id: str,
        plugin_id: str,
        patch: PatchPluginConfig,
    ) -> PluginConfigCatalog: ...

    async def list_sessions(self, *, limit: int = 100, cursor: str | None = None, workspace_root: str | None = None) -> SessionListResponse: ...

    async def list_threads(self, session_id: str, *, limit: int = 100, cursor: str | None = None, parent_thread_id: str | None = None, kind: Literal["main", "subagent"] | None = None) -> ThreadListResponse: ...

    async def get_thread(self, session_id: str, thread_id: str) -> ThreadSummary: ...
    async def list_pending_interactions(self, session_id: str) -> PendingSessionInteractions: ...

    async def list_jobs(
        self, session_id: str, thread_id: str
    ) -> JobListResponse: ...

    async def list_commands(
        self, session_id: str, thread_id: str
    ) -> CommandListResponse: ...

    async def list_messages(
        self,
        session_id: str,
        thread_id: str,
        *,
        cursor: Cursor | None = None,
        limit: int | None = None,
        before_id: str | None = None,
        after_id: str | None = None,
    ) -> HistoryPage[ConversationRecord]: ...

    async def list_display_messages(self, session_id: str, thread_id: str, *, cursor: Cursor | None = None, limit: int = 50, before_id: str | None = None, after_id: str | None = None) -> HistoryPage[DisplayRecord]: ...
    async def read_display_body(self, session_id: str, thread_id: str, message_id: str, *, field: str, offset: int = 0, limit: int = 4096) -> DisplayBodyPage: ...

    async def read_artifact(self, session_id: str, thread_id: str, artifact_id: str) -> bytes: ...

    async def update_pending_input(self, session_id: str, thread_id: str, message_id: str, *, action: Literal["edit", "remove", "steer"], content: str = ""): ...

    async def list_providers(self) -> ProviderCatalog: ...

    async def list_agents(self, session_id: str, thread_id: str) -> AgentListResponse: ...

    async def select_provider(
        self, session_id: str, thread_id: str, name: str, model: str | None = None
    ) -> ProviderSelectionResponse: ...

    async def select_effort(
        self, session_id: str, thread_id: str, effort: str
    ) -> EffortSelectionResponse: ...

    async def select_agent(
        self, session_id: str, thread_id: str, name: str
    ) -> AgentSelectionResponse: ...

    async def run_command(
        self, session_id: str, thread_id: str, *, raw: str
    ) -> CommandResponse: ...

    async def send_message(
        self,
        session_id: str,
        thread_id: str,
        content: str,
        *,
        request_id: str,
        delivery: Literal["queue", "steer"],
        media: list[MediaInput],
        attachments: list[AttachmentInput],
    ) -> None: ...

    async def interrupt(self, session_id: str, thread_id: str) -> InterruptResponse: ...

    async def respond_permission(
        self,
        session_id: str,
        thread_id: str,
        *,
        request_id: str,
        decision: Literal["allow", "deny"],
        scope: Literal["once", "session"] = "once",
    ) -> InteractionResponse: ...

    async def respond_user_input(
        self,
        session_id: str,
        thread_id: str,
        *,
        request_id: str,
        answer: str,
    ) -> InteractionResponse: ...

    def stream_events(
        self, session_id: str, thread_id: str, *, after: int | None = None
    ) -> AsyncGenerator[ServerEvent, None]: ...


@dataclass(frozen=True)
class TransportConfig:
    """Everything the transport needs to attach to one thread."""

    session_id: str = ""
    thread_id: str = "main"
    workspace_root: str | None = None
    mode: SessionMode = "new"
    agent: str | None = None
    #: The client's window: how many of the newest entries one attach asks for,
    #: and how many each page further back carries. It is the paging granularity,
    #: not a retention bound -- the reader can always walk further back.
    history_window: int = DEFAULT_HISTORY_WINDOW
    #: How many entries the client holds before it lets the pages the reader
    #: walked past go again. Only residency: the cursor chain restores them, so
    #: nothing becomes unreachable.
    history_retention: int = DEFAULT_HISTORY_RETENTION
    watchdog_seconds: float = 5.0
    reconnect_delays: tuple[float, ...] = (0.05, 0.1, 0.25)
    cursor_recoveries: int = 3
    baseline_rebuilds: int = 2


class TransportSession:
    """One attached thread: connect, read, recover, write."""

    _CONNECTION_ERRORS = (
        httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError, ConnectionError,
    )

    def __init__(
        self,
        backend: SessionBackend,
        *,
        config: TransportConfig | None = None,
        emit: Callable[[UiEvent], None],
        sleep: Callable[[float], Awaitable[None]] | None = None,
        new_input_id: Callable[[], str] | None = None,
    ) -> None:
        self._backend = backend
        self._config = config or TransportConfig()
        self._emit = emit
        self._sleep = sleep or asyncio.sleep
        self._new_input_id = new_input_id or (lambda: f"input-{uuid.uuid4().hex}")
        self._session_id = self._config.session_id
        self._thread_id = self._config.thread_id
        self._translator = FrameTranslator(
            session_id=self._session_id, thread_id=self._thread_id
        )
        self._cursor = 0
        self._stopped = False
        self._watchdog_failed = False
        self._cursor_recoveries = 0
        self._baseline_rebuilds = 0
        self._archived: ThreadSummary | None = None
        self._switch_lock = asyncio.Lock()
        # Switching sessions moves the read loop onto another subscription. The
        # old one is idle, so it cannot be waited on for a frame to notice.
        self._restart = asyncio.Event()
        self._restarting = False

    @property
    def cursor(self) -> int:
        """The last applied sequence; the point a resubscription resumes from."""
        return self._cursor

    @cursor.setter
    def cursor(self, value: int) -> None:
        self._cursor = max(0, int(value))

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def thread_id(self) -> str:
        return self._thread_id

    @property
    def archived(self) -> bool:
        return self._archived is not None

    def stop(self) -> None:
        self._stopped = True
        # The read loop may be blocked waiting for a frame on an idle
        # subscription; stopping must not wait for the server to say something.
        self._restart.set()

    # --- connect ------------------------------------------------------

    def _retry_delay(self, attempt: int) -> float:
        delays = self._config.reconnect_delays
        return delays[attempt] if attempt < len(delays) else self._config.watchdog_seconds

    async def _hello(self) -> None:
        attempt = 0
        # Retrying a hello is safe even when the server is late to bind. An
        # unacknowledged session creation must not be replayed here.
        while not self._stopped:
            try:
                await self._backend.hello(
                    client_name="xbotv2-tui",
                    session_id=self._config.session_id or None,
                    thread_id=self._config.thread_id,
                )
                return
            except self._CONNECTION_ERRORS as exc:
                if attempt == 0:
                    self._emit(ConnectionChanged(Connection.DISCONNECTED, str(exc)))
                await self._sleep(self._retry_delay(attempt))
                attempt += 1
        raise asyncio.CancelledError

    async def connect(self) -> OpenSessionResponse | ThreadSummary:
        """Handshake and adopt the session baseline.

        Raises whatever the server raised, after reporting it: the caller decides
        whether to retry, and the user sees that the connection failed.
        """
        self._emit(ConnectionChanged(Connection.CONNECTING))
        try:
            await self._hello()
            self._translator = FrameTranslator(
                session_id=self._session_id, thread_id=self._thread_id
            )
            opened = await self._open_view(
                mode=self._config.mode,
                session_id=self._session_id or None,
                thread_id=self._thread_id,
                workspace_root=self._config.workspace_root,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            model_unavailable = (
                isinstance(exc, XBotClientError) and exc.code in MODEL_SELECTION_ERROR_CODES
            )
            if model_unavailable:
                self._emit(
                    LocalNotice(
                        notice_kind="model",
                        text=f"{exc.message} Open /settings to edit the configuration.",
                        level="warning",
                    )
                )
            elif isinstance(exc, XBotClientError) and exc.code == "invalid_overlay_yaml":
                self._emit(
                    LocalNotice(
                        notice_kind="config",
                        text=f"{exc.message} Open /settings to edit the configuration.",
                        level="warning",
                    )
                )
            else:
                self._emit(LoopError(code="connect_failed", message=str(exc)))
            self._emit(
                ConnectionChanged(
                    Connection.DISCONNECTED, str(exc), model_unavailable=model_unavailable
                )
            )
            raise
        # The descriptor carries no turn answer, so the thread read is what
        # settles whether a turn is already running on attach.
        if not self.archived:
            await self.watchdog_once()
        self._emit(ConnectionChanged(Connection.CONNECTED))
        return opened

    def _attached_to(self, session_id: str, thread_id: str) -> None:
        self._session_id, self._thread_id = session_id, thread_id
        self._translator = FrameTranslator(session_id=session_id, thread_id=thread_id)

    async def _adopt(self, opened: OpenSessionResponse) -> None:
        key = opened.data.key
        pending = replay_pending_interactions(opened.data.pending_interactions)
        page = await self._backend.list_display_messages(key.session_id, key.thread_id, limit=self._config.history_window)
        self._attached_to(key.session_id, key.thread_id)
        self._archived = None
        self._emit(opened)
        self._emit(DisplayHistoryLoaded(page))
        for event in pending:
            self._emit(event)
        self._cursor = opened.data.event_cursor

    async def _open_view(
        self,
        *,
        mode: SessionMode,
        session_id: str | None,
        thread_id: str,
        workspace_root: str | None,
    ) -> OpenSessionResponse | ThreadSummary:
        summary = (
            await self._backend.get_thread(session_id, thread_id)
            if mode == "resume" and session_id
            else None
        )
        if summary is not None and summary.kind == "subagent" and summary.status == "inactive":
            page = await self._backend.list_display_messages(
                summary.session_id,
                summary.thread_id,
                limit=self._config.history_window,
            )
            self._attached_to(summary.session_id, summary.thread_id)
            self._archived = summary
            self._watchdog_failed = False
            self._cursor = 0
            self._emit(ArchivedThreadOpened(summary))
            self._emit(DisplayHistoryLoaded(page))
            return summary
        opened = await self._open(
            mode=mode,
            session_id=session_id,
            thread_id=thread_id,
            workspace_root=workspace_root,
            summary=summary,
        )
        await self._adopt(opened)
        return opened

    async def switch(
        self,
        *,
        session_id: str,
        thread_id: str,
        mode: SessionMode = "resume",
        workspace_root: str | None = None,
    ) -> None:
        """Attach to another session without tearing the client down.

        A failed switch changes nothing: the client stays where it was, and the
        caller decides what to tell the user.
        """
        async with self._switch_lock:
            if not thread_id:
                thread_id = await self._main_thread(session_id)
            await self._open_view(
                mode=mode,
                session_id=session_id or None,
                thread_id=thread_id,
                workspace_root=workspace_root,
            )
            self._cursor_recoveries = 0
            self._baseline_rebuilds = 0
            self._restart.set()
            if not self.archived:
                await self.watchdog_once()
            self._emit(ConnectionChanged(Connection.CONNECTED))

    async def _main_thread(self, session_id: str) -> str:
        """Find the session's main thread without scanning other pages."""
        listing = await self._backend.list_threads(session_id, kind="main", limit=1)
        if not listing.threads:
            raise ValueError(f"session {session_id!r} has no main thread to attach to")
        return listing.threads[0].thread_id

    async def list_providers(self) -> ProviderCatalog:
        """The provider/model catalogue, for the pickers."""
        return await self._backend.list_providers()

    async def list_agents(self) -> AgentListResponse:
        """The agents this thread can switch to."""
        return await self._backend.list_agents(self._session_id, self._thread_id)

    async def list_jobs(self) -> JobListResponse:
        """The authoritative background jobs for the attached thread."""
        return await self._backend.list_jobs(self._session_id, self._thread_id)

    async def configuration(self) -> ConfigurationCatalog:
        return await self._backend.list_configuration(
            self._session_id, self._thread_id, overlay_only=self.archived,
        )

    async def configuration_document(self, resource_id: str, *, scope: PluginConfigScope) -> ConfigurationDocument:
        return await self._backend.get_configuration(
            self._session_id, self._thread_id, resource_id, scope=scope, overlay_only=self.archived,
        )

    async def save_configuration(self, document: ConfigurationDocument) -> ConfigurationDocument:
        return await self._backend.save_configuration(self._session_id, self._thread_id, document)

    async def list_plugin_config(
        self, *, scope: PluginConfigScope = "workspace"
    ) -> PluginConfigCatalog:
        """Read producer-declared plugin configuration metadata."""
        return await self._backend.list_plugin_config(
            self._session_id, self._thread_id, scope=scope
        )

    async def update_plugin_config(
        self, plugin_id: str, patch: PatchPluginConfig
    ) -> PluginConfigCatalog:
        """Replace one declared plugin overlay through the public API."""
        return await self._backend.update_plugin_config(
            self._session_id, self._thread_id, plugin_id, patch
        )

    async def select_provider(
        self, name: str, model: str | None = None
    ) -> ProviderSelectionResponse:
        return await self._backend.select_provider(
            self._session_id, self._thread_id, name, model
        )

    async def select_effort(self, effort: str) -> EffortSelectionResponse:
        return await self._backend.select_effort(self._session_id, self._thread_id, effort)

    async def select_agent(self, name: str) -> AgentSelectionResponse:
        return await self._backend.select_agent(self._session_id, self._thread_id, name)

    async def list_commands(self) -> Sequence[CommandDescription]:
        """The commands the server offers for the attached thread."""
        if self.archived:
            return ()
        response = await self._backend.list_commands(self._session_id, self._thread_id)
        return tuple(response.commands)

    async def run_command(self, raw: str) -> CommandExecution:
        """Run one server-owned command and return what it answered.

        The line goes over as typed: the server owns the catalogue, so it is what
        splits the name from its arguments and decides whether the command can
        run at all.
        """
        response = await self._backend.run_command(self._session_id, self._thread_id, raw=raw)
        return response.data

    async def respond_permission(
        self,
        request_id: str,
        decision: Literal["allow", "deny"],
        scope: Literal["once", "session"] = "once",
        *,
        thread_id: str | None = None,
    ) -> None:
        await self._backend.respond_permission(
            self._session_id,
            thread_id or self._thread_id,
            request_id=request_id,
            decision=decision,
            scope=scope,
        )

    async def respond_user_input(self, request_id: str, answer: str) -> None:
        await self._backend.respond_user_input(
            self._session_id,
            self._thread_id,
            request_id=request_id,
            answer=answer,
        )

    async def list_threads(self, *, cursor: str | None = None) -> ThreadListResponse:
        """One page of this session's threads for the picker."""
        return await self._backend.list_threads(self._session_id, cursor=cursor)

    async def list_sessions(self, *, cursor: str | None = None) -> SessionListResponse:
        """One page of sessions for the session picker."""
        return await self._backend.list_sessions(cursor=cursor)

    # --- reading ------------------------------------------------------

    async def run(self) -> None:
        """Read the event stream until stopped or out of recovery budget."""
        attempt = 0
        disconnected = False
        while not self._stopped:
            try:
                applied = await self._consume_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._stopped:
                    return
                if self._rewind_cursor(exc):
                    continue
                try:
                    rebuilt = await self._rebuild_baseline(exc)
                except Exception as recovery_error:
                    exc = recovery_error
                    rebuilt = False
                if rebuilt:
                    if disconnected:
                        self._emit(ConnectionChanged(Connection.CONNECTED))
                    disconnected = False
                    attempt = 0
                    continue
                if attempt >= len(self._config.reconnect_delays):
                    if not isinstance(exc, self._CONNECTION_ERRORS):
                        self._fail(exc)
                        return
                    if not disconnected:
                        reason = str(exc) or type(exc).__name__
                        self._emit(LocalNotice(notice_kind="connection", text=reason, level="warning"))
                        self._emit(ConnectionChanged(Connection.DISCONNECTED, reason))
                        disconnected = True
                await self._sleep(self._retry_delay(attempt))
                if disconnected and await self.watchdog_once(report_failure=False):
                    self._emit(ConnectionChanged(Connection.CONNECTED))
                    disconnected = False
                    attempt = 0
                    continue
                attempt += 1
                continue
            if self._stopped:
                return
            if self._restarting:
                # A deliberate move to another session, not a broken stream.
                self._restarting = False
                attempt = 0
                disconnected = False
                continue
            if applied:
                attempt = 0
            if attempt >= len(self._config.reconnect_delays):
                self._fail(
                    RuntimeError("session event stream ended without a shutdown")
                )
                return
            await self._sleep(self._retry_delay(attempt))
            attempt += 1

    async def _consume_once(self) -> int:
        """Read one subscription until it ends, fails, or is restarted.

        The frame read races the restart signal, because a switch must take
        effect while the current subscription is simply idle.
        """
        if self.archived:
            await self._restart.wait()
            self._restart.clear()
            self._restarting = True
            return 0
        applied = 0
        stream = self._backend.stream_events(
            self._session_id, self._thread_id, after=self._cursor
        )
        iterator = stream
        read: asyncio.Task | None = None
        restart: asyncio.Task | None = None
        try:
            while not self._stopped:
                read = asyncio.create_task(iterator.__anext__())
                restart = asyncio.create_task(self._restart.wait())
                done, pending = await asyncio.wait(
                    {read, restart}, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                if restart in done:
                    self._restart.clear()
                    self._restarting = True
                    return applied
                try:
                    frame = read.result()
                except StopAsyncIteration:
                    return applied
                if self._apply(frame):
                    applied += 1
            return applied
        finally:
            child_tasks = [
                task for task in (read, restart) if task is not None
            ]
            for task in child_tasks:
                if not task.done():
                    task.cancel()
            if child_tasks:
                await asyncio.gather(*child_tasks, return_exceptions=True)
            await iterator.aclose()

    def _apply(self, frame: ServerEvent) -> bool:
        sequence = frame.sequence
        if sequence and sequence <= self._cursor:
            # Recovery resubscribes behind the cursor on purpose, so the server
            # replays frames already applied. Applying them again would double
            # every counter they carry.
            return False
        if sequence and self._cursor and sequence > self._cursor + 1:
            self._emit(
                StreamGapDetected(expected=self._cursor + 1, received=sequence)
            )
        try:
            events = self._translator.translate(frame)
        except FrameRejected as exc:
            # A frame this client cannot apply is a visible failure, never a
            # skip: the cursor still advances, because the frame was consumed.
            self._emit(LoopError(code="rejected_frame", message=str(exc)))
            events = ()
        for event in events:
            self._emit(event)
        if sequence:
            self._cursor = sequence
        return True

    def _rewind_cursor(self, exc: BaseException) -> bool:
        """Resubscribe from the oldest frame the server still retains."""
        if not isinstance(exc, XBotClientError) or exc.code != CURSOR_EXPIRED:
            return False
        if self._cursor_recoveries >= self._config.cursor_recoveries:
            return False
        oldest = exc.details.get("oldest_sequence")
        if not isinstance(oldest, int) or isinstance(oldest, bool) or oldest < 1:
            return False
        self._cursor = max(0, oldest - 1)
        self._cursor_recoveries += 1
        return True

    async def _rebuild_baseline(self, exc: BaseException) -> bool:
        """Re-open the session for a fresh cursor and history."""
        if not isinstance(exc, XBotClientError) or exc.code not in {
            CURSOR_EXPIRED, "thread_not_active", "invalid_session_event_cursor",
        }:
            return False
        if self._baseline_rebuilds >= self._config.baseline_rebuilds:
            return False
        self._baseline_rebuilds += 1
        async with self._switch_lock:
            await self._open_view(
                mode="resume", session_id=self._session_id or None,
                thread_id=self._thread_id, workspace_root=None,
            )
            self._cursor_recoveries = 0
        return True

    async def _open(
        self,
        *,
        mode: SessionMode,
        session_id: str | None,
        thread_id: str | None = None,
        workspace_root: str | None = None,
        summary: ThreadSummary | None = None,
    ) -> OpenSessionResponse:
        """Attach to one thread, window included.

        This is the only attach request the client sends. The first attach,
        recovery, and a thread switch must all ask for the same window, and
        spelling the request out per call is how one of them ends up asking for
        the whole conversation.
        """
        target_thread = thread_id or self._thread_id
        if mode == "resume" and session_id:
            summary = summary or await self._backend.get_thread(session_id, target_thread)
            if summary.kind == "subagent":
                return await self._backend.open_thread(
                    session_id,
                    thread_id=target_thread,
                    parent_thread_id=summary.parent_thread_id,
                    workspace_root=None,
                    mode=mode,
                    agent=None,
                    history_limit=self._config.history_window,
                    include_history=False,
                )
        return await self._backend.open_session(
            session_id=session_id,
            thread_id=target_thread,
            workspace_root=workspace_root,
            mode=mode,
            agent=self._config.agent or None,
            history_limit=self._config.history_window,
            include_history=False,
        )

    async def history_page(self, *, cursor: Cursor | None = None, before_id: str | None = None, after_id: str | None = None) -> HistoryPage[DisplayRecord]:
        return await self._backend.list_display_messages(
            self._session_id, self._thread_id, cursor=cursor,
            before_id=before_id, after_id=after_id, limit=min(self._config.history_window, self._config.history_retention),
        )

    def _fail(self, exc: BaseException) -> None:
        self._emit(LoopError(code="stream_failed", message=str(exc)))
        self._emit(ConnectionChanged(Connection.DISCONNECTED, str(exc)))

    # --- watchdog -----------------------------------------------------

    async def watchdog_once(self, *, report_failure: bool = True) -> bool:
        """One authoritative read of the attached thread.

        Reports a failure only when it is the first of a run, so an unreachable
        server is visible without one error line per tick.
        """
        identity = self._session_id, self._thread_id
        try:
            summary = await self._backend.get_thread(*identity)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if report_failure:
                self._note_watchdog_failure(str(exc))
            return False
        if identity != (self._session_id, self._thread_id):
            return False
        self._watchdog_failed = False
        self._emit(summary)
        await self._refresh_delegated_approvals(identity)
        return summary.status == "active"

    async def _refresh_delegated_approvals(self, identity: tuple[str, str]) -> None:
        try:
            response = await self._backend.list_pending_interactions(identity[0])
            approvals = translate_delegated_approvals(response, identity[1])
        except XBotClientError as error:
            if error.status_code == 404:
                return
            self._note_watchdog_failure(str(error))
            return
        except Exception as error:
            self._note_watchdog_failure(str(error))
            return
        if identity != (self._session_id, self._thread_id):
            return
        self._emit(approvals)

    async def _follow_archived_thread(self) -> bool:
        async with self._switch_lock:
            previous = self._archived
            if previous is None:
                return False
            try:
                summary = await self._backend.get_thread(self._session_id, self._thread_id)
                if summary.status == "inactive":
                    # A short run can finish between watchdog ticks. Read the new
                    # tail while leaving any separately paged history view intact.
                    if summary != previous:
                        page = await self._backend.list_display_messages(
                            self._session_id,
                            self._thread_id,
                            limit=self._config.history_window,
                        )
                        self._archived = summary
                        self._emit(summary)
                        self._emit(DisplayHistoryLoaded(page))
                    self._watchdog_failed = False
                    return False
                opened = await self._open(
                    mode="resume", session_id=self._session_id, summary=summary
                )
                await self._adopt(opened)
            except Exception as exc:  # the archive remains usable until the server is reachable
                self._note_watchdog_failure(str(exc) or type(exc).__name__)
                return False
            self._watchdog_failed = False
            self._emit(summary)
            self._restart.set()
            return True

    async def watch(
        self,
        should_poll: Callable[[], bool],
        on_live: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Follow archived activity and settle live turn status."""
        while not self._stopped:
            await self._sleep(self._config.watchdog_seconds)
            if self._stopped:
                return
            if self.archived:
                if await self._follow_archived_thread() and on_live is not None:
                    await on_live()
                await self._refresh_delegated_approvals((self._session_id, self._thread_id))
            elif should_poll():
                await self.watchdog_once()
            else:
                await self._refresh_delegated_approvals((self._session_id, self._thread_id))

    def _note_watchdog_failure(self, message: str) -> None:
        if not self._watchdog_failed:
            self._emit(LoopError(code="watchdog_failed", message=message))
        self._watchdog_failed = True

    # --- writes -------------------------------------------------------

    async def submit(
        self,
        text: str,
        *,
        delivery: Literal["queue", "steer"],
        media: Sequence[MediaInput] = (),
    ) -> str:
        """Send input, binding it to a client-generated id.

        The id is what the server echoes back, so the client recognises its own
        message by identity rather than by matching content.
        """
        input_id = self._new_input_id()
        self._emit(UserInputSubmitted(input_id=input_id, content=text, media_labels=tuple(item.name or item.media_type for item in media)))
        try:
            await self._backend.send_message(
                self._session_id,
                self._thread_id,
                text,
                request_id=input_id,
                delivery=delivery,
                media=list(media),
                attachments=[],
            )
            self._emit(UserInputAccepted(input_id=input_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._emit(UserInputFailed(input_id=input_id, error=str(exc)))
        return input_id

    async def interrupt(self) -> None:
        """Ask the server to stop the running turn."""
        self._emit(InterruptAsked())
        try:
            result = await self._backend.interrupt(self._session_id, self._thread_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._emit(LoopError(code="interrupt_failed", message=str(exc)))
            self._emit(InterruptSettled(cancelled=False))
            return
        self._emit(InterruptSettled(cancelled=result.cancelled))


__all__ = ["SessionBackend", "TransportConfig", "TransportSession"]
