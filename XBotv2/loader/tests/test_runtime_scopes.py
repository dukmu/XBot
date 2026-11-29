"""Acceptance through the production loader and session lifecycle API."""
import asyncio
import json
import os
import sys
import threading
from pathlib import Path

import pytest
from xcore.api.context import Context
from xcore.api.services import ServiceKey
from XBotv2.runtime import open_runtime
from XBotv2.loader.api.contracts import LoadError, PluginEntry, PluginOverlay, PluginTree
from XBotv2.loader.api.tree import load_process_tree
from XBotv2.config.api.contracts import SETTINGS
from XBotv2.loader.impl.runtime import Loader
from XBotv2.session.api.contracts import OpenSession, OpenThread, SESSIONS, THREAD_EVENTS
from XBotv2.agentloop.api.contracts import TOOLS, AGENT_LOOP
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.tools import Tool, ToolCall
from XBotv2.core.api.errors import OperationError
from XBotv2.llm.api.contracts import MODEL, LLM
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.jobs.api.contracts import JOBS, JobNotFound


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("MINIMAX_API_TOKEN", "test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")


def request(sid, workspace, *, mode="new", plugins=True, configs=None):
    return OpenSession(sid, "main", str(workspace), "minimax", mode, not plugins, model_override=MockLLM(), plugin_configs=configs)


def test_shared_plugin_import_path_lives_until_last_loader_closes(tmp_path):
    name = "xbot_shared_loader_fixture"
    (tmp_path / f"{name}.py").write_text(
        "def mount_thread(ctx, config):\n    pass\n"
        "mount_thread.inject = ()\nmount_thread.provide = ()\n",
        encoding="utf-8"
    )
    first = Loader(plugin_dirs=(tmp_path,))
    second = Loader(plugin_dirs=(tmp_path,))
    try:
        first.close()
        assert second.config_schema(PluginEntry(id=name, name=name)) is None
    finally:
        first.close()
        second.close()
        sys.modules.pop(name, None)
    assert str(tmp_path.resolve()) not in sys.path


async def test_runtime_plugin_overrides_are_shared_by_process_and_thread(tmp_path):
    root = await open_runtime(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"),
        overrides=PluginOverlay.parse([{"id": "jobs", "disabled": True}]),
    )
    try:
        scope = await root.require(SESSIONS).open(request("without-jobs", tmp_path))
        assert scope.get(JOBS, strict=False) is None
        assert scope.require(TOOLS).resolve("start_shell") is None
        entry = scope.require(SETTINGS).load_plugin_tree(tmp_path, "without-jobs").entry("jobs")
        assert entry is not None and entry.disabled
    finally:
        await root.close()


async def test_shared_root_isolation_and_repeated_close(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    root = await open_runtime(paths=paths)
    sessions = root.require(SESSIONS)
    baseline = len(root.registry.handles())
    baseline_tasks = asyncio.all_tasks()
    descriptors = Path("/proc/self/fd")

    def runtime_fds(directory):
        matches = []
        for descriptor in descriptors.iterdir():
            try:
                target = Path(os.readlink(descriptor))
            except FileNotFoundError:
                continue
            if target.is_relative_to(directory):
                matches.append(target)
        return matches

    assert not paths.sessions_dir.exists()
    try:
        for index in range(8):
            a, b = await asyncio.gather(sessions.open(request(f"a{index}", tmp_path, plugins=False)), sessions.open(request(f"b{index}", tmp_path, plugins=False)))
            assert a.root is b.root is root
            assert a is not b
            assert a.require(LLM).provider_config("opencode-go").headers["x-opencode-session"] == f"a{index}"
            assert b.require(LLM).provider_config("opencode-go").headers["x-opencode-session"] == f"b{index}"
            assert a.require(MODEL) is not b.require(MODEL)
            assert a.require(TOOLS) is not b.require(TOOLS)
            assert await sessions.locate(f"a{index}", "main") is a
            subscription = a.require("thread_events").subscribe()
            await sessions.close_session(f"a{index}")
            with pytest.raises(StopAsyncIteration):
                await anext(subscription)
            assert not b.require(AGENT_LOOP).busy
            await sessions.close_session(f"b{index}")
            assert len(root.registry.handles()) == baseline
            await asyncio.sleep(0)
            assert asyncio.all_tasks() == {task for task in baseline_tasks if not task.done()}
            if descriptors.exists():
                assert not runtime_fds(paths.data_dir / "locks")
            assert not list(paths.sessions_dir.glob("*"))
    finally:
        await root.close()
    assert not root.registry.handles()
    if descriptors.exists():
        assert not runtime_fds(paths.data_dir)


async def test_concurrent_open_shields_cancelled_waiter(tmp_path, monkeypatch):
    name = "scope_gate_extension"
    pkg = tmp_path / name / "impl"
    pkg.mkdir(parents=True)
    (pkg / "plugin.py").write_text('''import asyncio
entered = asyncio.Event()
release = asyncio.Event()
async def mount_thread(ctx, config):
    entered.set()
    await release.wait()
mount_thread.inject = ()
mount_thread.provide = ()
''')
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / ".xbot").mkdir()
    (tmp_path / ".xbot/plugins.yaml").write_text(f"- id: gate\n  name: {name}.impl.plugin\n")
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path / "data"))
    sessions = root.require(SESSIONS)
    first = asyncio.create_task(sessions.open(request("shared", tmp_path, plugins=True)))
    try:
        import sys
        while f"{name}.impl.plugin" not in sys.modules:
            await asyncio.sleep(0)
        module = sys.modules[f"{name}.impl.plugin"]
        await asyncio.wait_for(module.entered.wait(), 10)
        second = asyncio.create_task(sessions.open(request("shared", tmp_path, mode="resume")))
        another = tmp_path / "another-workspace"
        another.mkdir()
        wrong = asyncio.create_task(sessions.open(request("shared", another, mode="resume")))
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        module.release.set()
        opened = await asyncio.wait_for(second, 10)
        with pytest.raises(OperationError) as conflict:
            await asyncio.wait_for(wrong, 10)
        assert conflict.value.code == "workspace_conflict"
        assert await sessions.locate("shared", "main") is opened
        assert len(await sessions.scopes("shared")) == 1
    finally:
        await root.close()


