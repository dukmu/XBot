"""Owner-defined jobs use one explicit lifecycle state machine."""

import asyncio
import sys
from contextlib import aclosing
from dataclasses import dataclass

import pytest

from XBotv2.jobs.api.contracts import JOB_COMPLETED, JOB_UPDATED, JobExecutionError, JobNotFound, JobRegistryClosed
from XBotv2.jobs.impl.registry import JobRegistry
from XBotv2.agentloop.api.contracts import HumanInput, InboxItem, RuntimeInput
from XBotv2.core.api.domain import InboxTarget


async def test_cancel_hook_failure_still_settles_a_queued_job():
    class FailingCancel:
        async def run(self, job):
            pytest.fail("The queued job must not start")

        async def cancel(self, job):
            raise RuntimeError("cancel hook failed")

    registry = JobRegistry()
    job = await registry.create(spec=_Spec(), owner="test")
    registry.start(job.id, FailingCancel())
    with pytest.raises(RuntimeError, match="cancel hook failed"):
        await registry.cancel(job.id)
    waited = await registry.wait([job.id], timeout=0)
    assert [(view.id, view.state) for view in waited.ready] == [(job.id, "cancelled_before_start")]
    assert not waited.pending
    assert not await registry.shutdown()


async def test_recursive_listing_only_visits_the_requested_branch():
    registry = JobRegistry()
    first = await registry.create(spec=_Spec(), owner="test")
    second = await registry.create(spec=_Spec(), owner="test")
    child = await registry.create(spec=_Spec(kind="child"), owner="test", parent_job_id=first.id)
    grandchild = await registry.create(spec=_Spec(), owner="test", parent_job_id=child.id)
    await registry.create(spec=_Spec(), owner="test", parent_job_id=second.id)
    try:
        assert [view.id for view in registry.list(parent_job_id=first.id)] == [child.id]
        filtered = registry.list(parent_job_id=first.id, recursive=True, kind="probe")
        assert [view.id for view in filtered] == [grandchild.id]
    finally:
        await registry.shutdown()


@dataclass(frozen=True)
class _Spec:
    kind: str = "probe"
    label: str = "Probe job"


@dataclass(frozen=True)
class _Result:
    value: str

    def retained_bytes(self):
        return sys.getsizeof(self) + sys.getsizeof("") + 4 * len(self.value)


class _Runner:
    def __init__(self, result=None, error=None):
        self.result = result or _Result("complete")
        self.error = error
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, _job):
        self.started.set()
        await self.release.wait()
        if self.error is not None:
            raise self.error
        return self.result

    async def cancel(self, _job):
        return None


async def test_job_completion_event_survives_an_unavailable_agent_inbox():
    from xcore.api.context import Context

    from XBotv2.agentloop.api.events import RUNTIME_EVENT
    from XBotv2.core.api.errors import OperationError
    from XBotv2.jobs.impl.plugin import JobHandlers

    class UnavailableAgent:
        async def submit_input(self, item, *, wake):
            assert item.input.event == "job/completed" and wake
            raise OperationError("busy", "The inbox is temporarily unavailable.")

    context = Context()
    await context.start()
    registry = JobRegistry()
    jobs = registry.bind("thread", context)
    handlers = JobHandlers(jobs, UnavailableAgent(), context)
    client_events = []
    completed = asyncio.Event()
    context.on(RUNTIME_EVENT, lambda frame: client_events.append(frame.event))
    context.on(JOB_COMPLETED, handlers.publish_completion)
    context.on(JOB_COMPLETED, lambda _view: completed.set())
    try:
        job = await jobs.create(spec=_Spec(), owner="test")
        runner = _Runner()
        jobs.start(job.id, runner)
        runner.release.set()
        await asyncio.wait_for(completed.wait(), timeout=3)
        event, = client_events
        assert event.kind == "job_completed"
        assert event.view.id == job.id and event.view.state == "succeeded"
    finally:
        await registry.shutdown()
        await context.close()


async def test_job_transitions_from_queued_to_running_to_succeeded():
    registry = JobRegistry()
    job = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner(_Result("done"))
    registry.start(job.id, runner)

    await runner.started.wait()
    assert job.status == "running"
    runner.release.set()
    result = await registry.wait([job.id], timeout=1)

    assert result.pending == ()
    assert result.ready[0].state == "succeeded"
    assert result.ready[0].summary is None


