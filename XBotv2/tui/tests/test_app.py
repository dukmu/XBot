"""The app: keys, layout, and lifecycle, driven through a real Textual pilot.

This is where the whole stack meets a terminal. The scripted backend stands in
for the server; everything above it -- transport, reducer, controller, views -- is
the real code.
"""

from __future__ import annotations

import asyncio

import pytest
from textual.events import Paste
from textual.screen import Screen
from textual.scrollbar import ScrollTo
from textual.widgets import Button, Input, Static

from XBotv2.client import XBotClientError
from XBotv2.interactions.api.models import Answered, UserInputRecorded, UserInputRequest
from XBotv2.permissions.api.models import NamedPermission, PermissionRequest
from XBotv2.permissions.api.protocol import PermissionReviewStatus
from XBotv2.protocol.api.models import ErrorResponse
from XBotv2.session.api.records import AssistantRecord
from XBotv2.tui.impl.app import TuiApp
from XBotv2.tui.impl.events import InteractionOpened, InteractionResolved
from XBotv2.tui.impl.transport import TransportConfig
from XBotv2.tui.impl.view.completion import CompletionPopup
from XBotv2.tui.impl.view.composer import Composer
from XBotv2.tui.impl.view.interaction import InteractionInputPanel
from XBotv2.tui.impl.view.jobs import JobPanel
from XBotv2.tui.impl.view.queue import QueuePanel
from XBotv2.tui.impl.view.selection import SelectionPanel
from XBotv2.tui.impl.view.status_bar import StatusBar
from XBotv2.tui.impl.view.transcript import TranscriptScroll
from XBotv2.tui.tests.factories import (
    PNG_BYTES,
    SESSION,
    THREAD,
    ScriptedBackend,
    command,
    execution,
    assistant_record,
    frames,
    human_record,
    snapshot,
    stream,
    tool_record,
    thread,
    tui_app,
)


def app_for(
    backend: ScriptedBackend, *, new_input_id=None, workspace="", **overrides
) -> TuiApp:
    transcript_limit = overrides.pop("transcript_limit", 10)
    fields = {
        "session_id": SESSION,
        "thread_id": THREAD,
        "reconnect_delays": (),
        "baseline_rebuilds": 0,
        **overrides,
    }
    return tui_app(
        backend,
        config=TransportConfig(**fields),
        render_interval=0.01,
        transcript_limit=transcript_limit,
        new_input_id=new_input_id,
        workspace=workspace,
    )


async def settle(pilot, seconds: float = 0) -> None:
    """Advance workers, then flush the real controller without a fixed sleep."""
    if seconds:
        await asyncio.sleep(seconds)
    await pilot.pause()
    controller = getattr(pilot.app, "controller", None)
    if controller is not None:
        await controller.flush()
    await pilot.pause()


def status_text(app: TuiApp) -> str:
    content = app.query_one("#status", StatusBar).content
    return str(getattr(content, "plain", "") or "")


def transcript_text(app: TuiApp) -> str:
    parts = []
    scroll = app.query_one("#transcript", TranscriptScroll)
    for widget in scroll.children:
        for stat in widget.query(Static):
            content = getattr(stat, "content", None)
            parts.append(str(getattr(content, "plain", "") or getattr(content, "markup", "")))
    return "\n".join(parts)


# --- booting --------------------------------------------------------------


@pytest.mark.parametrize("startup_warning", [True, False])
async def test_unavailable_model_keeps_the_error_in_the_transcript(
    startup_warning: bool,
) -> None:
    message = "Provider 'future' is unavailable"
    backend = ScriptedBackend()
    if not startup_warning:
        backend.open_error = XBotClientError(
            400, ErrorResponse(code="provider_not_found", message=message)
        )
    app = tui_app(backend, model_warning=message if startup_warning else "")
    async with app.run_test(size=(70, 24)) as pilot:
        await settle(pilot)
        assert "Model unavailable" in status_text(app)
        assert "/settings" not in status_text(app)
        assert "! " in transcript_text(app)
        assert message in transcript_text(app)
        app.query_one("#composer", Composer).load_text("/debug")
        await pilot.press("enter")
        await settle(pilot)
        assert "debug(client)" in transcript_text(app)
        assert "Event cursor 0" in transcript_text(app)
        assert "Pending interactions 0" in transcript_text(app)
        assert not backend.sent


async def test_attached_session_uses_saved_workspace_for_ui_and_relative_paths() -> None:
    backend = ScriptedBackend(threads=(thread(workspace_root="/saved/workspace"),))
    app = app_for(backend, workspace="/launch/directory")
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert app.workspace == "/saved/workspace"
        assert app.controller.status_model().workspace == "/saved/workspace"


async def test_ctrl_e_moves_to_line_end_without_expanding_blocks() -> None:
    app = app_for(ScriptedBackend())
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("first line\nsecond line")
        composer.input.cursor_location = (0, 2)
        await pilot.press("ctrl+e")
        assert composer.input.cursor_location == (0, 10)
        await pilot.press("shift+enter", "x", "ctrl+z")
        assert composer.text == "first line\n\nsecond line"
        await pilot.press("ctrl+z")
        assert composer.text == "first line\nsecond line"


@pytest.mark.parametrize(("text", "selected"), [("bold", "bold"), ("中文", "中文")])
async def test_ctrl_c_copies_rendered_markdown_without_exiting(text: str, selected: str) -> None:
    from XBotv2.tui.impl.view.entries import TranscriptBody

    backend = ScriptedBackend(session=snapshot(history=(
        AssistantRecord.model_validate(assistant_record("a-md", f"**{text}** and `code`")),
    )))
    app = app_for(backend)
    copied = []
    app.copy_to_clipboard = copied.append
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        assert app.controller is not None
        app.controller.dispatch(backend.session)
        await settle(pilot)
        body = app.query_one(TranscriptBody)
        await pilot.mouse_down(body, offset=(2, 0))
        await pilot.hover(body, offset=(6, 0))
        await pilot.mouse_up(body, offset=(6, 0))
        assert app.screen.get_selected_text() == selected
        await pilot.press("ctrl+c")
        assert copied == [selected]
        assert app.is_running


@pytest.mark.parametrize("available", [True, False])
async def test_local_wsl_clipboard_and_terminal_fallback(monkeypatch, available) -> None:
    from unittest.mock import AsyncMock

    app = app_for(ScriptedBackend())
    monkeypatch.setenv("WSL_INTEROP", "test")
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    native = AsyncMock()
    native.returncode = 0
    start = AsyncMock(return_value=native, side_effect=None if available else FileNotFoundError())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    sent = []
    app.copy_to_clipboard = sent.append
    text = "中文 😀\nsecond line"
    assert await app._send_terminal_clipboard(text)
    if available:
        native.communicate.assert_awaited_once_with(text.encode("utf-16-le"))
        assert not sent
    else:
        assert sent == [text]


async def test_the_app_boots_and_shows_a_status_line() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert app.controller is not None
        assert "p/m" in status_text(app)
        assert not app.query_one("#jump-to-bottom").display
        assert not app.query("#thinking-activity")


async def test_session_context_and_runtime_status_share_the_bottom_statusline() -> None:
    app = app_for(ScriptedBackend())
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        status = app.query_one("#status", StatusBar)
        shown = status_text(app)
        assert "p/m" in shown
        assert len(app.query("#session")) == 0
        assert app.query_one("#transcript").region.y == 0
        assert app.query_one("#composer").region.y < status.region.y


async def test_single_bottom_bar_preserves_draft_and_status_on_resize() -> None:
    from rich.cells import cell_len

    app = app_for(ScriptedBackend())
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        status = app.query_one("#status", StatusBar)
        hint = app.query_one("#shortcut-hint", Static)
        composer.load_text("draft survives resize")

        assert status.region.y == hint.region.y == 23
        assert hint.content.plain == "? Shortcuts"
        assert cell_len(status_text(app)) <= status.region.width

        await pilot.resize_terminal(60, 28)
        await pilot.pause()

        assert status.region.y == hint.region.y == 27
        assert status.region.right < hint.region.x
        assert cell_len(status_text(app)) <= status.region.width
        assert composer.text == "draft survives resize"
        assert app.screen.focused is composer.input


async def test_scrolled_transcript_keeps_its_visible_entry_when_width_changes() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        assert app.controller is not None
        app.controller.dispatch(snapshot(
            history=[
                human_record(
                    f"m{index}",
                    f"message {index}: " + "a long conversation segment " * 4,
                )
                for index in range(20)
            ]
        ))
        await app.controller.flush()
        await settle(pilot)
        scroll = app.query_one("#transcript", TranscriptScroll)
        assert scroll.max_scroll_y > 1
        scroll.scroll_to(
            y=min(14, scroll.max_scroll_y - 1), animate=False, immediate=True
        )
        await settle(pilot)

        def first_visible_entry() -> str | None:
            viewport = scroll.region
            assert app.view is not None
            for entry_id in app.view.transcript.mounted_ids:
                widget = app.view.transcript.widget_for(entry_id)
                if widget is not None and widget.region.bottom > viewport.y:
                    return entry_id
            return None

        anchor = first_visible_entry()
        assert anchor is not None, (
            scroll.region,
            scroll.scroll_y,
            app.view.transcript.mounted_ids,
            tuple(
                (entry_id, app.view.transcript.widget_for(entry_id).region)
                for entry_id in app.view.transcript.mounted_ids
                if app.view.transcript.widget_for(entry_id) is not None
            ),
        )
        anchor_widget = app.view.transcript.widget_for(anchor)
        assert anchor_widget is not None
        visible_y = anchor_widget.region.y - scroll.region.y
        assert app.view is not None
        assert app.view.transcript.reader_at_end is False
        composer = app.query_one("#composer", Composer)
        composer.load_text("draft survives reflow")
        composer.focus()
        composer.input.selection = ((0, 0), (0, 5))

        await pilot.resize_terminal(50, 28)
        await settle(pilot)

        assert first_visible_entry() == anchor
        resized_anchor = app.view.transcript.widget_for(anchor)
        assert resized_anchor is not None
        assert resized_anchor.region.y - scroll.region.y == visible_y
        assert app.view.transcript.reader_at_end is False
        assert composer.text == "draft survives reflow"
        assert composer.input.selected_text == "draft"
        assert app.screen.focused is composer.input


@pytest.mark.parametrize("navigation", ["escape", "ctrl+end", "click"])
async def test_jump_to_bottom_keeps_the_draft_and_leaves_the_turn_running(navigation: str) -> None:
    from XBotv2.agentloop.api.outputs import AssistantTextDelta

    backend = ScriptedBackend(
        session=snapshot(history=[human_record(f"m{i}", f"Message {i}") for i in range(30)]),
        threads=(thread(turn_status="running"),),
    )
    app = app_for(backend, transcript_limit=40)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        assert app.controller is not None
        transcript = app.query_one(TranscriptScroll)
        jump = app.query_one("#jump-to-bottom", Button)
        composer = app.query_one(Composer)
        composer.load_text("unsent draft")
        await settle(pilot)
        assert transcript.max_scroll_y > 0, (transcript.region, transcript.virtual_size, len(transcript.children))
        assert transcript.is_vertical_scroll_end and not jump.display
        viewport = transcript.region

        await pilot.press("pageup")
        await settle(pilot)
        assert not transcript.is_vertical_scroll_end and jump.display, (
            transcript.scroll_y, transcript.max_scroll_y, jump.display,
        )
        assert jump.region.bottom == viewport.bottom and transcript.region == viewport
        assert jump.region.x > viewport.x + viewport.width // 2

        if navigation == "click":
            assert await pilot.click(jump)
        else:
            await pilot.press(navigation)
        await settle(pilot)

        assert transcript.is_vertical_scroll_end and not jump.display
        assert not backend.interrupts and not backend.review_takeovers
        assert composer.text == "unsent draft" and app.focused is composer.input

        app.controller.dispatch(AssistantTextDelta(text="Latest output\n" * 20))
        await settle(pilot)
        assert transcript.is_vertical_scroll_end and not jump.display


