"""The controller: coalesced rendering, one wiring point, no view-side logic.

The controller is exercised against the shared recording view from ``factories``,
so these tests need no terminal. What they check is the contract the app depends
on: events reach the reducer, rendering is coalesced, and the models the views
receive are built here rather than re-derived by each view.
"""

from __future__ import annotations

import asyncio
import pytest

from XBotv2.agentloop.api.outputs import AssistantReasoningDelta, AssistantTextDelta
from XBotv2.jobs.api.contracts import JobView
from XBotv2.tui.impl.controller import TuiController
from XBotv2.tui.impl.events import ConnectionChanged, LocalNotice
from XBotv2.tui.impl.status import Connection, Status, derive
from XBotv2.tui.impl.transport import TransportConfig
from XBotv2.tui.tests.factories import (
    SESSION,
    THREAD,
    RecordingView,
    ScriptedBackend,
    assistant_record,
    frame,
    frames,
    history_page,
    human_record,
    snapshot,
    stream,
    tool_record,
    thread,
)


class FakeSleep:
    """A sleep worth counting; ``on_tick`` lets a test stop the loop."""

    def __init__(self) -> None:
        self.ticks = 0
        self.on_tick = None

    async def __call__(self, _seconds: float) -> None:
        self.ticks += 1
        if self.on_tick is not None:
            self.on_tick()


class FakeClock:
    """A clock worth asserting on."""

    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def job(job_id: str, state: str = "running") -> JobView:
    return JobView(
        id=job_id,
        kind="subagent",
        label="review",
        state=state,
        elapsed_ms=0,
    )


def controller(
    backend: ScriptedBackend,
    *,
    view: RecordingView | None = None,
    clock: FakeClock | None = None,
    sleep=None,
    **overrides,
) -> tuple[TuiController, RecordingView]:
    view = view or RecordingView()
    fields = {
        "session_id": SESSION,
        "thread_id": THREAD,
        "reconnect_delays": (0.0,),
        "baseline_rebuilds": 0,
        **overrides,
    }
    config = TransportConfig(**fields)
    return TuiController(
        backend,
        view=view,
        config=config,
        clock=clock or FakeClock(),
        sleep=sleep or _no_sleep,
    ), view


async def _no_sleep(_seconds: float) -> None:
    return None


# --- events reach the reducer --------------------------------------------


def test_dispatching_an_event_updates_the_state(backend: ScriptedBackend) -> None:
    control, _view = controller(backend)
    control.dispatch(ConnectionChanged(Connection.CONNECTED))
    assert derive(control.state.facts) is Status.READY


def test_dispatching_does_not_render(backend: ScriptedBackend) -> None:
    """A render per event is how render work used to pile up behind the stream."""
    control, view = controller(backend)
    control.dispatch(ConnectionChanged(Connection.CONNECTED))
    assert view.renders == 0
    assert control.dirty is True


async def test_thinking_activity_requires_running_turn_before_output(
    backend: ScriptedBackend,
) -> None:
    from XBotv2.agentloop.api.outputs import AssistantTextDelta

    control, view = controller(backend)
    control.dispatch(ConnectionChanged(Connection.CONNECTED))
    control.dispatch(human_record("u1", "hello"))
    control.dispatch(_turn(1))
    await control.flush()
    assert view.thinking_activity[-1] is True

    control.dispatch(AssistantTextDelta(text="partial"))
    await control.flush()
    assert view.thinking_activity[-1] is False


async def test_thinking_activity_tracks_active_tool_then_returns_after_result(
    backend: ScriptedBackend,
) -> None:
    from XBotv2.agentloop.api.outputs import (
        StartedToolCall,
        ToolCallsStarted as LoopToolCallsStarted,
    )
    from XBotv2.core.api.tools import ToolCall
    from XBotv2.session.api.records import ToolRecord

    control, view = controller(backend)
    control.dispatch(ConnectionChanged(Connection.CONNECTED))
    control.dispatch(human_record("u1", "hello"))
    control.dispatch(_turn(1))
    await control.flush()
    assert view.thinking_activity[-1] is True

    call = ToolCall(id="c1", name="lookup", args={})
    control.dispatch(LoopToolCallsStarted(calls=(StartedToolCall(call=call, category="execute"),)))
    await control.flush()
    assert view.thinking_activity[-1] is False

    control.dispatch(ToolRecord.model_validate(tool_record("c1", "lookup", "found it")))
    await control.flush()
    assert view.thinking_activity[-1] is True