@pytest.mark.asyncio
async def test_job_failure_and_cancellation_are_distinct_terminal_states():
    registry = JobRegistry()
    failed = await registry.create(spec=_Spec(), owner="test")
    failure = _Runner(error=ValueError("broken"))
    registry.start(failed.id, failure)
    await failure.started.wait()
    failure.release.set()
    await registry.wait([failed.id], timeout=1)
    assert failed.status == "failed_running"
    assert registry.view(failed).summary == "broken"

    cancelled = await registry.create(spec=_Spec(), owner="test")
    blocked = _Runner()
    registry.start(cancelled.id, blocked)
    await blocked.started.wait()
    outcome = await registry.cancel(cancelled.id)
    assert outcome.cancelled
    assert cancelled.status == "cancelled_running"


@pytest.mark.asyncio
async def test_cancel_before_runner_is_scheduled_completes_each_job_once():
    class _Publisher:
        def __init__(self):
            self.events = []

        async def emit(self, name, view):
            self.events.append((name, view.id, view.state))

    publisher = _Publisher()
    registry = JobRegistry(publisher=publisher)
    first = await registry.create(spec=_Spec(kind="subagent"), owner="test")
    second = await registry.create(spec=_Spec(kind="subagent"), owner="test")
    registry.start(first.id, _Runner())
    registry.start(second.id, _Runner())

    # Do not yield between ``start`` and the first cancellation: this is the
    # shutdown window where the scheduled coroutine has not entered _execute.
    results = [
        await registry.cancel(first.id),
        await registry.cancel(second.id),
    ]
    waited = await registry.wait([first.id, second.id], timeout=0.1)

    assert all(result.cancelled for result in results)
    assert first.status == "cancelled_before_start"
    assert second.status in {"cancelled_before_start", "cancelled_running"}
    assert waited.pending == ()
    assert {view.id for view in waited.ready} == {first.id, second.id}
    for job in (first, second):
        terminal_updates = [
            event for event in publisher.events
            if event == (JOB_UPDATED, job.id, job.status)
        ]
        completions = [
            event for event in publisher.events
            if event == (JOB_COMPLETED, job.id, job.status)
        ]
        assert len(terminal_updates) == 1
        assert len(completions) == 1


@pytest.mark.asyncio
async def test_cancel_does_not_overwrite_result_that_finishes_during_cancel():
    class _FinishesOnCancel(_Runner):
        async def run(self, job):
            try:
                return await super().run(job)
            except asyncio.CancelledError:
                await self.release.wait()
                return self.result

        async def cancel(self, _job):
            self.release.set()
            await asyncio.sleep(0)

    registry = JobRegistry()
    job = await registry.create(spec=_Spec(), owner="test")
    runner = _FinishesOnCancel(_Result("won race"))
    registry.start(job.id, runner)
    await runner.started.wait()

    result = await registry.cancel(job.id)

    assert result.cancelled is False
    assert job.status == "succeeded"
    assert job.result == _Result("won race")


@pytest.mark.asyncio
async def test_kind_limit_serializes_job_execution():
    registry = JobRegistry(limits={"probe": 1})
    first = await registry.create(spec=_Spec(), owner="test")
    second = await registry.create(spec=_Spec(), owner="test")
    first_runner = _Runner()
    second_runner = _Runner()
    registry.start(first.id, first_runner)
    registry.start(second.id, second_runner)

    await first_runner.started.wait()
    await asyncio.sleep(0)
    assert not second_runner.started.is_set()
    first_runner.release.set()
    await second_runner.started.wait()
    second_runner.release.set()
    await registry.wait([first.id, second.id], timeout=1)


@pytest.mark.asyncio
async def test_shutdown_cancels_jobs_and_rejects_new_ones():
    registry = JobRegistry()
    job = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner()
    registry.start(job.id, runner)
    await runner.started.wait()

    stopped = await registry.shutdown()
    assert stopped[0].state == "cancelled_running"
    assert registry.all() == []
    with pytest.raises(JobRegistryClosed):
        await registry.create(spec=_Spec(), owner="test")


