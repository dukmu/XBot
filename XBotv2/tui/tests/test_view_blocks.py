"""Clamped blocks: long content never floods the transcript.

A tool result, a reasoning trace, or a long answer can be thousands of lines. The
transcript is a conversation, not a log viewer, so each of those becomes a block
with a fixed maximum height: collapsed it shows a one-line summary and a short
preview, expanded it shows the content inside its own scroll area. The decision of
what to show is a pure function, so it is tested without a terminal.
"""

from __future__ import annotations

from textual.app import App, ComposeResult

from XBotv2.tui.impl.view.blocks import (
    BLOCK_MAX_LINES,
    BLOCK_PREVIEW_LINES,
    ClampedBlock,
    count_lines,
    plan_block,
)


def many_lines(count: int, prefix: str = "line") -> str:
    return "\n".join(f"{prefix} {index}" for index in range(count))


# --- what a block shows ---------------------------------------------------


def test_short_content_is_shown_whole_and_is_not_collapsible() -> None:
    plan = plan_block("one\ntwo", label="reply")
    assert plan.collapsible is False
    assert plan.head == ""
    assert plan.body == "one\ntwo"


def test_short_think_or_tool_content_can_still_be_folded() -> None:
    plan = plan_block(
        "one\ntwo",
        label="Think",
        always_collapsible=True,
    )
    assert plan.collapsible is True
    assert "Think" in plan.head
    assert plan.body == "one\ntwo"


def test_long_content_collapses_to_a_summary_and_a_preview() -> None:
    plan = plan_block(many_lines(40), label="tool output")
    assert plan.collapsible is True
    assert plan.lines == 40
    assert "tool output" in plan.head
    assert "40 lines" in plan.head
    assert plan.head.startswith("▸ ")
    assert plan.body == "\n".join(
        f"line {index}" for index in range(BLOCK_PREVIEW_LINES)
    ), "a collapsed body is exactly the preview; the head carries the count"


def test_expanding_shows_the_whole_content() -> None:
    text = many_lines(40)
    plan = plan_block(text, label="tool output", expanded=True)
    assert plan.collapsible is True
    assert plan.body == text
    assert plan.head.startswith("▾ ")


def test_the_cut_off_is_exactly_the_maximum() -> None:
    assert plan_block(many_lines(BLOCK_MAX_LINES), label="x").collapsible is False
    assert plan_block(many_lines(BLOCK_MAX_LINES + 1), label="x").collapsible is True


def test_a_streaming_body_is_shown_to_its_end() -> None:
    """While a body is arriving, the default follows its newest lines."""
    plan = plan_block(many_lines(40), label="reply", streaming=True)
    assert plan.body == many_lines(40)
    assert plan.streaming is True


def test_a_reader_can_fold_a_streaming_body() -> None:
    plan = plan_block(
        many_lines(40), label="Think", expanded=False, streaming=True
    )
    assert plan.body == "\n".join(
        f"line {index}" for index in range(BLOCK_PREVIEW_LINES)
    )
    assert "streaming" in plan.head
    assert plan.head.startswith("▸ ")


def test_line_counting_ignores_a_trailing_newline() -> None:
    assert count_lines("one\ntwo\n") == 2
    assert count_lines("") == 0
    assert count_lines("one") == 1


# --- the widget -----------------------------------------------------------


class Harness(App[None]):
    def compose(self) -> ComposeResult:
        yield ClampedBlock(many_lines(40), label="tool output", id="block")

    def on_mount(self) -> None:
        self.block = self.query_one("#block", ClampedBlock)


class SingleBlockHarness(App[None]):
    def __init__(self, block: ClampedBlock) -> None:
        super().__init__()
        self._block = block

    def compose(self) -> ComposeResult:
        yield self._block

    def on_mount(self) -> None:
        self.block = self._block


def block_text(block: ClampedBlock) -> str:
    return "\n".join(
        str(getattr(part.content, "plain", "") or "") for part in [block.head_widget, block.body_widget] if part is not None
    )


async def test_a_collapsed_block_stays_short() -> None:
    app = Harness()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert app.block.expanded is False
        assert app.block.region.height <= BLOCK_PREVIEW_LINES + 1  # preview + summary row
        assert "line 39" not in block_text(app.block)


async def test_toggling_expands_the_full_content_in_the_transcript() -> None:
    app = Harness()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.block.toggle()
        await pilot.pause()
        assert app.block.expanded is True
        assert app.block.region.height > BLOCK_MAX_LINES
        assert "line 39" in block_text(app.block)


async def test_a_focused_block_toggles_from_the_keyboard() -> None:
    app = Harness()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.block.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app.block.expanded is True
        await pilot.press("space")
        await pilot.pause()
        assert app.block.expanded is False


async def test_short_content_has_no_summary_row() -> None:
    app = App[None]()
    block = ClampedBlock("just one line", label="reply", id="b")
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert block.collapsible is False
        assert block.head_widget is None


async def test_expanded_short_block_uses_only_its_real_height() -> None:
    block = ClampedBlock(
        "one line",
        label="Think",
        always_collapsible=True,
        id="short-block",
    )
    app = SingleBlockHarness(block)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert block.collapsible is True
        block.toggle()
        await pilot.pause()
        assert block.region.height == 2, "the Think header and one content line must not reserve an empty window"


