"""The Textual app: widgets, keys, and lifecycle. No business decisions.

This module answers only "what is on screen and what does a key do". Everything
else -- what the status is, what an event means, when to redraw -- belongs to the
controller, the reducer, and the transport.

``TextualViewAdapter`` is the one place that knows both worlds. It renders the
models it is handed and owns the transcript's scroll position; it derives nothing.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Awaitable, Callable, Literal, Sequence

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widget import Widget
from textual.containers import Horizontal, Vertical
from textual import on
from textual.widgets import Collapsible, Input, Static, TextArea
from XBotv2.client import XBotClientError

from XBotv2.jobs.api.contracts import JobView
from XBotv2.interactions.api.models import UserInputRequest
from XBotv2.permissions.api.models import PermissionRequest, ToolPermission
from XBotv2.agentloop.api.models import PendingInputData
from XBotv2.commands.api.contracts import CommandDescription, CommandsPort, split_command_args
from XBotv2.tui.impl.attachments import load_image
from XBotv2.tui.impl.commands import CommandRegistry, format_command_help
from XBotv2.tui.impl.controller import TuiController
from XBotv2.core.api.file_io import run_file_io
from XBotv2.tui.impl.preferences import save_status_line
from XBotv2.tui.impl.events import ConnectionChanged, InteractionRequest, LocalNotice
from XBotv2.tui.impl.theme import TUI_CSS
from XBotv2.tui.impl.state import SessionState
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
from XBotv2.tui.impl.view.blocks import ClampedBlock, count_lines
from XBotv2.tui.impl.view.entries import block_choice, format_payload
from XBotv2.tui.impl.view.jobs import JobPanel
from XBotv2.tui.impl.view.interaction import InteractionInputPanel
from XBotv2.tui.impl.view.queue import QueuePanel
from XBotv2.tui.impl.view.status_bar import StatusBar, StatusLine, expand_hint, status_report
from XBotv2.tui.impl.view.status_setup import StatusLineSetup
from XBotv2.tui.impl.config import DEFAULT_EXPANDED_BLOCK_LINES, DEFAULT_STATUS_LINE, StatusLineItem
from XBotv2.tui.impl.view.transcript import TranscriptScroll, TranscriptView

class TextualViewAdapter:
    """Renders the controller's models into the mounted widgets."""

    def __init__(
        self,
        *,
        transcript: TranscriptView,
        status: StatusBar,
        jobs: JobPanel,
        queue: QueuePanel,
        job_disclosure: Collapsible,
        panels: Horizontal,
        composer: Composer,
        present_interaction: Callable[[InteractionRequest | None], Awaitable[None]],
    ) -> None:
        self.transcript = transcript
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
        self, state: SessionState, *, thinking: bool
    ) -> bool:
        return await self.transcript.render(state, thinking=thinking)

    @property
    def reader_at_end(self) -> bool:
        return self.transcript.reader_at_end

    def render_status(self, model: StatusLine) -> None:
        self.status.show(replace(model, git_branch=self.git_branch) if model.workspace == self.git_workspace else model)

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

    async def page_older(self, state: SessionState) -> bool:
        return await self.transcript.page_older(state)

    async def page_newer(self, state: SessionState) -> bool:
        return await self.transcript.page_newer(state)

    def reveal_loaded_older(self, state: SessionState, boundary_id: str) -> None:
        self.transcript.reveal_loaded_older(state, boundary_id)

    async def go_to_tail(self, state: SessionState) -> None:
        await self.transcript.go_to_tail(state)


