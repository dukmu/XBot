"""Entry formatting is pure, so it is tested without a terminal.

The header and body of an entry are functions of that entry. Keeping them pure is
what makes it cheap to check the things a user actually reads -- is my message
marked as still sending, does a finished tool say how long it took, is a
structured tool payload shown readably.
"""

from __future__ import annotations

import html
from pathlib import Path
import re

import pytest
from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text
from textual.app import App
from textual.css.query import NoMatches
from textual.geometry import Offset
from textual.selection import SELECT_ALL, Selection
from textual.widgets import Static
import yaml

from XBotv2.interactions.api.models import ClientNotice
from XBotv2.tui.impl.state import SessionState, reduce
from XBotv2.tui.impl.timeline import (
    AssistantEntry,
    Delivery,
    ErrorEntry,
    NoticeEntry,
    ToolEntry,
    UserEntry,
)
from XBotv2.tui.impl.view.blocks import ClampedBlock
from XBotv2.tui.impl.view.entries import (
    _TranscriptMarkdown,
    EntryWidget,
    block_choice,
    entry_body,
    entry_classes,
    entry_header,
    entry_widget,
    format_payload,
    looks_like_markdown,
    prepare_entry_body,
)


def user(delivery: Delivery = Delivery.ACCEPTED, content: str = "hello") -> UserEntry:
    return UserEntry(id="u1", content=content, delivery=delivery)


def assistant(content: str = "answer", *, streaming: bool = False, reasoning: str = "") -> AssistantEntry:
    return AssistantEntry(
        id="a1", content=content, reasoning=reasoning, streaming=streaming
    )


def tool(**overrides) -> ToolEntry:
    fields = {
        "id": "c1",
        "name": "bash",
        "args": {},
        "status": "success",
        "result": "",
        "started_at": 10.0,
        "finished_at": 12.5,
    }
    return ToolEntry(**{**fields, **overrides})


# --- headers --------------------------------------------------------------


def test_a_pending_message_says_it_is_still_sending() -> None:
    assert "sending" in entry_header(user(Delivery.PENDING))


def test_a_failed_message_says_it_was_not_delivered() -> None:
    assert "not delivered" in entry_header(user(Delivery.FAILED))


def test_an_accepted_message_carries_no_caveat() -> None:
    assert entry_header(user(Delivery.ACCEPTED)) == "You"


def test_the_assistant_header_is_the_configured_label() -> None:
    assert entry_header(assistant(), assistant_label="Reviewer") == "Reviewer"


def test_a_streaming_answer_says_it_is_replying() -> None:
    assert "replying" in entry_header(assistant(streaming=True))


def test_a_running_tool_shows_the_call_and_no_duration_yet() -> None:
    header = entry_header(tool(status="running", finished_at=0.0))
    assert header == "● bash(*)"


def test_a_finished_tool_shows_how_long_it_took() -> None:
    header = entry_header(tool(args={"command": "ls"}))
    assert "bash(command: ls)" in header
    assert "Done" not in header, "the outcome is its own expandable row"


@pytest.mark.parametrize(
    ("name", "args", "visible"),
    [
        ("shell", {"command": "git status"}, "Ran git status"),
        ("edit", {"path": "/repo/app.py"}, "Edited /repo/app.py"),
        ("web_search", {"query": "Textual widgets"}, "Searched Textual widgets"),
        ("read", {"path": "/repo/README.md"}, "Read /repo/README.md"),
    ],
)
def test_every_tool_call_says_what_it_will_act_on(
    name: str, args: dict[str, str], visible: str
) -> None:
    assert visible in entry_header(tool(name=name, args=args))


def test_notice_and_error_headers() -> None:
    assert entry_header(NoticeEntry(id="n1", notice_kind="compact", text="t")) == "compact"
    assert entry_header(NoticeEntry(
        id="p1", notice_kind="interaction:permission", text="• edit → allowed"
    )) == "• edit → allowed"
    assert entry_header(NoticeEntry(
        id="q1", notice_kind="interaction:user_input", text="? Which? → answered"
    )) == "? Which? → answered"
    assert entry_header(ErrorEntry(id="e1", message="boom")) == "Runtime error"


