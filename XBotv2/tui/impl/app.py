"""The Textual app: widgets, keys, and lifecycle. No business decisions.

This module answers only "what is on screen and what does a key do". Everything
else -- what the status is, what an event means, when to redraw -- belongs to the
controller, the reducer, and the transport.

``TextualViewAdapter`` is the one place that knows both worlds. It renders the
models it is handed and owns the transcript's scroll position; it derives nothing.
"""

from __future__ import annotations

import asyncio
import subprocess
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
import os
import sys
from typing import ClassVar, Awaitable, Callable, Literal, Sequence

from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.widget import Widget
from textual.containers import Horizontal, Vertical
from textual import on
from textual.widgets import Button, Collapsible, Input, Static, TextArea
from XBotv2.client import XBotClientError
from XBotv2.session.api.contracts import ThreadSummary

from XBotv2.jobs.api.contracts import JobView
from XBotv2.interactions.api.models import UserInputRequest
from XBotv2.permissions.api.models import PermissionRequest, ToolPermission
from XBotv2.agentloop.api.models import PendingInputData
from XBotv2.commands.api.contracts import CommandDescription, CommandsPort, split_command_args
from XBotv2.core.api.artifacts import ArtifactKind
from XBotv2.tui.impl.attachments import load_image
from XBotv2.tui.impl.commands import CommandRegistry, ParsedCommand, format_command_help
from XBotv2.tui.impl.controller import TuiController
from XBotv2.core.api.domain import Cursor, InputDelivery
from XBotv2.core.api.file_io import run_file_io
from XBotv2.tui.impl.preferences import Submission, read_submissions, save_status_line, save_submissions
from XBotv2.tui.impl.events import ConnectionChanged, InteractionRequest, LocalNotice
from XBotv2.tui.impl.theme import TUI_CSS
from XBotv2.tui.impl.state import HistoryKnown, HistoryWindow, SessionState, display_timeline
from XBotv2.tui.impl.timeline import Delivery, UserEntry
from XBotv2.tui.impl.transport import (
    SessionBackend,
    TransportConfig,
)
from XBotv2.tui.impl.view.completion import CompletionPopup, CompletionPresenter
from XBotv2.tui.impl.view.palette import CommandPalette
from XBotv2.tui.impl.view.pickers import (
    filter_options,
    session_options,
    thread_options,
)
from XBotv2.tui.impl.view.selection import Option, SelectionPanel
from XBotv2.tui.impl.view.settings import SettingsPanel
from XBotv2.tui.impl.status import Connection, ServerTurn, derive, status_label
from XBotv2.tui.api.service import LocalSessionNavigation, TerminalDraft, resolve_local_workspace
from XBotv2.tui.impl.view.composer import Composer, ComposerModel, composer_can_submit
from XBotv2.tui.impl.view.blocks import ClampedBlock
from XBotv2.tui.impl.view.entries import block_choice, format_payload
from XBotv2.tui.impl.view.jobs import JobPanel
from XBotv2.tui.impl.view.interaction import InteractionInputPanel
from XBotv2.tui.impl.view.queue import QueuePanel
from XBotv2.tui.impl.view.status_bar import StatusBar, StatusLine, shortcut_hint, status_report
from XBotv2.tui.impl.view.status_setup import StatusLineSetup
from XBotv2.tui.impl.config import (
    DEFAULT_EXPANDED_BLOCK_LINES, DEFAULT_RENDER_INTERVAL, DEFAULT_STATUS_LINE, StatusLineItem,
)
from XBotv2.tui.impl.view.transcript import TranscriptScroll, TranscriptView

_SUBMISSION_HISTORY_CHARS = 1024 * 1024


@dataclass(slots=True)
class _InputHistory:
    scope: tuple[str, str]
    entries: list[tuple[str | UserEntry, bool]]
    position: int
    draft: str
    literal: bool
    cursor: tuple[int, int]
    older: Cursor | None
    seen: set[str]
    preceding: dict[str, list[tuple[str, bool]]]
    recalled_text: str | None = None
    recalled_cursor: tuple[int, int] | None = None

    def prepend(self, timeline) -> None:
        older = []
        for entry in timeline:
            if isinstance(entry, UserEntry) and entry.delivery is Delivery.ACCEPTED and entry.id not in self.seen:
                older.extend(self.preceding.pop(entry.id, ()))
                older.append((entry, True))
                self.seen.add(entry.id)
        self.entries[:0] = older
        self.position += len(older)


class TextualViewAdapter:
    """Renders the controller's models into the mounted widgets."""

    def __init__(
        self,
        *,
        transcript: TranscriptView,
        jump_to_bottom: Button,
        status: StatusBar,
        jobs: JobPanel,
        queue: QueuePanel,
        job_disclosure: Collapsible,
        panels: Horizontal,
        composer: Composer,
        present_interaction: Callable[[InteractionRequest | None], Awaitable[None]],
    ) -> None:
        self.transcript = transcript
        self.jump_to_bottom = jump_to_bottom
        self.status = status
        self.jobs = jobs
        self.queue = queue
        self.job_disclosure = job_disclosure
        self.panels = panels
        self.composer = composer
        self.present_interaction = present_interaction
        self.git_workspace = ""
        self.git_branch = ""

    async def render_transcript(
        self, state: SessionState | HistoryWindow, *, thinking: bool
    ) -> bool:
        changed = await self.transcript.render(state, thinking=thinking)
        self.update_transcript_navigation(state)
        return changed

    def can_jump_to_bottom(self, state: SessionState | HistoryWindow) -> bool:
        return (
            isinstance(state, HistoryWindow)
            or self.transcript.anchor is not None
            # Reading a disclosure pauses auto-follow even when all rows fit.
            or (not self.reader_at_end and not self.transcript.container.is_vertical_scroll_end)
        )

    def update_transcript_navigation(self, state: SessionState | HistoryWindow) -> None:
        self.jump_to_bottom.display = self.can_jump_to_bottom(state)

    @property
    def reader_at_end(self) -> bool:
        return self.transcript.reader_at_end

    def render_status(self, model: StatusLine) -> None:
        if model.workspace == self.git_workspace:
            model = replace(model, git_branch=self.git_branch)
        self.status.show(model)

    def render_jobs(self, jobs: Sequence[JobView]) -> None:
        self.jobs.show(jobs, width=self.jobs.size.width or 80)
        running = sum(job.state == "running" for job in jobs)
        queued = sum(job.state == "queued" for job in jobs)
        count = running + queued
        noun = "task" if count == 1 else "tasks"
        summary = f"{running} running · {queued} queued" if running and queued else (
            "running" if running else "queued"
        )
        self.job_disclosure.title = f"{count} background {noun} · {summary}"
        self._refresh_panels()

    def render_queue(self, items: Sequence[PendingInputData]) -> None:
        self.queue.show(items, width=self.queue.size.width or 80)
        self.queue.display = bool(items)

    def _refresh_panels(self) -> None:
        """One owner for the shared container: either panel may be showing.

        The job list remains an optional disclosure. Queued prompts are a
        separate visible list above the composer, so their content never hides
        behind a count-only summary.
        """
        jobs = self.jobs.rows > 0
        self.jobs.display = jobs
        self.job_disclosure.display = jobs
        self.panels.set_class(jobs, "visible")

    def render_composer(self, model: ComposerModel) -> None:
        self.composer.show(model)

    async def render_interaction(self, request: InteractionRequest | None) -> None:
        await self.present_interaction(request)

    async def page_older(self, state: SessionState | HistoryWindow) -> bool:
        return await self.transcript.page_older(state)

    async def page_newer(self, state: SessionState | HistoryWindow) -> bool:
        return await self.transcript.page_newer(state)

    def reveal_loaded_older(self, state: SessionState | HistoryWindow, boundary_id: str) -> None:
        self.transcript.reveal_loaded_older(state, boundary_id)

    async def go_to_tail(self, state: SessionState | HistoryWindow) -> None:
        await self.transcript.go_to_tail(state)