@pytest.mark.asyncio
async def test_any_wait_returns_for_already_completed_target():
    registry = JobRegistry()
    first = await registry.create(spec=_Spec(), owner="test")
    second = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner()
    registry.start(first.id, runner)
    runner.release.set()
    await registry.wait([first.id], timeout=1)
    registry.start(second.id, _Runner())
    result = await registry.wait([first.id, second.id], mode="any", timeout=0.1)
    assert [view.id for view in result.ready] == [first.id]
    assert result.pending == (second.id,)
    assert not result.timed_out
    await registry.shutdown()


@pytest.mark.asyncio
async def test_completed_jobs_are_bounded_and_running_wait_keeps_its_result():
    registry = JobRegistry()
    first = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner()
    registry.start(first.id, runner)
    waiter = asyncio.create_task(registry.wait([first.id], timeout=2))
    await asyncio.sleep(0)
    for _ in range(101):
        job = await registry.create(spec=_Spec(), owner="test")
        await registry.cancel(job.id)
    runner.release.set()
    assert (await waiter).ready[0].id == first.id
    assert len(registry.all()) == 100
    with pytest.raises(JobNotFound):
        await registry.wait(["probe_2"], timeout=0)
    await registry.shutdown()


@pytest.mark.asyncio
async def test_wait_observes_unclaimed_steer_but_ignores_own_completion():
    class Inbox:
        def __init__(self):
            self.pending = []
            self.observers = set()

        @property
        def has_steer(self):
            return any(item.target is InboxTarget.STEER for item in self.pending)

        def subscribe(self):
            event = asyncio.Event()
            self.observers.add(event)
            return event

        def unsubscribe(self, event):
            self.observers.remove(event)

        def send(self, item):
            self.pending.append(item)
            for event in self.observers:
                event.set()

    registry = JobRegistry()
    inbox = Inbox()
    job = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner()
    registry.start(job.id, runner)
    inbox.send(InboxItem(target=InboxTarget.NEXT_STEP, input=RuntimeInput(
        source=job.id, event="job/completed", content="done",
    )))
    waiter = asyncio.create_task(registry.wait([job.id], inbox=inbox))
    await asyncio.sleep(0)
    assert not waiter.done()
    inbox.send(InboxItem(target=InboxTarget.STEER, input=HumanInput(content="stop")))
    assert (await waiter).reason == "steered"
    assert not inbox.observers
    await registry.shutdown()


@pytest.mark.asyncio
async def test_cancelling_wait_does_not_cancel_job():
    registry = JobRegistry()
    job = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner()
    registry.start(job.id, runner)
    await runner.started.wait()
    waiter = asyncio.create_task(registry.wait([job.id]))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert job.status == "running"
    runner.release.set()
    assert (await registry.wait([job.id], timeout=1)).reason == "ready"
    await registry.shutdown()


async def test_completed_byte_budget_uses_lru_and_accounts_for_result_sizes():
    registry = JobRegistry(completed_limit=20, completed_bytes=35_000)
    jobs = []
    for size in (1_000, 2_000):
        job = await registry.create(spec=_Spec(), owner="test")
        runner = _Runner(_Result("x" * size))
        registry.start(job.id, runner)
        runner.release.set()
        await registry.wait([job.id], timeout=1)
        jobs.append(job)
    assert registry.get_or_none(jobs[0].id) is jobs[0]

    large = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner(_Result("x" * 6_000))
    registry.start(large.id, runner)
    runner.release.set()
    await registry.wait([large.id], timeout=1)
    assert registry.get_or_none(jobs[0].id) is jobs[0]
    assert registry.get_or_none(jobs[1].id) is None
    assert registry.get_or_none(large.id) is large

    huge = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner(_Result("x" * 20_000))
    registry.start(huge.id, runner)
    runner.release.set()
    result = await registry.wait([huge.id], timeout=1)
    assert result.results == ((huge.id, runner.result),)
    assert registry.get_or_none(huge.id) is None
    await registry.shutdown()
    assert registry.all() == []
    assert registry._completed_size == 0


@pytest.mark.parametrize("limits", [{"completed_limit": 0}, {"completed_bytes": 0}])
async def test_zero_completed_budget_releases_results_after_wait(limits):
    registry = JobRegistry(**limits)
    job = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner(_Result("finished"))
    registry.start(job.id, runner)
    waiter = asyncio.create_task(registry.wait([job.id], timeout=1))
    await asyncio.sleep(0)
    runner.release.set()
    assert (await waiter).results == ((job.id, runner.result),)
    assert registry.get_or_none(job.id) is None
    await registry.shutdown()