async def test_the_app_reads_the_thread_so_a_running_turn_shows_as_running() -> None:
    """Attaching mid-turn shows activity inside the transcript."""
    backend = ScriptedBackend(threads=(thread(turn_status="running"),))
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert "Thinking" in str(app.query_one("#thinking-activity", Static).content)


async def test_connecting_starts_the_background_tasks() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        names = {task.get_name() for task in app.background_tasks}
        assert names == {"tui-read", "tui-render", "tui-watch"}


# --- a turn renders -------------------------------------------------------


async def test_a_scripted_turn_reaches_the_screen() -> None:
    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    ("turn_started", {"turn": 1}),
                    ("assistant_text_delta", {"text": "working on it"}),
                    ("assistant_completed", assistant_record("a1", "working on it")),
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        rendered = transcript_text(app)
        assert "working on it" in rendered
        assert not app.query("#thinking-activity")


async def test_open_ended_user_input_uses_a_focused_typed_response_screen() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert app.controller is not None
        app.controller.dispatch(InteractionOpened(request=UserInputRequest(
            interaction_id="open-answer",
            source="plugin",
            question="What should the release note say?",
        )))
        await app.controller.flush()
        await pilot.pause()

        assert bool(app.query(InteractionInputPanel))
        await pilot.press("s", "h", "i", "p", "enter")
        await settle(pilot)

        assert backend.interaction_responses[-1] == {
            "kind": "user_input",
            "session_id": SESSION,
            "thread_id": THREAD,
            "request_id": "open-answer",
            "answer": "ship",
        }
        assert app.screen.focused is app.query_one("#composer", Composer).input


async def test_attach_rebuilds_a_pending_interaction_from_the_server_snapshot() -> None:
    request = UserInputRequest(
        interaction_id="resumed-answer",
        source="plugin",
        question="Which release channel?",
        options=(
            {"label": "Stable", "description": "Publish to all users"},
            {"label": "Preview", "description": "Publish to early adopters"},
        ),
    )
    backend = ScriptedBackend(session=snapshot(pending_interactions=(request,)))
    app = app_for(backend)

    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)

        assert bool(app.query(SelectionPanel))
        assert app.query_one(SelectionPanel).title_text == "Question"
        assert "Which release channel?" in app.query_one(SelectionPanel).description_text
        assert "Stable" in selection_text(app)
        await pilot.press("enter")
        await settle(pilot)

        assert backend.interaction_responses[-1] == {
            "kind": "user_input",
            "session_id": SESSION,
            "thread_id": THREAD,
            "request_id": "resumed-answer",
            "answer": "Stable",
        }


async def test_tui_routes_delegated_approval_to_the_origin_thread() -> None:
    from XBotv2.interactions.api.protocol import PendingSessionInteractions, PendingThreadInteraction

    backend = ScriptedBackend()
    request = PermissionRequest(
        interaction_id="worker-sandbox",
        source="sandbox",
        subject=NamedPermission(tool="sandbox.add_resource", params={"path": "report.txt"}),
        reason="Read the report",
        session_scope_label="Allow for this thread",
    )

    async def pending(session_id):
        assert session_id == SESSION
        return PendingSessionInteractions(items=(
            PendingThreadInteraction(thread_id="worker", request=request.model_dump(mode="json")),
        ))

    backend.list_pending_interactions = pending
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert app.controller is not None
        await app.controller.transport.watchdog_once()
        await settle(pilot)
        assert "Requesting thread: worker" in app.query_one(SelectionPanel).description_text
        assert not app.controller.state.pending_interactions
        await pilot.press("down", "enter")
        await settle(pilot)
        assert backend.interaction_responses[-1] == {
            "kind": "permission", "session_id": SESSION, "thread_id": "worker",
            "request_id": "worker-sandbox", "decision": "allow", "scope": "session",
        }


async def test_escape_denies_a_permission_instead_of_abandoning_it() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    request = PermissionRequest(
        interaction_id="permission-escape",
        source="permissions",
        subject=NamedPermission(tool="shell"),
        reason="Run a command",
        review_reason="Automatic review was interrupted for manual approval.",
    )
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert app.controller is not None
        app.controller.dispatch(PermissionReviewStatus(
            interaction_id=request.interaction_id, thread_id=THREAD, subject="shell",
            status="needs_human", reason=request.review_reason,
        ))
        app.controller.dispatch(InteractionOpened(request=request))
        await app.controller.flush()
        await pilot.pause()
        panel = app.query_one(SelectionPanel)
        assert "Run a command" in panel.description_text
        assert f"Auto-review · {request.review_reason}" in panel.description_text
        assert all(row.tooltip is None for row in panel.query(".selection-row"))
        assert "Awaiting human review" not in transcript_text(app)
        assert not app.query_one(Composer).display
        assert "Approval required" in status_text(app)

        await pilot.press("escape")
        await settle(pilot)

        assert backend.interaction_responses[-1] == {
            "kind": "permission",
            "session_id": SESSION,
            "thread_id": THREAD,
            "request_id": "permission-escape",
            "decision": "deny",
            "scope": "once",
        }


@pytest.mark.parametrize("route_missing", [False, True])
async def test_escape_does_not_stop_turn_when_the_review_has_just_finished(route_missing: bool) -> None:
    class Backend(ScriptedBackend):
        async def take_over_permission_review(self, session_id, thread_id, *, request_id=None):
            if route_missing and request_id is None:
                raise XBotClientError(404, ErrorResponse(code="not_found", message="Not Found"))
            return await super().take_over_permission_review(session_id, thread_id, request_id=request_id)

    backend = Backend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert app.controller is not None
        review = PermissionReviewStatus(
            interaction_id="reviewed-request", thread_id=THREAD, subject="edit", status="reviewing",
        )
        app.controller.dispatch(review)
        await pilot.press("escape")
        assert backend.review_takeovers == [(SESSION, THREAD, review.interaction_id)]
        assert not backend.interrupts

        app.controller.dispatch(review.model_copy(update={"status": "denied", "reason": "Scope too broad."}))
        await pilot.press("escape")
        assert backend.interrupts == 1


async def test_external_interaction_resolution_closes_its_stale_prompt() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert app.controller is not None
        app.controller.dispatch(InteractionOpened(request=UserInputRequest(
            interaction_id="external-answer",
            source="plugin",
            question="This may be answered elsewhere",
        )))
        await app.controller.flush()
        await pilot.pause()
        assert bool(app.query(InteractionInputPanel))

        app.controller.dispatch(InteractionResolved(payload=UserInputRecorded(
            interaction_id="external-answer",
            resolution=Answered(answer="answered in another client"),
        )))
        await app.controller.flush()
        await pilot.pause()

        assert not bool(app.query(InteractionInputPanel))
        assert backend.interaction_responses == []
        assert app.screen.focused is app.query_one("#composer", Composer).input


async def test_a_short_assistant_reply_uses_only_its_content_height() -> None:
    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    ("turn_started", {"turn": 1}),
                    ("message", {"kind": "human_input", "id": "in-1", "content": "hi"}),
                    ("assistant_text_delta", {"text": "A short reply."}),
                    ("assistant_completed", assistant_record("a1", "A short reply.")),
                    ("error", {
                        "code": "provider_error",
                        "message": "A reported error.",
                        "exception_type": "RuntimeError",
                    }),
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assistant = app.query_one(".assistant")
        assert assistant.region.height <= 5
        assert "A reported error." in transcript_text(app)


async def test_multiline_paste_reaches_the_server_once_without_text_loss() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    pasted = "第一行\nsecond line 🌱\n"
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        app.post_message(Paste(pasted))
        await pilot.pause()
        composer = app.query_one("#composer", Composer)
        assert composer.text == pasted

        await pilot.press("enter")
        await settle(pilot)

        assert len(backend.sent) == 1
        assert backend.sent[0]["content"] == pasted
        assert composer.text == ""


async def test_ctrl_c_copies_selected_transcript_text_and_only_quits_without_selection() -> None:
    from textual.widgets import Static

    backend = ScriptedBackend()
    app = app_for(backend)
    copied: list[str] = []
    app.copy_to_clipboard = copied.append
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("composer text")
        composer.input.selection = ((0, 0), (0, 8))
        await pilot.press("ctrl+c")
        assert copied == ["composer"]
        assert app.is_running

        composer.load_text("")
        text = Static("select this text")
        await app.query_one("#transcript").mount(text)
        await pilot.pause()
        app.screen._select_all_in_widget(text)
        assert app.screen.get_selected_text() == "select this text"
        await pilot.press("ctrl+c")
        assert copied == ["composer", "select this text"]
        assert app.is_running
        assert app.screen.get_selected_text() is None
        await pilot.press("ctrl+c")
        assert not app.is_running


async def test_the_prompt_entry_loses_its_sending_marker_once_accepted() -> None:
    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    ("turn_started", {"turn": 1}),
                    ("message", {"kind": "human_input", "id": "in-1", "content": "hello"}),
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend, new_input_id=lambda: "in-1")
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        await app.controller.submit("hello", delivery="queue")
        await settle(pilot)
        rendered = transcript_text(app)
        assert "hello" in rendered
        assert "sending" not in rendered


async def test_jobs_appear_in_their_panel() -> None:
    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    (
                        "job_updated",
                        {"view": {
                            "id": "j1",
                            "kind": "agent",
                            "label": "review the diff",
                            "state": "running",
                            "elapsed_ms": 1,
                        }},
                    )
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        panel = app.query_one("#jobs", JobPanel)
        assert panel.rows == 1
        assert "review the diff" in panel.row_text("j1")
        assert panel.display is True
        assert "1 background task · running" == app.query_one("#job-panel").title
        assert "1 task" not in status_text(app)


# --- keys -----------------------------------------------------------------


async def test_enter_in_the_composer_sends_a_message() -> None:
    backend = ScriptedBackend(streams=[stream(hold=True)])
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("please look at this")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.sent, "the message must reach the server"
        assert backend.sent[0]["content"] == "please look at this"
        assert backend.sent[0]["delivery"] is None
        assert composer.text == ""


