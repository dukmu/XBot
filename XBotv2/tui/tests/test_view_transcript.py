"""The transcript view: an id-diffed window over a real timeline.

These tests drive the real widgets through a real Textual app, and build the
state the way production does: wire frames through the protocol translator and
the reducer. Nothing is hand-assembled, so a change to any layer shows up here.

Invariants under test:
  I2  a streaming entry updates *its own* widget and no other
  I3  nothing outside the reader's window is touched, and nothing is dropped
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import threading
from typing import AsyncIterator

import pytest
from textual.app import App, ComposeResult

from XBotv2.agentloop.api.outputs import AssistantReasoningDelta, AssistantTextDelta
from XBotv2.core.api.domain import CompletedStop, ModelTiming
from XBotv2.session.api.records import AssistantRecord, DisplayBody, DisplayBodyPage, HumanInputRecord
from XBotv2.tui.impl.events import ConnectionChanged, LocalNotice
from XBotv2.tui.impl.protocol import FrameTranslator
from XBotv2.tui.impl.state import SessionState, reduce
from XBotv2.tui.impl.status import Connection
from XBotv2.tui.impl.timeline import AssistantEntry
from XBotv2.tui.impl.view.transcript import ThinkingActivity, TranscriptScroll, TranscriptView
from XBotv2.tui.tests.factories import (
    assistant_record,
    human_record,
    tool_record,
    SESSION,
    THREAD,
    frames,
    snapshot,
)


def build_state(*pairs: tuple[str, dict]) -> SessionState:
    """Feed wire frames through the translator and the reducer, as production does."""
    state = SessionState()
    reduce(state, ConnectionChanged(Connection.CONNECTED))
    translator = FrameTranslator(session_id=SESSION, thread_id=THREAD)
    for frame in frames(*pairs):
        for event in translator.translate(frame):
            reduce(state, event)
    return state


def user(message_id: str, content: str) -> tuple[str, dict]:
    return ("message", human_record(message_id, content).model_dump(mode="json"))


def tool_started(call_id: str, name: str = "bash") -> tuple[str, dict]:
    return (
        "tool_calls_started",
        {"calls": [{"call": {"id": call_id, "name": name, "args": {}}, "category": "execute"}]},
    )


def tool_finished(call_id: str, content: str = "ok") -> tuple[str, dict]:
    return (
        "tool_completed",
        tool_record(call_id, "bash", content),
    )


class Harness(App[None]):
    """A bare app with one transcript container."""

    def __init__(self, *, limit: int) -> None:
        super().__init__()
        self.limit = limit
        self.view: TranscriptView | None = None

    def compose(self) -> ComposeResult:
        yield TranscriptScroll(id="transcript")

    def on_mount(self) -> None:
        self.view = TranscriptView(
            self.query_one("#transcript", TranscriptScroll), limit=self.limit
        )


@asynccontextmanager
async def harness(limit: int = 3, *, size: tuple[int, int] = (80, 12)) -> AsyncIterator[tuple]:
    app = Harness(limit=limit)
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        yield app, pilot


def part_of(widget, selector: str) -> str:
    """The text one part of an entry widget is showing, or "" when it is absent.

    A body or reasoning part is a clamped block, so its text lives inside the
    block rather than on the part itself.
    """
    from textual.widgets import Static

    from XBotv2.tui.impl.view.blocks import ClampedBlock

    try:
        part = widget.query(selector).first()
    except Exception:  # noqa: BLE001 - an absent part is the normal case here
        return ""
    if isinstance(part, ClampedBlock):
        return part.shown_text
    if not isinstance(part, Static):
        return ""
    content = part.content
    return str(getattr(content, "plain", None) or getattr(content, "markup", "") or "")


def body_of(widget) -> str:
    """The rendered body text; Markdown keeps its markup, Text its plain form."""
    return part_of(widget, ".body")


def test_stream_updates_pin_once_per_refresh(monkeypatch) -> None:
    """Later layout passes follow the bottom in arrange without more scroll commands."""
    scroll = TranscriptScroll()
    callbacks = []
    pins = []
    monkeypatch.setattr(scroll, "call_after_refresh", callbacks.append)
    monkeypatch.setattr(scroll, "scroll_to_tail", lambda: pins.append(True))

    scroll.follow_tail_after_refresh()
    scroll.follow_tail_after_refresh()
    callbacks.pop(0)()
    assert pins == [True] and not callbacks
    scroll.follow_tail_after_refresh()
    while callbacks:
        callbacks.pop(0)()

    assert len(pins) == 2
    assert scroll._tail_follow_pending is False


def test_a_cancelled_tail_callback_cannot_join_a_new_follow_chain(monkeypatch) -> None:
    scroll = TranscriptScroll()
    callbacks = []
    pins = []
    monkeypatch.setattr(scroll, "call_after_refresh", callbacks.append)
    monkeypatch.setattr(scroll, "scroll_to_tail", lambda: pins.append(True))

    scroll.follow_tail_after_refresh()
    old_follow = callbacks.pop(0)
    scroll.cancel_tail_follow()
    scroll.follow_tail_after_refresh()
    new_follow = callbacks.pop(0)

    old_follow()
    assert pins == []
    assert callbacks == []

    new_follow()
    while callbacks:
        callbacks.pop(0)()

    assert len(pins) == 1
    assert scroll._tail_follow_pending is False


# --- the mounted window ---------------------------------------------------


async def test_a_short_transcript_mounts_every_entry() -> None:
    state = build_state(user("m1", "one"), user("m2", "two"))
    async with harness(limit=5) as (app, _pilot):
        await app.view.render(state)
        assert app.view.mounted_ids == ("m1", "m2")


async def test_the_window_is_bounded_and_shows_the_newest_entries() -> None:
    state = build_state(*[user(f"m{index}", str(index)) for index in range(6)])
    async with harness(limit=3) as (app, _pilot):
        await app.view.render(state)
        assert app.view.mounted_ids == ("m3", "m4", "m5")
        assert app.view.widget_count == 3


async def test_a_new_entry_at_the_tail_replaces_the_oldest_widget() -> None:
    state = build_state(*[user(f"m{index}", str(index)) for index in range(3)])
    async with harness(limit=3) as (app, _pilot):
        await app.view.render(state)
        oldest = app.view.widget_for("m0")
        reduce(state, FrameTranslator(session_id=SESSION, thread_id=THREAD).translate(
            frames(user("m3", "three"))[0]
        )[0])
        await app.view.render(state)
        assert app.view.mounted_ids == ("m1", "m2", "m3")
        assert app.view.widget_for("m0") is None
        assert oldest is not None


@pytest.mark.parametrize("switch_thread", [False, True])
async def test_window_replacement_batches_dom_mutations_without_intermediate_repaint(
    monkeypatch, switch_thread,
) -> None:
    """A bounded tail shift must never paint its remove-before-mount state."""
    from textual.widget import Widget

    state = build_state(*[user(f"m{index}", str(index)) for index in range(3)])
    async with harness(limit=3) as (app, _pilot):
        await app.view.render(state)
        batch_depths: list[int] = []
        original_mount = Widget.mount
        original_remove = Widget.remove_children

        def tracked_mount(widget, *children, **kwargs):
            if widget is app.view.container:
                batch_depths.append(app._batch_count)
            return original_mount(widget, *children, **kwargs)

        def tracked_remove(widget, *args, **kwargs):
            if widget is app.view.container:
                batch_depths.append(app._batch_count)
            return original_remove(widget, *args, **kwargs)

        monkeypatch.setattr(Widget, "mount", tracked_mount)
        monkeypatch.setattr(Widget, "remove_children", tracked_remove)
        if switch_thread:
            state = build_state(user("child-message", "child thread"))
            state.thread_id = "child"
        else:
            reduce(
                state,
                FrameTranslator(session_id=SESSION, thread_id=THREAD).translate(
                    frames(user("m3", "three"))[0]
                )[0],
            )

        await app.view.render(state)

        assert len(batch_depths) == 2, "one old row leaves and one new row enters"
        assert all(depth > 0 for depth in batch_depths), (
            "Textual may repaint between awaited DOM mutations when they are not "
            "one batch"
        )


async def test_notice_during_thinking_keeps_the_tail_in_the_painted_frame(monkeypatch) -> None:
    state = build_state(*(user(f"m{i}", f"message {i}") for i in range(12)))
    reduce(state, AssistantReasoningDelta(text="first thought"))
    async with harness(limit=20) as (app, pilot):
        await app.view.render(state)
        await pilot.pause()
        scroll = app.view.container
        assert scroll.scroll_y == scroll.max_scroll_y > 0
        frames_at = []
        display = app._display

        def track(screen, renderable):
            if renderable is not None:
                frames_at.append((scroll.scroll_y, scroll.max_scroll_y))
            display(screen, renderable)

        monkeypatch.setattr(app, "_display", track)
        reduce(state, LocalNotice(notice_kind="thread", text="Back on the main thread"))
        await app.view.render(state)
        await pilot.pause()
        reduce(state, AssistantReasoningDelta(text="\nmore thinking after the notice"))
        await app.view.render(state)
        await pilot.pause()
        assert frames_at
        assert all(position == tail for position, tail in frames_at), frames_at


@pytest.mark.parametrize("manual", [False, True])
async def test_collapsing_live_thinking_leaves_short_history_at_the_top(manual) -> None:
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    state = build_state(user("prompt", "prompt"))
    reduce(state, AssistantReasoningDelta(text="line of thinking\n" * 28))
    async with harness(limit=5) as (app, pilot):
        app.view.set_live_reasoning(True)
        await app.view.render(state)
        await pilot.pause()
        reduce(state, AssistantReasoningDelta(text="one more line\n"))
        await app.view.render(state)
        await pilot.pause()
        if manual:
            app.query_one(".reasoning", ClampedBlock).toggle()
        else:
            app.view.set_live_reasoning(False, state.stream_entry_id)
            await app.view.render(state)
        await pilot.pause()

        scroll = app.view.container
        assert scroll.scroll_y == scroll.max_scroll_y == 0
        assert app.view.widget_for("prompt").region.y == scroll.region.y


async def test_rendering_an_unchanged_state_mounts_nothing_new() -> None:
    state = build_state(user("m1", "one"), user("m2", "two"))
    async with harness(limit=5) as (app, _pilot):
        await app.view.render(state)
        widget = app.view.widget_for("m1")
        assert await app.view.render(state) is False
        assert app.view.widget_for("m1") is widget, "an unchanged entry is not rebuilt"


async def test_transcript_notices_have_markers_and_spacing_between_turns() -> None:
    state = build_state(user("first", "check the result"))
    reduce(state, LocalNotice(notice_kind="thread", text="Back on the main thread"))
    reduce(state, LocalNotice(notice_kind="config", text="Overlay could not be read", level="warning"))
    for event in FrameTranslator(session_id=SESSION, thread_id=THREAD).translate(
        frames(user("next", "continue"))[0],
    ):
        reduce(state, event)
    async with harness(limit=6, size=(70, 24)) as (app, pilot):
        await app.view.render(state)
        await pilot.pause()
        first, info, warning, next_prompt = app.view.container.children
        assert part_of(info, ".meta") == "• Back on the main thread"
        assert part_of(warning, ".meta") == "! Overlay could not be read"
        assert not info.query(".body") and not warning.query(".body")
        for upper, lower in ((first, info), (info, warning), (warning, next_prompt)):
            assert lower.region.y > upper.region.bottom


async def test_reasoning_updates_do_not_reparse_an_unchanged_answer(monkeypatch):
    from textual.widgets import Static
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    state = build_state(user("m1", "explain"))
    reduce(state, AssistantTextDelta(text="**answer**"))
    reduce(state, AssistantReasoningDelta(text="first"))
    async with harness(limit=5) as (app, pilot):
        app.view.set_live_reasoning(True)
        await app.view.render(state)
        await pilot.pause()
        widget = app.view.widget_for(state.stream_entry_id)
        body = widget.query_one(".body", Static)
        rendered = body.content
        updates = []
        original = body.update

        def update(*args, **kwargs):
            updates.append(args)
            return original(*args, **kwargs)

        monkeypatch.setattr(body, "update", update)
        reduce(state, AssistantReasoningDelta(text=" second"))
        await app.view.render(state)
        await pilot.pause()
        assert widget.query_one(".reasoning", ClampedBlock).shown_text == "first second"
        assert body.content is rendered
        assert updates == []


async def test_no_change_render_does_not_schedule_tail_scroll(monkeypatch):
    state = build_state(user("m1", "one"))
    async with harness(limit=5) as (app, pilot):
        await app.view.render(state)
        await pilot.pause()
        calls = []
        monkeypatch.setattr(app.view.container, "follow_tail_after_refresh", lambda: calls.append(True))
        assert await app.view.render(state) is False
        assert calls == []


async def test_markdown_preparation_does_not_block_input_or_screen_updates(monkeypatch):
    from rich.markdown import Markdown
    from textual.widgets import Input

    class InteractiveHarness(Harness):
        def compose(self):
            yield from super().compose()
            yield Input(id="input")

    started = threading.Event()
    release = threading.Event()
    original = Markdown.__rich_console__

    def gated_render(self, console, options):
        started.set()
        release.wait(timeout=10)
        yield from original(self, console, options)

    state = build_state(user("m1", "explain"))
    app = InteractiveHarness(limit=5)
    async with app.run_test(size=(80, 24)) as pilot:
        await app.view.render(state)
        await pilot.pause()
        composer = app.query_one(Input)
        composer.focus()
        monkeypatch.setattr(Markdown, "__rich_console__", gated_render)
        reduce(state, AssistantTextDelta(text="## Answer\n\n**content**"))
        rendering = asyncio.create_task(app.view.render(state))
        try:
            async with asyncio.timeout(3):
                while not started.is_set():
                    await asyncio.sleep(0.005)
            assert not rendering.done(), "input must run while Markdown rendering is pending"
            await pilot.press(*"draftwhilewaiting")
            await pilot.pause()
            assert composer.value == "draftwhilewaiting"
            assert "draftwhilewaiting" in app.export_screenshot()
            assert not rendering.done(), "the draft must paint before Markdown is ready"
            assert not release.is_set()
        finally:
            release.set()
            await rendering
        await pilot.pause()
        assert app.view.widget_for(state.stream_entry_id) is not None


async def test_reader_scroll_during_markdown_preparation_is_preserved(monkeypatch):
    from rich.markdown import Markdown

    state = build_state(*(user(f"m{i}", f"message {i}") for i in range(40)))
    started = threading.Event()
    release = threading.Event()
    original = Markdown.__rich_console__

    def gated_render(self, console, options):
        started.set()
        release.wait(timeout=1)
        yield from original(self, console, options)

    async with harness(limit=50) as (app, pilot):
        await app.view.render(state)
        await pilot.pause()
        assert app.view.reader_at_end
        monkeypatch.setattr(Markdown, "__rich_console__", gated_render)
        reduce(state, AssistantTextDelta(text="## Answer\n\n**content**"))
        rendering = asyncio.create_task(app.view.render(state))
        try:
            async with asyncio.timeout(3):
                while not started.is_set():
                    await asyncio.sleep(0.005)
            app.view.container.scroll_home(animate=False, immediate=True)
            await pilot.pause()
            assert app.view.container.scroll_y == 0
        finally:
            release.set()
            await rendering
        await pilot.pause()
        assert app.view.container.scroll_y == 0, "a background render must not pull the reader to the tail"


async def test_markdown_resize_reflows_off_loop_while_input_remains_visible(monkeypatch):
    from rich.markdown import Markdown
    from textual.widgets import Input
    from XBotv2.tui.impl.view.entries import TranscriptBody

    class InteractiveHarness(Harness):
        DEFAULT_CSS = "#transcript { height: 1fr; } Input { height: 3; }"

        def compose(self):
            yield from super().compose()
            yield Input(id="input")

    app = InteractiveHarness(limit=5)
    state = build_state(user("m1", "explain"))
    reduce(state, AssistantTextDelta(text="## Answer\n\n" + "**content** 中文 " * 30))
    started, release = threading.Event(), threading.Event()
    original = Markdown.__rich_console__

    def gated_render(self, console, options):
        assert threading.current_thread() is not threading.main_thread()
        started.set()
        release.wait(timeout=3)
        yield from original(self, console, options)

    async with app.run_test(size=(80, 24)) as pilot:
        await app.view.render(state)
        await pilot.pause()
        editor = app.query_one(Input)
        editor.focus()
        monkeypatch.setattr(Markdown, "__rich_console__", gated_render)
        try:
            await pilot.resize_terminal(40, 24)
            async with asyncio.timeout(3):
                while not started.is_set():
                    await asyncio.sleep(.005)
            await pilot.press(*"resizedraft")
            await pilot.pause()
            assert "resizedraft" in app.export_screenshot()
            assert not release.is_set()
        finally:
            release.set()
            await app.workers.wait_for_complete()
        await pilot.pause()
        body = app.query_one("EntryWidget.assistant .body", TranscriptBody)
        assert body.content.has_width(body.content_size.width)
        assert body.size.height > 5


async def test_short_rebuilt_history_does_not_keep_an_out_of_range_scroll_offset():
    state = build_state(*(user(f"m{i}", f"message {i}") for i in range(40)))
    async with harness(limit=50) as (app, pilot):
        await app.view.render(state)
        await pilot.pause()
        app.view.container.scroll_to(y=10, animate=False, immediate=True)
        await pilot.pause()
        reduce(state, snapshot(history=[
            human_record("saved-prompt", "originalprompt"),
            human_record("saved-followup", "followup"),
        ]))
        await app.view.render(state)
        await pilot.pause()
        assert app.view.container.max_scroll_y == 0
        assert app.view.container.scroll_y == 0
        assert "originalprompt" in app.export_screenshot()


async def test_middle_record_replacement_keeps_unchanged_history_rows_visible():
    state = build_state(user("first", "first"), user("middle", "old"), user("last", "last"))
    async with harness(limit=5) as (app, pilot):
        await app.view.render(state)
        await pilot.pause()
        reduce(state, snapshot(history=[
            human_record("first", "first"),
            human_record("replacement", "new"),
            human_record("last", "last"),
        ]))
        await app.view.render(state)
        await pilot.pause()
        assert tuple(child.name for child in app.view.container.children) == (
            "first", "replacement", "last",
        )
        screen = app.export_screenshot()
        assert "first" in screen and "new" in screen and "last" in screen


@pytest.mark.parametrize("reading", [False, True])
async def test_streamed_thinking_widget_survives_completion_with_a_new_tool(reading) -> None:
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    state = build_state(user("human-record-1", "explain the next step"))
    reduce(state, AssistantReasoningDelta(text="checking the request"))
    streamed_id = state.stream_entry_id
    assert streamed_id is not None

    async with harness(limit=5) as (app, pilot):
        app.view.set_live_reasoning(True)
        await app.view.render(state)
        await pilot.pause()
        streamed_widget = app.view.widget_for(streamed_id)
        assert streamed_widget is not None
        streamed_block = streamed_widget.query_one(".reasoning", ClampedBlock)
        assert streamed_block.expanded
        human_widget = app.view.widget_for("human-record-1")
        if reading:
            await pilot.click(streamed_block.body_widget, offset=(2, 0))

        reduce(state, AssistantRecord(
            id="assistant-record-1",
            content="the answer",
            reasoning="checking the request",
            timing=ModelTiming(total_ms=1),
            stop=CompletedStop(),
        ))
        for event in FrameTranslator(session_id=SESSION, thread_id=THREAD).translate(frames(tool_started("c1"))[0]):
            reduce(state, event)
        await app.view.render(state)
        await pilot.pause()

        completed_widget = app.view.widget_for("assistant-record-1")
        assert completed_widget is streamed_widget
        completed_block = completed_widget.query_one(".reasoning", ClampedBlock)
        assert completed_block is streamed_block
        assert completed_block.expanded is reading
        assert completed_block.shown_text == ("checking the request" if reading else "")
        assert completed_block.head_text.startswith("▾ Think" if reading else "▸ Think")

        assert human_widget is app.view.widget_for("human-record-1")
        assert app.view.widget_for("c1") is not None
        transcript = app.view.container
        assert (
            human_widget.region.y < transcript.region.bottom
            and human_widget.region.bottom > transcript.region.y
        ), "the compact completed Think block leaves the user's prompt in view"


async def test_an_entry_that_left_the_timeline_is_unmounted() -> None:
    state = build_state(*[user(f"m{index}", str(index)) for index in range(3)])
    async with harness(limit=5) as (app, _pilot):
        await app.view.render(state)
        assert app.view.widget_for("m1") is not None
        state.timeline.remove("m1")
        await app.view.render(state)
        assert app.view.widget_for("m1") is None
        assert app.view.mounted_ids == ("m0", "m2")


# --- streaming integrity --------------------------------------------------


async def test_a_growing_answer_updates_its_own_widget() -> None:
    state = build_state(
        ("turn_started", {"turn": 1}),
        ("assistant_text_delta", {"text": "thinking"}),
    )
    async with harness(limit=5) as (app, _pilot):
        await app.view.render(state)
        streaming_id = state.stream_entry_id
        widget = app.view.widget_for(streaming_id)
        body = widget.query_one(".body")
        assert body_of(widget) == "● thinking"

        translator = FrameTranslator(session_id=SESSION, thread_id=THREAD)
        for event in translator.translate(
            frames(("assistant_text_delta", {"text": " harder"}))[0]
        ):
            reduce(state, event)
        await app.view.render(state)

        assert app.view.widget_for(streaming_id) is widget, "the same widget grows"
        assert widget.query_one(".body") is body, "streaming updates the body in place"
        assert body_of(widget) == "● thinking harder"


async def test_a_growing_answer_never_writes_into_another_entry() -> None:
    """The defect: a streamed tail landed in whichever widget was last."""
    state = build_state(
        ("turn_started", {"turn": 1}),
        ("assistant_completed", assistant_record("a1", "first answer")),
        user("m2", "steer"),
        ("assistant_text_delta", {"text": "second"}),
    )
    async with harness(limit=5) as (app, _pilot):
        await app.view.render(state)
        first = app.view.widget_for("a1")
        assert body_of(first) == "● first answer"
        translator = FrameTranslator(session_id=SESSION, thread_id=THREAD)
        for event in translator.translate(
            frames(("assistant_text_delta", {"text": " answer"}))[0]
        ):
            reduce(state, event)
        await app.view.render(state)
        assert body_of(first) == "● first answer", "the committed entry is not rewritten"
        assert body_of(app.view.widget_for("m2")) == "❯ steer"


async def test_a_tool_result_adopts_its_record_id_without_touching_other_rows() -> None:
    """The record replaces its temporary call row with its canonical identity."""
    state = build_state(
        ("turn_started", {"turn": 1}),
        tool_started("c1"),
        user("m2", "meanwhile"),
        user("m3", "and later"),
    )
    async with harness(limit=5) as (app, _pilot):
        await app.view.render(state)
        running = app.view.widget_for("c1")
        last = app.view.widget_for("m3")
        translator = FrameTranslator(session_id=SESSION, thread_id=THREAD)
        for event in translator.translate(frames(tool_finished("c1", "listing"))[0]):
            reduce(state, event)
        await app.view.render(state)
        assert app.view.widget_for("c1") is None
        widget = app.view.widget_for("tool-c1")
        assert widget is not None
        assert widget is running, "completion updates the mounted tool row in place"
        from XBotv2.tui.impl.view.blocks import ClampedBlock

        details = widget.query_one(".tool-call", ClampedBlock)
        await _pilot.pause()
        assert "listing" in details.head_text and not details.collapsible
        assert body_of(last) == "❯ and later", "the last widget is not a dumping ground"


# --- paging ---------------------------------------------------------------


async def test_paging_older_moves_the_window_and_keeps_it_bounded() -> None:
    state = build_state(*[user(f"m{index}", str(index)) for index in range(9)])
    async with harness(limit=3) as (app, _pilot):
        await app.view.render(state)
        assert app.view.mounted_ids == ("m6", "m7", "m8")
        assert await app.view.page_older(state) is True
        assert app.view.mounted_ids == ("m4", "m5", "m6")
        assert app.view.widget_count == 3
        assert app.view.anchor == "m6"


async def test_paging_older_stops_at_the_oldest_entry() -> None:
    state = build_state(*[user(f"m{index}", str(index)) for index in range(3)])
    async with harness(limit=3) as (app, _pilot):
        await app.view.render(state)
        assert await app.view.page_older(state) is False


async def test_paging_older_anchors_the_first_visible_overlapping_entry() -> None:
    state = build_state(user("old1", "first page"), user("old2", "first page"))
    state.timeline.upsert(AssistantEntry(id="tool-calls-only"))
    for name in ("boundary", "next", "last"):
        reduce(state, human_record(name, "\n".join([name] * 12)))
    async with harness(limit=4, size=(80, 8)) as (app, pilot):
        await app.view.render(state)
        await settle(pilot)
        scroll = app.view.container
        scroll.scroll_to(y=0, animate=False, immediate=True)
        await settle(pilot)
        boundary = app.view.widget_for("boundary")
        row = boundary.region.y
        assert not app.view.widget_for("tool-calls-only").display
        assert await app.view.page_older(state)
        await settle(pilot)
        assert scroll._reader_anchor is boundary
        assert boundary.region.y == row


async def test_first_frame_of_a_shorter_window_keeps_messages_visible() -> None:
    original = build_state(*(user(f"old-{i}", f"old {i}\n" * 12) for i in range(10)))
    shorter = build_state(*(user(f"new-{i}", f"new {i}") for i in range(3)))
    async with harness(limit=10, size=(44, 12)) as (app, pilot):
        await app.view.render(original)
        await settle(pilot)
        scroll = app.view.container
        scroll.scroll_history(older=True, rows=6)
        await settle(pilot)
        assert scroll.scroll_y > 12

        painted = []

        def capture_frame() -> None:
            first = app.view.widget_for("new-0")
            if first is not None and not app._batch_count and len(scroll.children) == 3:
                painted.append(first in app.screen._compositor.visible_widgets)

        app.post_display_hook = capture_frame
        await app.view.render(shorter)
        await settle(pilot)
        assert painted and all(painted)


async def test_tail_check_does_not_query_compositor_during_layout(monkeypatch) -> None:
    state = build_state(*[user(f"m{i}", "a\nb\nc") for i in range(12)])
    async with harness(limit=12) as (app, pilot):
        await app.view.render(state)
        await settle(pilot)
        scroll = app.view.container
        scroll.scroll_home(animate=False, immediate=True)
        await settle(pilot)
        assert scroll.max_scroll_y > 0
        with monkeypatch.context() as patch:
            def unexpected_lookup(*args):
                pytest.fail("Checking scroll position during layout queried widget geometry")

            patch.setattr(app.screen, "find_widget", unexpected_lookup)
            assert not scroll.following_tail


async def test_reopened_details_reuse_only_recent_unchanged_first_pages() -> None:
    calls = []

    async def read(_session, _thread, entry_id, field, offset, **kwargs):
        calls.append((entry_id, field, offset))
        return DisplayBodyPage(content="AB", offset=offset, total=2, next_offset=None)

    async with harness() as (app, pilot):
        view = app.view
        view.body_reader = read
        await view.render(build_state(user("m0", "hello")))
        await settle(pilot)
        reader = view._display_reader()
        await reader("m0", "reasoning", 0)
        await reader("m0", "reasoning", 0)
        assert len(calls) == 1
        await view._display_reader()("m0", "reasoning", 0)
        assert len(calls) == 2
        for i in range(10):
            await reader(f"m{i}", "result", 0)
        await reader("m0", "reasoning", 0)
        assert len(calls) == 13
        assert len(view._first_pages) == 8


async def test_bulk_expansion_loads_archived_bodies_only_when_visible(monkeypatch) -> None:
    from XBotv2.tui.impl.view.blocks import LazyBodyBlock

    state = build_state()
    body = DisplayBody(preview="saved", length=14)
    state.timeline.upsert(AssistantEntry(id="first", reasoning=body.preview, reasoning_ref=body))
    for index in range(20):
        reduce(state, human_record(f"m{index}", "between"))
    state.timeline.upsert(AssistantEntry(id="last", reasoning=body.preview, reasoning_ref=body))
    reads = []

    async def read(_session, _thread, entry_id, field, offset):
        reads.append((entry_id, field))
        return DisplayBodyPage(content="saved thinking", total=14, offset=offset, next_offset=None)

    async with harness(limit=25, size=(44, 12)) as (app, pilot):
        app.view.body_reader = read
        await app.view.render(state)
        await settle(pilot)
        scroll = app.view.container
        with app.batch_update():
            for block in scroll.query(LazyBodyBlock):
                block.toggle(defer_read=True)
        scroll.load_visible_archive_after_refresh()
        await settle(pilot)
        assert reads == [("last", "reasoning")]

        scroll.scroll_home(animate=False, immediate=True)
        await settle(pilot)
        assert reads == [("last", "reasoning"), ("first", "reasoning")]
        with monkeypatch.context() as patch:
            def unexpected_layout(*args):
                pytest.fail("An already loaded preview was laid out again")

            patch.setattr(app.view.widget_for("first"), "arrange", unexpected_layout)
            await scroll._load_visible_archive()


async def test_paging_newer_returns_towards_the_tail() -> None:
    state = build_state(*[user(f"m{index}", str(index)) for index in range(9)])
    async with harness(limit=3) as (app, _pilot):
        await app.view.render(state)
        await app.view.page_older(state)
        await app.view.page_older(state)
        assert app.view.mounted_ids == ("m2", "m3", "m4")
        for first in range(3, 7):
            assert await app.view.page_newer(state) is True
            assert app.view.mounted_ids == tuple(f"m{index}" for index in range(first, first + 3))
        assert app.view.anchor is None, "reaching the newest window is the tail"
        assert await app.view.page_newer(state) is False


async def test_going_to_the_tail_after_paging_back() -> None:
    state = build_state(*[user(f"m{index}", str(index)) for index in range(9)])
    async with harness(limit=3, size=(80, 6)) as (app, pilot):
        await app.view.render(state)
        await settle(pilot)
        await app.view.page_older(state)
        await app.view.go_to_tail(state)
        await settle(pilot)
        assert app.view.mounted_ids == ("m6", "m7", "m8")
        assert app.view.anchor is None
        assert app.view.reader_at_end is True


async def test_an_anchor_that_left_the_timeline_falls_back_to_the_tail() -> None:
    state = build_state(*[user(f"m{index}", str(index)) for index in range(9)])
    async with harness(limit=3) as (app, _pilot):
        await app.view.render(state)
        await app.view.page_older(state)
        anchored = app.view.anchor
        state.timeline.remove(anchored)
        await app.view.render(state)
        assert app.view.anchor is None
        assert app.view.mounted_ids == ("m5", "m7", "m8")


async def settle(pilot, rounds: int = 4) -> None:
    """Let every scheduled scroll and layout pass land.

    The view pins the tail on the next refresh, so a test that scrolls by hand
    must wait for that to have happened first; otherwise it races the pin and the
    result depends on how busy the loop is.
    """
    for _ in range(rounds):
        await pilot.pause()


async def test_the_reader_position_is_asked_of_the_container_not_remembered() -> None:
    state = build_state(*[user(f"m{index}", str(index)) for index in range(20)])
    async with harness(limit=20, size=(80, 6)) as (app, pilot):
        await app.view.render(state)
        await settle(pilot)
        assert app.view.reader_at_end is True, "a fresh render follows the tail"
        app.view.container.scroll_to(y=0, animate=False, immediate=True)
        await settle(pilot)
        assert app.view.reader_at_end is False
        await app.view.render(state)
        await settle(pilot)
        assert app.view.reader_at_end is False, "rendering must not move the reader"


async def test_tail_updates_do_not_move_a_reader_who_scrolled_back() -> None:
    state = build_state(
        *[
            user(f"m{index}", f"message {index}\nsecond line\nthird line")
            for index in range(20)
        ],
        ("turn_started", {"turn": 1}),
        ("assistant_text_delta", {"text": "live"}),
    )
    async with harness(limit=30, size=(80, 10)) as (app, pilot):
        await app.view.render(state)
        await settle(pilot)
        scroll = app.view.container
        scroll.scroll_to(y=18, animate=False, immediate=True)
        await settle(pilot)
        scroll._remember_reader_anchor()
        anchor = scroll._reader_anchor
        assert anchor is not None
        visible_y = anchor.region.y - scroll.scroll_y

        translator = FrameTranslator(session_id=SESSION, thread_id=THREAD)
        for suffix in (" result", " continues", " and finishes"):
            for event in translator.translate(
                frames(("assistant_text_delta", {"text": suffix}))[0]
            ):
                reduce(state, event)
            await app.view.render(state)
            await settle(pilot)
            assert scroll._reader_anchor is anchor
            assert anchor.region.y - scroll.scroll_y == visible_y


async def test_an_invalid_limit_is_rejected() -> None:
    app = Harness(limit=1)
    async with app.run_test() as pilot:
        await pilot.pause()
        with pytest.raises(ValueError):
            TranscriptView(app.query_one("#transcript", TranscriptScroll), limit=0)


async def test_two_renders_at_once_do_not_duplicate_rows() -> None:
    """The frame loop and a submission both flush.

    Without serializing, both plans are computed from the same mounted set, each
    mounts a widget for the same entry, and one is left orphaned in the DOM --
    a duplicated row that no later render removes.
    """
    state = build_state(user("m1", "one"), user("m2", "two"), user("m3", "three"))
    async with harness(limit=10) as (app, pilot):
        await asyncio.gather(app.view.render(state), app.view.render(state))
        await settle(pilot)
        scroll = app.query_one("#transcript", TranscriptScroll)
        assert len(scroll.children) == 3, [str(c.classes) for c in scroll.children]
        assert app.view.mounted_ids == ("m1", "m2", "m3")


async def test_a_render_racing_a_submission_keeps_one_row_per_entry() -> None:
    state = build_state(user("m1", "one"))
    async with harness(limit=10) as (app, pilot):
        await app.view.render(state)
        grown = build_state(user("m1", "one"), user("m2", "two"))
        await asyncio.gather(app.view.render(grown), app.view.render(grown))
        await settle(pilot)
        scroll = app.query_one("#transcript", TranscriptScroll)
        assert len(scroll.children) == 2


# --- what the reader asked to see ----------------------------------------


def reply(message_id: str, reasoning: str) -> tuple[tuple[str, dict], ...]:
    """A turn with streamed and canonical reasoning."""
    return (
        ("assistant_reasoning_delta", {"text": reasoning}),
        ("assistant_completed", assistant_record(message_id, "the answer", reasoning=reasoning)),
    )


def first_assistant(view):
    """The one assistant widget on screen, whatever id the stream gave it."""
    return view.widget_for(view.mounted_ids[-1])


async def test_reasoning_is_mounted_by_default() -> None:
    state = build_state(*reply("a1", "thinking hard"))
    async with harness(limit=5) as (app, _pilot):
        await app.view.render(state)
        widget = first_assistant(app.view)
        assert widget.query_one(".reasoning").head_text.startswith("▸ Think")
        assert "thinking hard" not in part_of(widget, ".reasoning")


async def test_thinking_activity_is_transient_and_not_a_timeline_entry() -> None:
    state = build_state(user("u1", "a question"))
    async with harness(limit=5) as (app, pilot):
        await app.view.render(state, thinking=True)
        await settle(pilot)
        assert len(app.query(ThinkingActivity)) == 1
        assert "Thinking" in str(app.query_one(ThinkingActivity).content)
        assert state.timeline.ids() == ("u1",)

        await app.view.render(state, thinking=False)
        await settle(pilot)
        assert len(app.query(ThinkingActivity)) == 0
        assert state.timeline.ids() == ("u1",)


async def test_the_same_visibility_is_not_a_change() -> None:
    state = build_state(*reply("a1", "thinking hard"))
    async with harness(limit=5) as (app, _pilot):
        await app.view.render(state)
        assert app.view.set_live_reasoning(False) is False
        assert await app.view.render(state) is False, "nothing was invalidated"


# --- one verbose step cannot flood the conversation -----------------------


async def test_a_huge_tool_result_cannot_flood_the_transcript() -> None:
    """The reported flooding: 2 000 lines of tool output used to be 2 000 rows."""
    from XBotv2.tui.impl.view.blocks import BLOCK_MAX_LINES

    huge = "\n".join(f"output {index}" for index in range(2000))
    state = build_state(
        user("m1", "run it"),
        tool_started("c1"),
        tool_finished("c1", huge),
    )
    async with harness(limit=10) as (app, _pilot):
        await app.view.render(state)
        scroll = app.query_one("#transcript", TranscriptScroll)
        tool_widget = app.view.widget_for("tool-c1")
        assert tool_widget is not None
        assert tool_widget.region.height <= BLOCK_MAX_LINES + 2, (
            "the meta row plus the clamped block, never the content size"
        )
        assert scroll.virtual_size.height <= 40, (
            f"the transcript holds {scroll.virtual_size.height} rows for 2 000 lines"
        )
        assert "run it" in part_of(app.view.widget_for("m1"), ".body")


# --- the older-history notice --------------------------------------------


def history_user(node: str, content: str) -> HumanInputRecord:
    return human_record(node, content)


def test_the_notice_says_what_the_client_knows_and_nothing_when_it_knows_all():
    from XBotv2.tui.impl.state import (
        HistoryAvailable,
        HistoryComplete,
    )
    from XBotv2.tui.impl.view.transcript import older_history_label

    assert older_history_label(HistoryComplete()) is None
    assert "Scroll up" in older_history_label(HistoryAvailable(cursor="c1"))


def attached(*items: HumanInputRecord, cursor: str | None = None) -> SessionState:
    """A state built the way production builds one: the server's attach answer."""
    state = SessionState()
    reduce(state, ConnectionChanged(Connection.CONNECTED))
    reduce(state, snapshot(history=list(items), history_cursor=cursor))
    return state