async def test_independent_runtime_cannot_share_session_owner(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    first, second = await open_runtime(paths=paths), await open_runtime(paths=paths)
    try:
        await first.require(SESSIONS).open(request("exclusive", tmp_path, plugins=False))
        with pytest.raises(OperationError) as conflict:
            await second.require(SESSIONS).open(request("exclusive", tmp_path, plugins=False))
        assert conflict.value.code == "busy"
        await second.require(SESSIONS).open(request("different", tmp_path, plugins=False))
        await first.require(SESSIONS).close_session("exclusive")
        await second.require(SESSIONS).open(request("exclusive", tmp_path, plugins=False))
    finally:
        await first.close()
        await second.close()


async def test_new_open_rechecks_durable_identity_after_acquiring_ownership(tmp_path, monkeypatch):
    from XBotv2.agentloop.api.state import LOOP_STATE
    from XBotv2.core.api.messages import HumanInputMessage
    from XBotv2.core.api.parts import TextPart
    from XBotv2.session.api.contracts import SessionExists

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    first, second = await open_runtime(paths=paths), await open_runtime(paths=paths)
    first_sessions, second_sessions = first.require(SESSIONS), second.require(SESSIONS)
    entering, release = asyncio.Event(), asyncio.Event()
    acquire = first_sessions._session_owner

    async def wait_to_acquire(*args):
        entering.set()
        await release.wait()
        return await acquire(*args)

    monkeypatch.setattr(first_sessions, "_session_owner", wait_to_acquire)
    create = request("concurrent-create", tmp_path, plugins=False)
    opening = asyncio.create_task(first_sessions.open(create))
    try:
        await asyncio.wait_for(entering.wait(), 5)
        saved = await second_sessions.open(create)
        await saved.require(LOOP_STATE).history.append(
            HumanInputMessage(id="original", parts=(TextPart(text="already created"),))
        )
        await second_sessions.close_session("concurrent-create")
        release.set()
        with pytest.raises(SessionExists):
            await opening
        assert not await first_sessions.scopes("concurrent-create")
        resumed = await first_sessions.open(request("concurrent-create", tmp_path, mode="resume", plugins=False))
        assert resumed.require(LOOP_STATE).history.snapshot()[0].id == "original"
    finally:
        release.set()
        await asyncio.gather(opening, return_exceptions=True)
        await first.close()
        await second.close()


@pytest.mark.parametrize("module_name, facet", [
    ("invalid_thread_facet", "mount_thread = 1"),
    ("failing_thread_facet", '''def mount_thread(ctx, config):
    raise RuntimeError("controlled thread activation failure")
mount_thread.inject = ()
mount_thread.provide = ()
'''),
])
async def test_required_thread_facet_failure_rolls_back_only_new_owner(
    tmp_path, monkeypatch, module_name, facet,
):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    root = await open_runtime(paths=paths)
    baseline = len(root.registry.handles())
    (tmp_path / ".xbot").mkdir()
    (tmp_path / ".xbot/plugins.yaml").write_text("- id: deliberate-failure\n  name: required_thread_failure\n")
    (tmp_path / ".xbot/plugins.yaml").write_text(f"- id: deliberate-failure\n  name: {module_name}\n")
    (tmp_path / f"{module_name}.py").write_text(facet)
    monkeypatch.syspath_prepend(str(tmp_path))
    sentinel = paths.session("existing").root / "accepted-input.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("keep accepted input")
    try:
        sessions = root.require(SESSIONS)
        with pytest.raises(LoadError, match="deliberate-failure"):
            await sessions.open(request("existing", tmp_path))
        assert sentinel.read_text() == "keep accepted input"
        assert len(root.registry.handles()) == baseline
        assert not await sessions.scopes("existing")
        await sessions.open(request("existing", tmp_path, plugins=False))
    finally:
        await root.close()


async def test_resume_failure_releases_the_session_for_another_runtime(tmp_path, monkeypatch):
    from XBotv2.agentloop.api.state import LOOP_STATE
    from XBotv2.agentloop.impl.execution import AgentLoop
    from XBotv2.core.api.messages import HumanInputMessage
    from XBotv2.core.api.parts import TextPart

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    root = await open_runtime(paths=paths)
    sessions = root.require(SESSIONS)
    resume = request("resume-failure", tmp_path, mode="resume", plugins=False)

    async def fail(_loop):
        raise OperationError("busy", "Controlled failure reading the pending inbox.")

    try:
        original = await sessions.open(request("resume-failure", tmp_path, plugins=False))
        await original.require(LOOP_STATE).history.append(
            HumanInputMessage(id="retained", parts=(TextPart(text="retained"),))
        )
        await sessions.close_session("resume-failure")

        with monkeypatch.context() as patch:
            patch.setattr(AgentLoop, "resume_pending_inputs", fail)
            with pytest.raises(OperationError) as error:
                await sessions.open(resume)
            assert error.value.code == "busy"
        assert not await sessions.scopes("resume-failure")

        competitor = await open_runtime(paths=paths)
        try:
            recovered = await competitor.require(SESSIONS).open(resume)
            assert recovered.require(LOOP_STATE).history.snapshot()[0].id == "retained"
        finally:
            await competitor.close()
    finally:
        await root.close()


async def test_optional_import_isolated_and_undeclared_provide_rejected(tmp_path, monkeypatch):
    root = Context()
    await root.start()
    loader = Loader()
    bad = tmp_path / "bad_scope_extension.py"
    bad.write_text('''def mount_thread(ctx, config):
    ctx.set("undeclared", object())
mount_thread.inject = ()
mount_thread.provide = ()
''')
    monkeypatch.syspath_prepend(str(tmp_path))
    tree = PluginTree([PluginEntry("optional", "missing_scope_extension", optional=True), PluginEntry("bad", "bad_scope_extension")])
    scope = loader.scope(root, "bad", kind="thread", tree=tree)
    try:
        with pytest.raises(LoadError, match="undeclared service"):
            await loader.mount(scope, tree, kind="thread")
        assert not root.has("undeclared")
        assert not root.registry.handles()
    finally:
        await root.close()


async def test_close_waits_for_real_tool_worker_and_lock(tmp_path):
    from XBotv2.interactions.api.contracts import CLIENT_EVENTS
    from XBotv2.permissions.api.models import Allowed, PermissionRequest

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    root = await open_runtime(paths=paths)
    competitor = await open_runtime(paths=paths)
    sessions = root.require(SESSIONS)
    provider = MockLLM([
        {"tool_calls": [{"id": "worker-call", "name": "blocking_io"}]},
        {"content": "finished"},
    ])
    scope = await sessions.open(OpenSession(
        "worker", "main", str(tmp_path), "minimax", "new", True,
        model_override=provider,
        plugin_configs={"permissions": {"default_decision": "ask", "rules": []}},
    ))
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    def blocking_io():
        started.set()
        release.wait()
        (tmp_path / "worker-result.txt").write_text("finished")
        finished.set()
        return "finished"
    events = scope.require(THREAD_EVENTS).subscribe()
    scope.require(TOOLS).register(Tool.from_function(blocking_io), owner=scope)
    try:
        await scope.require(AGENT_LOOP).send_message("Run the worker", "worker-input")
        async with asyncio.timeout(5):
            async for frame in events:
                if isinstance(frame.event, PermissionRequest):
                    assert frame.event.subject.tool_call.id == "worker-call"
                    scope.require(CLIENT_EVENTS).resolve(frame.event.interaction_id, Allowed())
                    break
        assert await asyncio.to_thread(started.wait, 10)
        close = asyncio.create_task(sessions.close_session("worker"))
        async with asyncio.timeout(5):
            while scope.is_active:
                await asyncio.sleep(0)
        assert not finished.is_set()
        assert not close.done()
        with pytest.raises(OperationError) as conflict:
            await competitor.require(SESSIONS).open(request("worker", tmp_path, mode="resume", plugins=False))
        assert conflict.value.code == "busy"
        release.set()
        await asyncio.wait_for(close, 10)
        assert finished.is_set()
        assert (tmp_path / "worker-result.txt").read_text() == "finished"
        await competitor.require(SESSIONS).open(request("worker", tmp_path, mode="resume", plugins=False))
    finally:
        await events.aclose()
        release.set()
        await root.close()
        await competitor.close()


async def test_jobs_share_registry_but_cannot_cross_thread_authority(tmp_path):
    from dataclasses import dataclass
    @dataclass
    class Spec:
        kind: str = "acceptance"
        label: str = "job"
    class Runner:
        def __init__(self):
            self.started = asyncio.Event()
            self.stopped = asyncio.Event()
        async def run(self, job):
            self.started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.stopped.set()
        async def cancel(self, job):
            pass
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path / "data"))
    sessions = root.require(SESSIONS)
    try:
        a, b = await asyncio.gather(sessions.open(request("jobs-a", tmp_path, plugins=False)), sessions.open(request("jobs-b", tmp_path, plugins=False)))
        a_jobs, b_jobs = a.require(JOBS), b.require(JOBS)
        first = await a_jobs.create(spec=Spec(), owner="test")
        second = await b_jobs.create(spec=Spec(), owner="test")
        assert first.id != second.id
        ra, rb = Runner(), Runner()
        a_jobs.start(first.id, ra)
        b_jobs.start(second.id, rb)
        await asyncio.wait_for(asyncio.gather(ra.started.wait(), rb.started.wait()), 5)
        assert [view.id for view in a_jobs.views()] == [first.id]
        assert [view.id for view in b_jobs.views()] == [second.id]
        assert a_jobs.get_or_none(second.id) is None
        with pytest.raises(JobNotFound):
            await a_jobs.cancel(second.id)
        await sessions.close_session("jobs-a")
        assert ra.stopped.is_set()
        assert a_jobs.closing
        from XBotv2.jobs.api.contracts import JobRegistryClosed
        with pytest.raises(JobRegistryClosed):
            await a_jobs.create(spec=Spec(), owner="stale")
        reopened = await sessions.open(request("jobs-a", tmp_path, mode="resume", plugins=False))
        fresh_jobs = reopened.require(JOBS)
        fresh = await fresh_jobs.create(spec=Spec(), owner="fresh")
        assert not fresh_jobs.closing
        with pytest.raises(JobRegistryClosed):
            a_jobs.get_or_none(fresh.id)
        with pytest.raises(JobRegistryClosed):
            await a_jobs.cancel(fresh.id)
        assert fresh_jobs.get_or_none(fresh.id) is fresh
        assert not rb.stopped.is_set()
        await root.close()
        assert rb.stopped.is_set()
    finally:
        await root.close()