def test_an_unknown_entry_is_rejected_loudly() -> None:
    with pytest.raises(TypeError):
        entry_header(object())  # type: ignore[arg-type]


# --- bodies ---------------------------------------------------------------


def test_a_tool_body_shows_arguments_and_result() -> None:
    body = entry_body(tool(args={"command": "ls"}, result="a\nb"))
    assert "args:" in body
    assert 'command: ls' in body
    assert "result: a\nb" in body


def test_a_tool_body_omits_what_is_empty() -> None:
    assert entry_body(tool(args={}, result="")) == ""


def test_a_notice_body_includes_its_detail() -> None:
    entry = NoticeEntry(id="n1", notice_kind="compact", text="compacted", detail="kept the gist")
    assert entry_body(entry) == "compacted\nkept the gist"


def test_classes_describe_the_entry_kind() -> None:
    assert entry_classes(user()) == "entry user"
    assert entry_classes(tool()) == "entry tool"


# --- payload formatting ---------------------------------------------------


def test_a_string_payload_is_shown_verbatim() -> None:
    assert format_payload("line\nline") == "line\nline"


def test_a_structured_payload_is_shown_readably_without_changing_values() -> None:
    rendered = format_payload({"b": 1, "a": [1, 2]})
    assert yaml.safe_load(rendered) == {"b": 1, "a": [1, 2]}
    assert rendered.index("a:") < rendered.index("b:"), "keys are sorted"


def test_structured_tool_payload_preserves_real_and_literal_newlines() -> None:
    payload = {"command": "echo first\necho second", "literal": r"\n\t", "nested": [{"text": "中文\n末行\n"}]}
    rendered = format_payload(payload)
    assert "echo first\n" in rendered
    assert "echo second" in rendered
    assert r"\n\t" in rendered
    assert yaml.safe_load(rendered) == payload


def test_an_empty_payload_renders_as_nothing() -> None:
    assert format_payload(None) == ""


def test_unicode_payloads_are_not_escaped() -> None:
    assert "中文" in format_payload({"note": "中文"})


async def test_terminal_output_preserves_literals_and_removes_embedded_styling() -> None:
    source = "\x1b[31m中文\x1b[0m\r\n[red] `code` " + r"\n" + "\x07"
    assert format_payload(source) == "中文\n[red] `code` " + r"\n\x07"
    async with App().run_test() as pilot:
        body = await prepare_entry_body(user(content=source), pilot.app.screen)
    assert body.plain == "❯ 中文\n  [red] `code` " + r"\n\x07"


# --- markdown heuristic ---------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["# heading", "## heading", "```\ncode\n```", "**bold**", "*italic*", "_italic_", "`code`", "[link](https://example.com)", "- item", "1. item", "| a | b |"],
)
def test_markdown_is_recognised(text: str) -> None:
    assert looks_like_markdown(text)


def test_plain_prose_is_not_treated_as_markdown() -> None:
    assert not looks_like_markdown("just a sentence about things")


async def test_an_assistant_body_is_parsed_only_when_it_has_markup() -> None:
    async with App().run_test() as pilot:
        screen = pilot.app.screen
        assert isinstance(await prepare_entry_body(assistant("## hi"), screen), Markdown)
        assert isinstance(await prepare_entry_body(assistant("plain words"), screen), Text)


def test_markdown_measurement_and_paint_reuse_identical_rich_output(monkeypatch):
    console = Console(width=80, force_terminal=True)
    markup = (
        "## Heading\n\n- **bold** and `code`\n  - *nested*\n\n"
        "> quote with [link](https://example.com)\n\n"
        "```python\nprint('你好')\n```\n\n| A | B |\n|---|---|\n| x | y |"
    )
    cached = _TranscriptMarkdown(markup)
    reference = Markdown(cached.markup, code_theme=cached.code_theme)
    options = console.options.update(width=80, highlight=False)
    painting = options.update(height=12)
    expected = [list(console.render(reference, option)) for option in (options, painting)]
    calls = 0
    render = Markdown.__rich_console__

    def counted(self, console, options):
        nonlocal calls
        calls += 1
        yield from render(self, console, options)

    monkeypatch.setattr(Markdown, "__rich_console__", counted)
    for _ in range(3):
        for option, segments in zip((options, painting), expected):
            assert list(console.render(cached, option)) == segments
    assert calls == 1, "measurement and painting reuse the same styled output"
    resized = options.update(width=40)
    assert list(console.render(cached, resized)) == list(console.render(reference, resized))