async def test_byte_budget_pins_existing_waiters_and_keeps_active_jobs():
    registry = JobRegistry(completed_bytes=3_000)
    first = await registry.create(spec=_Spec(), owner="test")
    second = await registry.create(spec=_Spec(), owner="test")
    large_runner = _Runner(_Result("x" * 10_000))
    pending_runner = _Runner()
    registry.start(first.id, large_runner)
    registry.start(second.id, pending_runner)
    waiter = asyncio.create_task(registry.wait([first.id, second.id], mode="all", timeout=2))
    await asyncio.sleep(0)
    large_runner.release.set()
    await large_runner.started.wait()
    while not first.terminal:
        await asyncio.sleep(0)
    assert registry.get_or_none(first.id) is first
    assert registry.get_or_none(second.id) is second
    pending_runner.release.set()
    result = await waiter
    assert dict(result.results)[first.id] == large_runner.result
    assert registry.get_or_none(first.id) is None
    await registry.shutdown()
    assert registry._completed_size == 0


@pytest.mark.parametrize("large_field", ["owner", "name", "error"])
async def test_large_identity_and_error_are_charged(large_field):
    registry = JobRegistry(completed_bytes=3_000)
    job = await registry.create(
        spec=_Spec(), owner="x" * 10_000 if large_field == "owner" else "test",
        name="x" * 10_000 if large_field == "name" else None,
    )
    runner = _Runner(error=ValueError("x" * 10_000) if large_field == "error" else None)
    registry.start(job.id, runner)
    runner.release.set()
    await registry.wait([job.id], timeout=1)
    assert registry.get_or_none(job.id) is None
    await registry.shutdown()


async def test_result_without_size_contract_fails_and_releases_waiter():
    registry = JobRegistry()
    job = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner(object())
    registry.start(job.id, runner)
    runner.release.set()
    waited = await registry.wait([job.id], timeout=1)
    assert waited.ready[0].state == "failed_running"
    assert "retained_bytes" in job.error.message
    await registry.shutdown()