async def test_ctrl_enter_steers_through_the_production_app_path() -> None:
    backend = ScriptedBackend(
        threads=(thread(turn_status="running"),),
        streams=[stream(*frames(("turn_started", {"turn": 1})), hold=True)],
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        assert composer.input.placeholder == "Send a follow-up"
        composer.load_text("change direction")
        await pilot.press("ctrl+enter")
        await settle(pilot)
        assert backend.sent[-1]["content"] == "change direction"
        assert backend.sent[-1]["delivery"] == "steer"

        composer.load_text("use the fallback key")
        await pilot.press("alt+s")
        await settle(pilot)
        assert backend.sent[-1]["content"] == "use the fallback key"
        assert backend.sent[-1]["delivery"] == "steer"


async def test_escape_interrupts_the_running_turn() -> None:
    backend = ScriptedBackend(
        threads=(thread(turn_status="running"),),
        streams=[stream(*frames(("turn_started", {"turn": 1})), hold=True)],
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert backend.interrupts == 1


async def test_page_up_moves_the_transcript_window() -> None:
    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    *[
                        ("message", {"kind": "human_input", "id": f"m{index}", "content": str(index)})
                        for index in range(30)
                    ]
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(80, 12)) as pilot:
        await settle(pilot)
        view = app.view
        assert view is not None
        newest = view.transcript.mounted_ids
        assert newest == tuple(f"m{index}" for index in range(20, 30))
        for _ in range(5):
            await pilot.press("pageup")
            await settle(pilot)
            if view.transcript.mounted_ids != newest:
                break
        assert view.transcript.mounted_ids == tuple(f"m{index}" for index in range(15, 25))
        for _ in range(5):
            await pilot.press("pagedown")
            await settle(pilot)
            if view.transcript.mounted_ids == newest:
                break
        assert view.transcript.mounted_ids == newest


async def test_pageup_reads_long_message_before_loading_older_entries() -> None:
    from XBotv2.agentloop.api.outputs import AssistantTextDelta

    app = app_for(ScriptedBackend(), transcript_limit=4)
    async with app.run_test(size=(80, 12)) as pilot:
        await settle(pilot)
        for index in range(4):
            app.controller.dispatch(human_record(f"m{index}", str(index)))
        app.controller.dispatch(AssistantTextDelta(text="\n".join(f"line {i}" for i in range(80))))
        await app.controller.flush()
        await settle(pilot)
        scroll = app.view.transcript.container
        assert scroll.scroll_y > scroll.size.height
        mounted = app.view.transcript.mounted_ids
        before = scroll.scroll_y
        await pilot.press("pageup")
        await settle(pilot)
        assert 0 < scroll.scroll_y < before
        assert app.view.transcript.mounted_ids == mounted
        assert "line 0" in transcript_text(app)


# --- lifecycle ------------------------------------------------------------


async def test_shutting_down_cancels_every_task() -> None:
    backend = ScriptedBackend(streams=[stream(hold=True)])
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert app.background_tasks
    assert app.background_tasks == (), "no task may outlive the app"


async def test_a_disconnect_is_visible_on_screen() -> None:
    backend = ScriptedBackend(streams=[stream(*frames(("turn_started", {"turn": 1})))])
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot, seconds=0.12)
        assert "Disconnected" in status_text(app)
        assert "stream" in transcript_text(app).lower() or "ended" in transcript_text(app).lower()


# --- slash-command completion --------------------------------------------


async def test_typing_a_slash_shows_the_completion_popup() -> None:
    from XBotv2.tui.impl.view.completion import CompletionPopup

    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.focus()
        await pilot.press("/", "h", "e")
        await settle(pilot)
        popup = app.query_one("#completion", CompletionPopup)
        assert app.completion.visible is True
        assert popup.visible is True
        assert app.completion.current is not None
        assert app.completion.current.name == "help"
        usage = popup.query_one(".completion-usage")
        assert usage.display and str(usage.content) == "/help [command]"
        assert usage.region.y > popup.query_one(".selected").region.y
        assert usage.region.bottom <= composer.region.y


async def test_tab_accepts_the_highlighted_command() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.focus()
        await pilot.press("/", "c", "l")
        await settle(pilot)
        await pilot.press("tab")
        await settle(pilot)
        assert composer.text == "/clear-screen"
        assert app.completion.visible is False