def test_markdown_append_reuses_blocks_and_agrees_with_full_render():
    console = Console(width=80, force_terminal=True)
    markup = "## Heading\n\nFirst **paragraph**.\n\n- One\n- Two"
    earlier = _TranscriptMarkdown(markup)
    options = console.options.update_width(60)
    earlier.prepare_lines(console, options)
    for suffix in ("\n- Three\n\n", "```python\nprint('你好')\n```\n\n", "A | B\n---|---\nx | y"):
        markup += suffix
        updated = _TranscriptMarkdown(markup, earlier)
        updated.prepare_lines(console, options, earlier)
        assert updated.parsed[0] is earlier.parsed[0]
        assert updated.lines_at(60)[0] is earlier.lines_at(60)[0]
        reference = Markdown(markup, code_theme=updated.code_theme)
        for width in (32, 60):
            selected = options.update_width(width)
            assert list(console.render(updated, selected)) == list(console.render(reference, selected))
        earlier = updated

    markup += "\n\nSee [details].\n\n[details]: https://example.com"
    updated = _TranscriptMarkdown(markup, earlier)
    assert updated.parsed[0] is not earlier.parsed[0]
    assert list(console.render(updated, options)) == list(console.render(Markdown(markup, code_theme=updated.code_theme), options))


async def test_a_user_body_is_never_parsed_as_markdown() -> None:
    async with App().run_test() as pilot:
        body = await prepare_entry_body(user(content="## not a heading"), pilot.app.screen)
    assert isinstance(body, Text)


# --- an update that cannot be applied must be visible --------------------


async def test_updating_a_widget_that_has_not_composed_reports_failure() -> None:
    """The caller must be able to tell that nothing was written.

    An entry that changes in the same frame it was mounted has no children yet;
    silently succeeding there left a stale "sending…" header on screen forever.
    """
    from XBotv2.tui.impl.view.entries import entry_widget, update_entry_widget

    async with App().run_test() as pilot:
        pending = user(Delivery.PENDING)
        widget = entry_widget(
            pending, body_renderable=await prepare_entry_body(pending, pilot.app.screen),
        )
        assert await update_entry_widget(widget, user(Delivery.ACCEPTED), body_renderable=None) is False


async def test_input_confirmation_refreshes_delivery_marker_without_content_change():
    from XBotv2.tui.impl.view.entries import update_entry_widget

    pending = user(Delivery.PENDING)
    app = EntryHarness(pending)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        widget = app.query_one(EntryWidget)
        body = widget.query_one(".body", Static)
        assert "sending…" in str(body.content)
        accepted = user(Delivery.ACCEPTED)
        assert await update_entry_widget(
            widget, accepted, previous=pending,
            body_renderable=await prepare_entry_body(accepted, app.screen),
        )
        await pilot.pause()
        assert str(body.content) == "❯ hello"


@pytest.mark.parametrize(
    ("entry", "marker"),
    [(user(content="hello"), "❯ hello"), (assistant("answer"), "● answer")],
)
async def test_conversation_entries_use_inline_claude_style_markers(
    entry: UserEntry | AssistantEntry,
    marker: str,
) -> None:
    app = EntryHarness(entry)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        widget = app.query_one(EntryWidget)
        with pytest.raises(NoMatches):
            widget.query_one(".meta", Static)
        block = widget.query_one(".body")
        assert str(block.content).startswith(marker)


# --- what the reader asked to see -----------------------------------------


def test_block_choice_reads_on_off_toggle() -> None:
    assert block_choice("on", current=False) is True
    assert block_choice("OFF", current=True) is False
    assert block_choice("toggle", current=True) is False
    assert block_choice("toggle", current=False) is True
    assert block_choice("", current=True) is False, "no argument means toggle"
    assert block_choice(" on ", current=False) is True


def test_block_choice_refuses_anything_else() -> None:
    assert block_choice("maybe", current=True) is None
    assert block_choice("on off", current=True) is None


# --- long content becomes a clamped block ---------------------------------


