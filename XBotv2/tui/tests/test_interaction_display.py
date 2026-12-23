import pytest
from textual.app import App, ComposeResult
from textual.widgets import Static

from XBotv2.tui.impl.events import InteractionOpened
from XBotv2.tui.impl.state import reduce
from XBotv2.tui.impl.view.entries import entry_widget
from XBotv2.tui.tests.test_state import (
    interaction_recorded,
    permission_request,
    session,
    user_input_request,
)


@pytest.mark.parametrize("prompt,resolution,expected", [
    (permission_request(), interaction_recorded("r1", decision="allow"), "• bash → allowed"),
    (user_input_request(), interaction_recorded("q1"), "? Which one? → answered"),
])
async def test_only_the_outcome_enters_the_transcript(prompt, resolution, expected):
    state = session(InteractionOpened(prompt))
    assert not list(state.timeline)
    reduce(state, resolution)
    outcome, = state.timeline
    widget = entry_widget(outcome, body_renderable=None)

    class InteractionApp(App):
        def compose(self) -> ComposeResult:
            yield widget

    async with InteractionApp().run_test() as pilot:
        await pilot.pause()
        assert len(widget.query(Static)) == 1
        assert str(widget.query_one(Static).content) == expected