class TuiApp(App[None]):
    """The XBotv2 terminal UI."""

    TITLE = "XBotv2"
    CSS = TUI_CSS
    # Textual ships its own ctrl+p palette; the client's own catalogue owns that
    # binding, so the built-in one is turned off.
    ENABLE_COMMAND_PALETTE = False
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+c", "copy_or_quit", "Copy / quit", priority=True),
        Binding("ctrl+d", "quit", "Quit"),
        Binding("escape", "escape", "Back to bottom or interrupt", show=False),
        Binding("pageup", "older", "Older", show=False, priority=True),
        Binding("pagedown", "newer", "Newer", show=False, priority=True),
        Binding("ctrl+end", "live", "Return to live", show=False, priority=True),
        Binding("ctrl+p", "palette", "Commands"),
        Binding("alt+p", "pending_interaction", "Pending interaction", show=False),
        Binding("ctrl+t", "agents", "Agent threads"),
        Binding("ctrl+q", "queue_editor", "Edit queue", priority=True),
        Binding("ctrl+o", "expand_blocks", "Expand folded content", priority=True),
        Binding("question_mark", "shortcut_key", "Keyboard shortcuts", show=False, priority=True),
    ]

    def __init__(
        self,
        *,
        backend: SessionBackend,
        commands: CommandsPort,
        config: TransportConfig | None = None,
        workspace: str = "",
        startup_notice: str = "",
        model_warning: str = "",
        status_line: tuple[StatusLineItem, ...] = DEFAULT_STATUS_LINE,
        history_path: Path | None = None,
        status_line_path: Path | None = None,
        assistant_label: str = "Assistant",
        transcript_limit: int = 100,
        expanded_block_lines: int = DEFAULT_EXPANDED_BLOCK_LINES,
        render_interval: float = DEFAULT_RENDER_INTERVAL,
        new_input_id: Callable[[], str] | None = None,
        local_navigation: LocalSessionNavigation | None = None,
    ) -> None:
        # Textual selects its NO_COLOR filter during construction.
        super().__init__(ansi_color=True)
        self._backend = backend
        self._config = config or TransportConfig()
        self._workspace = workspace
        self._startup_notice = startup_notice
        self._model_warning = model_warning
        self._status_line = status_line
        self._status_line_path = status_line_path
        self.assistant_label = assistant_label
        self.transcript_limit = transcript_limit
        self.expanded_block_lines = expanded_block_lines
        self.render_interval = render_interval
        self._new_input_id = new_input_id
        self.local_session_navigation = local_navigation
        self.controller: TuiController | None = None
        self.view: TextualViewAdapter | None = None
        # The command catalogue is chrome, not session state: it describes what
        # the user can type, not what the session is.
        self.commands = CommandRegistry(commands)
        self.completion = CompletionPresenter(self.commands)
        self._tasks: list[asyncio.Task] = []
        self._presented_interaction_id: str | None = None
        self._active_interaction_screen: (
            SelectionPanel | InteractionInputPanel | None
        ) = None
        self._queue_edit: tuple[str, str, str, str] | None = None
        self._recalled_input_is_text = False
        self._history_path = history_path
        self._submissions: deque[Submission] = deque(read_submissions(history_path) if history_path else ())
        self._submission_chars = sum(len(text) for _, text, _, _ in self._submissions)
        self._input_history: _InputHistory | None = None
        self._active_panel = None
        self._suspended_settings: tuple[SettingsPanel, Widget | None] | None = None
        self._history_loading = False
        self._native_drafts: dict[tuple[str, str], TerminalDraft] = {}

    def _build_driver(self, headless, inline, mouse, size):
        if (
            sys.platform == "linux" and not headless and not os.environ.get("TEXTUAL_DRIVER")
            and sys.__stdin__.isatty() and sys.__stderr__.isatty()
        ):
            from textual import constants
            from XBotv2.tui.impl.terminal_driver import LinuxInlineTerminalDriver, LinuxTerminalDriver

            driver = LinuxInlineTerminalDriver if inline else LinuxTerminalDriver
            self._driver = driver(self, debug=constants.DEBUG, mouse=mouse, size=size)
            return self._driver
        return super()._build_driver(headless, inline, mouse, size)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "shortcut_key":
            composer = self.query_one_optional("#composer", Composer)
            return (self._active_panel is None and self._queue_edit is None
                    and composer is not None and not composer.text)
        if self._active_panel is not None:
            if action == "expand_blocks":
                return self._active_panel is self._active_interaction_screen
            if action in {"older", "newer", "live"}:
                return False
        return super().check_action(action, parameters)

    @property
    def workspace(self) -> str:
        """The workspace label shown in the status line."""
        if self.controller is not None and self.controller.state.thread is not None:
            return self.controller.state.thread.workspace_root or self._workspace
        return self._workspace

    @property
    def transport_config(self) -> TransportConfig:
        """How this app was told to attach; read-only, for diagnostics and tests."""
        return self._config

    @property
    def background_tasks(self) -> tuple[asyncio.Task, ...]:
        """The tasks this app started; empty after shutdown."""
        return tuple(self._tasks)

    def compose(self) -> ComposeResult:
        with Vertical(id="transcript-frame"):
            yield TranscriptScroll(id="transcript")
            jump = Button("↓ Jump to bottom", id="jump-to-bottom", compact=True)
            jump.can_focus = False
            yield jump
        yield Vertical(id="inline-panel")
        yield Vertical(id="overlay-panel")
        yield QueuePanel(id="queue")
        with Horizontal(id="panels"):
            yield Collapsible(
                JobPanel(id="jobs"), title="Background tasks", id="job-panel",
                collapsed=True, collapsed_symbol="▸", expanded_symbol="▾",
            )
        yield CompletionPopup(id="completion", registry=self.commands)
        yield Composer(
            id="composer", on_submit=self._submit, completion=self.completion,
            on_history=self._move_input_history,
        )
        with Horizontal(id="bottom-bar"):
            yield StatusBar(items=self._status_line, id="status")
            yield Static(shortcut_hint(), id="shortcut-hint")

    async def on_mount(self) -> None:
        transcript = self.query_one("#transcript", TranscriptScroll)
        self.view = TextualViewAdapter(
            transcript=TranscriptView(
                transcript,
                limit=self.transcript_limit,
                expanded_block_lines=self.expanded_block_lines,
                assistant_label=self.assistant_label,
                body_reader=lambda session, thread, message, field, offset, limit=4096: self._backend.read_display_body(session, thread, message, field=field, offset=offset, limit=limit),
            ),
            jump_to_bottom=self.query_one("#jump-to-bottom", Button),
            status=self.query_one("#status", StatusBar),
            jobs=self.query_one("#jobs", JobPanel),
            queue=self.query_one("#queue", QueuePanel),
            job_disclosure=self.query_one("#job-panel", Collapsible),
            panels=self.query_one("#panels", Horizontal),
            composer=self.query_one("#composer", Composer),
            present_interaction=self._present_interaction,
        )
        self.controller = TuiController(
            self._backend,
            view=self.view,
            config=self._config,
            workspace=self._workspace,
            new_input_id=self._new_input_id,
        )
        self.watch(transcript, "scroll_y", self._update_transcript_navigation, init=False)
        # Textual publishes the virtual size before the viewport has settled.
        self.watch(transcript, "virtual_size", lambda: self.call_after_refresh(self._update_transcript_navigation), init=False)
        completion = self.query_one("#completion", CompletionPopup)
        self.completion.attach(completion)
        completion.on_choose = self._choose_completion
        self.query_one("#composer", Composer).focus()
        navigation = self.local_session_navigation
        if navigation is not None and navigation.draft is not None:
            draft = navigation.draft
            self.view.composer.load_text(draft.text)
            self._recalled_input_is_text = draft.literal
            for attachment in draft.attachments:
                self.controller.attach(attachment)
        self._tasks.append(
            asyncio.create_task(
                self.controller.flush_loop(self.render_interval),
                name="tui-render",
            )
        )
        if self._startup_notice:
            self.controller.dispatch(
                LocalNotice(notice_kind="recovery", text=self._startup_notice, level="warning")
            )
        connect = asyncio.create_task(self._boot(), name="tui-connect")
        self._tasks.append(connect)
        connect.add_done_callback(self._tasks.remove)

    async def _boot(self) -> None:
        assert self.controller is not None
        if self._model_warning:
            self.controller.dispatch(
                ConnectionChanged(
                    Connection.DISCONNECTED, self._model_warning, model_unavailable=True
                )
            )
            self.controller.dispatch(
                LocalNotice(
                    notice_kind="model",
                    text=f"{self._model_warning} Use /settings, then {self._reload_instruction()}.",
                    level="warning",
                )
            )
            await self.controller.flush()
            return
        try:
            navigation = self.local_session_navigation
            launch = navigation.launch_workspace if navigation is not None else None
            choose = partial(self._choose_resume_workspace, launch) if launch is not None else None
            await self.controller.connect(choose)
        except Exception:  # noqa: BLE001 — the reason must be readable, not a traceback
            # ``connect`` has already reported the failure as a visible error and
            # a DISCONNECTED state (the controller flushes in a ``finally``). A
            # client that cannot attach stays up: the user needs the reason on the
            # screen they are looking at (and to be able to run /exit), not a
            # traceback out of the alternate screen. The local renderer stays
            # active for settings, drafts and client commands.
            if self._can_reload_runtime():
                self._notify("runtime", "Use /reload to apply local configuration changes.")
            return
        await self._adopt_commands()
        self._start_connection_tasks()

    def _start_connection_tasks(self) -> None:
        assert self.controller is not None
        if any(task.get_name() == "tui-read" and not task.done() for task in self._tasks):
            return
        for task in self._tasks:
            if task.get_name() == "tui-watch":
                task.cancel()
        self._tasks.extend(
            [
                asyncio.create_task(self.controller.run(), name="tui-read"),
                asyncio.create_task(self.controller.watch(self._adopt_commands), name="tui-watch"),
            ]
        )

    async def on_unmount(self) -> None:
        if self.controller is not None:
            self.controller.stop()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    def merge_commands(self, catalog: Sequence[CommandDescription]) -> None:
        """Adopt the server's command catalogue."""
        self.commands.merge(catalog)

    async def _adopt_commands(self) -> None:
        """Ask the server what it offers for the attached thread.

        Server commands are discovered, never listed here: the catalogue decides
        what the user can type, so a plugin that adds a command needs no client
        change. A thread or session switch re-reads it, because the answer is
        per attached thread.
        """
        if self.controller is None:
            return
        state = self.controller.state
        identity = state.session_id, state.thread_id
        try:
            catalog = await self.controller.transport.list_commands()
        except Exception as exc:  # noqa: BLE001 — the user must see why discovery failed
            if identity == (state.session_id, state.thread_id):
                self._notify("command", f"Could not list server commands: {exc}")
            return
        if identity == (state.session_id, state.thread_id):
            self.merge_commands(catalog)
            if "git-branch" in self._status_line:
                await self._status_with_branch()

    @on(TextArea.Changed)
    def _composer_changed(self, event: TextArea.Changed) -> None:
        if self.view is not None and event.text_area is self.view.composer.input:
            text = event.text_area.text
            if not text:
                self._recalled_input_is_text = False
            history = self._input_history
            if self._recalled_input_is_text or (history is not None and text == history.recalled_text):
                self.completion.dismiss()
            else:
                self.completion.refresh(text)

    def _choose_completion(self, index: int) -> None:
        assert self.view is not None
        composer = self.view.composer.input
        composer.choose_completion(index)
        composer.focus()

    # --- actions ------------------------------------------------------

    async def _submit(
        self, text: str, delivery: InputDelivery | None
    ) -> None:
        """A slash command is the client's to run; anything else is a message.

        The client commands keep working in a read-only view (that is how the
        user leaves one); a message does not, and saying so is the difference
        between a rule and a silently swallowed keystroke.
        """
        if self.controller is None:
            self.query_one("#composer", Composer).load_text(text)
            return
        if self._queue_edit is not None:
            session, thread, message_id, draft = self._queue_edit
            if (session, thread) != (self.controller.state.session_id, self.controller.state.thread_id) or self.controller.state.read_only:
                self.view.composer.load_text(text)
                self._notify("queue", "Thread changed; your edit is preserved. Esc cancels editing.")
                return
            try:
                await self._backend.update_pending_input(session, thread, message_id, action="edit", content=text)
            except Exception as exc:
                self.view.composer.load_text(text)
                self._notify("queue", f"Could not save queued input: {exc}. Your edit is preserved.")
                return
            self._queue_edit = None
            self.view.composer.set_queue_editing(False)
            self.view.composer.load_text(draft)
            return
        literal = self._recalled_input_is_text
        self._input_history = None
        parsed = None if literal else self.commands.parse(text)
        state = self.controller.state
        scope = state.session_id, state.thread_id
        if parsed is None:
            if self.controller.state.facts.connection is not Connection.CONNECTED:
                self.view.composer.load_text(text)
                self._notify("composer", "Waiting for the connection. Your draft is preserved.")
                return
            if not composer_can_submit(self.controller.composer_model(), text=text):
                self._notify(
                    self.composer_refusal_kind(),
                    self.composer_refusal(),
                )
                return
            self._recalled_input_is_text = False
            identity = await self.controller.submit(text, delivery=delivery)
            await self._remember_submission(scope, text, literal, identity)
            return
        identity = await self._run_command(parsed, delivery=delivery)
        await self._remember_submission(scope, text, False, identity)

    async def _remember_submission(
        self, scope: tuple[str, str], text: str, literal: bool, identity: str | None,
    ) -> None:
        size = len(text)
        if size > _SUBMISSION_HISTORY_CHARS or not text.strip():
            return
        while self._submissions and (
            len(self._submissions) >= 100 or self._submission_chars + size > _SUBMISSION_HISTORY_CHARS
        ):
            _, evicted, _, _ = self._submissions.popleft()
            self._submission_chars -= len(evicted)
        self._submissions.append((scope, text, literal, identity))
        self._submission_chars += size
        await self._save_history()

    async def _save_history(self) -> None:
        if self._history_path:
            try:
                await run_file_io(save_submissions, self._history_path, tuple(self._submissions))
            except OSError as exc:
                self._notify("history", f"Could not save command history: {exc}", level="warning")

    def composer_refusal_kind(self) -> str:
        return "thread" if self.controller is not None and self.controller.state.read_only else "composer"

    def composer_refusal(self) -> str:
        if self.controller is not None and self.controller.state.read_only:
            return "This is a read-only thread view; only commands run here."
        return "There is nothing to send."

    async def _run_command(
        self, parsed: ParsedCommand, *, delivery: InputDelivery | None,
    ) -> str | None:
        if parsed.description is None:
            self._notify("command", f"Unknown command: {parsed.raw}")
            return
        # Not one of ours. The catalogue says who runs it, so the client never
        # guesses: a prompt command is a prompt template and belongs on the
        # message endpoint; anything else is one command line for the server.
        kind = parsed.description.kind
        if kind == "client":
            command = self.commands.client_command(parsed.name)
            if command is None or command.handler is None:
                self._notify("command", f"Client command /{parsed.name} is unavailable.")
                return
            result = await command.handler(parsed.args)
            if result.message:
                self._notify(
                    parsed.name, result.message,
                    level="error" if result.status == "error" else "info",
                )
            return
        if kind == "prompt":
            assert self.controller is not None
            return await self.controller.submit(parsed.raw, delivery=delivery)
        assert self.controller is not None
        state = self.controller.state
        if not parsed.args and parsed.name in {"provider", "model"}:
            await self._choose_model_route(parsed.name == "provider")
            return
        self.run_worker(
            self._run_server_command(parsed, (state.session_id, state.thread_id)),
            name="tui-server-command",
        )

    async def _choose_model_route(self, providers: bool) -> None:
        assert self.controller is not None
        state = self.controller.state
        identity = state.session_id, state.thread_id
        kind = "provider" if providers else "model"
        try:
            catalog = await self._backend.list_providers()
        except Exception as error:
            self._notify(kind, str(error), level="error")
            return
        routes = {}
        options = []
        for provider in catalog.providers:
            for model in (None,) if providers else provider.models:
                key = provider.name if model is None else f"{provider.name}/{model.model}"
                routes[key] = (provider.name, model.model if model is not None else None)
                detail = (
                    f"Default model · {provider.default_model}" if model is None else
                    f"{model.max_context_tokens:,} context tokens"
                )
                options.append(Option(key, key, detail))
        if not options:
            self._notify(kind, "No configured options. Use /settings to add a provider.", level="warning")
            return
        if identity != (state.session_id, state.thread_id):
            return

        async def select(key: str) -> None:
            if identity != (state.session_id, state.thread_id):
                return
            try:
                selected = await self._backend.select_provider(*identity, *routes[key])
            except Exception as error:
                self._notify(kind, str(error), level="error")
                return
            if identity == (state.session_id, state.thread_id):
                self._notify(kind, f"Using {selected.provider}/{selected.model}")

        await self._show_panel(
            self._selection_screen(
                f"Choose a {kind}", options,
                initial_value=state.provider if providers else f"{state.provider}/{state.model}",
                show_selected_detail=True,
            ),
            callback=lambda key: self._chosen(key, select), inline=True,
        )

    async def _run_server_command(self, parsed: ParsedCommand, identity: tuple[str, str]) -> None:
        assert self.controller is not None
        state = self.controller.state
        if identity != (state.session_id, state.thread_id):
            return
        try:
            result = await self.controller.transport.run_command(f"/{parsed.name} {parsed.args}".strip())
        except Exception as exc:  # noqa: BLE001 — a failed command must be visible
            if identity == (state.session_id, state.thread_id):
                self._notify(parsed.name, f"/{parsed.name} failed: {exc}", level="error")
            return
        if identity != (state.session_id, state.thread_id):
            return
        message = result.message.strip()
        if not message:
            message = f"/{parsed.name}: no output"
        self._notify(parsed.name, message, level="error" if result.status == "error" else "info")
        if result.status == "ok" and {"commands", "thread", "agents"} & set(result.effects):
            await self._adopt_commands()
        if result.status == "ok" and "thread" in result.effects and identity == (
            state.session_id, state.thread_id
        ):
            await self.controller.transport.watchdog_once()

    def _notify(self, kind: str, text: str, *, level: str = "info") -> None:
        if self.controller is not None:
            self.controller.dispatch(LocalNotice(notice_kind=kind, text=text, level=level))

    @staticmethod
    def _selection_screen(
        title: str,
        options: Sequence[Option],
        *,
        searchable: bool = True,
        description: str = "",
        hint: str = "",
        compact: bool = False,
        cancel_value: str | None = None,
        initial_value: str | None = None,
        placeholder: str = "Filter",
        show_selected_detail: bool = False,
        option_action: tuple[str, Callable[[str], None]] | None = None,
        page: bool = False, links: Sequence[Option] = (),
    ) -> SelectionPanel:
        choices = tuple(options)
        return SelectionPanel(
            title,
            choices,
            search=(lambda query: filter_options(choices, query)) if searchable else None,
            placeholder=placeholder,
            description=description,
            hint=hint,
            compact=compact,
            cancel_value=cancel_value,
            initial_value=initial_value,
            show_selected_detail=show_selected_detail,
            option_action=option_action, page=page, links=links,
        )

    async def _close_panel(self, panel) -> None:
        if self._active_panel is panel:
            self._active_panel = None
            panel.on_result = None
            with self.batch_update():
                panel.parent.display = False
                self.query_one("#composer", Composer).display = True
                self.screen.set_focus(self.query_one("#composer", Composer).input, scroll_visible=False)
                await panel.remove()

    async def _show_panel(self, panel, callback, *, inline: bool = False) -> None:
        if (self._active_panel is not None
                and self._active_panel is self._active_interaction_screen
                and panel is not self._active_interaction_screen):
            self._notify("interaction", "Respond to the current request first.")
            return
        if isinstance(self._active_panel, SettingsPanel) and self._active_panel.has_draft:
            self._suspend_settings(self._active_panel)
        elif self._active_panel is not None:
            await self._close_panel(self._active_panel)
        container = self.query_one("#inline-panel" if inline else "#overlay-panel", Vertical)
        self._active_panel = panel

        def finish(value) -> None:
            async def close_and_apply() -> None:
                if self._active_panel is not panel:
                    return
                if isinstance(panel, SettingsPanel) and panel.has_draft:
                    self._suspend_settings(panel)
                    return
                await self._close_panel(panel)
                callback(value)
            self.run_worker(close_and_apply(), exclusive=False, name="tui-panel-result")

        panel.on_result = finish
        with self.batch_update():
            interacting = panel is self._active_interaction_screen
            container.set_class(interacting, "interacting")
            self.query_one("#composer", Composer).display = not interacting
            container.display = True
            await container.mount(panel)

    def _suspend_settings(self, panel: SettingsPanel) -> None:
        self._suspended_settings = (panel, self.focused)
        self._active_panel = None
        panel.display = False
        panel.parent.display = False
        self.query_one("#composer", Composer).focus()

    async def _resume_settings(self) -> SettingsPanel | None:
        if self._suspended_settings is None:
            return None
        if self._active_panel is not None:
            await self._close_panel(self._active_panel)
        panel, previous_focus = self._suspended_settings
        self._suspended_settings = None
        self._active_panel = panel
        panel.parent.display = True
        panel.display = True
        if previous_focus is not None and previous_focus.is_mounted:
            self.call_after_refresh(previous_focus.focus)
        return panel

    def _has_settings_draft(self) -> bool:
        active = self._active_panel
        return (isinstance(active, SettingsPanel) and active.has_draft) or (
            self._suspended_settings is not None and self._suspended_settings[0].has_draft
        )

    async def _present_interaction(
        self, request: InteractionRequest | None, *, custom_answer: bool = False,
    ) -> None:
        """Focus the first blocking request or open its answer editor."""
        if request is None:
            self._presented_interaction_id = None
            active = self._active_interaction_screen
            self._active_interaction_screen = None
            if active is not None and self._active_panel is active:
                await self._close_panel(active)
            return
        if custom_answer:
            if (
                not isinstance(request, UserInputRequest)
                or self.controller is None
                or self.controller.pending_interaction() != request
            ):
                return
            screen = InteractionInputPanel(request.question, source=request.source)
        else:
            if request.interaction_id == self._presented_interaction_id:
                return
            screen = self._interaction_screen(request)
            if screen is None:
                return
        self._presented_interaction_id = request.interaction_id
        self._active_interaction_screen = screen
        await self._show_panel(
            screen, lambda value: self._interaction_chosen(request, screen, value), inline=True,
        )

    async def action_pending_interaction(self) -> None:
        if self.controller is None or self._active_interaction_screen is not None:
            return
        request = self.controller.pending_interaction()
        if request is not None:
            self._presented_interaction_id = None
            await self._present_interaction(request)

    def _interaction_chosen(
        self, request: InteractionRequest, panel: SelectionPanel | InteractionInputPanel, value: str | None,
    ) -> None:
        self._active_interaction_screen = None
        if isinstance(request, UserInputRequest) and isinstance(panel, SelectionPanel) and value is not None:
            if value == "custom":
                self.run_worker(
                    self._present_interaction(request, custom_answer=True), name="tui-custom-answer",
                )
                return
            value = value.removeprefix("choice:")
        if value is not None or isinstance(request, UserInputRequest):
            self.run_worker(
                self._resolve_interaction(request, value),
                exclusive=False,
                name="tui-interaction",
            )

    async def _resolve_interaction(
        self, request: InteractionRequest, value: str | None,
    ) -> None:
        if self.controller is None:
            return
        try:
            if isinstance(request, PermissionRequest):
                if value == "deny":
                    await self.controller.respond_permission(
                        request.interaction_id, "deny"
                    )
                elif value is not None:
                    await self.controller.respond_permission(
                        request.interaction_id, "allow", value
                    )
            elif isinstance(request, UserInputRequest):
                await self.controller.respond_user_input(
                    request.interaction_id, value
                )
        except Exception as exc:  # noqa: BLE001 — retry stays in the panel
            if self._presented_interaction_id == request.interaction_id:
                self._presented_interaction_id = None
            self._notify(
                "interaction",
                f"Could not respond to {request.interaction_id}: {exc}",
            )


    def _interaction_screen(
        self,
        request: InteractionRequest,
    ) -> SelectionPanel | InteractionInputPanel | None:
        """Build presentation from the request's public typed shape.

        ``PermissionRequest`` is the one protocol for every approval — a
        gated tool call, a sandbox escape, a sandbox resource — so it has
        one rendering: the subject, its arguments, why it was raised, and
        which code path raised it. Nothing branches on the subject kind.
        """
        if isinstance(request, PermissionRequest):
            return self._permission_screen(request)
        if isinstance(request, UserInputRequest) and request.options:
            return SelectionPanel(
                "Question",
                tuple(
                    Option(f"choice:{option.label}", option.label, option.description)
                    for option in request.options
                ) + (Option("custom", "Write your own answer"),),
                description=(
                    f"{request.question}\nRequested by {request.source}"
                    if request.source
                    else request.question
                ),
                hint="↑↓ choose · Enter confirm · Esc skip",
                compact=True,
                close_label="Skip",
            )
        if isinstance(request, UserInputRequest):
            return InteractionInputPanel(request.question, source=request.source)
        return None

    def _permission_screen(
        self, request: PermissionRequest,
    ) -> SelectionPanel:
        """One prompt for every permission request, whatever raised it."""
        if isinstance(request.subject, ToolPermission):
            subject = request.subject.tool_call.name
            arguments = request.subject.tool_call.args
        else:
            subject = request.subject.tool
            arguments = request.subject.params
        lines = [f"Tool: {subject}"]
        if self.controller is not None:
            origin = self.controller.state.delegated_approvals.get(request.interaction_id)
            if origin is not None:
                lines.insert(0, f"Requesting thread: {origin[0]}")
        if arguments and isinstance(command := arguments.get("command"), str):
            lines.append(f"$ {command}")
            arguments = {key: value for key, value in arguments.items() if key != "command"}
        if request.reason != f"Permission approval required for tool: {subject}.":
            lines.append(request.reason)
        if request.review_reason:
            lines.append(f"Auto-review · {request.review_reason}")
        payload = format_payload(arguments) if arguments else ""
        details = ClampedBlock(
            payload, label="Arguments", always_show_label=True,
            always_collapsible=True, preview_lines=0,
            max_lines=self.expanded_block_lines, limit_expanded=True,
        ) if payload else None
        return SelectionPanel(
            "Run outside sandbox" if request.approval_kind == "sandbox_escape" else "Permission required",
            (
                Option("once", "Allow once"),
                Option("session", request.session_scope_label or "Allow for this session"),
                Option("deny", "Deny"),
            ),
            description="\n".join(lines),
            details=details,
            hint="↑↓ choose · Enter confirm · Esc deny",
            compact=True,
            cancel_value="deny",
        )

    async def _cmd_help(self, raw_args: str) -> None:
        try:
            args = split_command_args(raw_args)
        except ValueError as error:
            self._notify("help", str(error))
            return
        if len(args) > 1:
            self._notify("help", "Usage: /help [command]")
            return
        if args:
            spec = self.commands.resolve(args[0])
            if spec is None:
                name = args[0].lstrip("/")
                self._notify(
                    "help",
                    f"Unknown command: /{name}\nUse /help to list available commands.",
                )
                return
            self._notify("help", format_command_help(spec))
            return
        lines = [
            f"{spec.slash}  {spec.description}"
            for name in self.commands.names()
            for spec in [self.commands.get(name)]
            if spec is not None
        ]
        self._notify("help", "\n".join(lines))

    async def action_shortcut_key(self) -> None:
        await self.action_shortcuts()

    async def action_shortcuts(self) -> None:
        if self._active_panel is not None:
            return
        await self._show_panel(
            self._selection_screen(
                "Keyboard shortcuts", (), searchable=False,
                description=(
                    "Compose\n"
                    "Enter          Send\n"
                    "Shift+Enter    New line · Alt+J\n"
                    "Ctrl+Enter     Steer · Alt+S\n"
                    "Alt+N          Send next step\n"
                    "Tab            Queue while running\n"
                    "↑↓             History at editor edge\n"
                    "/              Commands · Tab inserts\n\n"
                    "Conversation\n"
                    "Esc            Bottom, then interrupt\n"
                    "Ctrl+End       Live output\n"
                    "PgUp/PgDn      Scroll\n"
                    "Ctrl+O         Expand or fold details\n"
                    "Ctrl+P         Commands\n"
                    "Ctrl+T         Threads\n"
                    "Ctrl+Q         Input queue\n"
                    "Alt+P          Pending request\n"
                    "Esc            Take over auto-review\n"
                    "Ctrl+C         Copy selection or quit\n"
                    "Ctrl+D         Quit\n\n"
                    "Sessions and threads\n"
                    "d              Manage session\n"
                    "s              Stop thread\n"
                    "/              Filter list\n"
                    "Enter          Select or confirm\n"
                    "Esc            Leave filter or close\n\n"
                    "Settings\n"
                    "Ctrl+O         YAML nodes\n"
                    "Ctrl+F         Find\n"
                    "Ctrl+G         Review changes\n"
                    "Ctrl+S         Save\n"
                    "Ctrl+D         Discard\n"
                    "Esc            Back\n\n"
                    "YAML nodes\n"
                    "e / d          Edit / remove\n"
                    "a              Add item\n"
                    "m / M          Add key / sibling\n"
                    "Alt+↑/↓        Move list item"
                ),
                hint="PgUp/PgDn scroll · Esc close",
            ), callback=lambda _: None,
        )

    async def _choose_catalog(
        self, *, title: str, load, rows, select, current: str,
        filters: tuple[str, str], resource: str, notice_kind: str,
        page_view: bool = False, links: Sequence[Option] = (),
        option_action: tuple[str, str, Callable[[str], Awaitable[None]]] | None = None,
    ) -> None:
        default_filter, paged_filter = filters

        async def show_page(cursor: str | None = None) -> None:
            try:
                page = await load(cursor=cursor)
            except Exception as exc:  # noqa: BLE001 — the user must see the failure
                self._notify(notice_kind, f"Could not list {resource}: {exc}")
                return
            options = list(rows(page, current=current))
            navigation = {}
            if page.previous_cursor is not None:
                navigation["\0previous"] = page.previous_cursor
                options.insert(0, Option(value="\0previous", label="← Previous page"))
            if page.next_cursor is not None:
                navigation["\0next"] = page.next_cursor
                options.append(Option(value="\0next", label="Next page →"))
            if not options and not page_view:
                self._notify(title.lower(), f"Nothing to choose from in {title.lower()}.")
                return

            async def apply(value: str) -> None:
                if value in navigation:
                    await show_page(navigation[value])
                else:
                    await select(value)

            def act(value: str) -> None:
                if option_action is not None and not value.startswith("\0"):
                    self._chosen(value, option_action[2])

            hint = "↑↓ move · Enter select · Esc close"
            if option_action is not None:
                key, label, _ = option_action
                hint = f"Enter Open  {key} {label.title()}  / Filter"
            await self._show_panel(
                self._selection_screen(
                    title, options, initial_value=current,
                    placeholder=paged_filter if navigation else default_filter,
                    show_selected_detail=True, hint=hint, page=page_view, links=links,
                    option_action=(option_action[0], act) if option_action is not None else None,
                ),
                callback=lambda value: self._chosen(value, apply), inline=not page_view,
            )

        await show_page()

    def _chosen(self, value, apply) -> None:
        if value is not None:
            self.run_worker(apply(value), exclusive=False, name="tui-choose")

    async def _cmd_session(self, args: str) -> None:
        assert self.controller is not None
        current = self.controller.state.session_id
        command, _, target = args.strip().partition(" ")
        target = target.strip()
        if command in {"archive", "restore", "delete"}:
            await self._change_session(command, target or current)
        elif command in {"archived", "all"} and not target:
            await self._choose_sessions(archived=command == "archived", all_workspaces=True)
        elif command and not target:
            await self._switch_session(command)
        elif command:
            self._notify("session", "Usage: /session [session-id | all | archived | (archive|restore|delete) [session-id]]")
        else:
            await self._choose_sessions()

    async def _choose_sessions(self, *, archived: bool = False, all_workspaces: bool = False) -> None:
        assert self.controller is not None
        workspace = None if all_workspaces or archived else self.workspace or None
        title = "Archived sessions" if archived else "Sessions"
        if workspace:
            title += f" · {Path(workspace).name or workspace}"
        targets = []
        if archived:
            targets.append(Option("\0sessions", "Back to sessions"))
        else:
            if self.workspace:
                targets.append(Option("\0scope", "All workspaces" if workspace else "Current workspace"))
            targets.append(Option("\0archived", "Archived"))

        async def actions(value: str) -> None:
            await self._choose_session_action(value, archived=archived)

        async def select(value: str) -> None:
            if value == "\0sessions":
                await self._choose_sessions()
            elif value == "\0archived":
                await self._choose_sessions(archived=True)
            elif value == "\0scope":
                await self._choose_sessions(all_workspaces=bool(workspace))
            elif archived:
                await actions(value)
            else:
                await self._switch_session(value)

        await self._choose_catalog(
            title=title,
            load=self._backend.list_archived_sessions if archived else partial(self.controller.transport.list_sessions, workspace_root=workspace),
            rows=lambda page, *, current: session_options(page.sessions, current=current),
            page_view=True, links=targets,
            select=select, current=self.controller.state.session_id,
            filters=("Filter by title, ID or workspace", "Filter this page by title, ID or workspace"),
            resource=title.lower(), notice_kind="session", option_action=("d", "manage", actions),
        )

    async def _choose_session_action(self, session_id: str, *, archived: bool) -> None:
        change = Option("restore", "Restore to workspace") if archived else Option("archive", "Archive")
        await self._show_panel(
            self._selection_screen(
                session_id, (change, Option("delete", "Delete permanently")),
                searchable=False, compact=True,
            ),
            callback=lambda value: self._chosen(value, lambda action: self._change_session(action, session_id)),
            inline=True,
        )

    async def _change_session(self, action: str, session_id: str) -> None:
        if not session_id:
            self._notify("session", "Choose a saved session first.", level="warning")
            return
        assert self.controller is not None
        if action == "delete":
            await self._show_panel(
                self._selection_screen(
                    f"Delete {session_id} permanently?",
                    (Option("cancel", "Cancel"), Option("delete", "Delete session and all its threads")),
                    initial_value="cancel", searchable=False, compact=True,
                ),
                callback=lambda value: self._chosen(value, partial(self._confirm_session_delete, session_id)),
                inline=True,
            )
            return
        try:
            await self._backend.set_session_archived(session_id, action == "archive")
        except Exception as exc:  # noqa: BLE001 — surface server and transport failures
            self._notify("session", f"Could not {action} {session_id}: {exc}", level="warning")
            return
        verb = "Archived" if action == "archive" else "Restored"
        self._notify("session", f"{verb} {session_id}")

    async def _confirm_session_delete(self, session_id: str, choice: str) -> None:
        if choice != "delete":
            return
        assert self.controller is not None
        if self.controller.state.session_id == session_id:
            await self._switch_session("", workspace=Path(self.workspace or Path.cwd()))
            if self.controller.state.session_id == session_id:
                return
        try:
            await self._backend.delete_session(session_id)
        except Exception as exc:  # noqa: BLE001 — surface server and transport failures
            self._notify("session", f"Could not delete {session_id}: {exc}", level="warning")
            return
        for key in [key for key in self._native_drafts if key[0] == session_id]:
            del self._native_drafts[key]
        self._submissions = deque(item for item in self._submissions if item[0][0] != session_id)
        self._submission_chars = sum(len(text) for _, text, _, _ in self._submissions)
        await self._save_history()
        self._notify("session", f"Deleted {session_id}")

    async def _choose_resume_workspace(self, current: Path, summary: ThreadSummary) -> str:
        saved = summary.workspace_root
        if not saved or Path(saved) == current:
            return saved
        choice = asyncio.get_running_loop().create_future()
        await self._show_panel(
            self._selection_screen(
                "Choose the session workspace",
                (Option("saved", "Keep the saved workspace", saved),
                 Option("current", "Use the current directory", str(current))),
                searchable=False, compact=True, initial_value="saved", cancel_value="saved",
                show_selected_detail=True,
            ),
            callback=choice.set_result,
            inline=True,
        )
        if await choice != "current":
            return saved
        changed = await self._backend.change_workspace(
            summary.session_id, str(current), expected_workspace=saved,
        )
        return changed.workspace_root

    async def _cmd_pwd(self, args: str) -> None:
        if args.strip():
            self._notify("workspace", "Usage: /pwd", level="warning")
        elif self.workspace:
            self._notify("workspace", self.workspace)
        else:
            self._notify("workspace", "No session workspace is available.", level="warning")

    async def _cmd_cd(self, args: str) -> None:
        try:
            parts = split_command_args(args)
        except ValueError as error:
            self._notify("workspace", str(error), level="warning")
            return
        if len(parts) != 1 or not parts[0]:
            self._notify("workspace", "Usage: /cd <directory>", level="warning")
            return
        assert self.controller is not None
        state = self.controller.state
        if state.thread is None or state.facts.connection is not Connection.CONNECTED:
            self._notify("workspace", "Connect to a session before changing its directory.", level="warning")
            return
        if state.read_only:
            self._notify("workspace", "Return to the main thread before changing its directory.", level="warning")
            return
        if self._local_handoff_draft("changing the session workspace") is None:
            return

        async def change(summary: ThreadSummary) -> str:
            changed = await self._backend.change_workspace(
                summary.session_id, parts[0], expected_workspace=summary.workspace_root,
            )
            return changed.workspace_root

        try:
            await self.controller.switch_session(
                state.session_id, state.thread_id, choose_workspace=change,
            )
        except (OSError, ValueError, RuntimeError, XBotClientError) as error:
            self._notify("workspace", f"Could not change workspace: {error}", level="warning")
            return
        self._input_history = None
        await self._adopt_commands()
        self._start_connection_tasks()
        self._notify("workspace", self.workspace)

    async def _cmd_new(self, args: str) -> None:
        try:
            parts = split_command_args(args)
        except ValueError as error:
            self._notify("new", str(error), level="warning")
            return
        if len(parts) > 1 or (parts and not parts[0]):
            self._notify("new", "Usage: /new [workspace]", level="warning")
            return
        workspace = parts[0] if parts else None
        try:
            directory = resolve_local_workspace(Path(self.workspace or Path.cwd()), workspace)
        except (OSError, ValueError, RuntimeError) as exc:
            self._notify("new", str(exc), level="warning")
            return
        await self._switch_session("", workspace=directory)

    def _can_reload_runtime(self) -> bool:
        navigation = self.local_session_navigation
        return navigation is not None and navigation.reload is not None

    def _reload_instruction(self) -> str:
        return "run /reload" if self._can_reload_runtime() else "restart to reconnect"

    async def _cmd_reload(self, args: str) -> None:
        if args.strip():
            self._notify("reload", "Usage: /reload")
            return
        navigation = self.local_session_navigation
        if navigation is None or navigation.reload is None or self.controller is None:
            return
        draft = self._local_handoff_draft("reloading the session")
        if draft is None:
            return
        state = self.controller.state
        try:
            unactivated = navigation.open_unactivated
            if navigation.preserve_unactivated and state.facts.connection is Connection.CONNECTED:
                scope = await self._backend.inspect_scope(state.session_id, state.thread_id)
                unactivated = not scope.activated
            navigation.reload(
                state.session_id or self._config.session_id,
                state.thread_id or self._config.thread_id,
                self.workspace,
                draft,
                unactivated,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            self._notify("reload", f"Could not reload the session: {exc}", level="warning")
            return
        self.exit()

    def _local_handoff_draft(self, action: str) -> TerminalDraft | None:
        assert self.controller is not None and self.view is not None
        if self._has_settings_draft():
            self._notify("settings", f"Use /settings to save or discard the draft before {action}.", level="warning")
            return None
        state = self.controller.state
        if (
            state.facts.turn_open
            or state.facts.server_turn is ServerTurn.RUNNING
            or state.pending_submissions
            or state.pending_interactions
            or state.queue
            or self._queue_edit is not None
            or bool(state.jobs)
        ):
            self._notify(
                "session",
                f"Finish or interrupt active work before {action}.",
                level="warning",
            )
            return None
        return TerminalDraft(
            self.view.composer.text, self._recalled_input_is_text, self.controller.attachments
        )

    async def _cmd_settings(self, args: str) -> None:
        if args.strip():
            self._notify("settings", "Usage: /settings")
            return
        await self._open_settings()

    async def _cmd_status(self, args: str) -> None:
        if args.strip():
            self._notify("status", "Usage: /status")
            return
        assert self.controller is not None
        state = self.controller.state
        identity = state.session_id, state.thread_id
        model = await self._status_with_branch()
        if state is self.controller.state and identity == (state.session_id, state.thread_id):
            self.controller.dispatch(status_report(model, state))

    async def _status_with_branch(self) -> StatusLine:
        assert self.controller is not None
        model = self.controller.status_model()
        if self.local_session_navigation is None or not model.workspace or self.view is None:
            return model
        try:
            result = await asyncio.to_thread(
                subprocess.run, ["git", "-C", model.workspace, "branch", "--show-current"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=1.0,
            )
            stdout = result.stdout
        except (OSError, subprocess.TimeoutExpired):
            stdout = b""
        self.view.git_workspace = model.workspace
        self.view.git_branch = stdout.decode(errors="replace").strip()
        model = self.controller.status_model()
        self.view.render_status(model)
        if model.workspace == self.view.git_workspace:
            return replace(model, git_branch=self.view.git_branch)
        return model

    async def _cmd_statusline(self, args: str) -> None:
        if args.strip():
            self._notify("statusline", "Usage: /statusline")
            return
        assert self.controller is not None
        panel = StatusLineSetup(self.controller.status_model(), self._status_line)
        await self._show_panel(
            panel,
            callback=lambda items: self._chosen(items, self._apply_status_line),
        )
        if self._active_panel is panel:
            self.run_worker(self._refresh_statusline(panel), name="statusline-refresh")

    async def _refresh_statusline(self, panel: StatusLineSetup) -> None:
        model = await self._status_with_branch()
        if self._active_panel is panel:
            panel.update_model(model)

    async def _apply_status_line(self, items: tuple[StatusLineItem, ...]) -> None:
        if self._status_line_path is not None:
            try:
                await run_file_io(save_status_line, self._status_line_path, items)
            except OSError as exc:
                self._notify("statusline", f"Could not save status line: {exc}", level="error")
                return
        self._status_line = items
        if self.view is not None:
            self.view.status.set_items(items)

    async def _cmd_debug(self, args: str) -> None:
        if args.strip():
            self._notify("debug", "Usage: /debug")
            return
        assert self.controller is not None
        state = self.controller.state
        transport = self.controller.transport
        session = state.session_id or transport.session_id or "unopened"
        thread = state.thread_id or transport.thread_id or "main"
        activity = status_label(derive(state.facts), state.facts)
        self._notify(
            "client",
            f"Session {session} · Thread {thread}\n"
            f"Activity {activity} · Event cursor {transport.cursor}\n"
            f"Queued {len(state.human_queue)} · Awaiting confirmation {len(state.pending_submissions)}\n"
            f"Pending interactions {len(state.pending_interactions)}",
            level="debug",
        )
        await self.action_live()

    async def _open_settings(self) -> None:
        if self.controller is None:
            return
        active = self._active_panel
        if active is not None and active is self._active_interaction_screen:
            self._notify("interaction", "Respond to the current request first.")
            return
        if isinstance(active, SettingsPanel) or await self._resume_settings() is not None:
            return
        try:
            transport = self.controller.transport
            target = (transport.session_id, transport.thread_id)
            options = (
                {} if self.controller.state.facts.connection is Connection.CONNECTED
                else {"overlay_only": True}
            )
            catalog = await self._backend.list_configuration(*target, **options)
            read = partial(self._backend.get_configuration, *target, **options)
            save = partial(self._backend.save_configuration, *target, **options)
        except Exception as exc:
            self._notify("settings", f"Could not load configuration resources: {exc}")
            return
        await self._show_panel(
            SettingsPanel(
                catalog,
                read=read,
                save=save,
                read_only=self.controller.state.read_only,
                reload_runtime=self._can_reload_runtime(),
            ),
            callback=lambda _: None,
        )

    async def action_open_settings(self) -> None:
        await self._cmd_settings("")

    async def action_agents(self) -> None:
        """Inspect the server's subagent threads through the shared picker."""
        await self._choose_threads()

    async def _cmd_thread(self, args: str) -> None:
        """Show what a session thread holds; a subagent thread is read-only.

        ``main`` (or the attached thread's own id) returns to the thread the
        session is driven from, and is the only target that resolves without the
        picker: the server decides which thread is the main one.
        """
        assert self.controller is not None
        target = args.strip()
        if target:
            if target in {"main", self.controller.state.thread_id}:
                await self._switch_thread("")
                return
            await self._switch_thread(target)
            return
        await self._choose_threads()

    async def _choose_threads(self) -> None:
        assert self.controller is not None
        session_id = self.controller.state.session_id

        async def stop(thread_id: str) -> None:
            panel = self._active_panel
            try:
                result = await self._backend.interrupt(session_id, thread_id)
            except Exception as exc:
                self._notify("thread", f"Could not stop {thread_id}: {exc}", level="warning")
            else:
                message = f"Stopping {thread_id}." if result.cancelled else f"{thread_id} is already idle."
                self._notify("thread", message)
            if panel is not None:
                await self._close_panel(panel)

        await self._choose_catalog(
            title="Threads",
            load=self.controller.transport.list_threads,
            rows=lambda page, *, current: thread_options(page.threads, current=current),
            select=self._switch_thread, current=self.controller.state.thread_id,
            filters=("Filter threads", "Filter this page"), resource="threads", notice_kind="subagents",
            option_action=("s", "stop", stop),
        )

    async def _switch_thread(self, thread_id: str) -> None:
        assert self.controller is not None
        label = thread_id or "main"
        try:
            await self.controller.switch_thread(thread_id)
        except Exception as exc:  # noqa: BLE001 — a failed read must be visible
            detail = str(exc) or type(exc).__name__
            self._notify("thread", f"Could not read thread {label}: {detail}")
            return
        self._input_history = None
        await self._adopt_commands()
        if self.controller.state.read_only:
            kind = "archived subagent" if self.controller.transport.archived else "subagent"
            self._notify(
                "thread",
                f"Viewing {kind} thread {self.controller.state.thread_id} (read-only)",
            )
        else:
            self._notify("thread", "Back on the main thread")

    async def _switch_session(
        self, session_id: str, *, workspace: Path | None = None
    ) -> None:
        assert self.controller is not None and self.view is not None
        state = self.controller.state
        source = (state.session_id, state.thread_id)
        draft = None
        if self.local_session_navigation is not None:
            draft = self._local_handoff_draft("switching sessions")
            if draft is None:
                return
        try:
            if workspace is None:
                current = self.workspace
                choose = (
                    partial(self._choose_resume_workspace, Path(current))
                    if current and self.local_session_navigation is not None else None
                )
                await self.controller.switch_session(session_id, "", choose_workspace=choose)
            else:
                await self.controller.switch_session(
                    "", "main", mode="new", workspace_root=str(workspace)
                )
        except Exception as exc:  # noqa: BLE001 — a failed switch must be visible
            action = f"switch to {session_id}" if workspace is None else "start a new session"
            self._notify("session", f"Could not {action}: {exc}", level="warning")
            return
        destination = (state.session_id, state.thread_id)
        self._input_history = None
        if draft is not None and source != destination:
            if any(source) and (draft.text or draft.attachments):
                self._native_drafts[source] = draft
            else:
                self._native_drafts.pop(source, None)
            pending = self._native_drafts.pop(destination, None)
            self.view.composer.load_text(pending.text if pending else "")
            self._recalled_input_is_text = bool(pending and pending.literal)
            self.controller.clear_attachments()
            if pending is not None:
                for item in pending.attachments:
                    self.controller.attach(item)
        await self._adopt_commands()
        self._start_connection_tasks()
        if workspace is not None:
            self._notify("session", f"New session in {workspace}")
        else:
            self._notify("session", f"Switched to {session_id}")

    async def _cmd_detail(self, args: str) -> None:
        if self.view is None or self.controller is None:
            return
        transcript = self.view.transcript
        value = block_choice(args, current=transcript.live_reasoning)
        if value is None:
            self._notify("detail", "Usage: /detail [on|off|toggle]")
            return
        transcript.set_live_reasoning(value, self.controller.state.stream_entry_id)
        self._notify("detail", f"Live thinking {'expanded' if value else 'folded'}")

    async def _cmd_attach(self, args: str) -> None:
        """Hold a local image until the next message is sent.

        Reading the file happens here, not in the reducer: an unreadable or
        non-image path is reported to the user and leaves the pending list alone.
        """
        assert self.controller is not None
        target = args.strip()
        if not target:
            self._notify("attach", "Usage: /attach <path> | /attach clear")
            return
        if target == "clear":
            self.controller.clear_attachments()
            self._notify("attach", "Attachments cleared.")
            return
        path = Path(target).expanduser()
        if not path.is_absolute():
            path = Path(self.workspace or Path.cwd()) / path
        try:
            image = load_image(path)
        except FileNotFoundError:
            self._notify("attach", f"No such file: {path}")
            return
        except ValueError as exc:  # a readable file that is not an image
            self._notify("attach", str(exc))
            return
        self.controller.attach(image)
        self._notify("attach", f"Attached {path.name}")

    async def _cmd_export(self, args: str) -> None:
        await self._exchange_archive("export", args)

    async def _cmd_import(self, args: str) -> None:
        await self._exchange_archive("import", args)

    async def _exchange_archive(self, command: Literal["export", "import"], args: str) -> None:
        try:
            paths = split_command_args(args)
            if len(paths) != 1:
                raise ValueError(f"Usage: /{command} <path>")
            path = Path(paths[0]).expanduser().absolute()
            if self.controller is None:
                return
            state = self.controller.state
            if command == "export":
                await self._backend.export_conversation(state.session_id, state.thread_id, path)
                self._notify(command, f"Exported conversation to {path}")
            else:
                imported = await self._backend.import_conversation(path, workspace_root=self.workspace or None)
                self._notify(command, f"Imported {imported.session_id} · /session {imported.session_id}")
        except (OSError, ValueError, XBotClientError) as error:
            self._notify(command, str(error), level="error")

    async def _cmd_clear_screen(self, _args: str) -> None:
        assert self.controller is not None
        await self.controller.clear_transcript()

    async def _send_terminal_clipboard(self, text: str) -> bool:
        # A local Windows clipboard does not depend on terminal OSC 52 support.
        if not self.is_headless and os.environ.get("WSL_INTEROP") and not os.environ.get("SSH_CONNECTION"):
            with suppress(OSError):
                process = await asyncio.create_subprocess_exec(
                    "/mnt/c/Windows/System32/clip.exe", stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                await process.communicate(text.encode("utf-16-le"))
                if process.returncode == 0:
                    return True
        try:
            self.copy_to_clipboard(text)
            if self._driver is not None:
                self._driver.flush()
        except OSError as exc:
            self._notify("copy", f"Could not send text to the terminal clipboard: {exc}", level="warning")
            return False
        return True

    async def _cmd_exit(self, _args: str) -> None:
        await self.action_quit()

    async def action_quit(self) -> None:
        if self._has_settings_draft():
            if isinstance(self._active_panel, SettingsPanel):
                self._active_panel.warn_unsaved()
            else:
                self._notify("settings", "Use /settings to save or discard the draft before quitting.", level="warning")
            return
        self.exit()

    async def action_copy_or_quit(self) -> None:
        """Copy an active selection; keep Ctrl-C as the no-selection exit key."""
        focused = self.screen.focused
        selected = focused.selected_text if isinstance(focused, (Input, TextArea)) else ""
        selected = selected or self.screen.get_selected_text()
        if selected:
            if await self._send_terminal_clipboard(selected):
                self.screen.clear_selection()
                self.notify(
                    f"Sent {len(selected)} characters to the terminal clipboard.",
                    title="Clipboard",
                    timeout=2,
                    markup=False,
                )
            return
        if not isinstance(self._active_panel, SettingsPanel):
            await self.action_quit()

    async def action_escape(self) -> None:
        if self._active_panel is not None and self._active_panel is self._active_interaction_screen:
            self._active_panel.request_close()
            return
        if self._queue_edit is not None and self.view is not None:
            self.view.composer.load_text(self._queue_edit[3])
            self._queue_edit = None
            self.view.composer.set_queue_editing(False)
            return
        if self.controller is None:
            return
        if self.view is not None and self.view.can_jump_to_bottom(self.controller.transcript):
            await self.action_live()
            return
        if await self.controller.take_over_permission_review():
            return
        if self.controller.state.read_only:
            await self._switch_thread("")
            return
        await self.controller.interrupt()

    async def action_queue_editor(self) -> None:
        if self.controller is None or self.view is None or self._queue_edit is not None:
            return
        state = self.controller.state
        if state.read_only:
            self._notify("queue", "This thread is read-only.")
            return
        identity = (state.session_id, state.thread_id)
        options = [Option(item.message_id, f"{item.content.replace(chr(10), ' ')[:80]}  [{item.target.value}]") for item in state.human_queue]
        if not options:
            self._notify("queue", "No queued inputs.")
            return
        async def selected(message_id: str) -> None:
            if identity != (state.session_id, state.thread_id) or state.read_only:
                self._notify("queue", "Thread changed; select the input again.")
                return
            item = next((item for item in state.human_queue if item.message_id == message_id), None)
            if item is None:
                self._notify("queue", "That input is no longer queued.")
                return
            async def apply(action: str) -> None:
                if identity != (state.session_id, state.thread_id) or state.read_only:
                    self._notify("queue", "Thread changed; select the input again.")
                    return
                if action == "edit":
                    current = next((entry for entry in state.human_queue if entry.message_id == message_id), None)
                    if current is None:
                        self._notify("queue", "That input is no longer queued.")
                        return
                    if current.artifact_count:
                        self._notify("queue", "Editing this queued message is unavailable; Remove and Steer are available.")
                        return
                    self._queue_edit = (*identity, message_id, self.view.composer.text)
                    self.view.composer.set_queue_editing(True)
                    self.view.composer.load_text(current.content)
                    self.view.composer.focus()
                    return
                try:
                    await self._backend.update_pending_input(*identity, message_id, action=action)
                except Exception as exc:
                    self._notify("queue", f"Could not update queued input: {exc}")
            options = []
            if item.target != "steer":
                options.append(Option("steer", "Steer"))
            options.extend((Option("edit", "Edit"), Option("remove", "Remove")))
            if item.target == "next-turn":
                options.append(Option("next-step", "Send at next step"))
            await self._show_panel(
                SelectionPanel("Queued input", options),
                callback=lambda value: self._chosen(value, apply),
            )
        await self._show_panel(SelectionPanel("Queued inputs", options, hint="Up/Down select · Enter actions · Esc cancel"), callback=lambda value: self._chosen(value, selected))

    async def _cmd_recover(self, args: str) -> None:
        if args.strip():
            self._notify("recovery", "Usage: /recover")
            return
        if self.controller is None or self.view is None:
            return
        controller, view = self.controller, self.view
        state = controller.state
        if state.read_only:
            self._notify("recovery", "This thread is read-only.")
            return
        if view.composer.text or controller.attachments:
            self._notify(
                "recovery", "Clear the current draft and attachments before recalling an input."
            )
            return
        identity = (state.session_id, state.thread_id)
        try:
            items = (await self._backend.list_recovery_drafts(*identity)).items
        except Exception as exc:
            self._notify("recovery", f"Could not list interrupted inputs: {exc}")
            return
        if identity != (controller.state.session_id, controller.state.thread_id):
            self._notify("recovery", "Thread changed. Open /recover again.")
            return
        if not items:
            self._notify("recovery", "No recoverable messages in this thread.")
            return

        async def recall(message_id: str) -> None:
            try:
                result = await self._backend.read_recovery_draft(*identity, message_id)
            except Exception as exc:
                self._notify("recovery", f"Could not read the interrupted input: {exc}")
                return
            if result.content is None:
                self._notify("recovery", "This input is unavailable.")
                return
            current = controller.state
            if identity != (current.session_id, current.thread_id) or current.read_only:
                self._notify("recovery", "Thread changed. Open /recover again.")
                return
            if view.composer.text or controller.attachments:
                self._notify("recovery", "The current draft is preserved. Open /recover again.")
                return
            self._recalled_input_is_text = self.commands.is_command(result.content)
            view.composer.load_text(result.content)
            view.composer.focus()
            self._notify("recovery", "Recalled as a draft. Review it before sending.")

        options = [Option(item.message_id, item.preview) for item in items]
        await self._show_panel(
            SelectionPanel(
                "Interrupted messages", options, hint="Enter recalls as a draft · Esc cancel"
            ),
            callback=lambda value: self._chosen(value, recall),
        )

    async def _move_input_history(self, direction: int, at_edge: bool) -> bool:
        if self.controller is None or self.view is None or self._queue_edit is not None:
            return False
        state = self.controller.state
        scope = state.session_id, state.thread_id
        editor = self.view.composer.input
        history = self._input_history
        if not at_edge and (
            history is None or history.scope != scope or history.recalled_text != editor.text
            or history.recalled_cursor != editor.cursor_location
        ):
            return False
        if history is None or history.scope != scope:
            if direction > 0:
                return False
            older = state.older
            history = _InputHistory(
                scope, [], 0, editor.text, self._recalled_input_is_text, editor.cursor_location,
                older.cursor if isinstance(older, HistoryKnown) and not state.read_only else None,
                {item.message_id for item in state.queue}, {},
            )
            pending = []
            for owner, text, literal, identity in self._submissions:
                if owner != scope:
                    continue
                if identity is None:
                    pending.append((text, False))
                elif text:
                    history.seen.add(identity)
                    history.entries.extend(pending)
                    history.entries.append((text, literal))
                    pending = []
                elif pending:
                    history.preceding[identity] = pending
                    pending = []
            history.entries.extend(pending)
            history.position = len(history.entries)
            if not state.read_only:
                history.prepend(state.timeline)
            self._input_history = history
        while history.position == 0 and direction < 0 and history.older is not None:
            try:
                page = await self._backend.list_display_messages(*scope, cursor=history.older, limit=100)
            except Exception as exc:
                self._notify("history", f"Could not read earlier inputs: {exc}")
                return True
            if self._input_history is not history or editor.text != (history.recalled_text or history.draft):
                return True
            history.older = page.older_cursor if page.older_cursor != history.older else None
            history.prepend(display_timeline([item for item in page.items if item.kind == "human_input"]))
        position = history.position + direction
        if position < 0:
            if not history.entries:
                self._input_history = None
                return False
            return True
        if position == len(history.entries):
            self._input_history = None
            self._recalled_input_is_text = history.literal
            editor.load_text(history.draft)
            editor.cursor_location = history.cursor
            return True

        entry, literal = history.entries[position]
        before = editor.text
        try:
            text = entry if isinstance(entry, str) else await self._history_body(scope, entry)
        except Exception as exc:
            self._notify("history", f"Could not read input: {exc}")
            return True
        if (
            scope != (state.session_id, state.thread_id) or editor.text != before
            or (isinstance(entry, UserEntry) and state.read_only)
        ):
            self._input_history = None
            return True

        history.position = position
        history.recalled_text = text
        self._recalled_input_is_text = literal and self.commands.is_command(text)
        editor.load_text(text)
        row = 0 if direction < 0 else editor.document.line_count - 1
        editor.cursor_location = (row, 0 if direction < 0 else len(editor.document.get_line(row)))
        history.recalled_cursor = editor.cursor_location
        # Recall takes precedence over completion until the command is edited.
        self.completion.dismiss()
        return True

    async def _history_body(self, scope: tuple[str, str], entry: UserEntry) -> str:
        original = next((
            ref for ref in entry.artifacts
            if ref.kind == ArtifactKind.CONTEXT and ref.name == "original-user-input.txt"
        ), None)
        if original is not None:
            return (await self._backend.read_artifact(*scope, original.id)).decode("utf-8")
        if entry.body_ref is None or entry.body_ref.length <= len(entry.content):
            return entry.content
        parts = []
        offset = 0
        while offset is not None:
            page = await self._backend.read_display_body(
                *scope, entry.id, field="content", offset=offset, limit=16384,
            )
            parts.append(page.content)
            offset = page.next_offset
        return "".join(parts)

    @on(TranscriptScroll.HistoryEdge)
    def _history_edge(self, event: TranscriptScroll.HistoryEdge) -> None:
        event.stop()
        if self.controller is None or self.view is None or self._history_loading:
            return
        if not event.older and not (
            self.view.transcript.anchor is not None
            or self.controller.composer_model().viewing_history
        ):
            return
        self._history_loading = True
        scroll = self.view.transcript.container
        scroll.begin_page()

        def finish() -> None:
            self._history_loading = False
            scroll.finish_page()
            self._update_transcript_navigation()

        async def load() -> None:
            try:
                if event.older:
                    await self.controller.page_older(retain_limit=self.transcript_limit, fill=event.fill)
                else:
                    await self.controller.page_newer()
            finally:
                self.call_after_refresh(finish)

        self.run_worker(load(), name="history-scroll")

    async def action_older(self) -> None:
        self._page_transcript(older=True)

    async def action_newer(self) -> None:
        self._page_transcript(older=False)

    def _page_transcript(self, *, older: bool) -> None:
        if isinstance(self.focused, ClampedBlock) and self.focused.page_body(older=older):
            return
        if self.view is not None:
            self.view.transcript.container.scroll_history(older=older)

    async def action_live(self) -> None:
        if self.controller is not None:
            await self.controller.go_to_tail()
            self._update_transcript_navigation()

    @on(ClampedBlock.Reading)
    def _block_reading(self) -> None:
        self._update_transcript_navigation()

    def _update_transcript_navigation(self) -> None:
        if self.view is not None and self.controller is not None:
            self.view.update_transcript_navigation(self.controller.transcript)

    @on(Button.Pressed, "#jump-to-bottom")
    async def _jump_to_bottom(self, event: Button.Pressed) -> None:
        event.stop()
        await self.action_live()

    async def action_expand_blocks(self) -> None:
        """Fold content open (or closed again) without leaving the composer.

        Close open blocks first when the transcript has mixed disclosure
        states. The next press opens every block from the composer.
        """
        if self._active_panel is not None:
            blocks = [block for block in self._active_panel.query(ClampedBlock) if block.collapsible]
            close = any(block.expanded for block in blocks)
            for block in blocks:
                if block.expanded == close:
                    block.toggle()
        elif self.view is not None:
            await self.view.transcript.container.toggle_blocks()

    async def action_palette(self) -> None:
        await self._show_panel(CommandPalette(self.commands), callback=self._command_chosen)

    def _command_chosen(self, value: str | None) -> None:
        """Put the chosen command into the composer, ready for arguments."""
        if not value:
            return
        composer = self.query_one("#composer", Composer)
        composer.load_text(f"{value} ")
        composer.focus()


__all__ = ["TUI_CSS", "TextualViewAdapter", "TuiApp"]