class EntryHarness(App[None]):
    """One entry widget, mounted, so its children exist."""

    def __init__(self, entry, **options) -> None:
        super().__init__()
        self._entry = entry
        self._entry_options = options

    async def on_mount(self) -> None:
        await self.mount(entry_widget(
            self._entry, body_renderable=await prepare_entry_body(self._entry, self.screen),
            **self._entry_options,
        ))


async def test_markdown_can_copy_rendered_text_and_cell_aligned_selection() -> None:
    app = EntryHarness(assistant("**中文** and `code`\n\n```python\nprint('ok')\n```"))
    async with app.run_test(size=(40, 20)) as pilot:
        await pilot.pause()
        body = app.query_one(".body", Static)
        selected = body.get_selection(SELECT_ALL)
        assert selected is not None
        assert "中文" in selected[0]
        assert "print('ok')" in selected[0]
        assert "**" not in selected[0]
        # Textual's compositor maps four Chinese terminal cells to two source
        # characters using the display row's selection metadata.
        row = next(i for i, line in enumerate(selected[0].splitlines()) if "中文" in line)
        line = selected[0].splitlines()[row]
        x = len(line[:line.index("中文")])
        assert body.get_selection(Selection(Offset(x, row), Offset(x + 2, row))) == ("中文", "\n")


async def test_first_line_markdown_heading_is_rendered_without_source_markers() -> None:
    app = EntryHarness(assistant("# Heading\n\nParagraph **bold**."))
    async with app.run_test(size=(40, 20)) as pilot:
        await pilot.pause()
        body = app.query_one(".body", Static)
        selected = body.get_selection(SELECT_ALL)
        assert selected is not None
        assert "Heading" in selected[0]
        assert "# Heading" not in selected[0]
        assert "●" in selected[0]


@pytest.mark.parametrize("width", [40, 80])
async def test_tool_multiline_arguments_wrap_and_remain_scrollable(width: int) -> None:
    from XBotv2.tui.impl.view.blocks import BLOCK_MAX_LINES

    command = "echo first\necho 中文\n" + "/long/path/" * 30 + " FINAL"
    app = EntryHarness(tool(args={"command": command}, result={"output": "one\ntwo"}))
    async with app.run_test(size=(width, 24)) as pilot:
        await pilot.pause()
        (call,) = blocks_of(app.query_one(EntryWidget))
        call.toggle()
        await pilot.pause()
        assert "echo first\n" in call.shown_text
        assert "echo 中文" in call.shown_text
        assert call.region.height <= BLOCK_MAX_LINES
        body = call.body_widget
        assert body is not None
        assert body.size.height > len(call.shown_text.splitlines()), "long paths soft-wrap"
        assert body.size.width <= width
        call.scroll_end(animate=False)
        await pilot.pause()
        assert "FINAL" in html.unescape(re.sub("<[^>]+>", "", app.export_screenshot()))
        assert "OUTPUT" in call.shown_text
        assert "one\n" in call.shown_text and "two" in call.shown_text


def blocks_of(entry_widget) -> list:
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    return [child for child in entry_widget.children if isinstance(child, ClampedBlock)]


async def test_edit_disclosure_shows_colored_changes_without_json_escapes() -> None:
    app = EntryHarness(tool(
        name="edit", args={"path": "file.py", "mode": "replace", "old_text": "old()\n", "new_text": "new()\n"},
        result='{"changed":true}',
    ))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        (block,) = blocks_of(app.query_one(EntryWidget))
        block.toggle()
        await pilot.pause()
        assert "file.py" in block.head_text
        assert block.shown_text == "-old()\n+new()"
        assert block.body_widget is not None
        assert {str(span.style) for span in block.body_widget.content.spans} >= {"red", "green"}


@pytest.mark.parametrize("height", [6, 12])
async def test_a_long_tool_result_is_hidden_until_expanded_inside_a_block(height: int) -> None:
    huge = "\n".join(f"output {index}" for index in range(500))
    app = EntryHarness(tool(result=huge), expanded_block_lines=height)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        blocks = blocks_of(app.query_one(EntryWidget))
        (block,) = blocks
        assert block.label.startswith("● bash")
        assert block.collapsible is True
        assert block.region.height == 1 and not block.shown_text
        block.toggle()
        await pilot.pause()
        assert block.region.height == height
        assert "output 499" in block.shown_text