async def test_open_turn_does_not_redraw_without_new_events(backend: ScriptedBackend) -> None:
    clock = FakeClock()
    sleep = FakeSleep()
    control, view = controller(backend, clock=clock, sleep=sleep)
    control.dispatch(ConnectionChanged(Connection.CONNECTED))
    control.dispatch(_turn(1))
    await control.flush()
    counts = tuple(map(len, (view.transcripts, view.statuses, view.job_lists, view.queues, view.composers)))

    render = asyncio.create_task(control.flush_loop())
    await asyncio.sleep(0)
    control.stop()
    await render
    assert sleep.ticks == 0
    assert view.thinking_activity == [True]
    assert tuple(map(len, (view.transcripts, view.statuses, view.job_lists, view.queues, view.composers))) == counts


async def test_a_burst_of_events_costs_one_render(backend: ScriptedBackend) -> None:
    control, view = controller(backend)
    control.dispatch(ConnectionChanged(Connection.CONNECTED))
    for _ in range(50):
        control.dispatch(_turn(1))
    await control.flush()
    assert view.renders == 1


async def test_flushing_twice_without_changes_renders_once(backend: ScriptedBackend) -> None:
    control, view = controller(backend)
    control.dispatch(ConnectionChanged(Connection.CONNECTED))
    assert await control.flush() is True
    assert await control.flush() is False
    assert view.renders == 1


async def test_every_flush_updates_all_four_views(backend: ScriptedBackend) -> None:
    control, view = controller(backend)
    control.dispatch(ConnectionChanged(Connection.CONNECTED))
    await control.flush()
    assert view.transcripts
    assert view.statuses
    assert view.job_lists
    assert view.composers


# --- connect and run ------------------------------------------------------


async def test_connecting_renders_the_adopted_baseline(backend: ScriptedBackend) -> None:
    control, view = controller(backend)
    await control.connect()
    assert view.renders == 1
    assert control.state.session_id == SESSION


async def test_connecting_reads_the_thread_so_a_running_turn_is_visible(
    backend: ScriptedBackend,
) -> None:
    backend.threads = (thread(turn_status="running"),)
    control, view = controller(backend)
    await control.connect()
    assert derive(control.state.facts) is Status.RUNNING
    assert view.thinking_activity[-1] is True


async def test_idle_watchdog_does_not_issue_periodic_http_reads(
    backend: ScriptedBackend,
) -> None:
    sleep = FakeSleep()
    control, _view = controller(backend, sleep=sleep)
    await control.connect()
    reads_after_connect = len(backend.read_threads)
    sleep.on_tick = lambda: control.stop() if sleep.ticks >= 2 else None

    await control.watch()

    assert len(backend.read_threads) == reads_after_connect


async def test_running_watchdog_keeps_checking_for_a_missing_terminal_frame(
    backend: ScriptedBackend,
) -> None:
    sleep = FakeSleep()
    backend.threads = (thread(turn_status="running"),)
    control, _view = controller(backend, sleep=sleep)
    await control.connect()
    reads_after_connect = len(backend.read_threads)
    sleep.on_tick = lambda: control.stop() if sleep.ticks >= 2 else None

    await control.watch()

    assert len(backend.read_threads) == reads_after_connect + 1


async def test_connecting_hydrates_active_jobs_from_the_public_snapshot(
    backend: ScriptedBackend,
) -> None:
    backend.jobs = (job("subagent-1"),)
    control, view = controller(backend)

    await control.connect()

    assert backend.job_reads == [(SESSION, THREAD)]
    assert list(control.state.jobs) == ["subagent-1"]
    assert control.state.facts.jobs_running == 1
    assert view.job_lists[-1] == backend.jobs