async def test_workspace_provider_overlays_share_clients_for_identical_routes(tmp_path):
    from XBotv2.llm.api.contracts import LLM
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    first, second = tmp_path / "first", tmp_path / "second"
    for directory, model in [(first, "first-model"), (second, "second-model")]:
        (directory / ".xbot").mkdir(parents=True)
        (directory / ".xbot/plugins.yaml").write_text(f'''- id: llm
  config:
    default_provider: local
    providers:
      local:
        protocol: mock
        default_model: {model}
        models:
          - model: {model}
            max_context_tokens: 8192
            max_output_tokens: 2048
''')
    session_config = paths.session("overlay-session").config_file
    session_config.parent.mkdir(parents=True)
    session_config.write_text("- id: llm\n  config:\n    providers:\n      local:\n        default_model: session-model\n        models:\n          - model: session-model\n            max_context_tokens: 8192\n            max_output_tokens: 2048\n")
    root = await open_runtime(paths=paths)
    created = []
    def build(provider, model):
        created.append(model.model)
        return MockLLM()
    root.require(LLM).unregister("mock")
    root.require(LLM).register("mock", build)
    try:
        sessions = root.require(SESSIONS)
        a, b, twin, selected = await asyncio.gather(*(sessions.open(OpenSession(sid, "main", str(workspace), None, "new", True)) for sid, workspace in [("overlay-a", first), ("overlay-b", second), ("overlay-twin", first), ("overlay-session", first)]))
        assert a.require(LLM).provider_config("opencode-go").headers["x-opencode-session"] == "overlay-a"
        assert twin.require(LLM).provider_config("opencode-go").headers["x-opencode-session"] == "overlay-twin"
        assert a.require(LLM).default_name() == b.require(LLM).default_name() == "local"
        assert a.require(LLM).provider_config("local").default_model == "first-model"
        assert b.require(LLM).provider_config("local").default_model == "second-model"
        assert selected.require(LLM).provider_config("local").default_model == "session-model"
        assert sorted(created) == ["first-model", "second-model", "session-model"]
        provider = a.require(LLM).provider_config("local")
        first_use = a.require(LLM).acquire(provider)
        twin_use = twin.require(LLM).acquire(twin.require(LLM).provider_config("local"))
        try:
            assert sorted(created) == ["first-model", "second-model", "session-model"]
        finally:
            await first_use.close()
            await twin_use.close()
        from XBotv2.agentloop.api.state import LOOP_STATE
        assert a.require(LOOP_STATE).metadata.value.runtime_selection.model.route.model == "first-model"
        assert b.require(LOOP_STATE).metadata.value.runtime_selection.model.route.model == "second-model"
        assert selected.require(LOOP_STATE).metadata.value.runtime_selection.model.route.model == "session-model"
    finally:
        await root.close()