async def test_escape_dismisses_the_popup_without_clearing_the_input() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.focus()
        await pilot.press("/", "h")
        await settle(pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert app.completion.visible is False
        assert composer.text == "/h"


async def test_the_popup_hides_once_arguments_are_typed() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.focus()
        await pilot.press("/", "h", "e", "l", "p", "space")
        await settle(pilot)
        assert app.completion.visible is False


async def test_the_app_adopts_the_server_command_catalogue() -> None:
    from XBotv2.commands.api.contracts import CommandDescription

    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        app.merge_commands((
            CommandDescription(
                name="status",
                slash="/status",
                kind="server",
                description="show the current status",
                usage="/status",
                exclusive=False,
            ),
        ))
        assert app.commands.get("status") is not None
        parsed = app.commands.parse("/status")
        assert parsed is not None and parsed.name == "status"


async def test_discovered_server_command_executes_without_client_registration() -> None:
    from XBotv2.commands.api.contracts import CommandDescription

    backend = ScriptedBackend(commands=(CommandDescription(
        name="new-command", slash="/new-command", kind="server",
        description="New server capability", usage="/new-command <value>", exclusive=False,
    ),))
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        app.query_one("#composer", Composer).load_text("/new-command example")
        await pilot.press("enter")
        await settle(pilot)
    assert backend.command_calls[-1]["raw"] == "/new-command example"


async def test_one_pageup_loads_and_displays_the_previous_server_page() -> None:
    from XBotv2.tui.tests.factories import history_page

    backend = ScriptedBackend(
        session=snapshot(
            history=[human_record(f"tail-{index}", f"tail {index}") for index in range(10)],
            history_cursor="older-cursor",
        ),
        pages=[history_page(*[
            human_record(f"old-{index}", f"older {index}") for index in range(10)
        ])],
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert app.view is not None
        assert app.view.transcript.mounted_ids == tuple(
            f"tail-{index}" for index in range(10)
        )

        for _ in range(10):
            await pilot.press("pageup")
            await settle(pilot)
            if backend.page_reads:
                break

        assert backend.page_reads[-1]["before_id"] == "tail-0"
        assert app.view.transcript.mounted_ids == (
            *[f"old-{index}" for index in range(5, 10)],
            *[f"tail-{index}" for index in range(5)],
        )


async def test_scrolling_loads_adjacent_server_pages_and_keeps_boundary() -> None:
    from XBotv2.tui.tests.factories import history_page

    backend = ScriptedBackend(
        session=snapshot(history=[human_record(f"tail-{i}", f"tail {i}") for i in range(10)], history_cursor="older"),
        pages=[
            history_page(*[human_record(f"old-{i}", f"old {i}") for i in range(10)], older_cursor="older-again"),
            history_page(*[human_record(f"earlier-{i}", f"earlier {i}") for i in range(10)]),
        ],
    )
    app = app_for(backend)
    async with app.run_test(size=(80, 12)) as pilot:
        await settle(pilot)
        transcript = app.view.transcript
        scroll = transcript.container
        scroll.post_message(ScrollTo(y=0, animate=False))
        boundary = transcript.widget_for("tail-0")
        assert boundary is not None
        await settle(pilot)
        assert len(backend.page_reads) == 1
        assert transcript.widget_for("tail-0") is boundary
        assert abs(boundary.region.y - scroll.region.y) <= 1
        for _ in range(12):
            await pilot.press("pageup")
            await settle(pilot)
            if len(backend.page_reads) >= 2:
                break
        assert len(backend.page_reads) == 2
        assert any(name.startswith("earlier-") for name in transcript.mounted_ids)
        assert transcript.widget_count <= transcript.limit
        for _ in range(16):
            await pilot.press("pagedown")
            await settle(pilot)
            if not app.view.can_jump_to_bottom(app.controller.transcript):
                break
        assert transcript.anchor is None and scroll.is_vertical_scroll_end
        assert len(backend.page_reads) == 2
        assert app.controller._history_state is None
        assert "tail-9" in transcript.mounted_ids


async def test_resumed_folded_history_stays_filled_during_fast_wheel_reversals() -> None:
    from textual.events import MouseScrollDown, MouseScrollUp
    from XBotv2.session.api.records import ToolRecord
    from XBotv2.tui.tests.factories import history_page

    recent = [
        ToolRecord.model_validate(tool_record(str(i), "shell", "ok"))
        if i % 10 else human_record(f"tail-{i}", f"tail {i}")
        for i in range(50)
    ]
    backend = ScriptedBackend(
        session=snapshot(history=recent, history_cursor="older"),
        pages=[history_page(*(human_record(f"old-{i}", f"older {i}") for i in range(50)))],
    )
    app = app_for(backend, transcript_limit=100)
    async with app.run_test(size=(90, 35)) as pilot:
        await settle(pilot)
        transcript = app.view.transcript
        scroll = transcript.container
        previous = transcript.widget_for("old-49")
        assert previous is not None and scroll.max_scroll_y > 0
        for direction in (MouseScrollUp, MouseScrollDown) * 4:
            for _ in range(8):
                scroll.post_message(direction(scroll, 2, 2, 0, 0, 0, False, False, False))
            await pilot.pause()
            viewport = scroll.scrollable_content_region
            rows = app.screen._compositor.render_strips()
            assert any(row.text.strip() for row in rows[viewport.bottom - 2:viewport.bottom])
            assert transcript.widget_for("old-49") is previous
        assert len(backend.page_reads) == 1
        assert scroll.is_vertical_scroll_end
        assert not app.controller.composer_model().viewing_history


async def test_wheel_reversal_during_history_request_uses_the_new_layout() -> None:
    from textual.events import MouseScrollDown
    from XBotv2.tui.tests.factories import history_page

    backend = ScriptedBackend(
        session=snapshot(history=[human_record(str(i), f"current {i}") for i in range(20)], history_cursor="older"),
        pages=[history_page(*(human_record(f"old-{i}", f"earlier {i}") for i in range(20)))],
    )
    requested, release = asyncio.Event(), asyncio.Event()
    fetch = backend.list_messages

    async def delayed(*args, **kwargs):
        requested.set()
        await release.wait()
        return await fetch(*args, **kwargs)

    backend.list_messages = delayed
    app = app_for(backend, transcript_limit=100)
    async with app.run_test(size=(80, 18)) as pilot:
        await settle(pilot)
        view = app.view.transcript
        scroll = view.container
        scroll.scroll_history(older=True, rows=scroll.max_scroll_y)
        await asyncio.wait_for(requested.wait(), 3)
        for _ in range(3):
            scroll.post_message(MouseScrollDown(scroll, 2, 2, 0, 0, 0, False, False, False))
        await pilot.pause()
        release.set()
        await settle(pilot)
        assert view.widget_for("0").region.y == scroll.region.y - 3 * app.scroll_sensitivity_y
        assert len(backend.page_reads) == 1


async def test_archived_tool_groups_create_details_on_demand() -> None:
    from XBotv2.session.api.records import ToolRecord
    from XBotv2.tui.impl.view.transcript import ToolGroup

    records = [
        ToolRecord.model_validate(tool_record(str(i), "shell", "one\ntwo")) for i in range(4)
    ]
    app = app_for(ScriptedBackend(session=snapshot(history=records)))
    async with app.run_test(size=(90, 24)) as pilot:
        await settle(pilot)
        group = app.query_one(ToolGroup)
        assert not app.query(".tool-call")
        await pilot.press("ctrl+o")
        await settle(pilot)
        assert group.expanded
        calls = list(app.query(".tool-call"))
        assert len(calls) == 4
        assert all(call.expanded and "two" in call.shown_text for call in calls)
        await pilot.press("ctrl+o")
        await settle(pilot)
        assert not group.expanded
        await pilot.click(group.head_widget)
        await settle(pilot)
        assert group.expanded and list(app.query(".tool-call")) == calls


async def test_bulk_expansion_loads_only_visible_calls_and_preserves_scroll_position() -> None:
    from textual.events import MouseScrollDown, MouseScrollUp

    from XBotv2.session.api.records import AssistantRecord, ToolRecord
    from XBotv2.tui.impl.view.transcript import ToolGroup

    records = [
        ToolRecord.model_validate(tool_record("earlier", "shell", "earlier output")),
        AssistantRecord.model_validate(assistant_record("note", "Next steps")),
    ] + [
        ToolRecord.model_validate(tool_record(str(i), "shell", "one\ntwo\n" * 6)) for i in range(60)
    ]
    app = app_for(ScriptedBackend(session=snapshot(history=records)), transcript_limit=100)
    async with app.run_test(size=(80, 20)) as pilot:
        await settle(pilot)
        await pilot.press("ctrl+o")
        await settle(pilot)
        group = app.query_one(ToolGroup)
        scroll = app.view.transcript.container
        assert group.expanded and 0 < len(app.query(".tool-call")) < len(records)
        assert scroll.is_vertical_scroll_end
        assert group.members[-1].query_one(".tool-call").expanded
        assert group.members[1].deferred_tool is not None

        for _ in range(8):
            before = scroll.visible_entry_rows()
            for event in (MouseScrollUp, MouseScrollUp, MouseScrollDown):
                scroll.post_message(event(scroll, 2, 2, 0, 0, 0, False, False, False))
            await settle(pilot)
            after = scroll.visible_entry_rows()
            assert any(after.get(row) == y + app.scroll_sensitivity_y for row, y in before.items())
        scroll.scroll_home(animate=False, immediate=True)
        await settle(pilot)
        assert group.members[0].query_one(".tool-call").expanded
        await pilot.press("ctrl+o")
        await settle(pilot)
        assert not group.expanded
        assert not scroll._pending_open
        assert not any(call.expanded for call in app.query(".tool-call"))


async def test_resizing_at_the_live_tail_leaves_first_key_in_the_composer() -> None:
    from XBotv2.tui.tests.factories import history_page

    backend = ScriptedBackend(
        session=snapshot(
            history=[human_record(f"tail-{i}", f"tail {i}") for i in range(10)],
            history_cursor="older",
        ),
        pages=[history_page(human_record("old", "earlier"))],
    )
    app = app_for(backend)
    async with app.run_test(size=(80, 12)) as pilot:
        await settle(pilot)
        scroll = app.view.transcript.container
        assert scroll.scroll_y > 0 and scroll.following_tail

        await pilot.resize_terminal(80, 50)
        await pilot.press("q")
        await settle(pilot)
        assert app.view.composer.text == "q"
        assert not backend.page_reads
        assert not app.controller.composer_model().viewing_history

        await pilot.press("u")
        assert app.view.composer.text == "qu"
        await pilot.press("pageup")
        await settle(pilot)
        assert backend.page_reads[0]["before_id"] == "tail-0"


async def test_pageup_reveals_loaded_history_when_both_pages_fit_the_window() -> None:
    """The production 50-record page must work with its 100-entry DOM window."""
    from XBotv2.tui.tests.factories import history_page

    backend = ScriptedBackend(
        session=snapshot(
            history=[
                human_record(f"tail-{index}", f"tail {index}: " + "recent " * 8)
                for index in range(25)
            ],
            history_cursor="older-cursor",
        ),
        pages=[history_page(*[
            human_record(f"old-{index}", f"older {index}: " + "history " * 8)
            for index in range(25)
        ])],
    )
    app = app_for(backend, transcript_limit=100)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        transcript = app.view.transcript
        boundary_rows = []

        def observe_layout(_screen):
            boundary = transcript.widget_for("tail-0")
            if transcript.widget_for("old-24") is not None and boundary is not None:
                boundary_rows.append(boundary.region.y - transcript.container.region.y)

        app.screen.screen_layout_refresh_signal.subscribe(
            transcript.container, observe_layout, immediate=True,
        )

        for _ in range(10):
            await pilot.press("pageup")
            await settle(pilot)
            if backend.page_reads:
                break

        assert backend.page_reads[-1]["before_id"] == "tail-0"
        assert boundary_rows and all(abs(row) <= 1 for row in boundary_rows)
        old = app.view.transcript.widget_for("old-24")
        viewport = app.view.transcript.container.region
        assert old is not None
        boundary = app.view.transcript.widget_for("tail-0")
        assert boundary is not None and boundary.region.y == viewport.y
        assert old.region.bottom <= boundary.region.y
        app.view.transcript.container.scroll_relative(y=-3, animate=False, immediate=True)
        await settle(pilot)
        assert old.region.bottom > viewport.y

        for _ in range(10):
            await pilot.press("pagedown")
            await settle(pilot)
            tail = app.view.transcript.widget_for("tail-24")
            if tail is not None and tail.region.y < viewport.bottom and tail.region.bottom > viewport.y:
                break

        tail = app.view.transcript.widget_for("tail-24")
        assert tail is not None
        assert tail.region.y < viewport.bottom and tail.region.bottom > viewport.y
        assert transcript.widget_for("old-24") is old
        assert len(backend.page_reads) == 1


# --- the command palette and slash commands ------------------------------


async def test_ctrl_p_opens_the_palette_and_fills_the_composer() -> None:
    from XBotv2.tui.impl.view.palette import CommandPalette

    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        await pilot.press("ctrl+p")
        await settle(pilot)
        assert bool(app.query(CommandPalette))
        await pilot.press("down", "enter")
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        assert composer.text.startswith("/")


async def test_a_slash_command_is_run_locally_not_sent_as_a_message() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/help")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.sent == [], "a client command must never reach the server"
        assert "clear-screen" in transcript_text(app)


async def test_help_for_one_command_uses_its_catalogue_description() -> None:
    backend = ScriptedBackend(
        commands=(
            command(
                "compact",
                description="Replace older turns with a summary",
                usage="/compact [instructions]",
                parameters={"instructions": "optional summary guidance"},
                examples=("/compact", "/compact preserve file names"),
            ),
        )
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/help compact")
        await pilot.press("enter")
        await settle(pilot)
        rendered = transcript_text(app)
        assert "Replace older turns with a summary" in rendered
        assert "Usage: /compact [instructions]" in rendered
        assert "instructions  optional summary guidance" in rendered
        assert "/compact preserve file names" in rendered
        assert "/clear-screen" not in rendered, "one-command help is not the catalogue"
        assert backend.sent == []


async def test_help_resolves_the_same_aliases_as_command_execution() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/help /q")
        await pilot.press("enter")
        await settle(pilot)
        rendered = transcript_text(app)
        assert "Usage: /exit" in rendered
        assert "/clear-screen" not in rendered


async def test_help_reports_an_unknown_command() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/help missing")
        await pilot.press("enter")
        await settle(pilot)
        assert "Unknown command: /missing" in transcript_text(app)


async def test_help_rejects_more_than_one_command_name() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/help status extra")
        await pilot.press("enter")
        await settle(pilot)
        assert "Usage: /help [command]" in transcript_text(app)


async def test_an_unknown_command_is_reported_and_not_sent() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/nope")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.sent == []
        assert "Unknown command" in transcript_text(app)


async def test_clear_screen_forgets_the_rendered_conversation() -> None:
    backend = ScriptedBackend(
        streams=[stream(*frames(("message", {"kind": "human_input", "id": "m1", "content": "kept"})), hold=True)]
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert "kept" in transcript_text(app)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/clear-screen")
        await pilot.press("enter")
        await settle(pilot)
        assert app.view is not None
        assert app.view.transcript.mounted_ids == ()
        assert app.controller.state.timeline.get("m1") is None
        assert backend.sent == []


async def test_exit_quits_the_app() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/exit")
        await pilot.press("enter")
        await settle(pilot)
        assert app.is_running is False


def test_the_app_uses_the_theme_module() -> None:
    """Otherwise the stylesheet could rot in a file nothing reads."""
    from XBotv2.tui.impl.theme import TUI_CSS

    assert TuiApp.CSS == TUI_CSS
    assert TuiApp.ENABLE_COMMAND_PALETTE is False, (
        "Textual's own ctrl+p palette would take the binding"
    )


# --- /session: list, pick, switch ----------------------------------------


def summary(session_id: str, *, title: str = "", status: str = "inactive"):
    from XBotv2.session.api.contracts import SessionSummary

    return SessionSummary(
        session_id=session_id, status=status, title=title or session_id, blank=False
    )


async def test_slash_session_switches_to_the_named_session() -> None:
    from XBotv2.tui.tests.factories import snapshot

    backend = ScriptedBackend()
    backend.session = snapshot(
        session_id="tui-e2e",
        history=[human_record("n1", "old history")],
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        backend.session = snapshot(
            session_id="other-session",
            history=[human_record("n2", "from the other one")],
        )
        composer = app.query_one("#composer", Composer)
        composer.load_text("/session other-session")
        await pilot.press("enter")
        await settle(pilot)
        rendered = transcript_text(app)
        assert "from the other one" in rendered
        assert "old history" not in rendered
        assert app.controller is not None
        assert app.controller.state.session_id == "other-session"


async def test_slash_session_without_an_argument_opens_a_picker() -> None:
    from XBotv2.tui.impl.view.selection import SelectionPanel

    backend = ScriptedBackend(session_catalog=[summary("one"), summary("two", title="Second")])
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/session")
        await pilot.press("enter")
        await settle(pilot)
        assert bool(app.query(SelectionPanel))
        values = [option.value for option in app.query_one(SelectionPanel).model.options]
        assert values == ["one", "two"]
        assert app.query_one(SelectionPanel).region.height == app.screen.size.height
        assert app.query_one("#selection-links").is_on_screen


@pytest.mark.parametrize("action", ["archive", "restore", "delete"])
async def test_d_offers_actions_for_the_highlighted_session(action, monkeypatch) -> None:
    backend = ScriptedBackend(session_catalog=[summary("first"), summary("selected")])
    changes = []

    async def set_archived(session_id, archived):
        changes.append(("archive" if archived else "restore", session_id))

    async def delete(session_id):
        changes.append(("delete", session_id))

    monkeypatch.setattr(backend, "set_session_archived", set_archived, raising=False)
    monkeypatch.setattr(backend, "delete_session", delete, raising=False)
    monkeypatch.setattr(backend, "list_archived_sessions", backend.list_sessions, raising=False)
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/session archived" if action == "restore" else "/session")
        await pilot.press("enter")
        await settle(pilot)
        await pilot.press("down", "d")
        await settle(pilot)
        panel = app.query_one(SelectionPanel)
        assert panel.title_text == "selected"
        assert [option.value for option in panel.model.options] == [
            "restore" if action == "restore" else "archive", "delete",
        ]
        assert changes == []

        if action == "delete":
            await pilot.press("down", "enter")
            await settle(pilot)
            assert app.query_one(SelectionPanel).model.current.value == "cancel"
            assert changes == []
            await pilot.press("down")
        await pilot.press("enter")
        await settle(pilot)
        assert changes == [(action, "selected")]


async def test_session_filter_accepts_d_and_thread_picker_stops_the_selected_scope(monkeypatch) -> None:
    backend = ScriptedBackend(
        session_catalog=[summary("document")],
        threads=(thread(), thread(thread_id="worker", kind="subagent", agent="reviewer")),
    )
    stopped = []
    interrupt = backend.interrupt

    async def stop(session_id, thread_id):
        stopped.append((session_id, thread_id))
        return await interrupt(session_id, thread_id)

    monkeypatch.setattr(backend, "interrupt", stop)
    app = app_for(backend)
    async with app.run_test(size=(100, 26)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/session")
        await pilot.press("enter", "slash", "d")
        await settle(pilot)
        panel = app.query_one(SelectionPanel)
        assert panel.title_text == "Sessions"
        assert panel.query_one("#selection-input", Input).value == "d"
        await pilot.press("escape", "escape", "ctrl+t")
        await settle(pilot)
        assert app.query_one(SelectionPanel).title_text == "Threads"
        await pilot.press("down", "s")
        await settle(pilot)
        assert stopped == [(app.controller.state.session_id, "worker")]


async def test_question_mark_opens_shortcuts_and_stays_literal_in_a_draft() -> None:
    app = app_for(ScriptedBackend())
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        assert composer.hint_text == ""
        await pilot.press("question_mark")
        await settle(pilot)
        panel = app.query_one(SelectionPanel)
        assert panel.title_text == "Keyboard shortcuts"
        assert "Ctrl+O         Expand or fold details" in panel.description_text
        await pilot.press("escape")
        await pilot.press("q", "question_mark")
        assert composer.text == "q?"
        assert "Enter send" in composer.hint_text


async def test_slash_session_starts_on_the_current_session_in_a_long_catalog() -> None:
    from XBotv2.tui.impl.view.selection import MAX_ROWS, SelectionPanel

    sessions = [summary(f"old-{index}") for index in range(MAX_ROWS + 1)]
    sessions.append(summary("s1", title="Current work", status="active"))
    backend = ScriptedBackend(session_catalog=sessions)
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/session")
        await pilot.press("enter")
        await settle(pilot)

        assert bool(app.query(SelectionPanel))
        assert app.query_one(SelectionPanel).model.current is not None
        assert app.query_one(SelectionPanel).model.current.value == "s1"
        assert any(
            row.startswith("▸ Current work")
            for row in app.query_one(SelectionPanel).rendered_rows
        )


async def test_picking_a_session_from_the_picker_switches_to_it() -> None:
    from XBotv2.tui.tests.factories import snapshot

    backend = ScriptedBackend(session_catalog=[summary("one"), summary("two")])
    backend.session = snapshot(session_id="tui-e2e")
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        backend.session = snapshot(
            session_id="two",
            history=[human_record("n3", "picked two")],
        )
        composer = app.query_one("#composer", Composer)
        composer.load_text("/session")
        await pilot.press("enter")
        await settle(pilot)
        await pilot.click(app.query(SelectionPanel).first().query(".selection-row")[1])
        await settle(pilot)
        assert app.controller is not None
        assert app.controller.state.session_id == "two"
        assert "picked two" in transcript_text(app)


async def test_a_failed_session_switch_is_reported_and_changes_nothing() -> None:
    from XBotv2.tui.tests.factories import snapshot

    backend = ScriptedBackend()
    backend.session = snapshot(session_id="tui-e2e")
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        backend.open_error = RuntimeError("no such session")
        composer = app.query_one("#composer", Composer)
        composer.load_text("/session missing")
        await pilot.press("enter")
        await settle(pilot)
        assert app.controller is not None
        assert app.controller.state.session_id == "tui-e2e"
        assert "no such session" in transcript_text(app)


# --- /attach --------------------------------------------------------------


def image_file(tmp_path, name: str = "shot.png"):
    path = tmp_path / name
    path.write_bytes(PNG_BYTES)
    return path


async def test_attach_holds_a_local_image_for_the_next_message(tmp_path) -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    path = image_file(tmp_path)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text(f"/attach {path}")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.sent == [], "attaching is local; nothing is sent yet"
        assert app.controller is not None
        assert [image.media_type for image in app.controller.attachments] == ["image/png"]
        assert f"Attached {path.name}" in transcript_text(app)
        assert "1 image" in composer.hint_text
        composer.load_text("look at this")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.sent[-1]["media"][0].media_type == "image/png"


async def test_a_relative_attach_is_resolved_against_the_workspace(tmp_path) -> None:
    backend = ScriptedBackend()
    image_file(tmp_path)
    app = app_for(backend, workspace=str(tmp_path))
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/attach shot.png")
        await pilot.press("enter")
        await settle(pilot)
        assert app.controller is not None
        assert len(app.controller.attachments) == 1


async def test_attaching_a_missing_file_attaches_nothing_and_says_so(tmp_path) -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text(f"/attach {tmp_path / 'nope.png'}")
        await pilot.press("enter")
        await settle(pilot)
        assert app.controller is not None
        assert app.controller.attachments == ()
        assert "No such file" in transcript_text(app)


async def test_attaching_a_non_image_attaches_nothing_and_says_so(tmp_path) -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    notes = tmp_path / "notes.txt"
    notes.write_text("hello", encoding="utf-8")
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text(f"/attach {notes}")
        await pilot.press("enter")
        await settle(pilot)
        assert app.controller is not None
        assert app.controller.attachments == ()
        assert "not an image" in transcript_text(app)


async def test_attach_clear_drops_what_was_pending(tmp_path) -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        for path in (image_file(tmp_path, "a.png"), image_file(tmp_path, "b.png")):
            composer.load_text(f"/attach {path}")
            await pilot.press("enter")
            await settle(pilot)
        assert app.controller is not None
        assert len(app.controller.attachments) == 2
        composer.load_text("/attach clear")
        await pilot.press("enter")
        await settle(pilot)
        assert app.controller.attachments == ()
        assert app.controller.composer_model().pending_images == 0
        assert "cleared" in transcript_text(app).lower()
        composer.load_text("plain text")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.sent[-1]["media"] == []


async def test_attach_without_arguments_explains_itself() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/attach")
        await pilot.press("enter")
        await settle(pilot)
        assert app.controller is not None
        assert app.controller.attachments == ()
        assert "/attach <path>" in transcript_text(app)


# --- /thread: reading a subagent thread ------------------------------------


async def test_thread_lists_what_the_session_holds_and_picks_one() -> None:
    from XBotv2.tui.impl.view.selection import SelectionPanel

    backend = ScriptedBackend(
        threads=(
            thread(),
            thread(
                thread_id="child-1",
                kind="subagent",
                agent="task",
                title="Research",
                message_count=4,
            ),
        )
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        backend.session = snapshot(thread_id="child-1")
        composer = app.query_one("#composer", Composer)
        composer.load_text("/thread")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.sent == [], "listing threads is local"
        assert bool(app.query(SelectionPanel))
        panel = app.query_one(SelectionPanel)
        assert panel.title_text == "Threads"
        await pilot.press("down")
        await settle(pilot)
        detail = panel.query_one("#selection-metadata", Static).content.plain
        assert "child-1" in detail and "read-only" in detail
        await pilot.press("enter")
        await settle(pilot)
        assert app.controller is not None
        assert app.controller.state.thread_id == "child-1"


async def test_thread_picker_preselects_the_thread_being_viewed() -> None:
    backend = ScriptedBackend(
        threads=(thread(), thread(thread_id="child-1", kind="subagent", agent="reviewer"))
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        backend.session = snapshot(thread_id="child-1")
        composer = app.query_one("#composer", Composer)
        composer.load_text("/thread child-1")
        await pilot.press("enter")
        await settle(pilot)

        await pilot.press("ctrl+t")
        await settle(pilot)

        assert bool(app.query(SelectionPanel))
        assert app.query_one(SelectionPanel).model.current is not None
        assert app.query_one(SelectionPanel).model.current.value == "child-1"


def selection_text(app: TuiApp) -> str:
    """Everything the current screen is showing, for picker assertions."""
    parts: list[str] = []
    for widget in app.query_one(SelectionPanel).query(Static):
        content = getattr(widget, "content", None)
        parts.append(str(getattr(content, "plain", "") or ""))
    return "\n".join(parts)


async def test_choosing_a_thread_shows_it_read_only() -> None:
    backend = ScriptedBackend(
        threads=(thread(), thread(thread_id="child-1", kind="subagent", agent="task"))
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        backend.session = snapshot(
            thread_id="child-1",
            history=[human_record("n4", "subagent work")],
        )
        composer = app.query_one("#composer", Composer)
        composer.load_text("/thread child-1")
        await pilot.press("enter")
        await settle(pilot)
        assert "subagent work" in transcript_text(app)
        assert app.controller is not None
        assert app.controller.composer_model().read_only is True
        assert "subagent:child-1" in status_text(app)
        before = list(backend.sent)
        composer.load_text("this must not be sent")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.sent == before, "a subagent thread is not user-driven"
        assert "read-only" in transcript_text(app).lower(), (
            "a refused message says why instead of vanishing"
        )


async def test_agent_thread_picker_switches_read_only_and_escape_returns_to_main() -> None:
    backend = ScriptedBackend(
        threads=(thread(), thread(thread_id="child-1", kind="subagent", agent="reviewer"))
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("parent draft")

        await pilot.press("ctrl+t")
        await settle(pilot)
        assert bool(app.query(SelectionPanel))
        assert app.query_one(SelectionPanel).title_text == "Threads"

        backend.session = snapshot(
            thread_id="child-1",
            history=[human_record("child-message", "reviewing the change")],
        )
        await pilot.press("down", "enter")
        await settle(pilot)
        assert app.controller is not None
        assert app.controller.state.thread_id == "child-1"
        assert app.controller.state.read_only
        assert composer.text == "parent draft"
        assert "reviewing the change" in transcript_text(app)

        backend.session = snapshot(history=[human_record("parent-message", "parent work")])
        await pilot.press("escape")
        await settle(pilot)
        assert app.controller.state.thread_id == THREAD
        assert not app.controller.state.read_only
        assert composer.text == "parent draft"
        assert app.screen.focused is composer.input


async def test_returning_to_the_main_thread_restores_the_composer() -> None:
    backend = ScriptedBackend(
        threads=(thread(), thread(thread_id="child-1", kind="subagent"))
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        backend.session = snapshot(thread_id="child-1")
        composer = app.query_one("#composer", Composer)
        composer.load_text("/thread child-1")
        await pilot.press("enter")
        await settle(pilot)
        assert app.controller is not None and app.controller.composer_model().read_only
        backend.session = snapshot(history=[human_record("n5", "main work")])
        composer.load_text("/thread main")
        await pilot.press("enter")
        await settle(pilot)
        assert "main work" in transcript_text(app)
        assert backend.opened[-1]["thread_id"] == THREAD, (
            "/thread main asks the server for the session's own main thread"
        )
        assert app.controller.composer_model().read_only is False
        composer.load_text("hello again")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.sent[-1]["content"] == "hello again"


async def test_a_failed_thread_read_is_reported_and_changes_nothing() -> None:
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/thread ghost")
        await pilot.press("enter")
        await settle(pilot)
        error = transcript_text(app)
        assert "ghost" in error and "not found" in error
        assert app.controller is not None
        assert app.controller.state.session_id == SESSION
        assert app.controller.state.thread_id == THREAD


# --- live reasoning and tool details --------------------------------------


def reasoning_turn(text: str = "deliberating") -> tuple:
    return (
        frames(
            ("assistant_reasoning_delta", {"text": text}),
            ("assistant_completed", assistant_record("a1", "the answer", reasoning=text)),
        )[0],
        frames(
            ("assistant_reasoning_delta", {"text": text}),
            ("assistant_completed", assistant_record("a1", "the answer", reasoning=text)),
        )[1],
    )


async def test_streamed_reasoning_renders_as_a_think_block_through_completion() -> None:
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    backend = ScriptedBackend(streams=[stream(*reasoning_turn(), hold=True)])
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        think_blocks = [
            block for block in app.query(ClampedBlock) if block.label == "Think"
        ]
        assert len(think_blocks) == 1
        assert think_blocks[0].shown_text == ""
        await pilot.click(think_blocks[0].head_widget)
        assert "deliberating" in think_blocks[0].shown_text
        assert "the answer" in transcript_text(app)


async def test_expanding_think_keeps_the_final_reply_at_the_following_tail() -> None:
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    reasoning = "\n".join(f"thought {index}" for index in range(30))
    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    ("turn_started", {"turn": 1}),
                    (
                        "message",
                        {"kind": "human_input", "id": "user-1", "content": "show reasoning"},
                    ),
                    ("assistant_reasoning_delta", {"text": reasoning}),
                    (
                        "assistant_completed",
                        assistant_record("assistant-1", "the final reply", reasoning=reasoning),
                    ),
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        block = next(block for block in app.query(ClampedBlock) if block.label == "Think")
        assert not block.expanded
        transcript = app.query_one("#transcript", TranscriptScroll)
        assert app.view is not None
        answer_entry = app.view.transcript.widget_for("assistant-1")
        assert answer_entry is not None
        answer = answer_entry.query_one(".body", Static)
        user_entry = app.view.transcript.widget_for("user-1")
        assert user_entry is not None
        assert (
            user_entry.region.y < transcript.region.bottom
            and user_entry.region.bottom > transcript.region.y
        ), "a completed turn keeps the submitted prompt in the visible transcript"
        assert user_entry.region.y == transcript.region.y, (
            "when the transcript underfills its viewport, the first turn starts "
            "at the top instead of inheriting stale scroll space; "
            f"scroll={transcript.scroll_y}/{transcript.max_scroll_y}, "
            f"children={[(child.id, type(child).__name__, child.region) for child in transcript.children]}"
        )
        assert answer.region.bottom <= transcript.region.bottom

        await pilot.press("ctrl+o")
        await settle(pilot)

        assert block.expanded
        assert answer.region.y < transcript.region.bottom
        assert answer.region.bottom <= transcript.region.bottom, (
            "expanding an old block must not hide the final answer when the reader "
            "was following the transcript tail"
        )


@pytest.mark.parametrize("navigation", ["wheel", "page", "thumb"])
async def test_scrolled_thinking_can_be_closed_by_its_heading(navigation) -> None:
    from textual.events import MouseScrollUp

    from XBotv2.agentloop.api.outputs import AssistantReasoningDelta, AssistantTextDelta
    from XBotv2.tui.impl.events import LocalNotice
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    app = tui_app(ScriptedBackend(), expanded_block_lines=8)
    reasoning = "\n".join(f"thought {index}" for index in range(45))
    async with app.run_test(size=(90, 24)) as pilot:
        await settle(pilot)
        app.view.transcript.set_live_reasoning(True)
        history = "\n".join(f"previous answer row {index}" for index in range(35))
        app.controller.dispatch(AssistantTextDelta(text=history))
        app.controller.dispatch(AssistantRecord.model_validate(assistant_record("previous", history)))
        app.controller.dispatch(AssistantReasoningDelta(text=reasoning))
        await settle(pilot)
        block = app.query_one(".reasoning", ClampedBlock)
        transcript = app.query_one(TranscriptScroll)
        heading = block.head_widget
        assert block.region.height == 8
        assert block.scroll_y == block.max_scroll_y > 0
        assert transcript.scroll_y == transcript.max_scroll_y > 0
        header_y = heading.region.y

        if navigation == "wheel":
            await pilot._post_mouse_events([MouseScrollUp], offset=(heading.region.x + 4, header_y + 2))
        elif navigation == "page":
            block.focus(scroll_visible=False)
            await pilot.press("pageup")
        else:
            scrollbar = block.vertical_scrollbar
            bottom = scrollbar.region.height - 1
            assert await pilot.mouse_down(scrollbar, offset=(0, bottom))
            await pilot.hover(scrollbar, offset=(0, bottom - 2))
            await pilot.mouse_up(scrollbar, offset=(0, bottom - 2))
            await pilot.pause(0.15)
        await settle(pilot)
        position = block.scroll_y
        assert 0 < position < block.max_scroll_y
        assert heading.region.y == header_y

        reasoning += "\nnew thought"
        app.controller.dispatch(LocalNotice(notice_kind="thread", text="Thread notice"))
        app.controller.dispatch(AssistantReasoningDelta(text="\nnew thought"))
        await settle(pilot)
        assert block.scroll_y == position
        assert heading.region.y == header_y
        app.controller.dispatch(AssistantRecord.model_validate(
            assistant_record("answer", "the answer", reasoning=reasoning),
        ))
        await settle(pilot)
        assert block.expanded and block.scroll_y == position

        assert await pilot.click(heading)
        await settle(pilot)
        assert not block.expanded
        assert heading.region.overlaps(transcript.scrollable_content_region)
        assert heading.content.plain.startswith("▸ Think")


async def test_short_terminal_keeps_the_active_thinking_heading_in_view() -> None:
    from XBotv2.agentloop.api.outputs import AssistantReasoningDelta
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    app = app_for(ScriptedBackend())
    async with app.run_test(size=(80, 12)) as pilot:
        await settle(pilot)
        app.view.transcript.set_live_reasoning(True)
        app.controller.dispatch(AssistantReasoningDelta(text="one thought\n" * 40))
        await settle(pilot)
        block = app.query_one(".reasoning", ClampedBlock)
        transcript = app.query_one(TranscriptScroll)
        for height in (12, 24, 11):
            await pilot.resize_terminal(80, height)
            await settle(pilot)
            assert block.head_widget.region.overlaps(transcript.scrollable_content_region)
            assert block.region.height <= transcript.scrollable_content_region.height
        assert await pilot.click(block.head_widget)
        await settle(pilot)
        assert not block.expanded


async def test_detail_off_only_shows_the_streaming_think_heading() -> None:
    from XBotv2.agentloop.api.outputs import AssistantReasoningDelta
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    ("tool_calls_started", {"calls": [{"call": {"id": "c1", "name": "bash", "args": {"cmd": "ls -la"}}, "category": "execute"}]}),
                    ("tool_completed", tool_record("c1", "bash", "visible preview\nSECRET-OUTPUT")),
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        app.view.transcript.set_live_reasoning(True)
        assert "visible preview" not in transcript_text(app)
        assert "SECRET-OUTPUT" not in transcript_text(app)
        await pilot.press("ctrl+o")
        await settle(pilot)
        assert "SECRET-OUTPUT" in transcript_text(app)
        composer = app.query_one("#composer", Composer)
        app.controller.dispatch(AssistantReasoningDelta(text="first thought"))
        await settle(pilot)
        think = app.query_one(".reasoning", ClampedBlock)
        assert think.expanded

        composer.load_text("/detail off")
        await pilot.press("enter")
        await settle(pilot)
        assert think.head_text == "▸ Think · 1 line · ≈5 tokens streaming"
        assert think.shown_text == ""
        assert "SECRET-OUTPUT" in transcript_text(app)

        app.controller.dispatch(AssistantReasoningDelta(text="\nsecond thought"))
        await settle(pilot)
        assert think.head_text == "▸ Think · 2 lines · ≈10 tokens streaming"
        assert think.shown_text == ""
        assert think.head_widget.tooltip is None

        composer.load_text("/detail on")
        await pilot.press("enter")
        await settle(pilot)
        assert app.query_one(".reasoning", ClampedBlock) is think
        assert think.expanded
        assert "second thought" in think.shown_text


async def test_a_nonsense_block_argument_reports_usage_and_changes_nothing() -> None:
    backend = ScriptedBackend(streams=[stream(*reasoning_turn(), hold=True)])
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/detail maybe")
        await pilot.press("enter")
        await settle(pilot)
        assert "Usage: /detail [on|off|toggle]" in transcript_text(app)
        assert "▸ Think" in transcript_text(app) and "deliberating" not in transcript_text(app)


# --- the queued follow-ups panel ------------------------------------------


def queued(message_id: str, content: str) -> tuple[str, dict]:
    return (
        "queue_updated",
        {"items": [{"message_id": message_id, "content": content, "target": "next-turn"}]},
    )


async def test_a_queued_follow_up_is_visible_and_counted() -> None:
    _, update = queued("q1", "after this")
    update["items"].append({
        "message_id": "runtime-1", "content": "<runtime_event/>",
        "target": "next-step", "kind": "runtime",
    })
    backend = ScriptedBackend(streams=[stream(*frames(("queue_updated", update)), hold=True)])
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        panel = app.query_one("#queue", QueuePanel)
        composer = app.query_one("#composer", Composer)
        assert panel.rows == 1
        assert "after this" in panel.row_text("q1")
        assert panel.display is True
        row = panel.row_widget("q1")
        assert row is not None
        assert row.region.height > 0
        assert panel.region.bottom <= composer.region.y
        assert "queued:1" in status_text(app)


async def test_the_queue_panel_hides_when_the_queue_empties() -> None:
    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    queued("q1", "after this"),
                    ("queue_updated", {"items": []}),
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        panel = app.query_one("#queue", QueuePanel)
        assert panel.rows == 0
        assert panel.display is False, "an empty panel must not take the screen"


async def test_the_jobs_panel_still_shows_while_the_queue_is_hidden() -> None:
    """Both panels share one container, so neither may hide the other."""
    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    (
                        "job_updated",
                        {"view": {
                            "id": "j1", "kind": "shell", "label": "pytest",
                            "state": "running", "elapsed_ms": 1,
                        }},
                    ),
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        jobs = app.query_one("#jobs", JobPanel)
        disclosure = app.query_one("#job-panel")
        assert jobs.display is True
        assert disclosure.title == "1 background task · running"
        assert disclosure.collapsed is True, "job details do not consume transcript height by default"
        assert disclosure.region.height == 1
        assert app.query_one("#queue", QueuePanel).display is False
        assert app.query_one("#panels").display is True


async def test_queued_prompts_are_visible_above_the_composer_and_jobs_stay_compact() -> None:
    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    queued("q1", "follow-up"),
                    (
                        "job_updated",
                        {"view": {
                            "id": "j1", "kind": "shell", "label": "pytest",
                            "state": "running", "elapsed_ms": 1,
                        }},
                    ),
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        queue = app.query_one("#queue", QueuePanel)
        composer = app.query_one("#composer", Composer)
        queued_row = queue.row_widget("q1")
        assert queued_row is not None
        assert "follow-up" in str(queued_row.content)
        assert queued_row.region.height > 0
        assert queue.region.bottom <= composer.region.y

        tasks = app.query_one("#job-panel")
        assert queue.region.bottom <= tasks.region.y
        assert tasks.title == "1 background task · running"
        assert tasks.collapsed is True


# --- a failed start must be readable, not a traceback ---------------------


async def test_a_failed_connect_reports_why_and_keeps_the_app_up() -> None:
    """A misconfigured server used to crash the app out of the alt screen.

    ``connect`` emits a visible error and *then* re-raises, so the app has to
    decide what to do with it: the user needs the reason on screen, in the client
    they are looking at, not a Python traceback they have to scroll.
    """
    backend = ScriptedBackend()
    backend.open_error = RuntimeError("Environment variable MINIMAX_API_TOKEN is not set")
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert isinstance(app.screen, Screen), "the app must still be running"
        assert "MINIMAX_API_TOKEN" in transcript_text(app)
        assert "Disconnected" in status_text(app)
        assert {task.get_name() for task in app.background_tasks} == {"tui-render"}
        composer = app.query_one("#composer", Composer)
        composer.load_text("unsent draft")
        await pilot.press("enter")
        await settle(pilot)
        assert "Your draft is preserved" in transcript_text(app)
        assert composer.text == "unsent draft"
        composer.load_text("/exit")
        await pilot.press("enter")
        await settle(pilot)
        assert app.is_running is False, "the user can still leave a client that failed to attach"


# --- where the pieces sit on the screen -----------------------------------


async def test_the_status_and_disclosure_share_a_row_below_the_composer() -> None:
    """Status and disclosure share one line below the composer."""
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        status = app.query_one("#status", StatusBar)
        hint = app.query_one("#shortcut-hint", Static)
        composer = app.query_one("#composer", Composer)
        transcript = app.query_one("#transcript", TranscriptScroll)
        assert status.region.y > composer.region.y, "the status line goes under the input"
        assert status.region.y > transcript.region.y
        assert status.region.y == hint.region.y
        assert hint.region.bottom == app.size.height


async def test_the_completion_popup_sits_above_the_input() -> None:
    """A dropdown belongs next to the field it completes, not below it."""
    backend = ScriptedBackend()
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/")
        await settle(pilot)
        popup = app.query_one("#completion", CompletionPopup)
        assert popup.display is True
        assert popup.region.y < composer.region.y



# --- a verbose turn cannot take the screen --------------------------------


async def test_a_huge_tool_result_leaves_the_input_on_screen() -> None:
    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    ("tool_calls_started", {"calls": [{"call": {"id": "c1", "name": "bash", "args": {}}, "category": "execute"}]}),
                    (
                        "tool_completed",
                        tool_record("c1", "bash", "\n".join(f"row {index}" for index in range(2000))),
                    ),
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        status = app.query_one("#status", StatusBar)
        hint = app.query_one("#shortcut-hint", Static)
        assert composer.region.height > 0 and composer.region.y < 24
        assert status.region.y == hint.region.y
        assert hint.region.bottom == app.size.height
        assert "row 1999" not in transcript_text(app), "the payload stays folded"


# --- server commands are discovered, never hardcoded ----------------------


async def test_the_server_catalogue_is_discovered_on_attach() -> None:
    backend = ScriptedBackend(
        commands=(
            command("status", description="Show the current session and thread status"),
            command("model", description="List or switch the model within a provider"),
        )
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert backend.command_reads, "the client asks the server what it offers"
        assert backend.command_reads[0] == (SESSION, THREAD)
        assert app.commands.get("status") is not None
        composer = app.query_one("#composer", Composer)
        composer.load_text("/help")
        await pilot.press("enter")
        await settle(pilot)
        assert "/status" in transcript_text(app)
        assert "/model" in transcript_text(app)


async def test_a_server_command_is_run_on_the_server_and_its_answer_shown() -> None:
    from XBotv2.tui.tests.factories import execution

    backend = ScriptedBackend(
        commands=(command("model"),),
        command_result=execution(message="session s1 · thread agent · idle"),
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/model list")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.command_calls[-1]["raw"] == "/model list"
        assert "session s1 · thread agent · idle" in transcript_text(app)
        assert backend.sent == [], "a server command is not a chat message"


async def test_a_failing_server_command_is_visible() -> None:
    from XBotv2.tui.tests.factories import execution

    backend = ScriptedBackend(
        commands=(command("undo"),),
        command_result=execution(
            command="undo", status="error", message="nothing to undo"
        ),
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/undo")
        await pilot.press("enter")
        await settle(pilot)
        assert "nothing to undo" in transcript_text(app)


async def test_a_command_call_that_raises_is_reported_not_swallowed() -> None:
    backend = ScriptedBackend(
        commands=(command("undo"),), command_error=RuntimeError("server is gone")
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/undo")
        await pilot.press("enter")
        await settle(pilot)
        assert "server is gone" in transcript_text(app)


async def test_a_catalogue_that_cannot_be_read_is_reported_and_harmless() -> None:
    backend = ScriptedBackend(commands_error=RuntimeError("no catalogue for you"))
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert "no catalogue for you" in transcript_text(app)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/help")
        await pilot.press("enter")
        await settle(pilot)
        assert "/clear-screen" in transcript_text(app), "client commands still work"


async def test_the_catalogue_is_refreshed_after_switching_sessions() -> None:
    backend = ScriptedBackend(commands=(command("status"),))
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        assert len(backend.command_reads) == 1
        backend.session = snapshot(session_id="other")
        backend.commands = (command("status"), command("effort"))
        composer = app.query_one("#composer", Composer)
        composer.load_text("/session other")
        await pilot.press("enter")
        await settle(pilot)
        assert len(backend.command_reads) >= 2, "a new thread may offer other commands"
        assert app.commands.get("effort") is not None


async def test_a_folded_think_block_expands_from_the_keyboard() -> None:
    """The summary row promises a key, so the key has to work from the composer.

    Focus sits in the input while the reader types; a binding that only worked
    once the block was focused would make the promise a lie.
    """
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    backend = ScriptedBackend(
        streams=[
            stream(
                *frames(
                    ("assistant_text_delta", {"text": "final answer"}),
                    ("assistant_reasoning_delta", {"text": "\n".join(f"thought {i}" for i in range(40))}),
                    ("assistant_completed", assistant_record(
                        "a1", "final answer", reasoning="\n".join(f"thought {i}" for i in range(40))
                    )),
                ),
                hold=True,
            )
        ]
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        block = app.query_one(ClampedBlock)
        assert block.collapsible is True and block.expanded is False
        assert "thought 39" not in transcript_text(app)

        await pilot.press("ctrl+o")
        await settle(pilot)
        assert block.expanded is True
        assert "thought 39" in transcript_text(app), "the folded content is now readable"

        await pilot.press("ctrl+o")
        await settle(pilot)
        assert block.expanded is False




# --- one chooser for every selection --------------------------------------


async def test_the_session_picker_goes_through_the_shared_chooser() -> None:
    backend = ScriptedBackend(session_catalog=[summary("one"), summary("two")])
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        backend.session = snapshot(session_id="two")
        composer = app.query_one("#composer", Composer)
        composer.load_text("/session")
        await pilot.press("enter")
        await settle(pilot)
        assert bool(app.query(SelectionPanel)), transcript_text(app)
        await pilot.press("down", "enter")
        await settle(pilot)
        assert app.controller is not None
        assert app.controller.state.session_id == "two"










@pytest.mark.parametrize(("command_name", "model"), [("provider", None), ("model", "m1")])
async def test_provider_and_model_commands_open_the_shared_picker(command_name, model) -> None:
    backend = ScriptedBackend(commands=(command(command_name),))
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        app.query_one("#composer", Composer).load_text(f"/{command_name}")
        await pilot.press("enter")
        await settle(pilot)
        assert app.query(SelectionPanel)
        await pilot.press("enter")
        await settle(pilot)
        assert backend.selections == [{"kind": "provider", "name": "p1", "model": model}]
        assert backend.command_calls == []


async def test_arguments_still_go_to_the_server_command() -> None:
    """A late popup from the previous keystroke leaves command arguments intact."""
    backend = ScriptedBackend(commands=(command("model"),), command_result=execution(message="ok"))
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/model use m9")
        await settle(pilot)
        app.completion.refresh("/s")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.command_calls[-1]["raw"] == "/model use m9"
        assert backend.selections == [], "an argument form is not a picker"
        assert app.screen is not None and not bool(app.query(SelectionPanel))


async def test_status_uses_the_tui_report_with_the_server_catalog_present() -> None:
    backend = ScriptedBackend(commands=(command("status"),))
    app = app_for(backend)
    async with app.run_test(size=(68, 19)) as pilot:
        await settle(pilot)
        transcript = app.query_one(TranscriptScroll)
        previous_region = transcript.region
        app.query_one("#composer", Composer).load_text("/status")
        await pilot.press("enter")
        await settle(pilot)
        assert transcript.region == previous_region
        assert app._active_panel is None
        report = transcript_text(app)
        assert "Model" in report and "Unknown / 4,096 tokens" in report
        assert "0% used" not in report
        assert "Unavailable" not in report and "Last turn" not in report
        assert "Thread usage" not in report
        assert not app.query_one("#jump-to-bottom").display
        assert backend.command_calls == []
        await pilot.press("x")
        assert app.query_one("#composer", Composer).text == "x"


async def test_settings_uses_server_resources_through_the_client() -> None:
    from XBotv2.config.api.resources import ConfigurationCatalog, ConfigurationDocument, ConfigurationResource
    from textual.widgets import TextArea

    class ResourceBackend(ScriptedBackend):
        async def list_configuration(self, session_id, thread_id):
            return ConfigurationCatalog(resources=(ConfigurationResource(
                id="fresh:source", title="New source", scopes=("global", "workspace"), format="yaml", description="Restart to apply"
            ),))

        async def get_configuration(self, session_id, thread_id, resource_id, *, scope):
            return ConfigurationDocument(
                id=resource_id, scope=scope, revision="r1", content="original",
                source="/home/example/.cache/xbot-dev-prod/config/plugins.yaml",
            )

        async def save_configuration(self, session_id, thread_id, document):
            self.saved = document
            return document

    backend = ResourceBackend()
    app = app_for(backend)
    copied = []
    app.copy_to_clipboard = copied.append
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/settings")
        await pilot.press("enter")
        await settle(pilot)
        editor = app.query_one("#settings-text", TextArea)
        assert app.focused is editor
        heading = app.query_one("#settings-heading", Static)
        assert "xbot-dev-prod" not in str(heading.content)
        assert str(heading.tooltip).endswith("config/plugins.yaml")
        editor.load_text("line\n" * 30)
        editor.move_cursor((30, 0))
        await pilot.press("pageup")
        assert editor.cursor_location[0] < 30
        editor.load_text("changed")
        await pilot.pause()
        await pilot.click("#settings-close")
        await settle(pilot)
        assert app.focused is app.query_one("#composer", Composer).input
        assert not editor.has_focus and editor.text == "changed"
        composer.load_text("/settings")
        await pilot.press("enter")
        await settle(pilot)
        assert app.focused is editor
        await pilot.press("ctrl+g")
        preview = app.query_one("#settings-preview", TextArea)
        assert preview.has_focus and "+changed" in preview.text
        preview.selection = ((0, 4), (0, 9))
        await pilot.press("ctrl+c")
        assert copied == ["Saved"]
        await pilot.press("ctrl+s")
        await settle(pilot)
        assert backend.saved.id == "fresh:source"
        assert backend.saved.content == "changed"
        assert backend.saved.revision == "r1"


async def test_settings_preserves_the_composer_draft_on_close() -> None:
    app = app_for(ScriptedBackend())
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("unsent draft")

        await app.run_action("open_settings")
        await pilot.pause()
        assert app.screen.query_one("#settings-title", Static)

        await pilot.click("#settings-close")
        await pilot.pause()
        assert composer.text == "unsent draft"
        assert app.screen.focused is composer.input




































async def test_jobs_command_uses_the_server_catalog() -> None:
    backend = ScriptedBackend(commands=(command("jobs"),), command_result=execution(message="j1 running"))
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        app.query_one("#composer", Composer).load_text("/jobs")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.command_calls[-1]["raw"] == "/jobs"
        assert "j1 running" in transcript_text(app)


async def test_jobs_arguments_go_to_the_server() -> None:
    backend = ScriptedBackend(
        commands=(command("jobs"),), command_result=execution(message="stopped j1")
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/jobs stop j1")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.command_calls[-1]["raw"] == "/jobs stop j1"
        assert "stopped j1" in transcript_text(app)


async def test_a_prompt_command_is_submitted_as_a_message() -> None:
    """``kind`` is the catalogue's word for who runs a line.

    ``prompt`` is not a command the server executes: it is a prompt template, and
    the endpoint that carries it is the message endpoint. The TUI used to post it
    to the command resource and show the server's refusal.
    """
    backend = ScriptedBackend(commands=(command("goal", kind="prompt"),))
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/goal ship the API")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.command_calls == [], "a prompt is not executed as a command"
        assert backend.sent[-1]["content"] == "/goal ship the API"


async def test_a_server_command_is_posted_as_one_line() -> None:
    from XBotv2.tui.tests.factories import execution

    backend = ScriptedBackend(
        commands=(command("model"),), command_result=execution(message="ok")
    )
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/model list")
        await pilot.press("enter")
        await settle(pilot)
        assert backend.command_calls[-1]["raw"] == "/model list"
        assert "kind" not in backend.command_calls[-1], (
            "the server resolves the line; the client does not label it"
        )

async def test_session_picker_navigates_pages_and_selects_session() -> None:
    backend = ScriptedBackend(session_catalog=[summary(f"item-{index:03}") for index in range(101)])
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/session")
        await pilot.press("enter")
        await settle(pilot)
        options = app.query_one(SelectionPanel).model.options
        assert sum(not option.value.startswith("\0") for option in options) == 100
        await pilot.press("up", "enter")
        await settle(pilot)
        assert [option.label for option in app.query_one(SelectionPanel).model.options] == ["← Previous page", "item-100"]
        await pilot.press("enter")
        await settle(pilot)
        assert app.query_one(SelectionPanel).model.options[0].label == "item-000"
        await pilot.press("up", "enter")
        await settle(pilot)
        backend.session = snapshot(session_id="item-100")
        await pilot.press("down", "enter")
        await settle(pilot)
        assert app.controller.state.session_id == "item-100"

async def test_thread_picker_navigates_pages_and_opens_read_only_subagent() -> None:
    backend = ScriptedBackend(threads=(thread(), *(thread(thread_id=f"child-{index:03}", kind="subagent", parent_thread_id=THREAD, agent="task") for index in range(100))))
    app = app_for(backend)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("/thread")
        await pilot.press("enter")
        await settle(pilot)
        await pilot.press("up", "enter")
        await settle(pilot)
        assert [option.value for option in app.query_one(SelectionPanel).model.options] == ["\0previous", "child-099"]
        await pilot.press("enter")
        await settle(pilot)
        assert app.query_one(SelectionPanel).model.options[-1].value == "\0next"
        await pilot.press("up", "enter")
        await settle(pilot)
        backend.session = snapshot(thread_id="child-099")
        await pilot.press("down", "enter")
        await settle(pilot)
        assert app.controller.state.thread_id == "child-099"
        assert app.controller.state.read_only

async def test_display_history_reads_normal_chat_and_pages_very_long_messages() -> None:
    from XBotv2.session.api.records import DisplayBody, DisplayBodyPage, DisplayHistoryPage, DisplayRecord
    from XBotv2.tui.impl.view.blocks import LazyBodyBlock
    from XBotv2.tui.impl.view.entries import ArchivedMessageBody, TranscriptBody

    text = "A" * ArchivedMessageBody.PAGE_SIZE + "B" * 4096
    backend = ScriptedBackend()
    calls = []

    async def display_page(session_id, thread_id, **kwargs):
        return DisplayHistoryPage(items=(DisplayRecord(kind="assistant", id="answer", fields={"content": DisplayBody(preview=text[:64], length=len(text)), "reasoning": DisplayBody(preview="", length=0)}),))

    async def body_page(session_id, thread_id, message_id, *, field, offset=0, limit=4096):
        calls.append((session_id, thread_id, message_id, field, offset))
        return DisplayBodyPage(content=text[offset:offset + limit], offset=offset, total=len(text), next_offset=offset + limit if offset + limit < len(text) else None)

    backend.list_display_messages = display_page
    backend.read_display_body = body_page
    app = app_for(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        entry = app.query_one(ArchivedMessageBody)
        assert not app.query(LazyBodyBlock)
        assert entry.query_one(TranscriptBody).content.plain == "● " + text[:8192]
        entry.query_one(".archive-continue", Button).press()
        await settle(pilot)
        assert entry.query_one(TranscriptBody).content.plain == "● " + text[8192:]
        entry.query_one(".archive-previous", Button).press()
        await settle(pilot)
        assert entry.query_one(TranscriptBody).content.plain == "● " + text[:8192]
        assert [call[-1] for call in calls] == [0, 8192, 0]

async def test_shell_stdout_artifact_pages_inside_one_disclosure() -> None:
    from XBotv2.core.api.artifacts import ArtifactKind, ArtifactRef
    from XBotv2.session.api.records import DisplayBody, DisplayBodyPage, DisplayHistoryPage, DisplayRecord
    from XBotv2.tui.impl.view.blocks import LazyBodyBlock

    ref = ArtifactRef(id="tool_results/output", kind=ArtifactKind.TOOL_RESULT, name="shell-output.txt", media_type="text/plain; charset=utf-8", size=8192)
    backend = ScriptedBackend()
    calls = []

    async def display_page(session_id, thread_id, **kwargs):
        record = DisplayRecord(kind="tool", id="tool-output", tool_name="shell", call_id="call", outcome="succeeded", artifacts=(ref,), fields={"args": DisplayBody(preview="{}", length=2), "result": DisplayBody(preview="preview", length=7)})
        return DisplayHistoryPage(items=(record,))

    async def body_page(session_id, thread_id, message_id, *, field, offset=0, limit=4096):
        calls.append((message_id, field, offset))
        end = min(offset + limit, ref.size)
        return DisplayBodyPage(content=("shell body " * 900)[offset:end], offset=offset, total=ref.size, next_offset=end if end < ref.size else None)

    backend.list_display_messages = display_page
    backend.read_display_body = body_page
    app = app_for(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        block = app.query_one(".tool-call", LazyBodyBlock)
        assert not app.query(".tool-artifact")
        assert not calls
        block.toggle()
        await settle(pilot)
        assert calls == [("tool-output", "artifact:tool_results/output", 0)]
        assert block.shown_text.startswith("shell body")
        assert block.action_next_body_page()
        await settle(pilot)
        assert len(calls) == 2 and calls[1][2] > 0
        block.toggle()
        await settle(pilot)
        assert block.region.height == 1 and not block.shown_text

async def test_media_only_history_and_nontext_tool_artifacts_are_visible() -> None:
    from XBotv2.core.api.artifacts import ArtifactKind, ArtifactRef
    from XBotv2.session.api.records import DisplayBody, DisplayHistoryPage, DisplayRecord

    image = ArtifactRef(id="media/image", kind=ArtifactKind.MEDIA, name="photo.png", media_type="image/png", size=3)
    binary = ArtifactRef(id="tool_results/data", kind=ArtifactKind.TOOL_RESULT, name="data.bin", media_type="application/octet-stream", size=4)
    backend = ScriptedBackend()
    async def display_page(session_id, thread_id, **kwargs):
        return DisplayHistoryPage(items=(
            DisplayRecord(kind="human_input", id="image-only", media=(image,), fields={"content": DisplayBody(preview="", length=0)}),
            DisplayRecord(kind="tool", id="tool", tool_name="shell", call_id="call", outcome="succeeded", artifacts=(binary,), fields={"args": DisplayBody(preview="{}", length=2), "result": DisplayBody(preview="", length=0)}),
        ))
    backend.list_display_messages = display_page
    app = app_for(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        rendered = transcript_text(app)
        assert "photo.png" in rendered and "image/png" in rendered
        assert "media/image" not in rendered
        assert "media/image" in str(app.query_one(".user .attachments", Static).tooltip)
        assert "data.bin" in rendered and "application/octet-stream" in rendered


@pytest.mark.parametrize("opening", ["permission", "question", "settings", "picker"])
async def test_panels_share_controls_and_preserve_the_composer_draft(opening: str) -> None:
    from XBotv2.tui.impl.view.panel import Panel
    from XBotv2.tui.impl.view.settings import SettingsPanel

    backend = ScriptedBackend(
        session=snapshot(history=[human_record("context", "Conversation context")]),
        threads=(thread(turn_status="running"),),
        streams=[stream(*frames(("turn_started", {"turn": 1})), hold=True)],
    )
    app = app_for(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        composer = app.query_one("#composer", Composer)
        composer.load_text("draft")
        await settle(pilot)
        transcript = app.query_one(TranscriptScroll)
        transcript_region, composer_region = transcript.region, composer.region
        if opening in {"permission", "question"}:
            request = (
                PermissionRequest(interaction_id="permission-inline", source="permissions",
                                  subject=NamedPermission(tool="shell"), reason="Run a command")
                if opening == "permission" else
                UserInputRequest(interaction_id="question-inline", source="plugin", question="Continue?")
            )
            app.controller.dispatch(InteractionOpened(request=request))
            await app.controller.flush()
        elif opening == "settings":
            await app.run_action("open_settings")
        else:
            await pilot.press("ctrl+p")
        await settle(pilot)
        panel_type = {"permission": SelectionPanel, "question": InteractionInputPanel,
                      "settings": SettingsPanel, "picker": SelectionPanel}[opening]
        panel = app.query_one(panel_type)
        assert isinstance(panel, Panel)
        assert "Conversation context" in transcript_text(app)
        assert panel.region.height > 0
        if opening in {"permission", "question"}:
            assert transcript.region.bottom <= panel.region.y
            assert not composer.display
            assert panel.region.bottom <= app.query_one("#bottom-bar").region.y
        else:
            assert panel.parent.id == "overlay-panel"
            assert transcript.region == transcript_region
            assert composer.region == composer_region
        await pilot.press("escape")
        await settle(pilot)
        assert not app.query(panel_type)
        assert backend.interrupts == 0
        assert composer.text == "draft"
        assert app.screen.focused is composer.input


async def test_narrow_picker_keeps_keyboard_selection_visible() -> None:
    from XBotv2.tui.impl.view.palette import CommandPalette

    app = app_for(ScriptedBackend())
    async with app.run_test(size=(40, 16)) as pilot:
        await settle(pilot)
        await pilot.press("ctrl+p")
        await settle(pilot)
        panel = app.query_one(CommandPalette)
        for _ in range(6):
            await pilot.press("down")
        await pilot.pause()
        selected = panel.query_one(".selection-row.selected")
        viewport = panel.query_one("#selection")
        assert selected.region.y >= viewport.region.y
        assert selected.region.bottom <= viewport.region.bottom
        assert app.query_one("#transcript").region.height > 0
        assert app.query_one("#composer").region.bottom <= 16


async def test_statusline_changes_order_previews_and_persists(tmp_path) -> None:
    from XBotv2.tui.impl.preferences import read_status_line
    from XBotv2.tui.impl.view.status_setup import StatusLineSetup

    path = tmp_path / "textual-statusline.json"
    app = tui_app(ScriptedBackend(), status_line_path=path, status_line=("model", "session-id"))
    async with app.run_test(size=(50, 24)) as pilot:
        await settle(pilot)
        app.query_one(Composer).load_text("/statusline")
        await pilot.press("enter")
        await settle(pilot)
        panel = app.query_one(StatusLineSetup)
        assert panel.query_one("#status-line-preview", Static).content.plain.startswith("p/m")
        await pilot.press("right")
        await settle(pilot)
        assert panel.query_one("#status-line-preview", Static).content.plain.startswith(SESSION)
        await pilot.press("enter")
        await settle(pilot)
        assert read_status_line(path, ()) == ("session-id", "model")
        assert status_text(app).startswith(SESSION)


async def test_session_scope_uses_the_workspace_for_each_page_and_all_can_leave_it(monkeypatch):
    backend = ScriptedBackend(session_catalog=[summary("one")])
    original = backend.list_sessions
    roots = []

    async def load(**kwargs):
        roots.append(kwargs["workspace_root"])
        return await original(**kwargs)

    monkeypatch.setattr(backend, "list_sessions", load)
    app = app_for(backend, workspace="/work")
    async with app.run_test(size=(70, 22)) as pilot:
        await settle(pilot)
        await app._cmd_session("")
        await settle(pilot)
        assert roots == [app.workspace] and roots[0]
        await pilot.press("escape")
        await settle(pilot)
        await app._cmd_session("all")
        await settle(pilot)
        assert roots[-1] is None


async def test_full_page_session_navigation_keeps_scope_links_and_draft():
    backend = ScriptedBackend(session_catalog=[summary(str(i), title=f"Task {i}") for i in range(45)])
    app = app_for(backend, workspace="/work")
    async with app.run_test(size=(88, 30)) as pilot:
        await settle(pilot)
        composer = app.query_one(Composer)
        composer.load_text("draft")
        await app._cmd_session("")
        await settle(pilot)
        panel = app.query_one(SelectionPanel)
        assert panel.query_one("#selection-list").size.height > 12
        await pilot.press("pagedown")
        await settle(pilot)
        assert panel.model.index > 12
        await pilot.resize_terminal(39, 18)
        await settle(pilot)
        assert panel.query_one(".selection-row.selected").is_on_screen
        assert panel.query_one("#selection-hint").is_on_screen
        assert await pilot.click("#selection-links Button")
        await settle(pilot)
        assert app.query_one(SelectionPanel).links[0].label == "Current workspace"
        await pilot.press("escape")
        await settle(pilot)
        assert composer.text == "draft" and composer.input.has_focus