async def test_rebuilding_a_baseline_removes_jobs_finished_while_disconnected(
    backend: ScriptedBackend,
) -> None:
    backend.jobs = (job("background-job"),)
    backend.session = snapshot(event_cursor=7)
    control, view = controller(backend, baseline_rebuilds=1, reconnect_delays=())
    await control.connect()
    assert control.state.facts.jobs_running == 1

    backend.jobs = ()
    backend.session = snapshot(event_cursor=9)
    backend.streams = [stream(frame("turn_started", {"turn": 2}, sequence=9)), stream()]
    await control.run()

    assert backend.streams[1].after == 9
    assert control.state.facts.jobs_running == 0
    assert view.job_lists[-1] == ()


async def test_switching_threads_replaces_instead_of_leaking_previous_jobs(
    backend: ScriptedBackend,
) -> None:
    backend.jobs = (job("parent-job"),)
    backend.threads = (
        thread(),
        thread(
            thread_id="child-1",
            kind="subagent",
            parent_thread_id=THREAD,
            agent="reviewer",
        ),
    )
    control, view = controller(backend)
    await control.connect()
    backend.jobs = ()
    backend.session = snapshot(thread_id="child-1")

    await control.switch_thread("child-1")

    assert backend.job_reads[-1] == (SESSION, "child-1")
    assert control.state.jobs == {}
    assert control.state.facts.jobs_running == 0
    assert view.job_lists[-1] == ()


async def test_a_failed_connect_still_renders_the_failure(backend: ScriptedBackend) -> None:
    backend.open_error = RuntimeError("refused")
    control, view = controller(backend)
    with pytest.raises(RuntimeError):
        await control.connect()
    assert derive(control.state.facts) is Status.DISCONNECTED
    assert _recorded_errors(control), "the failure must be in the transcript"


async def test_running_the_stream_renders_the_result(backend: ScriptedBackend) -> None:
    backend.streams = [
        stream(*frames(
            ("turn_started", {"turn": 1}),
            ("assistant_completed", assistant_record("a1", "hello")),
            (
                "turn_ended",
                {
                    "turn": 1,
                    "outcome": {"kind": "finished", "stop_reason": "completed"},
                },
            ),
        ))
    ]
    control, view = controller(backend, reconnect_delays=())
    await control.connect()
    await control.run()
    from XBotv2.tui.impl.timeline import AssistantEntry

    assert [
        entry.content for entry in control.state.timeline if isinstance(entry, AssistantEntry)
    ] == ["hello"]
    assert view.renders >= 1


# --- models ---------------------------------------------------------------


async def test_the_status_model_reflects_a_running_turn(backend: ScriptedBackend) -> None:
    control, _view = controller(backend)
    await control.connect()
    control.dispatch(_turn(3))
    model = control.status_model()
    assert derive(model.facts) is Status.RUNNING


def test_running_delivery_help_is_not_duplicated_inside_the_composer(backend: ScriptedBackend) -> None:
    control, _view = controller(backend)
    control.dispatch(_turn(1))
    hint = _composer_hint(control.composer_model())
    assert hint == ""


# --- actions delegate -----------------------------------------------------


async def test_submitting_goes_through_the_transport_with_a_client_id(
    backend: ScriptedBackend,
) -> None:
    control, _view = controller(backend)
    await control.connect()
    input_id = await control.submit("hello", delivery="queue")
    assert backend.sent[0]["request_id"] == input_id
    assert backend.sent[0]["delivery"] == "queue"