@pytest.mark.parametrize("supports_subagents", [False, True])
async def test_external_impl_plugin_is_discovered_and_mounted_in_its_declared_scopes(
    tmp_path, supports_subagents,
):
    plugins = tmp_path / "extensions"
    module_name = "external_scope_opt_in" if supports_subagents else "external_scope_default"
    implementation = plugins / module_name / "impl"
    implementation.mkdir(parents=True)
    (implementation / "plugin.py").write_text('''def mount_process(ctx, config):
    ctx.set("extension.shared", object())
mount_process.inject = ()
mount_process.provide = ("extension.shared",)

def mount_thread(ctx, config):
    ctx.set("extension.private", (ctx.require("extension.shared"), object()))
mount_thread.inject = ("extension.shared",)
mount_thread.provide = ("extension.private",)
''' + ("mount_thread.supports_subagents = True\n" if supports_subagents else ""))
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path / "data"), plugin_dirs=[plugins])
    try:
        sessions = root.require(SESSIONS)
        a, b = await asyncio.gather(sessions.open(request("external-a", tmp_path)), sessions.open(request("external-b", tmp_path)))
        assert a.require("extension.private")[0] is b.require("extension.private")[0] is root.require("extension.shared")
        assert a.require("extension.private")[1] is not b.require("extension.private")[1]
        assert not root.has("extension.private")
        child = await sessions.open_thread(OpenThread(
            session_id="external-a",
            thread_id="probe",
            parent_thread_id="main",
            workspace_root=str(tmp_path),
            provider_name="minimax",
            mode="new",
            no_plugins=False,
            selected_agent="Explorer",
        ))
        assert child.has("extension.private") == supports_subagents
    finally:
        await root.close()