async def test_the_notice_is_above_the_window_and_gone_when_nothing_is_missing():
    state = attached(history_user("m1", "one"))
    async with harness(limit=5) as (app, pilot):
        await app.view.render(state)
        assert not app.query("#older-history")

        state = attached(history_user("m1", "one"), cursor="c1")
        await app.view.render(state)
        await pilot.pause()

        order = list(app.query("#transcript > *"))
        assert order.index(app.view.older_notice) < order.index(
            app.view.widget_for("m1")
        )

        # Once the client holds the beginning there is nothing left to say.
        state = attached(history_user("m1", "one"))
        await app.view.render(state)
        await pilot.pause()

        assert not app.query("#older-history")


async def test_history_page_shows_navigation_notice():
    from XBotv2.tui.impl.state import HistoryWindow

    state = attached(history_user("m1", "one"), cursor="c1")
    window = HistoryWindow(state.session_id, state.thread_id, state.timeline, state.older)
    async with harness(limit=5) as (app, pilot):
        await app.view.render(window)
        await pilot.pause()
        assert "History" in str(app.view.older_notice.content)
        assert "Scroll up for earlier messages" in str(app.view.older_notice.content)


async def test_consecutive_mixed_tools_share_one_heading_and_survive_window_eviction():
    from XBotv2.tui.impl.view.transcript import ToolGroup

    state = build_state(
        tool_started("a", "read"), ("tool_completed", tool_record("a", "read", "alpha")),
        tool_started("b", "edit"), ("tool_completed", tool_record("b", "edit", "beta")),
    )
    async with harness(limit=2) as (app, pilot):
        await app.view.render(state)
        await pilot.pause()
        group = app.query_one(ToolGroup)
        assert "2 tool calls" in group.head_text
        assert not group.members[1].display
        await pilot.click(group.head_widget)
        await pilot.pause()
        assert group.members[1].display
        group.toggle()
        for event in FrameTranslator(session_id=SESSION, thread_id=THREAD).translate(frames(user("m", "next"))[0]):
            reduce(state, event)
        await app.view.render(state)
        await pilot.pause()
        assert not app.query(ToolGroup)
        assert app.view.widget_for("tool-b").display