async def test_process_budget_configuration_and_rejected_thread_override(tmp_path, monkeypatch):
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.llm.impl.mock import MockLLM
    from XBotv2.loader.api.contracts import LoadError
    from XBotv2.runtime import open_runtime
    from XBotv2.session.api.contracts import OpenSession, SESSIONS

    monkeypatch.setenv("MINIMAX_API_TOKEN", "test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    paths.config_dir.mkdir(parents=True)
    (paths.config_dir / "plugins.yaml").write_text(
        "- id: jobs\n  config:\n    completed_limit: 2\n    completed_bytes: 4096\n",
        encoding="utf-8",
    )
    root = await open_runtime(paths=paths)
    sessions = root.require(SESSIONS)
    try:
        def request(sid, configs=None):
            return OpenSession(
                sid, "main", str(tmp_path), "minimax", "new", True,
                model_override=MockLLM(), plugin_configs=configs,
            )

        scope = await sessions.open(request("configured"))
        jobs = scope.require("jobs")
        for _ in range(3):
            job = await jobs.create(spec=_Spec(), owner="test")
            await jobs.cancel(job.id)
        assert len(jobs.all()) == 2
        with pytest.raises(LoadError, match="process-scoped"):
            await sessions.open(request("override", {"jobs": {"completed_limit": 3}}))
    finally:
        await root.close()


async def test_failed_result_estimator_error_still_completes():
    class BadResult:
        def retained_bytes(self):
            raise RuntimeError("cannot measure result")

    registry = JobRegistry()
    job = await registry.create(spec=_Spec(), owner="test")
    runner = _Runner(error=JobExecutionError("failed", result=BadResult()))
    registry.start(job.id, runner)
    runner.release.set()
    waited = await registry.wait([job.id], timeout=1)
    assert waited.ready[0].state == "failed_running"
    assert job.error.message == "cannot measure result"
    assert job.result is None
    await registry.shutdown()


async def test_shell_job_details_survive_runtime_restart(tmp_path):
    from XBotv2.agentloop.api.contracts import TOOLS
    from XBotv2.commands.api.contracts import COMMANDS
    from XBotv2.agentloop.impl.tools import invoke_tool_function
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.jobs.api.contracts import JOBS
    from XBotv2.jobs.impl.shell import start_shell
    from XBotv2.runtime import open_runtime
    from XBotv2.session.api.contracts import SESSIONS, OpenSession

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    root = await open_runtime(paths=paths)
    try:
        scope = await root.require(SESSIONS).open(OpenSession(
            "job-history", "main", str(tmp_path), "mock", "new", True,
            interactive=False,
        ))
        jobs = scope.require(JOBS)
        await start_shell(
            "printf saved-output", default_cwd=str(tmp_path),
            artifacts=scope.artifacts, job_registry=jobs,
        )
        job = jobs.all()[0]
        await jobs.wait([job.id], timeout=5)
        assert job.status == "succeeded"
    finally:
        await root.close()

    reopened = await open_runtime(paths=paths)
    try:
        scope = await reopened.require(SESSIONS).open(OpenSession(
            "job-history", "main", None, None, "resume", True,
            interactive=False,
        ))
        assert not scope.require(JOBS).all()
        jobs_command = scope.require(COMMANDS).get("jobs")
        listing = await jobs_command.handler("history")
        assert f"{job.id}  succeeded" in listing.message
        output = await jobs_command.handler(f"history {job.id} 6")
        assert output.status == "ok"
        assert output.message.endswith("output")
        tool = scope.require(TOOLS).resolve("job")
        saved = await invoke_tool_function(tool, {
            "action": "history", "id": job.id, "cursor": 6,
        })
        assert saved.kind == "succeeded"
        assert saved.output.parts[0].text == output.message
    finally:
        await reopened.close()


async def test_job_completion_wakes_idle_child_once_and_persists_the_notice(tmp_path):
    from XBotv2.agentloop.api.contracts import AGENT_LOOP
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.jobs.api.contracts import JOBS
    from XBotv2.llm.impl.mock import MockLLM
    from XBotv2.runtime import open_runtime
    from XBotv2.session.api.contracts import (
        SESSIONS,
        THREAD_EVENTS,
        OpenSession,
        OpenThread,
        ThreadNotActive,
    )
    from XBotv2.tests.runtime import engine_of

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    root = await open_runtime(paths=paths)
    try:
        sessions = root.require(SESSIONS)
        await sessions.open(OpenSession(
            "idle-child", "main", str(tmp_path), "mock", "new", True, interactive=False,
        ))
        model = MockLLM([{"content": "Ready."}])
        child = await sessions.open_thread(OpenThread(
            session_id="idle-child", thread_id="child", parent_thread_id="main",
            mode="new", workspace_root=None, provider_name="mock", no_plugins=True,
            model_override=model,
        ))
        jobs = child.require(JOBS)
        job = await jobs.create(spec=_Spec(), owner="test")
        runner = _Runner()
        jobs.start(job.id, runner)
        await asyncio.wait_for(runner.started.wait(), timeout=5)
        sessions.idle_timeout = 0.001
        await asyncio.sleep(0.01)
        await sessions._reap_idle()
        assert await sessions.locate("idle-child", "child") is child
        await sessions.locate("idle-child", "main")

        async with asyncio.timeout(5), aclosing(child.require(THREAD_EVENTS).subscribe()) as events:
            runner.release.set()
            await jobs.wait([job.id], timeout=5)
            async for frame in events:
                if frame.event.kind == "turn_ended":
                    break
        assert model.call_count == 1
        await asyncio.sleep(0.01)
        await sessions._reap_idle()
        with pytest.raises(ThreadNotActive):
            await sessions.locate("idle-child", "child")

        reopened = await sessions.open_thread(OpenThread(
            session_id="idle-child", thread_id="child", parent_thread_id="main",
            mode="resume", workspace_root=None, provider_name=None,
            no_plugins=True, model_override=model,
        ))
        loop = reopened.require(AGENT_LOOP)
        assert not loop.pending_input_count
        assert not await loop.resume_pending_inputs()
        notices = [message for message in engine_of(reopened).messages
                   if message.kind == "runtime_notice" and message.event == "job/completed"]
        assert [message.id for message in notices] == [f"job-completed-{job.id}"]
        assert model.call_count == 1
    finally:
        await root.close()