class TuiApp(App[None]):
    """The XBotv2 terminal UI."""

    TITLE = "XBotv2"
    CSS = TUI_CSS
    # Textual ships its own ctrl+p palette; the client's own catalogue owns that
    # binding, so the built-in one is turned off.
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("ctrl+c", "copy_or_quit", "Copy / quit", priority=True),
        Binding("ctrl+d", "quit", "Quit"),
        Binding("escape", "interrupt", "Interrupt the turn"),
        Binding("pageup", "older", "Older", show=False, priority=True),
        Binding("pagedown", "newer", "Newer", show=False, priority=True),
        Binding("ctrl+end", "live", "Return to live", show=False, priority=True),
        Binding("ctrl+p", "palette", "Commands"),
        Binding("alt+p", "pending_interaction", "Pending interaction", show=False),
        Binding("ctrl+t", "agents", "Agent threads"),
        Binding("ctrl+q", "queue_editor", "Edit queue", priority=True),
        Binding("ctrl+r", "recall_input", "Recall message", priority=True),
        Binding("ctrl+o", "expand_blocks", "Expand folded content", priority=True),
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
        status_line_path: Path | None = None,
        assistant_label: str = "Assistant",
        transcript_limit: int = 100,
        expanded_block_lines: int = DEFAULT_EXPANDED_BLOCK_LINES,
        render_interval: float = 0.1,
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
        self._active_panel = None
        self._suspended_settings: tuple[SettingsPanel, Widget | None] | None = None
        self._history_loading = False
        self._native_drafts: dict[tuple[str, str], TerminalDraft] = {}

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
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
        yield TranscriptScroll(id="transcript")
        yield Vertical(id="inline-panel")
        with Horizontal(id="panels"):
            yield Collapsible(
                JobPanel(id="jobs"), title="Background tasks", id="job-panel",
                collapsed=True, collapsed_symbol="▸", expanded_symbol="▾",
            )
        yield QueuePanel(id="queue")
        yield CompletionPopup(id="completion", registry=self.commands)
        yield Composer(id="composer", on_submit=self._submit, completion=self.completion)
        with Horizontal(id="bottom-bar"):
            yield StatusBar(items=self._status_line, id="status")
            yield Static(expand_hint(), id="expand-hint")

    async def on_mount(self) -> None:
        self.view = TextualViewAdapter(
            transcript=TranscriptView(
                self.query_one("#transcript", TranscriptScroll),
                limit=self.transcript_limit,
                expanded_block_lines=self.expanded_block_lines,
                assistant_label=self.assistant_label,
                body_reader=lambda session, thread, message, field, offset, limit=4096: self._backend.read_display_body(session, thread, message, field=field, offset=offset, limit=limit),
            ),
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
        completion = self.query_one("#completion", CompletionPopup)
        self.completion.attach(completion)
        completion.on_choose = self._choose_completion
        self.query_one("#composer", Composer).focus()
        if self.local_session_navigation is not None:
            navigation = self.local_session_navigation
            if navigation.draft:
                self.view.composer.load_text(navigation.draft.text)
                self._recalled_input_is_text = navigation.draft.literal
                for attachment in navigation.draft.attachments:
                    self.controller.attach(attachment)
            if navigation.notice:
                self._notify("session", navigation.notice, level="warning")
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
            await self.controller.connect()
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
            catalog = await self.controller.commands()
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
            if self._recalled_input_is_text:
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
        self, text: str, delivery: Literal["queue", "steer"]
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
        parsed = None if self._recalled_input_is_text else self.commands.parse(text)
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
            await self.controller.submit(text, delivery=delivery)
            return
        await self._run_command(parsed, delivery=delivery)

    def composer_refusal_kind(self) -> str:
        return "thread" if self.controller is not None and self.controller.state.read_only else "composer"

    def composer_refusal(self) -> str:
        if self.controller is not None and self.controller.state.read_only:
            return "This is a read-only thread view; only commands run here."
        return "There is nothing to send."

    async def _run_command(
        self, parsed, *, delivery: Literal["queue", "steer"]
    ) -> None:
        if parsed.description is None:
            self._notify("command", f"Unknown command: {parsed.raw}")
            return
        # Not one of ours. The catalogue says who runs it, so the client never
        # guesses: a prompt command is a prompt template and belongs on the
        # message endpoint; anything else is one command line for the server.
        kind = parsed.description.kind if parsed.description is not None else "server"
        if kind == "client":
            command = self.commands.client_command(parsed.name)
            if command is None or command.handler is None:
                self._notify("command", f"Client command /{parsed.name} is unavailable.")
                return
            result = await command.handler(parsed.args)
            if result.status == "error":
                self._notify(parsed.name, result.message)
            elif result.message:
                self._notify(parsed.name, result.message)
            return
        if kind == "prompt":
            assert self.controller is not None
            await self.controller.submit(parsed.raw, delivery=delivery)
            return
        await self._run_server_command(parsed)

    async def _run_server_command(self, parsed) -> None:
        assert self.controller is not None
        try:
            result = await self.controller.run_command(f"/{parsed.name} {parsed.args}".strip())
        except Exception as exc:  # noqa: BLE001 — a failed command must be visible
            self._notify(parsed.name, f"/{parsed.name} failed: {exc}", level="error")
            return
        if result.status == "ok" and {"commands", "thread", "agents"} & set(result.effects):
            await self._adopt_commands()
        message = result.message.strip()
        if not message:
            message = f"/{parsed.name}: no output"
        self._notify(parsed.name, message, level="error" if result.status == "error" else "info")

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
        )

    async def _close_panel(self, panel) -> None:
        if self._active_panel is panel:
            self._active_panel = None
            panel.on_result = None
            await panel.remove()
            container = self.query_one("#inline-panel", Vertical)
            container.display = False
            container.remove_class("report-open")
            self.screen.remove_class("editing-configuration")
            self.query_one("#composer", Composer).focus()

    async def _show_panel(self, panel, callback) -> None:
        if (self._active_panel is not None
                and self._active_panel is self._active_interaction_screen
                and panel is not self._active_interaction_screen):
            self._notify("interaction", "Respond to the current request first.")
            return
        if isinstance(self._active_panel, SettingsPanel) and self._active_panel.has_draft:
            self._suspend_settings(self._active_panel)
        elif self._active_panel is not None:
            await self._close_panel(self._active_panel)
        container = self.query_one("#inline-panel", Vertical)
        self._active_panel = panel
        self.screen.set_class(isinstance(panel, SettingsPanel), "editing-configuration")
        container.set_class(panel.has_class("report"), "report-open")
        container.display = True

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
        await container.mount(panel)

    def _suspend_settings(self, panel: SettingsPanel) -> None:
        self._suspended_settings = (panel, self.focused)
        self._active_panel = None
        panel.display = False
        self.query_one("#inline-panel", Vertical).display = False
        self.screen.remove_class("editing-configuration")
        self.query_one("#composer", Composer).focus()

    async def _resume_settings(self) -> SettingsPanel | None:
        if self._suspended_settings is None:
            return None
        if self._active_panel is not None:
            await self._close_panel(self._active_panel)
        panel, previous_focus = self._suspended_settings
        self._suspended_settings = None
        self._active_panel = panel
        self.query_one("#inline-panel", Vertical).display = True
        self.screen.add_class("editing-configuration")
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
        self, request: InteractionRequest | None
    ) -> None:
        """Focus the first new blocking request in a typed chooser.

        The request already belongs to the reducer's pending-interaction state;
        this method adds no lifecycle or response semantics. A dismissed
        question can be reopened through the pending status.
        """
        if request is None:
            self._presented_interaction_id = None
            active = self._active_interaction_screen
            self._active_interaction_screen = None
            if active is not None and self._active_panel is active:
                await self._close_panel(active)
            return
        if request.interaction_id == self._presented_interaction_id:
            return
        screen = self._interaction_screen(request)
        if screen is None:
            return
        self._presented_interaction_id = request.interaction_id
        self._active_interaction_screen = screen
        await self._show_panel(screen, lambda value: self._interaction_chosen(request, value))

    async def action_pending_interaction(self) -> None:
        if self.controller is None or self._active_interaction_screen is not None:
            return
        request = self.controller.pending_interaction()
        if request is not None:
            self._presented_interaction_id = None
            await self._present_interaction(request)

    def _interaction_chosen(
        self, request: InteractionRequest, value: str | None
    ) -> None:
        self._active_interaction_screen = None
        self.call_after_refresh(self.query_one("#composer", Composer).focus)
        if value is not None:
            self.run_worker(
                self._resolve_interaction(request, value),
                exclusive=False,
                name="tui-interaction",
            )

    async def _resolve_interaction(
        self, request: InteractionRequest, value: str
    ) -> None:
        if self.controller is None:
            return
        try:
            if isinstance(request, PermissionRequest):
                if value == "deny":
                    await self.controller.respond_permission(
                        request.interaction_id, "deny"
                    )
                else:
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
            return self._selection_screen(
                "Question",
                tuple(
                    Option(option.label, option.label, option.description)
                    for option in request.options
                ),
                searchable=False,
                description=(
                    f"{request.question}\nRequested by {request.source}"
                    if request.source
                    else request.question
                ),
                hint="↑↓ choose · Enter confirm · Esc dismiss",
                compact=True,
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
        lines.append(request.reason)
        payload = format_payload(arguments) if arguments else ""
        details = ClampedBlock(
            payload, label="Arguments", always_show_label=True,
            always_collapsible=count_lines(payload) > 3, preview_lines=2,
            max_lines=self.expanded_block_lines, limit_expanded=True,
        ) if payload else None
        return SelectionPanel(
            "Permission required",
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

    async def _choose(
        self,
        *,
        title: str,
        load,
        apply,
        description: str = "",
        initial_value: str | None = None,
        placeholder: str = "Filter",
        show_selected_detail: bool = False,
    ) -> None:
        """Offer a selection and apply the chosen row.

        Every picker in the client comes through here -- ``/session``,
        ``/thread``, ``/provider``, ``/model``, ``/effort``, ``/agent``. Only two
        things differ between them: where the rows come from (a pure function of
        a model the server sent) and what a chosen row does. A command that
        pushes its own screen would be a second implementation of this one.
        """
        try:
            options = tuple(await load())
        except Exception as exc:  # noqa: BLE001 — the user must see why it is empty
            self._notify(title.lower(), f"Could not list {title.lower()}: {exc}")
            return
        if not options:
            self._notify(title.lower(), f"Nothing to choose from in {title.lower()}.")
            return
        await self._show_panel(
            self._selection_screen(
                title,
                options,
                description=description,
                initial_value=initial_value,
                placeholder=placeholder,
                show_selected_detail=show_selected_detail,
                hint="↑↓ move · Enter select · Esc close",
            ),
            callback=lambda value: self._chosen(value, apply),
        )

    def _chosen(self, value, apply) -> None:
        if value is not None:
            self.run_worker(apply(value), exclusive=False, name="tui-choose")

    async def _cmd_session(self, args: str) -> None:
        """Switch sessions by name, or offer the ones the server holds."""
        target = args.strip()
        if target:
            await self._switch_session(target)
            return
        navigation = self.local_session_navigation
        if navigation is not None and navigation.catalog is not None:
            catalog = navigation.catalog

            async def load():
                items = await asyncio.to_thread(catalog)
                return session_options(items, current=self._config.session_id)

            await self._choose(
                title="Resume a session",
                load=load,
                apply=self._apply_session,
                initial_value=self._config.session_id,
                placeholder="Filter by title, ID or workspace",
                show_selected_detail=True,
            )
            return

        async def show_page(cursor: str | None = None) -> None:
            assert self.controller is not None
            try:
                page = await self.controller.sessions(cursor=cursor)
            except Exception as exc:  # noqa: BLE001 — the user must see the failure
                self._notify("sessions", f"Could not list sessions: {exc}")
                return
            options = list(session_options(page.sessions, current=self.controller.state.session_id))
            if page.previous_cursor is not None:
                options.insert(0, Option(value="\0previous", label="← Previous page"))
            if page.next_cursor is not None:
                options.append(Option(value="\0next", label="Next page →"))

            async def load():
                return options

            async def apply(value: str) -> None:
                if value == "\0previous":
                    await show_page(page.previous_cursor)
                elif value == "\0next":
                    await show_page(page.next_cursor)
                else:
                    await self._apply_session(value)

            await self._choose(
                title="Resume a session", load=load, apply=apply,
                placeholder=(
                    "Filter this page by title, ID or workspace"
                    if page.previous_cursor or page.next_cursor
                    else "Filter by title, ID or workspace"
                ),
                initial_value=self.controller.state.session_id,
                show_selected_detail=True,
            )

        await show_page()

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
        navigation = self.local_session_navigation
        if navigation is not None and navigation.request is not None:
            self._switch_local_session(None, workspace=workspace)
            return
        try:
            directory = resolve_local_workspace(Path(self.workspace or Path.cwd()), workspace)
        except (OSError, ValueError, RuntimeError) as exc:
            self._notify("new", str(exc), level="warning")
            return
        await self._switch_server_session("", workspace=directory)

    def _switch_local_session(self, identity: str | None, *, workspace: str | None = None) -> None:
        navigation = self.local_session_navigation
        assert navigation is not None and navigation.request is not None
        if identity == self._config.session_id:
            self._restore_composer_focus()
            return
        draft = self._local_handoff_draft("switching sessions")
        if draft is None:
            return
        try:
            navigation.request(identity, draft, workspace)
        except (OSError, ValueError, RuntimeError) as exc:
            operation = "start a new session" if identity is None else "switch sessions"
            self._notify("session", f"Could not {operation}: {exc}", level="warning")
            return
        self.exit()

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
        report = Static(status_report(self.controller.status_model(), state))
        panel = SelectionPanel("Status", (), details=report, hint="↑↓ scroll · Esc close")
        await self._show_panel(panel, callback=lambda _: None)
        if self._active_panel is panel:
            self.run_worker(self._refresh_status(panel, report), name="status-refresh")

    async def _refresh_status(self, panel: SelectionPanel, report: Static) -> None:
        assert self.controller is not None
        state = self.controller.state
        identity = state.session_id, state.thread_id
        problem = ""
        if all(identity) and state.facts.connection is Connection.CONNECTED:
            try:
                summary = await self._backend.get_thread(*identity)
            except (OSError, ValueError, XBotClientError) as exc:
                problem = f"Could not refresh thread timing · {exc}"
            else:
                if identity != (state.session_id, state.thread_id):
                    return
                state.thread = summary
        model = await self._status_with_branch()
        if identity == (state.session_id, state.thread_id) and self._active_panel is panel:
            report.update(status_report(model, state, problem=problem))

    async def _status_with_branch(self) -> StatusLine:
        assert self.controller is not None
        model = self.controller.status_model()
        if self.local_session_navigation is None or not model.workspace or self.view is None:
            return model
        try:
            process = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                model.workspace,
                "branch",
                "--show-current",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                async with asyncio.timeout(1.0):
                    stdout, _ = await process.communicate()
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        except (OSError, TimeoutError):
            stdout = b""
        self.view.git_workspace = model.workspace
        self.view.git_branch = stdout.decode(errors="replace").strip()
        self.view.render_status(model)
        return replace(model, git_branch=self.view.git_branch)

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
            callback=lambda _: self._restore_composer_focus(),
        )

    def _restore_composer_focus(self) -> None:
        if self.is_mounted:
            self.call_after_refresh(self.query_one("#composer", Composer).input.focus)

    async def action_open_settings(self) -> None:
        await self._cmd_settings("")

    async def action_agents(self) -> None:
        """Inspect the server's subagent threads through the shared picker."""
        await self._choose_threads()

    async def _apply_session(self, value: str) -> None:
        await self._switch_session(value)

    async def _apply_thread(self, value: str) -> None:
        await self._switch_thread(value)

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

    async def _choose_threads(self, cursor: str | None = None) -> None:
        assert self.controller is not None
        try:
            page = await self.controller.threads(cursor=cursor)
        except Exception as exc:  # noqa: BLE001 — the user must see the failure
            self._notify("subagents", f"Could not list threads: {exc}")
            return
        options = list(thread_options(page.threads, current=self.controller.state.thread_id))
        if page.previous_cursor is not None:
            options.insert(0, Option(value="\0previous", label="← Previous page"))
        if page.next_cursor is not None:
            options.append(Option(value="\0next", label="Next page →"))

        async def load():
            return options

        async def apply(value: str) -> None:
            if value == "\0previous":
                await self._choose_threads(page.previous_cursor)
            elif value == "\0next":
                await self._choose_threads(page.next_cursor)
            else:
                await self._apply_thread(value)

        await self._choose(
            title="Threads", load=load, apply=apply,
            placeholder="Filter this page" if page.previous_cursor or page.next_cursor else "Filter threads",
            initial_value=self.controller.state.thread_id,
            show_selected_detail=True,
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
        await self._adopt_commands()
        if self.controller.state.read_only:
            kind = "archived subagent" if self.controller.transport.archived else "subagent"
            self._notify(
                "thread",
                f"Viewing {kind} thread {self.controller.state.thread_id} (read-only)",
            )
        else:
            self._notify("thread", "Back on the main thread")

    async def _switch_session(self, session_id: str) -> None:
        navigation = self.local_session_navigation
        if navigation is not None and navigation.request is not None:
            self._switch_local_session(session_id)
            return
        await self._switch_server_session(session_id)

    async def _switch_server_session(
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
                await self.controller.switch_session(session_id, "")
            else:
                await self.controller.switch_session(
                    "", "main", mode="new", workspace_root=str(workspace)
                )
        except Exception as exc:  # noqa: BLE001 — a failed switch must be visible
            action = f"switch to {session_id}" if workspace is None else "start a new session"
            self._notify("session", f"Could not {action}: {exc}", level="warning")
            return
        destination = (state.session_id, state.thread_id)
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

    async def _cmd_details(self, args: str) -> None:
        if self.view is None:
            return
        transcript = self.view.transcript
        value = block_choice(args, current=transcript.details)
        if value is None:
            self._notify("details", "Usage: /details [on|off|toggle]")
            return
        transcript.set_details(value)
        self._notify("details", f"Tool details {'shown' if value else 'hidden'}")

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

    def _send_terminal_clipboard(self, text: str) -> bool:
        try:
            self.copy_to_clipboard(text)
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
            if self._send_terminal_clipboard(selected):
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

    async def action_interrupt(self) -> None:
        if self._queue_edit is not None and self.view is not None:
            self.view.composer.load_text(self._queue_edit[3])
            self._queue_edit = None
            self.view.composer.set_queue_editing(False)
            return
        if self.controller is None:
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
            await self._show_panel(SelectionPanel("Queued input", [Option("steer", "Steer"), Option("edit", "Edit"), Option("remove", "Remove")]), callback=lambda value: self._chosen(value, apply))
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

    async def action_recall_input(self) -> None:
        from XBotv2.tui.impl.timeline import Delivery, UserEntry

        if self.controller is None or self.view is None or self._queue_edit is not None:
            return
        state = self.controller.state
        if state.read_only:
            self._notify("history", "This thread is read-only.")
            return
        identity = (state.session_id, state.thread_id)
        history = self.controller._history_state or state
        draft = self.view.composer.text
        entries = [entry for entry in history.timeline if isinstance(entry, UserEntry) and entry.delivery is Delivery.ACCEPTED and entry.id not in {item.message_id for item in state.queue}]
        if not entries:
            self._notify("history", "No loaded user messages to recall.")
            return
        options = [Option(entry.id, entry.content.replace("\n", " ")[:80]) for entry in reversed(entries)]
        async def selected(message_id: str) -> None:
            entry = next(entry for entry in entries if entry.id == message_id)
            text = entry.content
            from XBotv2.core.api.artifacts import ArtifactKind
            original = next((ref for ref in entry.artifacts if ref.kind == ArtifactKind.CONTEXT and ref.name == "original-user-input.txt"), None)
            if original is not None:
                try:
                    text = (await self._backend.read_artifact(*identity, original.id)).decode("utf-8")
                except Exception as exc:
                    self._notify("history", f"Could not read original message: {exc}")
                    return
            elif entry.body_ref is not None and entry.body_ref.length > len(text):
                try:
                    parts = []
                    offset = 0
                    while True:
                        page = await self._backend.read_display_body(*identity, message_id, field="content", offset=offset)
                        parts.append(page.content)
                        if page.next_offset is None:
                            break
                        offset = page.next_offset
                    text = "".join(parts)
                except Exception as exc:
                    self._notify("history", f"Could not read complete message: {exc}")
                    return
            if identity != (state.session_id, state.thread_id) or state.read_only:
                self._notify("history", "Thread changed; message was not recalled.")
                return
            if self.view.composer.text != draft:
                self._notify("history", "Draft changed; message was not recalled.")
                return
            self.view.composer.load_text(text)
            self.view.composer.focus()
            self._notify("history", "Recalled as a new draft; history is unchanged. Reattach any files before sending.")
        await self._show_panel(SelectionPanel("Recall a message as a new draft", options, description="The selected message replaces the current draft.", hint="Up/Down select · Enter recall · Esc cancel"), callback=lambda value: self._chosen(value, selected))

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

        async def load() -> None:
            try:
                if event.older:
                    await self.controller.page_older()
                else:
                    await self.controller.page_newer()
            finally:
                self._history_loading = False

        self.run_worker(load(), name="history-scroll")

    async def action_older(self) -> None:
        if self.view is not None:
            scroll = self.view.transcript.container
            if scroll.scroll_y > 0:
                scroll.scroll_page_up(animate=False)
                return
        self._history_edge(TranscriptScroll.HistoryEdge(older=True))

    async def action_newer(self) -> None:
        if self.view is not None:
            scroll = self.view.transcript.container
            if not scroll.is_vertical_scroll_end:
                scroll.scroll_page_down(animate=False)
                return
        self._history_edge(TranscriptScroll.HistoryEdge(older=False))

    async def action_live(self) -> None:
        if self.controller is not None:
            await self.controller.go_to_tail()

    async def action_expand_blocks(self) -> None:
        """Fold content open (or closed again) without leaving the composer.

        Close open blocks first when the transcript has mixed disclosure
        states. The next press opens every block from the composer.
        """
        blocks = [item for item in self.query(ClampedBlock) if item.collapsible]
        if not blocks:
            return
        transcript = self.view.transcript if self.view is not None else None
        following = transcript.reader_at_end if transcript is not None else False
        opening = not any(item.expanded for item in blocks)
        tool = None
        if opening and following and transcript is not None:
            viewport = transcript.container.scrollable_content_region
            tool = next((block for block in reversed(blocks)
                         if block.has_class("tool-call") and block.region.overlaps(viewport)), None)
        for item in blocks:
            if item.expanded != opening:
                item.toggle()
        if following and transcript is not None:
            container = transcript.container
            if tool is None:
                self.call_after_refresh(container.scroll_to_tail)
            else:
                container.cancel_tail_follow()
                container.suppress_navigation_edges()
                self.call_after_refresh(lambda: container.scroll_to_widget(tool, top=True, animate=False))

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