async def test_tool_group_grows_without_closing_or_swallowing_live_errors_and_replies():
    from XBotv2.tui.impl.timeline import ToolEntry
    from XBotv2.tui.impl.view.transcript import ToolGroup

    state = build_state()
    for entry in (
        ToolEntry(id="one", name="read", status="success", result="first"),
        AssistantEntry(id="empty"),
        ToolEntry(id="two", name="custom_plugin", status="success", result="second"),
        ToolEntry(id="three", name="shell", status="running"),
    ):
        state.timeline.upsert(entry)
    async with harness(limit=12) as (app, pilot):
        await app.view.render(state)
        await pilot.pause()
        group = app.query_one(ToolGroup)
        assert len(group.members) == 2 and app.view.widget_for("three").display
        group.toggle()
        for entry in (
            ToolEntry(id="three", name="shell", status="success", result="third"),
            ToolEntry(id="error", name="edit", status="denied", result="denied"),
            ToolEntry(id="four", name="read", status="success"),
            AssistantEntry(id="text", content="A visible reply"),
            ToolEntry(id="five", name="read", status="success"),
        ):
            state.timeline.upsert(entry)
        await app.view.render(state)
        await pilot.pause()
        assert list(app.query(ToolGroup)) == [group]
        assert group.expanded and "3 tool calls" in group.head_text
        assert all(row.display for row in group.members)
        group.toggle()
        assert not app.view.widget_for("three").display
        assert all(app.view.widget_for(key).display for key in ("error", "four", "text", "five"))