async def test_installed_plugin_entry_point_activates_only_when_selected(tmp_path, monkeypatch):
    installed = tmp_path / "site-packages"
    metadata = installed / "xbot_installed_probe-1.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Name: xbot-installed-probe\nVersion: 1.0\n", encoding="utf-8")
    (metadata / "entry_points.txt").write_text(
        "[xbot.plugins.v1]\nexample.installed-probe = xbot_installed_probe\n", encoding="utf-8",
    )
    (installed / "xbot_installed_probe.py").write_text("""\
def mount_thread(ctx, config):
    ctx.provide('installed.probe', config['value'])

mount_thread.inject = ()
mount_thread.provide = ('installed.probe',)
""", encoding="utf-8")
    monkeypatch.syspath_prepend(str(installed))
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    paths.config_dir.mkdir(parents=True)
    (paths.config_dir / "plugins.yaml").write_text("""\
plugins:
  - id: installed-probe
    name: pip:example.installed-probe
    config: {value: installed}
  - id: disabled-probe
    name: pip:example.not-installed
    disabled: true
""", encoding="utf-8")

    root = await open_runtime(paths=paths)
    try:
        assert not root.has("installed.probe")
        scope = await root.require(SESSIONS).open(request("installed", tmp_path))
        assert scope.require("installed.probe") == "installed"
    finally:
        await root.close()


async def test_failed_pre_stop_retains_scope_and_lock_until_retry(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    root, competitor = await open_runtime(paths=paths), await open_runtime(paths=paths)
    sessions = root.require(SESSIONS)
    scope = await sessions.open(request("retry-close", tmp_path, plugins=False))
    fail = True
    async def stop():
        if fail:
            raise RuntimeError("controlled drain failure")
    scope.pre_stop(stop)
    try:
        with pytest.raises(ExceptionGroup, match="remain owned"):
            await sessions.close_session("retry-close")
        assert await sessions.locate("retry-close", "main") is scope
        assert not scope.is_active
        with pytest.raises(OperationError, match="closing"):
            await sessions.open(request("retry-close", tmp_path, plugins=False))
        with pytest.raises(OperationError) as conflict:
            await competitor.require(SESSIONS).open(request("retry-close", tmp_path, plugins=False))
        assert conflict.value.code == "busy"
        fail = False
        await sessions.close_session("retry-close")
        reopened = await sessions.open(request("retry-close", tmp_path, plugins=False))
        assert reopened is not scope
    finally:
        fail = False
        await root.close()
        await competitor.close()


async def test_closing_session_drains_leaves_and_retries_owned_ancestors(tmp_path):
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path / "data"))
    sessions = root.require(SESSIONS)
    order = []
    fail = True

    def stop(identity):
        async def drain():
            if identity == "grandchild" and fail:
                raise RuntimeError("controlled leaf failure")
            order.append(identity)
        return drain

    try:
        main = await sessions.open(request("tree", tmp_path, plugins=False))
        main.pre_stop(stop("main"))
        for identity, parent in (("child", "main"), ("grandchild", "child"), ("sibling", "main")):
            child = await sessions.open_thread(OpenThread(
                "tree", identity, parent, None, None, "new", True,
                model_override=MockLLM(),
            ))
            child.pre_stop(stop(identity))
        with pytest.raises(ExceptionGroup, match="remain owned"):
            await sessions.close_session("tree")
        assert order == ["sibling"]
        assert {identity for _, identity in await sessions.active_threads()} == {
            "main", "child", "grandchild",
        }

        fail = False
        await sessions.close_session("tree")
        assert order == ["sibling", "grandchild", "child", "main"]
        assert not await sessions.active_threads()
    finally:
        fail = False
        await root.close()


async def test_close_waits_for_resume_admission_before_draining(tmp_path, monkeypatch):
    from XBotv2.session.api.storage import THREAD_REPOSITORY

    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path / "data"))
    sessions = root.require(SESSIONS)
    entered, release = asyncio.Event(), asyncio.Event()
    try:
        scope = await sessions.open(request("resume-race", tmp_path, plugins=False))
        await scope.require(THREAD_REPOSITORY).ensure()
        await sessions.close_session("resume-race")
        has_thread = sessions._repository.has_thread

        async def pause_lookup(session_id, thread_id):
            entered.set()
            await release.wait()
            return await has_thread(session_id, thread_id)

        monkeypatch.setattr(sessions._repository, "has_thread", pause_lookup)
        opening = asyncio.create_task(sessions.open(request("resume-race", tmp_path, mode="resume", plugins=False)))
        await asyncio.wait_for(entered.wait(), 5)
        closing = asyncio.create_task(sessions.close_session("resume-race"))
        await asyncio.sleep(0)
        release.set()
        async with asyncio.timeout(5):
            await closing
            await asyncio.gather(opening, return_exceptions=True)
        assert not await sessions.scopes("resume-race")
    finally:
        release.set()
        await root.close()