async def test_submitting_renders_the_optimistic_entry(backend: ScriptedBackend) -> None:
    import asyncio
    entered, release = asyncio.Event(), asyncio.Event()
    async def send(*args, **kwargs):
        entered.set()
        await release.wait()
    backend.send_message = send
    control, view = controller(backend)
    await control.connect()
    before = view.renders
    task = asyncio.create_task(control.submit("hello", delivery="queue"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await control.flush()
        assert view.renders > before
        assert any(getattr(entry, "content", "") == "hello" for entry in control.state.timeline)
        release.set()
        await asyncio.wait_for(task, 5)
        assert not control.state.submission_in_flight
        assert view.pages == ["tail"]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_submitting_while_reading_history_keeps_the_reader_anchor(
    backend: ScriptedBackend,
) -> None:
    view = RecordingView(at_end=False)
    control, view = controller(backend, view=view)
    await control.connect()
    await control.submit("stream off-screen", delivery="steer")
    assert view.pages == []


async def test_interrupting_delegates_and_renders(backend: ScriptedBackend) -> None:
    control, view = controller(backend)
    await control.connect()
    await control.interrupt()
    assert backend.interrupts == 1
    assert view.renders >= 2


async def test_paging_delegates_to_the_view(backend: ScriptedBackend) -> None:
    control, view = controller(backend)
    await control.connect()
    assert await control.page_older() is True
    assert await control.page_newer() is True
    await control.go_to_tail()
    assert view.pages == ["older", "newer", "tail"]


# --- the render loop ------------------------------------------------------


async def test_first_fragments_and_notices_preempt_stream_coalescing(backend: ScriptedBackend) -> None:
    control, view = controller(backend)
    await control.flush()
    render = asyncio.create_task(control.flush_loop(interval=60))
    try:
        control.dispatch(AssistantReasoningDelta(text="First thought"))
        await asyncio.sleep(0)
        assert view.renders == 2

        control.dispatch(AssistantReasoningDelta(text=" and more"))
        await asyncio.sleep(0)
        assert view.renders == 2

        control.dispatch(AssistantTextDelta(text="First answer"))
        await asyncio.sleep(0)
        assert view.renders == 3

        control.dispatch(AssistantTextDelta(text=" and more"))
        await asyncio.sleep(0)
        assert view.renders == 3

        control.dispatch(LocalNotice(notice_kind="runtime", text="Notice"))
        await asyncio.sleep(0)
        assert view.renders == 4
    finally:
        control.stop()
        await render


async def test_continued_text_flushes_without_updating_unrelated_views(backend: ScriptedBackend) -> None:
    painted = asyncio.Event()

    class View(RecordingView):
        async def render_transcript(self, state, *, thinking):
            result = await super().render_transcript(state, thinking=thinking)
            painted.set()
            return result

    control, view = controller(backend, view=View())
    control.dispatch(AssistantTextDelta(text="Start"))
    render = asyncio.create_task(control.flush_loop(interval=0.01))
    try:
        await asyncio.wait_for(painted.wait(), 1)
        painted.clear()
        control.dispatch(AssistantTextDelta(text=" more"))
        control.dispatch(AssistantTextDelta(text=" text"))
        await asyncio.wait_for(painted.wait(), 1)
        assert view.renders == 2
        assert len(view.statuses) == len(view.composers) == len(view.interactions) == 1
        assert control.state.timeline.get(control.state.stream_entry_id).content == "Start more text"
    finally:
        control.stop()
        await render


async def test_the_render_loop_stops_without_rendering_when_nothing_changed(
    backend: ScriptedBackend,
) -> None:
    sleeper = FakeSleep()
    control, view = controller(backend, sleep=sleeper)
    await control.flush()
    render = asyncio.create_task(control.flush_loop(interval=0.05))
    await asyncio.sleep(0)
    control.stop()
    await render
    assert sleeper.ticks == 0
    assert view.renders == 1, "only the explicit flush rendered"


async def test_a_stopped_controller_does_not_render_again(backend: ScriptedBackend) -> None:
    control, view = controller(backend)
    await control.flush()
    control.stop()
    control.dispatch(ConnectionChanged(Connection.DISCONNECTED))
    await control.flush_loop(interval=0.05)
    assert view.renders == 1


# --- helpers --------------------------------------------------------------


def _turn(turn: int):
    from XBotv2.agentloop.api.outputs import LoopTurnStarted

    return LoopTurnStarted(turn=turn)


def _plain(model) -> str:
    from XBotv2.tui.impl.view.status_bar import render_status_line

    return render_status_line(model, width=120).plain


def _composer_hint(model) -> str:
    from XBotv2.tui.impl.view.composer import composer_hint

    return composer_hint(model)


def _recorded_errors(control: TuiController) -> list:
    """Errors the reducer recorded, read from the transcript."""
    from XBotv2.tui.impl.timeline import ErrorEntry

    return [entry for entry in control.state.timeline if isinstance(entry, ErrorEntry)]


# --- attachments ----------------------------------------------------------


def image(data: str = "AAAA") -> object:
    from XBotv2.agentloop.api.models import MediaInput

    return MediaInput(data=data, media_type="image/png")


def test_attaching_an_image_shows_it_in_the_composer(backend: ScriptedBackend) -> None:
    control, _view = controller(backend)
    control.attach(image())
    assert len(control.attachments) == 1
    model = control.composer_model()
    assert model.pending_images == 1
    assert "1 image" in _composer_hint(model)


def test_attachments_can_be_cleared(backend: ScriptedBackend) -> None:
    control, _view = controller(backend)
    control.attach(image())
    control.clear_attachments()
    assert control.attachments == ()
    assert control.composer_model().pending_images == 0


async def test_submitting_sends_the_attachments_and_consumes_them(
    backend: ScriptedBackend,
) -> None:
    control, _view = controller(backend)
    await control.connect()
    control.attach(image("Zm9v"))
    await control.submit("look at this", delivery="queue")
    assert backend.sent[-1]["media"] == [image("Zm9v")], (
        "the image travels with the message, as the repository's own model"
    )
    assert control.attachments == (), "the attachment is consumed by the submission"


async def test_submitting_an_attachment_with_no_text_is_allowed(
    backend: ScriptedBackend,
) -> None:
    control, _view = controller(backend)
    await control.connect()
    control.attach(image())
    await control.submit("", delivery="queue")
    assert backend.sent, "an image-only message is still a message"
    assert backend.sent[-1]["content"] == ""
    assert backend.sent[-1]["media"]


# --- reading a subagent thread -------------------------------------------


async def test_the_composer_is_read_only_on_a_subagent_thread(
    backend: ScriptedBackend,
) -> None:
    control, _view = controller(backend)
    await control.connect()
    assert control.composer_model().read_only is False
    control.dispatch(
        thread(kind="subagent", thread_id="child"),
    )
    assert control.composer_model().read_only is True
    assert "read-only" in _composer_hint(control.composer_model()).lower()


async def test_switching_to_a_child_thread_attaches_to_it(
    backend: ScriptedBackend,
) -> None:
    from XBotv2.tui.tests.factories import snapshot

    control, _view = controller(backend)
    await control.connect()
    backend.session = snapshot(
            thread_id="child",
            history=[human_record("node-1", "sub")],
        )
    backend.threads = (
        thread(),
        thread(thread_id="child", kind="subagent", agent="task"),
    )
    await control.switch_thread("child")
    assert backend.opened[-1]["thread_id"] == "child"
    assert backend.opened[-1]["mode"] == "resume"
    assert control.state.thread_id == "child"
    assert control.composer_model().read_only is True, "the server's kind is the authority"


async def test_switching_back_to_main_reuses_the_server_listing(
    backend: ScriptedBackend,
) -> None:
    from XBotv2.tui.tests.factories import snapshot

    control, _view = controller(backend)
    await control.connect()
    backend.threads = (thread(), thread(thread_id="child", kind="subagent"))
    backend.session = snapshot(thread_id="child")
    await control.switch_thread("child")
    backend.session = snapshot(thread_id=THREAD)
    await control.switch_thread("")
    assert backend.opened[-1]["thread_id"] == THREAD, "no thread means the main one"
    assert control.composer_model().read_only is False


async def test_the_thread_list_comes_from_the_server(backend: ScriptedBackend) -> None:
    backend.threads = (thread(), thread(thread_id="child", kind="subagent"))
    control, _view = controller(backend)
    threads = await control.transport.list_threads()
    assert [item.thread_id for item in threads.threads] == [THREAD, "child"]


# --- the queued-input panel ------------------------------------------------


async def test_the_queue_is_rendered_from_state(backend: ScriptedBackend) -> None:
    from XBotv2.session.api.events import QueueReplacedEvent

    control, view = controller(backend)
    await control.connect()
    control.dispatch(
        QueueReplacedEvent(
                items=[
                    {
                        "message_id": "q1",
                        "content": "after this",
                        "target": "next-turn",
                    }
                ]
            )
    )
    await control.flush()
    assert [item.message_id for item in view.queues[-1]] == ["q1"]


async def test_an_empty_queue_is_rendered_as_empty(backend: ScriptedBackend) -> None:
    control, view = controller(backend)
    await control.connect()
    await control.flush()
    assert view.queues[-1] == ()


# --- the server command catalogue -----------------------------------------


async def test_the_transport_reads_the_command_catalogue(backend: ScriptedBackend) -> None:
    from XBotv2.tui.tests.factories import command

    backend.commands = (command("status"), command("model"))
    control, _view = controller(backend)
    await control.connect()
    assert [item.name for item in await control.transport.list_commands()] == ["status", "model"]


async def test_the_transport_runs_a_server_command(backend: ScriptedBackend) -> None:
    from XBotv2.tui.tests.factories import command, execution

    backend.commands = (command("status"),)
    backend.command_result = execution(message="fine")
    control, _view = controller(backend)
    await control.connect()
    result = await control.transport.run_command("/status")
    assert result.message == "fine"
    assert backend.command_calls[-1]["raw"] == "/status"


# --- older history --------------------------------------------------------


async def test_paging_up_inside_the_window_asks_the_server_for_nothing(backend: ScriptedBackend) -> None:
    control, view = controller(backend)
    await control.connect()
    assert await control.page_older()
    assert backend.page_reads == []


async def test_previous_page_keeps_unpainted_stream_fragments(backend: ScriptedBackend) -> None:
    backend.session = snapshot(history=[human_record("live", "question")], history_cursor="c1")
    backend.pages = [history_page(human_record("prev", "older"))]
    control, _ = controller(backend, view=RecordingView(can_move_older=False))
    await control.connect()
    control.dispatch(AssistantTextDelta(text="one"))
    control.dispatch(AssistantTextDelta(text=" two"))
    assert await control.page_older(retain_limit=100)
    assert control.state.timeline.head_id() == "prev"
    assert control.state.timeline.get(control.state.stream_entry_id).content == "one two"


async def test_history_failure_keeps_view_and_allows_retry(backend: ScriptedBackend) -> None:
    backend.session = snapshot(history=[human_record("u9", "live")], history_cursor="c1")
    backend.page_error = RuntimeError("server is unreachable")
    view = RecordingView(can_move_older=False)
    control, _ = controller(backend, view=view)
    await control.connect()
    assert not await control.page_older()
    assert control._history_state is None
    backend.page_error = None
    backend.pages = [history_page(human_record("u1", "older"))]
    assert await control.page_older()
    assert control._history_state.timeline.ids()[:2] == ("u1", "u9")


async def test_paging_up_at_the_beginning_does_not_request_history(backend: ScriptedBackend) -> None:
    backend.session = snapshot(history=[human_record("u1", "first")])
    view = RecordingView(can_move_older=False)
    control, _ = controller(backend, view=view)
    await control.connect()
    assert not await control.page_older()
    assert backend.page_reads == []


async def test_live_history_is_bounded_without_loading_older_pages(backend: ScriptedBackend) -> None:
    control, _ = controller(backend, history_retention=3)
    for index in range(10):
        control.dispatch(human_record(f"u{index}", "old"))
    await control.flush()
    assert control.state.timeline.ids() == ("u7", "u8", "u9")
    control.dispatch(LocalNotice(notice_kind="test", text="x" * (3 * 1024 * 1024)))
    await control.flush()
    assert len(control.state.timeline.ids()) == 1
    assert next(iter(control.state.timeline)).text == "x" * (3 * 1024 * 1024)


async def test_merged_archive_respects_text_budget_and_retains_boundary(backend: ScriptedBackend, monkeypatch) -> None:
    from XBotv2.tui.impl import controller as controller_module

    monkeypatch.setattr(controller_module, "_HISTORY_TEXT_BUDGET", 4000)
    backend.session = snapshot(history=[human_record("live", "l" * 200)], history_cursor="older")
    backend.pages = [history_page(*(human_record(f"old-{i}", "x" * 200) for i in range(3)))]
    control, _ = controller(backend, view=RecordingView(can_move_older=False))
    await control.connect()
    assert await control.page_older()
    entries = list(control._history_state.timeline)
    assert entries[-1].id == "live"
    assert any(entry.id.startswith("old-") for entry in entries)
    assert sum(controller_module.estimate_text_bytes(vars(entry)) for entry in entries) <= 4000
    assert control._history_state.before_id == entries[0].id


async def test_retention_keeps_in_flight_entries(backend: ScriptedBackend) -> None:
    from XBotv2.agentloop.api.outputs import AssistantTextDelta, StartedToolCall, ToolCallsStarted as LoopToolCallsStarted
    from XBotv2.core.api.tools import ToolCall
    from XBotv2.tui.impl.events import UserInputSubmitted

    control, _ = controller(backend, history_retention=1)
    control.dispatch(human_record("old", "old"))
    control.dispatch(UserInputSubmitted(input_id="pending", content="waiting"))
    control.dispatch(AssistantTextDelta(text="streaming"))
    stream_id = control.state.stream_entry_id
    control.dispatch(LoopToolCallsStarted(calls=(
        StartedToolCall(call=ToolCall(id="tool", name="test", args={}), category="execute"),
    )))
    await control.flush()
    assert set(control.state.timeline.ids()) == {"pending", stream_id, "tool"}


async def test_history_pages_merge_while_live_events_continue(backend: ScriptedBackend) -> None:
    from XBotv2.core.api.history import HistoryPage
    backend.session = snapshot(history=[human_record("u9", "live")], history_cursor="older")
    backend.pages = [
        HistoryPage((human_record("u5", "five"),), "older", "newer"),
        HistoryPage((human_record("u3", "three"),), None, "back"),
        HistoryPage((human_record("u5", "five"),), "older", "newer"),
        HistoryPage((human_record("u8", "eight"),), "older", None),
    ]
    view = RecordingView(can_move_older=False, can_move_newer=False)
    control, _ = controller(backend, view=view, history_retention=2)
    await control.connect()
    assert await control.page_older()
    assert backend.page_reads[-1]["before_id"] == "u9"
    assert control._history_state.timeline.ids() == ("u5", "u9")
    assert await control.page_older()
    assert control._history_state.timeline.ids() == ("u3", "u5", "u9")
    control.dispatch(human_record("u10", "new live"))
    await control.flush()
    assert control._history_state.timeline.ids() == ("u3", "u5", "u9")
    assert control.state.timeline.ids() == ("u9", "u10")
    assert await control.page_newer()
    assert control._history_state is None
    assert control.state.timeline.ids() == ("u9", "u10")

async def test_large_history_page_holds_previews_and_returns_to_live(backend: ScriptedBackend) -> None:
    from XBotv2.core.api.history import HistoryPage
    backend.session = snapshot(history=[human_record("live", "latest")], history_cursor="older")
    large = "x" * (2 * 1024 * 1024)
    backend.pages = [HistoryPage((human_record("old", large), human_record("new", large)), None, None)]
    view = RecordingView(can_move_older=False, can_move_newer=False)
    control, _ = controller(backend, view=view)
    await control.connect()
    assert await control.page_older()
    assert control._history_state.timeline.ids() == ("old", "new", "live")
    for entry_id in ("old", "new"):
        entry = control._history_state.timeline.get(entry_id)
        assert len(entry.content) == 512 and entry.body_ref.length == len(large)
    assert await control.page_newer()
    assert control._history_state is None
    assert control.state.timeline.ids() == ("live",)


@pytest.mark.parametrize("reset", ["session", "live"])
async def test_late_history_page_does_not_reverse_navigation(backend: ScriptedBackend, reset: str) -> None:
    import asyncio
    from XBotv2.core.api.history import HistoryPage

    backend.session = snapshot(history=[human_record("current", "current")], history_cursor="older")
    control, view = controller(backend, view=RecordingView(can_move_older=False))
    await control.connect()
    requested = asyncio.Event()
    release = asyncio.Event()

    async def gated_page(*args, **kwargs):
        requested.set()
        await release.wait()
        return HistoryPage((human_record("old", "stale"),), None)

    backend.list_messages = gated_page
    task = asyncio.create_task(control.page_older())
    try:
        await asyncio.wait_for(requested.wait(), 5)
        if reset == "session":
            control.dispatch(snapshot(session_id="other", history=[human_record("other", "new session")]))
        else:
            await control.go_to_tail()
        release.set()
        assert not await asyncio.wait_for(task, 5)
        assert control._history_state is None
        assert control.state.timeline.ids() == (("other",) if reset == "session" else ("current",))
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