async def test_an_answer_is_never_a_folded_diagnostic_block() -> None:
    """The final response is transcript content, however long it is."""

    long = EntryHarness(
        assistant(content="\n".join(f"para {i}" for i in range(80)))
    )
    async with long.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        entry = long.query_one(EntryWidget)
        assert blocks_of(entry) == []
        assert "para 79" in str(entry.query_one(".body", Static).content)


async def test_reasoning_is_its_own_clamped_block() -> None:

    app = EntryHarness(
        assistant(reasoning="\n".join(f"thought {i}" for i in range(60)))
    )
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        blocks = [b for b in blocks_of(app.query_one(EntryWidget)) if b.label == "Think"]
        assert len(blocks) == 1, "reasoning is its own block, beside the body"
        assert "60 lines" in str(blocks[0].head_widget.content.plain)


async def test_tool_only_assistant_does_not_take_a_blank_row() -> None:
    app = EntryHarness(assistant(content="", reasoning=" \n\n"))
    async with app.run_test(size=(36, 18)):
        entry = app.query_one(EntryWidget)
        assert not entry.display
        assert entry.region.height == 0


async def test_trailing_blank_lines_do_not_extend_a_transcript_reply() -> None:
    raw = "First update\n\nSecond update\n \n\n\n\n\n"
    entry = assistant(content=raw)
    async with EntryHarness(entry).run_test(size=(88, 45)) as pilot:
        body = pilot.app.query_one(".body", Static)
        assert body.region.height == 3
        assert str(body.content).splitlines() == ["● First update", "  ", "  Second update"]
        assert entry.content == raw


async def test_long_thinking_stays_on_one_row_until_opened() -> None:
    app = EntryHarness(assistant(content="", reasoning="\n\n" + "检查结果 " * 80))
    async with app.run_test(size=(36, 18)) as pilot:
        block = app.query_one(".reasoning", ClampedBlock)
        assert block.region.height == 1
        await pilot.click(block.head_widget)
        await pilot.pause()
        assert block.expanded
        assert block.body_widget.region.height > 2
        assert block.shown_text.startswith("检查结果")


async def test_context_injection_is_one_collapsed_row_with_exact_inspectable_content() -> None:
    content = '<system_reminder source="goal">\ncontinue working\n</system_reminder>'
    app = EntryHarness(NoticeEntry(
        id="notice-1", notice_kind="context", text="Context · goal · round",
        detail=content,
    ))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        entry = app.query_one(EntryWidget)
        (block,) = blocks_of(entry)
        assert entry.region.height == 1
        assert "Context · goal · round" in block.head_text
        assert block.shown_text == ""
        block.toggle()
        await pilot.pause()
        assert block.shown_text == content


async def test_plugin_notice_renders_at_80x24(
    tmp_path: Path,
) -> None:
    state = SessionState()
    reduce(state, ClientNotice(source="goal", message="Goal paused · Ship the release"))
    notices = [entry for entry in state.timeline if isinstance(entry, NoticeEntry)]
    [notice] = notices
    assert isinstance(notice, NoticeEntry)
    app = EntryHarness(notice)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        entry = app.query_one(EntryWidget)
        assert entry.region.bottom <= app.screen.region.bottom
        svg = app.export_screenshot(title="Goal status at 80x24")
        (tmp_path / "goal-status-80x24.svg").write_text(svg, encoding="utf-8")
        rendered = html.unescape(re.sub(r"<[^>]+>", "", svg)).replace("\xa0", " ")
        assert "Goal paused · Ship the release" in rendered