async def test_folded_runs_leave_earlier_conversation_visible_after_collapse():
    from XBotv2.tui.impl.timeline import ToolEntry
    from XBotv2.tui.impl.view.transcript import ToolGroup

    state = build_state(*(user(f"m{i}", f"prior message {i}") for i in range(12)))
    for i in range(12):
        state.timeline.upsert(ToolEntry(id=f"read-{i}", name="read", status="success", result="ok"))
    async with harness(limit=12, size=(60, 8)) as (app, pilot):
        await app.view.render(state)
        await pilot.pause()
        scroll = app.view.container
        group = app.query_one(ToolGroup)
        assert scroll.max_scroll_y > 0
        group.toggle()
        await pilot.pause()
        scroll.scroll_to_tail()
        await pilot.pause()
        group.toggle()
        await pilot.pause()
        assert scroll.scroll_y == scroll.max_scroll_y
        assert app.view.widget_for("m11") in scroll.visible_entry_rows()


async def test_wheel_burst_moves_once_and_preserves_distance(monkeypatch):
    from textual.events import MouseScrollDown, MouseScrollUp

    state = build_state(*(user(f"m{i}", str(i)) for i in range(40)))
    async with harness(limit=40) as (app, pilot):
        await app.view.render(state)
        await pilot.pause()
        scroll = app.view.container
        before = scroll.scroll_y
        moves = []
        move = scroll.scroll_history

        def track(**kwargs):
            moves.append(kwargs)
            move(**kwargs)

        monkeypatch.setattr(scroll, "scroll_history", track)
        scroll.post_message(MouseScrollDown(scroll, 2, 2, 0, 0, 0, False, False, False))
        for _ in range(6):
            scroll.post_message(MouseScrollUp(scroll, 2, 2, 0, 0, 0, False, False, False))
        await pilot.pause()
        assert before - scroll.scroll_y == 6 * app.scroll_sensitivity_y
        assert len(moves) == 1