async def test_expanded_medium_block_uses_only_its_real_height() -> None:
    block = ClampedBlock(
        many_lines(5),
        label="Think",
        always_collapsible=True,
        id="medium-block",
    )
    app = SingleBlockHarness(block)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        block.toggle()
        await pilot.pause()
        assert block.region.height == 6, "height is min(header + content, BLOCK_MAX_LINES)"


async def test_think_block_collapses_when_streaming_finishes() -> None:
    block = ClampedBlock(
        many_lines(40),
        label="Think",
        always_collapsible=True,
        collapse_after_streaming=True,
        id="think",
    )
    app = SingleBlockHarness(block)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        block.show(many_lines(40), streaming=True)
        await pilot.pause()
        assert block.expanded is True
        block.show(many_lines(41), streaming=False)
        await pilot.pause()
        assert block.expanded is False
        assert block.region.height <= BLOCK_PREVIEW_LINES + 1
        assert "line 0" in block_text(block)
        assert "line 40" not in block_text(block)
        assert block.head_text.startswith("▸ ")


async def test_a_regular_answer_remains_open_after_streaming() -> None:
    app = Harness()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.block.show(many_lines(40), streaming=True)
        app.block.show(many_lines(41), streaming=False)
        await pilot.pause()
        assert app.block.expanded is True
        assert "line 40" in block_text(app.block)


async def test_short_streamed_reply_does_not_keep_an_expanded_window() -> None:
    block = ClampedBlock("short reply", label="reply", streaming=True, id="reply")
    app = SingleBlockHarness(block)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        block.show("short reply", streaming=False)
        await pilot.pause()
        assert block.collapsible is False
        assert block.region.height == 1


async def test_reader_can_keep_streaming_think_folded() -> None:
    block = ClampedBlock(
        many_lines(40),
        label="Think",
        always_collapsible=True,
        collapse_after_streaming=True,
        streaming=True,
        id="think",
    )
    app = SingleBlockHarness(block)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert block.expanded is True
        block.toggle()
        block.show(many_lines(41), streaming=True)
        await pilot.pause()
        assert block.expanded is False
        assert "line 40" not in block_text(block)
        assert "streaming" in block.head_text
        block.show(many_lines(42), streaming=False)
        await pilot.pause()
        assert block.expanded is False
        assert "streaming" not in block.head_text


async def test_manual_think_expansion_survives_stream_completion() -> None:
    block = ClampedBlock(
        many_lines(40),
        label="Think",
        always_collapsible=True,
        collapse_after_streaming=True,
        streaming=True,
        id="think",
    )
    app = SingleBlockHarness(block)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        block.toggle()
        block.toggle()
        block.show(many_lines(41), streaming=True)
        block.show(many_lines(42), streaming=False)
        await pilot.pause()
        assert block.expanded is True
        assert block.region.height > BLOCK_MAX_LINES
        assert "line 41" in block_text(block)

async def test_lazy_body_keeps_preview_visible_until_the_first_page_arrives():
    import asyncio
    from XBotv2.session.api.records import DisplayBodyPage
    from XBotv2.tui.impl.view.blocks import LazyBodyBlock

    release = asyncio.Event()

    async def read(offset):
        await release.wait()
        return DisplayBodyPage(content="saved thinking", offset=offset, total=14, next_offset=None)

    class AppWithLazyBlock(App):
        def compose(self):
            yield LazyBodyBlock("saved", length=14, reader=read, label="Think")

    async with AppWithLazyBlock().run_test() as pilot:
        block = pilot.app.query_one(LazyBodyBlock)
        await pilot.click(block.head_widget)
        assert block.expanded
        assert block.shown_text == "saved"
        release.set()
        await pilot.pause()
        assert block.shown_text == "saved thinking"


async def test_lazy_body_pages_collapse_and_discard_late_response():
    import asyncio
    from XBotv2.session.api.records import DisplayBodyPage
    from XBotv2.tui.impl.view.blocks import LazyBodyBlock

    requested = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def read(offset):
        calls.append(offset)
        if offset == 4096:
            requested.set()
            await release.wait()
        return DisplayBodyPage(content=("A" if offset == 0 else "B") * 4096, offset=offset, total=8192, next_offset=4096 if offset == 0 else None)

    class AppWithLazyBlock(App):
        def compose(self):
            yield LazyBodyBlock("preview", length=8192, reader=read, label="Reply", id="lazy")

    app = AppWithLazyBlock()
    async with app.run_test() as pilot:
        block = app.query_one("#lazy", LazyBodyBlock)
        block.toggle()
        await pilot.pause()
        assert block.shown_text == "A" * 4096
        assert block.action_next_body_page()
        await asyncio.wait_for(requested.wait(), 5)
        block.toggle()
        release.set()
        await pilot.pause()
        assert not block.expanded
        assert block._text == "preview"
        assert "B" * 100 not in block.shown_text
        block.toggle()
        await pilot.pause()
        assert block.shown_text == "A" * 4096
        assert block.action_next_body_page()
        await pilot.pause()
        assert calls == [0, 4096, 0, 4096]
        assert block.shown_text == "B" * 4096
        assert block.action_previous_body_page()
        await pilot.pause()
        assert block.shown_text == "A" * 4096