async def test_nested_component_cannot_publish_outside_facet_plan(tmp_path, monkeypatch):
    (tmp_path / "nested_scope_extension.py").write_text('''def child(ctx, config):
    ctx.set("escaped", object())
child.inject = ()
child.provide = ("escaped",)

def mount_thread(ctx, config):
    ctx.plugin(child)
mount_thread.inject = ()
mount_thread.provide = ()
''')
    monkeypatch.syspath_prepend(str(tmp_path))
    root = Context()
    await root.start()
    loader = Loader()
    tree = PluginTree([PluginEntry("nested", "nested_scope_extension")])
    scope = loader.scope(root, "nested", kind="thread", tree=tree)
    try:
        with pytest.raises(LoadError, match="undeclared service"):
            await loader.mount(scope, tree, kind="thread")
        assert not root.has("escaped")
        assert not root.registry.handles()
    finally:
        await root.close()


async def test_reopen_rebinds_current_definition_and_preserves_explicit_provider(tmp_path):
    from XBotv2.agentloop.api.state import LOOP_STATE
    from XBotv2.session.api.contracts import THREAD_EVENTS
    from XBotv2.agents.api.contracts import AGENT_RUNTIME
    definitions = tmp_path / ".agents"
    definitions.mkdir()
    source = definitions / "reviewer.md"
    source.write_text("---\ndescription: Review\nmode: primary\nlimits:\n  max_turns: 2\ntool_policy:\n  enabled: [read]\n---\nFirst definition\n")
    (tmp_path / ".xbot").mkdir()
    (tmp_path / ".xbot/plugins.yaml").write_text("- id: llm\n  config:\n    providers:\n      selected:\n        protocol: mock\n        default_model: explicit-model\n        models:\n          - model: explicit-model\n            max_context_tokens: 8192\n            max_output_tokens: 2048\n")
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path / "data"))
    sessions = root.require(SESSIONS)
    try:
        scope = await sessions.open(OpenSession("definition", "main", str(tmp_path), None, "new", True, selected_agent="reviewer", model_override=MockLLM()))
        events = scope.require(THREAD_EVENTS).subscribe()
        await scope.require(AGENT_LOOP).send_message("hello", "definition-input")
        async with asyncio.timeout(5):
            async for frame in events:
                if frame.event.kind == "turn_ended":
                    break
        await events.aclose()
        await scope.require(AGENT_RUNTIME).select_provider("selected", model="explicit-model")
        await sessions.close_session("definition")
        source.write_text("---\ndescription: Review\nmode: primary\nlimits:\n  max_turns: 3\ntool_policy:\n  enabled: [search]\n---\nSecond definition\n")
        resumed = await sessions.open(OpenSession("definition", "main", str(tmp_path), None, "resume", True, model_override=MockLLM()))
        metadata = resumed.require(LOOP_STATE).metadata.value
        assert metadata.runtime_selection.agent_name == "reviewer"
        assert "Second definition" in metadata.runtime_selection.prompt
        assert "First definition" not in metadata.runtime_selection.prompt
        assert metadata.runtime_selection.limits.max_turns == 3
        assert metadata.runtime_selection.enabled_tools == ("search",)
        assert metadata.runtime_selection.model.route.provider == "selected"
        assert metadata.runtime_selection.model.route.model == "explicit-model"
        assert metadata.provider_override == "selected"
        assert metadata.model_override == "explicit-model"
    finally:
        await root.close()


async def test_disabled_thread_facet_retains_private_service_boundary(tmp_path):
    from XBotv2.commands.api.contracts import COMMANDS
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path / "data"))
    commands = root.require(COMMANDS)
    baseline = commands.all()
    (tmp_path / ".xbot").mkdir()
    (tmp_path / ".xbot/plugins.yaml").write_text("- id: commands\n  disabled: true\n")
    try:
        scope = await root.require(SESSIONS).open(request("disabled-commands", tmp_path, plugins=False))
        assert not scope.has(COMMANDS)
        assert scope.has(AGENT_LOOP)
        assert commands.all() == baseline
    finally:
        await root.close()