async def test_short_reasoning_remains_a_collapsible_think_block() -> None:
    app = EntryHarness(assistant(reasoning="brief thought"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        (block,) = [
            item for item in blocks_of(app.query_one(EntryWidget))
            if item.label == "Think"
        ]
        assert block.collapsible is True
        assert "Think" in block.head_text
        assert "▸ Think" in block.head_text


async def test_short_call_fits_then_folds_on_resize_without_repeating_the_command() -> None:
    command = "echo " + "路径" * 15
    from XBotv2.session.api.records import DisplayBody

    app = EntryHarness(tool(
        name="shell", args={"command": command}, result="ok",
        text_args={"command": DisplayBody(preview=command, length=len(command))},
    ))
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        (block,) = blocks_of(app.query_one(EntryWidget))
        assert not block.collapsible and block.region.height == 1
        assert command in block.head_text and "ok" in block.head_text
        await pilot.resize_terminal(36, 24)
        await pilot.pause()
        assert block.collapsible and "▸" in block.head_text
        assert block.region.height == 1 and not block.shown_text
        block.toggle()
        await pilot.pause()
        assert block.shown_text == command + "\n\nSTDOUT / STDERR\nok"
        assert "echo" not in block.head_text
        block.toggle()
        await pilot.resize_terminal(100, 24)
        await pilot.pause()
        assert not block.collapsible and block.region.height == 1


async def test_an_error_is_never_folded_away() -> None:
    """I4: the reason a turn failed has to be readable, however long it is."""

    message = "\n".join(f"failure line {index}" for index in range(80))
    app = EntryHarness(ErrorEntry(id="e1", message=message))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        entry = app.query_one(EntryWidget)
        assert blocks_of(entry) == []
        from textual.widgets import Static

        assert "failure line 79" in str(entry.query_one(".body", Static).content)


async def test_help_is_never_folded() -> None:
    """Reference output the user explicitly asked for must be readable.

    Everything else may fold; a help listing that says "… 12 more lines" is a
    command that does not work.
    """

    listing = "\n".join(f"/command-{index}  does something" for index in range(15))
    app = EntryHarness(NoticeEntry(id="n1", notice_kind="help", text=listing))
    async with app.run_test(size=(80, 40)) as pilot:
        await pilot.pause()
        entry = app.query_one(EntryWidget)
        assert blocks_of(entry) == []
        from textual.widgets import Static

        assert "command-14" in str(entry.query_one(".body", Static).content)


async def test_archived_edit_with_implicit_mode_renders_a_diff_on_open():
    import json
    from XBotv2.session.api.records import DisplayBody, DisplayBodyPage

    prefix = "unchanged line\n" * 30
    data = json.dumps({"path": "a.py", "old_text": prefix + "old", "new_text": prefix + "new"})
    reads = []

    async def read(identity, field, offset, limit):
        reads.append(field)
        return DisplayBodyPage(content=data, offset=0, total=len(data), next_offset=None)

    ref = DisplayBody(preview=data[:512], length=len(data))
    app = EntryHarness(tool(name="edit", args_ref=ref), body_reader=read)
    async with app.run_test(size=(76, 24)) as pilot:
        await pilot.pause()
        block = app.query_one(ClampedBlock)
        assert reads == []
        await pilot.click(block.head_widget)
        await pilot.pause()
        assert reads == ["args"]
        assert "Changes · a.py" in block.shown_text
        assert "-old\n+new" in block.shown_text
        assert {str(span.style) for span in block.body_widget.content.spans} >= {"red", "green"}


async def test_archived_multiline_result_reads_as_text_after_expanding() -> None:
    import json
    from XBotv2.session.api.records import DisplayBody, DisplayBodyPage
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    raw = json.dumps({"message": "first line\nsecond line"})

    async def read(identity, field, offset, limit):
        assert field == "result"
        return DisplayBodyPage(content=raw, offset=0, total=len(raw), next_offset=None)

    ref = DisplayBody(preview=raw[:12], length=len(raw))
    app = EntryHarness(tool(name="example", result_ref=ref), body_reader=read)
    async with app.run_test(size=(45, 18)) as pilot:
        await pilot.pause()
        block = app.query_one(ClampedBlock)
        await pilot.click(block.head_widget)
        await pilot.pause()
        assert "first line\n  second line" in block.shown_text


@pytest.mark.parametrize("status", ["success", "error"])
async def test_folded_shell_only_previews_failures(status):
    app = EntryHarness(tool(name="shell", args={"command": "make"}, status=status, result="line one\nline two"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        block = app.query_one(ClampedBlock)
        assert block.collapsible
        if status == "success":
            assert block.region.height == 1 and not block.shown_text
        else:
            assert "Error · line one" in block.shown_text
        block.toggle()
        await pilot.pause()
        assert "line one\nline two" in block.shown_text
