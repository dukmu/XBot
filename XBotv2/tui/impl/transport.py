"""Own the attached thread, the event stream and live user input.

It owns four things the rest of the client must not worry about:

* **sequence continuity** -- frames are applied once, in order. A gap or an
  evicted cursor triggers a fresh baseline before applying later frames.
* **recovery** -- a bounded rebuild re-opens the session for a fresh baseline.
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
from XBotv2.agentloop.api.outputs import LoopError
from XBotv2.agentloop.api.protocol import RecoveryDraft, RecoveryDraftList
from XBotv2.commands.api.contracts import CommandDescription, CommandExecution
from XBotv2.commands.api.protocol import CommandListResponse, CommandResponse
from XBotv2.client import XBotClientError
from XBotv2.core.api.domain import Cursor, InputDelivery
from XBotv2.core.api.history import HistoryPage
from XBotv2.interactions.api.protocol import InteractionResponse, PendingSessionInteractions
from XBotv2.jobs.api.protocol import JobListResponse
from XBotv2.llm.api.contracts import MODEL_SELECTION_ERROR_CODES, ProviderCatalog
from XBotv2.llm.api.protocol import ProviderSelectionResponse
from XBotv2.protocol.api.models import ServerEvent, HelloResponse
from XBotv2.agentloop.api.models import AttachmentInput, MediaInput
from XBotv2.agentloop.api.protocol import ImportedConversation
from pathlib import Path
from XBotv2.session.api.contracts import SessionMode, SessionSummary, ThreadSummary
from XBotv2.session.api.protocol import (
    DeleteSessionResponse,
    OpenSessionResponse,
    SessionListResponse,
    ThreadListResponse,
    InterruptResponse,
)
from XBotv2.workspaces.api.protocol import ArchivedSessionsResponse, WorkspaceSessionPageResponse
from XBotv2.session.api.records import ConversationRecord, DisplayBodyPage, DisplayHistoryPage
from XBotv2.tui.impl.events import (
    ArchivedThreadOpened,
    ConnectionChanged,
    DisplayHistoryLoaded,
    InterruptAsked,
    InterruptFailed,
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
    from XBotv2.config.api.contracts import PluginConfigScope
    from XBotv2.session.api.protocol import ScopeInfo

CURSOR_EXPIRED = "session_event_cursor_expired"


WorkspaceChoice = Callable[[ThreadSummary], Awaitable[str | None]]


class SessionBackend(Protocol):
    """The slice of the HTTP client the transport uses.

    ``XBotClient`` satisfies this structurally, so production passes it directly
    and a test can script the server without re-implementing the client.
    """

    async def list_providers(self) -> ProviderCatalog: ...
    async def select_provider(
        self, session_id: str, thread_id: str, name: str, model: str | None = None,
    ) -> ProviderSelectionResponse: ...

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


    async def change_workspace(
        self, session_id: str, directory: str, *, expected_workspace: str,
    ) -> SessionSummary: ...

    async def list_sessions(self, *, limit: int = 100, cursor: str | None = None, workspace_root: str | None = None) -> SessionListResponse: ...

    async def list_archived_sessions(self, *, limit: int = 100, cursor: str | None = None) -> WorkspaceSessionPageResponse: ...

    async def set_session_archived(self, session_id: str, archived: bool) -> ArchivedSessionsResponse: ...

    async def delete_session(self, session_id: str) -> DeleteSessionResponse: ...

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

    async def list_display_messages(self, session_id: str, thread_id: str, *, cursor: Cursor | None = None, limit: int = 50, before_id: str | None = None, after_id: str | None = None) -> DisplayHistoryPage: ...
    async def read_display_body(self, session_id: str, thread_id: str, message_id: str, *, field: str, offset: int = 0, limit: int = 4096) -> DisplayBodyPage: ...

    async def read_artifact(self, session_id: str, thread_id: str, artifact_id: str) -> bytes: ...

    async def update_pending_input(self, session_id: str, thread_id: str, message_id: str, *, action: Literal["edit", "remove", "steer", "next-step"], content: str = ""): ...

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
        delivery: InputDelivery | None,
        media: list[MediaInput],
        attachments: list[AttachmentInput],
    ) -> None: ...

    async def interrupt(self, session_id: str, thread_id: str) -> InterruptResponse: ...

    async def take_over_permission_review(
        self, session_id: str, thread_id: str, *, request_id: str | None = None,
    ) -> bool: ...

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
        answer: str | None = None,
        skip: bool = False,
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
    baseline_rebuilds: int = 2


class _EventSequenceGap(RuntimeError):
    pass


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
        self._baseline_rebuilds = 0
        self._archived: ThreadSummary | None = None
        self._switch_lock = asyncio.Lock()
        # Switching sessions moves the read loop onto another subscription. The
        # old one is idle, so it cannot be waited on for a frame to notice.
        self._restart = asyncio.Event()
        self._summary_refresh = asyncio.Event()

    @property
    def cursor(self) -> int:
        """The last applied sequence; the point a resubscription resumes from."""
        return self._cursor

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
        self._summary_refresh.set()

    # --- connect ------------------------------------------------------

    def _retry_delay(self, attempt: int) -> float:
        delays = self._config.reconnect_delays
        return delays[attempt] if attempt < len(delays) else self._config.watchdog_seconds

    def _transient(self, exc: Exception) -> bool:
        return isinstance(exc, self._CONNECTION_ERRORS) or (
            isinstance(exc, XBotClientError) and (
                exc.retryable or exc.status_code in {408, 429, 502, 503, 504}
            )
        )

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
            except (*self._CONNECTION_ERRORS, XBotClientError) as exc:
                if not self._transient(exc):
                    raise
                if attempt == 0:
                    self._emit(ConnectionChanged(Connection.DISCONNECTED, str(exc)))
                await self._sleep(self._retry_delay(attempt))
                attempt += 1
        raise asyncio.CancelledError

    async def connect(self, choose_workspace: WorkspaceChoice | None = None) -> OpenSessionResponse | ThreadSummary:
        """Handshake and adopt the session baseline.

        Raises whatever the server raised, after reporting it: the caller decides
        whether to retry, and the user sees that the connection failed.
        """
        self._emit(ConnectionChanged(Connection.CONNECTING))
        try:
            await self._hello()
            opened = await self._open_view(
                mode=self._config.mode,
                session_id=self._session_id or None,
                thread_id=self._thread_id,
                workspace_root=self._config.workspace_root,
                choose_workspace=choose_workspace,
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
        # The descriptor does not include the current turn status.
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
        jobs_error = None
        try:
            jobs = await self._backend.list_jobs(key.session_id, key.thread_id)
        except Exception as exc:
            jobs = JobListResponse(session_id=key.session_id, thread_id=key.thread_id)
            jobs_error = LocalNotice(
                notice_kind="jobs",
                text=f"Could not load background tasks: {exc}",
                level="warning",
            )
        self._attached_to(key.session_id, key.thread_id)
        self._archived = None
        self._cursor = opened.data.event_cursor
        self._emit(opened)
        self._emit(DisplayHistoryLoaded(page))
        for event in pending:
            self._emit(event)
        self._emit(jobs)
        if jobs_error is not None:
            self._emit(jobs_error)

    async def _open_view(
        self,
        *,
        mode: SessionMode,
        session_id: str | None,
        thread_id: str,
        workspace_root: str | None,
        choose_workspace: WorkspaceChoice | None = None,
    ) -> OpenSessionResponse | ThreadSummary:
        summary = (
            await self._backend.get_thread(session_id, thread_id)
            if mode == "resume" and session_id
            else None
        )
        if summary is not None and choose_workspace is not None:
            workspace_root = await choose_workspace(summary) or summary.workspace_root
            if workspace_root != summary.workspace_root:
                summary = await self._backend.get_thread(summary.session_id, summary.thread_id)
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
        choose_workspace: WorkspaceChoice | None = None,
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
                choose_workspace=choose_workspace,
            )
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

    async def respond_user_input(self, request_id: str, answer: str | None) -> None:
        await self._backend.respond_user_input(
            self._session_id,
            self._thread_id,
            request_id=request_id,
            answer=answer,
            skip=answer is None,
        )

    async def list_threads(self, *, cursor: str | None = None) -> ThreadListResponse:
        """One page of this session's threads for the picker."""
        return await self._backend.list_threads(self._session_id, cursor=cursor)

    async def list_sessions(self, *, cursor: str | None = None, workspace_root: str | None = None) -> SessionListResponse:
        """One page of sessions for the session picker."""
        return await self._backend.list_sessions(cursor=cursor, workspace_root=workspace_root)

    # --- reading ------------------------------------------------------

    async def run(self) -> None:
        """Read the event stream until stopped or out of recovery budget."""
        attempt = 0
        disconnected = False
        while not self._stopped:
            attachment = self._translator
            try:
                applied = await self._consume_once()
                if applied is not None and not self._stopped and (not applied or not self._config.reconnect_delays):
                    raise ConnectionError("Event stream closed. Reconnecting…")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._stopped:
                    return
                try:
                    rebuilt = await self._rebuild_baseline(exc, attachment)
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
                    if not self._config.reconnect_delays or not self._transient(exc):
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
            if applied is None:
                attempt = 0
                disconnected = False
                continue
            if disconnected:
                self._emit(ConnectionChanged(Connection.CONNECTED))
                disconnected = False
            attempt = 0
            await self._sleep(self._retry_delay(attempt))

    async def _consume_once(self) -> int | None:
        """Read one subscription until it ends, fails, or is restarted.

        The frame read races the restart signal, so a switch can interrupt an
        idle subscription. A restart returns None.
        """
        if self.archived:
            await self._restart.wait()
            self._restart.clear()
            return None
        applied = 0
        iterator = self._backend.stream_events(
            self._session_id, self._thread_id, after=self._cursor
        )
        async def consume() -> None:
            nonlocal applied
            async for frame in iterator:
                if self._stopped or self._restart.is_set():
                    break
                if self._apply(frame):
                    applied += 1
                    if frame.sequence:
                        self._baseline_rebuilds = 0
                    if (
                        frame.kind == "permission_review" and frame.payload.get("status") == "needs_human"
                        and frame.payload.get("thread_id") != frame.thread_id
                    ):
                        await self._refresh_delegated_approvals((frame.session_id, frame.thread_id))
                    if applied % 64 == 0:
                        await asyncio.sleep(0)

        read = asyncio.create_task(consume())
        restart = asyncio.create_task(self._restart.wait())
        try:
            done, _ = await asyncio.wait({read, restart}, return_when=asyncio.FIRST_COMPLETED)
            if restart in done or self._restart.is_set():
                self._restart.clear()
                return None
            read.result()
            return applied
        finally:
            for task in (read, restart):
                task.cancel()
            await asyncio.gather(read, restart, return_exceptions=True)
            await iterator.aclose()

    def _apply(self, frame: ServerEvent) -> bool:
        sequence = frame.sequence
        if sequence and sequence <= self._cursor:
            # Duplicated frames must not update counters twice.
            return False
        if sequence and self._cursor and sequence > self._cursor + 1:
            self._emit(
                StreamGapDetected(expected=self._cursor + 1, received=sequence)
            )
            raise _EventSequenceGap(
                f"Expected session event {self._cursor + 1}, received {sequence}"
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
        if frame.kind == "turn_ended" and not self.archived:
            self._summary_refresh.set()
        if sequence:
            self._cursor = sequence
        return True

    async def _rebuild_baseline(self, exc: BaseException, attachment: FrameTranslator) -> bool:
        async with self._switch_lock:
            if attachment is not self._translator:
                # The switch already installed a baseline after this stream failed.
                return True
            if not (
                isinstance(exc, _EventSequenceGap)
                or isinstance(exc, XBotClientError) and exc.code in {
                    CURSOR_EXPIRED, "thread_not_active", "invalid_session_event_cursor",
                }
            ):
                return False
            if self._baseline_rebuilds >= self._config.baseline_rebuilds:
                return False
            self._baseline_rebuilds += 1
            await self._open_view(
                mode="resume", session_id=self._session_id or None,
                thread_id=self._thread_id, workspace_root=None,
            )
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

    async def history_page(self, *, cursor: Cursor | None = None, before_id: str | None = None, after_id: str | None = None) -> DisplayHistoryPage:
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
            if not self._summary_refresh.is_set():
                timer = asyncio.create_task(self._sleep(self._config.watchdog_seconds))
                refresh = asyncio.create_task(self._summary_refresh.wait())
                try:
                    done, _ = await asyncio.wait((timer, refresh), return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    timer.cancel()
                    refresh.cancel()
                    await asyncio.gather(timer, refresh, return_exceptions=True)
            refreshed = self._summary_refresh.is_set()
            self._summary_refresh.clear()
            if self._stopped:
                return
            if self.archived:
                if await self._follow_archived_thread() and on_live is not None:
                    await on_live()
                await self._refresh_delegated_approvals((self._session_id, self._thread_id))
            elif refreshed or should_poll():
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
        delivery: InputDelivery | None,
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
            await self._backend.interrupt(self._session_id, self._thread_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._emit(InterruptFailed(message=f"Could not stop the task: {exc}"))
            return
        self._emit(InterruptSettled())

    async def take_over_permission_review(self, request_id: str | None) -> bool:
        if self.archived or not self._session_id:
            return False
        try:
            accepted = await self._backend.take_over_permission_review(
                self._session_id, self._thread_id, request_id=request_id,
            )
        except Exception as exc:
            if request_id is None and isinstance(exc, XBotClientError) and exc.status_code == 404:
                return False  # The server may have no permissions plugin.
            self._emit(LocalNotice(
                notice_kind="permission", level="error", text=f"Could not take over automatic review: {exc}",
            ))
            return True
        # A verdict can arrive just before Esc. Never cancel the turn on that key press.
        return accepted or request_id is not None


__all__ = ["SessionBackend", "TransportConfig", "TransportSession"]