async def test_resume_uses_saved_workspace_and_rejects_explicit_conflict(tmp_path):
    from XBotv2.session.api.contracts import THREAD_INFO, THREAD_EVENTS
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace, other = tmp_path / "workspace", tmp_path / "other"
    workspace.mkdir()
    other.mkdir()
    root = await open_runtime(paths=paths)
    sessions = root.require(SESSIONS)
    try:
        scope = await sessions.open(OpenSession("workspace-owner", "main", str(workspace), None, "new", True, model_override=MockLLM([{"content": "saved"}])))
        events = scope.require(THREAD_EVENTS).subscribe()
        await scope.require(AGENT_LOOP).send_message("save input", "workspace-input")
        async with asyncio.timeout(5):
            async for frame in events:
                if frame.event.kind == "turn_ended":
                    break
        await events.aclose()
        await sessions.close_session("workspace-owner")
        before = await sessions.session_summary("workspace-owner")
        with pytest.raises(OperationError) as conflict:
            await sessions.open(OpenSession("workspace-owner", "main", str(other), None, "resume", True))
        assert conflict.value.code == "workspace_conflict"
        assert await sessions.session_summary("workspace-owner") == before
        resumed = await sessions.open(OpenSession("workspace-owner", "main", None, None, "resume", True, model_override=MockLLM()))
        assert resumed.require(THREAD_INFO).workspace_root == workspace
        with pytest.raises(OperationError) as conflict:
            await sessions.open(OpenSession("workspace-owner", "main", str(other), None, "resume", True))
        assert conflict.value.code == "workspace_conflict"
        assert await sessions.locate("workspace-owner", "main") is resumed
    finally:
        await root.close()


async def test_children_with_same_provider_call_id_have_independent_interactions(tmp_path):
    from XBotv2.core.api.stream import ModelCompleted
    from XBotv2.core.api.tools import ToolSucceeded, ToolDenied
    from XBotv2.interactions.api.contracts import (
        CLIENT_EVENTS, INTERACTIONS, InteractionNotPending,
    )
    from XBotv2.interactions.api.models import UserInputRequest, Answered
    from XBotv2.permissions.api.models import PermissionRequest, Allowed, Denied
    from XBotv2.session.api.contracts import THREAD_EVENTS, OpenThread

    class WaitingProvider(MockLLM):
        def __init__(self):
            super().__init__()
            self.started, self.release = asyncio.Event(), asyncio.Event()

        async def _astream_once(self, request):
            self.started.set()
            await self.release.wait()
            yield ModelCompleted(response=self.to_response({"content": "done"}))

    providers = [WaitingProvider(), WaitingProvider()]
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path / "data"))
    sessions = root.require(SESSIONS)
    tasks = []
    streams = []
    try:
        parent = await sessions.open(request("interactions", tmp_path, plugins=False))
        names = ("first", "second")
        children = await asyncio.gather(*(
            sessions.open_thread(OpenThread(
                "interactions", name, "main", None, None, "new", True, model_override=provider,
            ))
            for name, provider in zip(names, providers, strict=True)
        ))

        async def child_tool(value: str):
            return value

        parent.require(TOOLS).register(Tool.from_function(child_tool), owner=parent)
        for child, name in zip(children, names, strict=True):
            child.require(TOOLS).register(Tool.from_function(child_tool), owner=child)
            streams.append(child.require(THREAD_EVENTS).subscribe())
            await child.require(AGENT_LOOP).send_message("open an interactive turn", f"{name}-input")
        await asyncio.wait_for(asyncio.gather(*(provider.started.wait() for provider in providers)), 5)

        for child, value in zip(children, names, strict=True):
            tasks.append(asyncio.create_task(child.require(TOOLS).execute_all([ToolCall(id="same-provider-call", name="child_tool", args={"value": value})])))
            tasks.append(asyncio.create_task(child.require(INTERACTIONS).request_user_input(value, tool_call_id="same-provider-call")))
        request_ids = set()
        for index, (child, name, events) in enumerate(zip(children, names, streams, strict=True)):
            pending = {}
            async with asyncio.timeout(5):
                async for frame in events:
                    if isinstance(frame.event, (PermissionRequest, UserInputRequest)):
                        pending[type(frame.event)] = frame.event
                    if len(pending) == 2:
                        break
            for event in pending.values():
                request_ids.add(event.interaction_id)
                if isinstance(event, PermissionRequest):
                    assert event.subject.tool_call.id == "same-provider-call"
                    assert event.subject.tool_call.args["value"] == name
                    resolution = Allowed() if name == "first" else Denied(reason="second child denied")
                else:
                    assert event.tool_call_id == "same-provider-call"
                    resolution = Answered(answer=event.question + " answer")
                for unrelated in (parent, children[1 - index]):
                    with pytest.raises(InteractionNotPending):
                        unrelated.require(CLIENT_EVENTS).resolve(event.interaction_id, resolution)
                if isinstance(event, PermissionRequest):
                    import httpx
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=root.require("server")),
                        base_url="http://test",
                    ) as client:
                        snapshot = await client.get("/sessions/interactions/interactions/pending")
                    assert snapshot.status_code == 200
                    assert any(
                        item["thread_id"] == name and item["request"]["interaction_id"] == event.interaction_id
                        for item in snapshot.json()["items"]
                    )
                    assert not parent.require(CLIENT_EVENTS).pending_interactions()
                child.require(CLIENT_EVENTS).resolve(event.interaction_id, resolution)
        assert len(request_ids) == 4
        results = await asyncio.wait_for(asyncio.gather(*tasks), 5)
        assert isinstance(results[0][0].message.outcome, ToolSucceeded)
        assert results[1] == Answered(answer="first answer")
        assert isinstance(results[2][0].message.outcome, ToolDenied)
        assert results[3] == Answered(answer="second answer")
    finally:
        for stream in streams:
            await stream.aclose()
        for provider in providers:
            provider.release.set()
        await root.close()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_close_cancels_and_awaits_initializing_session_owner(tmp_path, monkeypatch):
    import importlib
    plugins = tmp_path / "extensions"
    implementation = plugins / "session_owner_gate" / "impl"
    implementation.mkdir(parents=True)
    (implementation / "plugin.py").write_text('''import asyncio
entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
async def mount_session(ctx, config):
    entered.set()
    try:
        await release.wait()
    finally:
        finished.set()
mount_session.inject = ()
mount_session.provide = ()
''')
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    root = await open_runtime(paths=paths, plugin_dirs=[plugins])
    competitor = await open_runtime(paths=paths)
    sessions = root.require(SESSIONS)
    baseline = len(root.registry.handles())
    module = importlib.import_module("session_owner_gate.impl.plugin")
    opening = asyncio.create_task(sessions.open(request("initializing", tmp_path)))
    try:
        await asyncio.wait_for(module.entered.wait(), 5)
        with pytest.raises(OperationError) as conflict:
            await competitor.require(SESSIONS).open(request("initializing", tmp_path, plugins=False))
        assert conflict.value.code == "busy"
        await asyncio.wait_for(sessions.close_session("initializing"), 5)
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert module.finished.is_set()
        module.release.set()
        await asyncio.sleep(0)
        assert not await sessions.scopes("initializing")
        assert len(root.registry.handles()) == baseline
        assert not [task for task in asyncio.all_tasks() if task.get_name() == "open-session:initializing"]
        await competitor.require(SESSIONS).open(request("initializing", tmp_path, plugins=False))
    finally:
        module.release.set()
        await root.close()
        await competitor.close()
        await asyncio.gather(opening, return_exceptions=True)


@pytest.mark.parametrize("optional", [False, True])
async def test_ready_failure_is_attributed_and_optional_owner_isolated(tmp_path, monkeypatch, optional):
    module = tmp_path / "ready_failing_extension.py"
    module.write_text('''def mount_thread(ctx, config):
    ctx.set("ready.partial", "must roll back")
    def fail():
        raise ValueError("ready failed")
    ctx.on("ready", fail)
mount_thread.inject = ()
mount_thread.provide = ("ready.partial",)
''')
    monkeypatch.syspath_prepend(str(tmp_path))
    root = Context()
    await root.start()
    loader = Loader()
    tree = PluginTree([PluginEntry("broken", "ready_failing_extension", optional=optional)])
    scope = loader.scope(root, "ready", kind="thread", tree=tree)
    try:
        if optional:
            await loader.mount(scope, tree, kind="thread")
            assert scope.is_active
        else:
            with pytest.raises(LoadError, match="ready failed"):
                await loader.mount(scope, tree, kind="thread")
        assert not scope.has("ready.partial")
        assert len(root.registry.handles()) == (1 if optional else 0)
    finally:
        await root.close()


async def test_optional_initialization_failure_allows_later_owner_and_final_tool_projection(tmp_path):
    plugins = tmp_path / "extensions"
    for name, body in [
        ("a_failed_init", '''def broken_tool(): return "broken"
def mount_thread(ctx, config):
    ctx.set("ready.partial", object())
    def initialize(event):
        ctx.require(TOOLS).register(Tool.from_function(broken_tool), owner=ctx)
        raise ValueError("optional initialization failed")
    ctx.on(THREAD_INITIALIZED, initialize)
mount_thread.inject = (TOOLS,)
mount_thread.provide = ("ready.partial",)
'''),
        ("z_later_init", '''def later_tool(): return "ready"
def mount_thread(ctx, config):
    def initialize(event):
        ctx.require(TOOLS).register(Tool.from_function(later_tool), owner=ctx)
        ctx.set("ready.later", True)
    ctx.on(THREAD_INITIALIZED, initialize)
mount_thread.inject = (TOOLS,)
mount_thread.provide = ("ready.later",)
''')]:
        implementation = plugins / name / "impl"
        implementation.mkdir(parents=True)
        (implementation / "plugin.py").write_text('''from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.agentloop.api.events import THREAD_INITIALIZED
from XBotv2.core.api.tools import Tool
''' + body)
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path / "data"), plugin_dirs=[plugins])
    try:
        scope = await root.require(SESSIONS).open(request("ready-initialization", tmp_path))
        from XBotv2.agentloop.api.state import LOOP_STATE
        assert scope.require("ready.later") is True
        assert not scope.has("ready.partial")
        assert scope.require(TOOLS).resolve("broken_tool") is None
        assert scope.require(TOOLS).resolve("later_tool") is not None
        selected = scope.require(LOOP_STATE).metadata.value.runtime_selection.enabled_tools
        assert "later_tool" in selected
        assert "broken_tool" not in selected
    finally:
        await root.close()


def test_process_profile_uses_final_overrides(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path)
    override = PluginOverlay.parse([{"id": "permissions", "profiles": ["client"]}])
    for profile in ("agent", "server", "acp"):
        assert load_process_tree(paths=paths, profile=profile).entry("permissions")
        assert load_process_tree(paths=paths, profile=profile, overrides=override).entry("permissions") is None
    assert load_process_tree(paths=paths, profile="client").entry("permissions") is None
    assert load_process_tree(paths=paths, profile="client", overrides=override).entry("permissions")
