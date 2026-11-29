"""Session approval through the registered tool guard and client router."""

import asyncio
from uuid import uuid4

import pytest

from XBotv2.agentloop.api.contracts import AGENT_LOOP, TOOLS
from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.agents.api.contracts import AGENT_RUNTIME
from XBotv2.commands.api.contracts import COMMANDS
from XBotv2.core.api.domain import LengthLimitedStop, ProviderError
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.stream import ModelCompleted, ModelFailed
from XBotv2.core.api.tools import Tool, ToolCall, ToolDenied, ToolFailed, ToolSucceeded
from XBotv2.interactions.api.contracts import CLIENT_EVENTS, InteractionNotPending
from XBotv2.interactions.api.responses import respond
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.permissions.api.models import Allowed
from XBotv2.permissions.api.protocol import PermissionReviewStatus
from XBotv2.session.api.contracts import OpenThread, SESSIONS
from XBotv2.tests.runtime import thread_scope


APPROVE = '{"decision":"approve_once","reason":"Matches the requested operation."}'


async def _execute(scope, tool_name, **args):
    [result] = await scope.require(TOOLS).execute_all([ToolCall(id=uuid4().hex, name=tool_name, args=args)])
    return result.message.outcome


async def _run_turn(scope, text):
    loop = scope.require(AGENT_LOOP)
    await loop.send_message(text, uuid4().hex)
    async with asyncio.timeout(6):
        while loop.busy:
            await asyncio.sleep(0.005)


async def _open(tmp_path, model, *, workspace=None, timeout=2):
    return await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"),
        workspace_root=workspace, session_id="approval", llm_override=model,
        extra_plugins=[{"id": "permissions", "config": {
            "review": {"mode": "auto_review", "timeout_seconds": timeout},
        }}],
    )


def _observe(scope):
    events = []

    def record(wrapper):
        if isinstance(wrapper.event, PermissionReviewStatus):
            events.append(wrapper.event)

    scope.on(RUNTIME_EVENT, record)
    return events


async def test_main_turn_executes_only_the_approved_escalated_call(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    model = MockLLM([
        {"tool_calls": [{"name": "shell", "args": {
            "command": "pwd", "sandbox_permissions": "require_escalated",
            "justification": "Show the current working directory.",
        }}]},
        {"content": APPROVE},
        {"content": "Done."},
    ])
    scope = await _open(tmp_path, model)
    try:
        reviews = _observe(scope)
        await _run_turn(scope, "Run pwd outside the sandbox in this workspace once.")
        assert len(model.request_history) == 3
        assert model.request_history[1].tools == ()
        assert model.request_history[1].selection == model.request_history[0].selection
        assert str(scope.thread_info.workspace_root) in model.request_history[1].messages[1].parts[0].text
        assert [item.status for item in reviews] == ["reviewing", "approved"]
        assert scope.require(CLIENT_EVENTS).pending_interactions() == []
        result = model.request_history[2].messages[-1]
        assert str(scope.thread_info.workspace_root) in str(result)
        assert "Automatic review denied" not in str(result)
    finally:
        await scope.root.close()


async def test_child_uses_main_reviewer_and_spends_only_its_matching_resource(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / ".agents").mkdir(parents=True)
    (workspace / ".agents" / "reader.md").write_text(
        "---\ndescription: Limited reader\nmode: subagent\nplugin_config:\n"
        "  sandbox: {workspace_read: deny}\n---\nRead the requested file.\n",
        encoding="utf-8",
    )
    (workspace / "memo.txt").write_text("allowed once", encoding="utf-8")
    (workspace / "other.txt").write_text("unrelated", encoding="utf-8")
    model = MockLLM([{"content": "Ready."}, {"content": APPROVE}])
    main = await _open(tmp_path, model, workspace=workspace)
    try:
        await _run_turn(main, "Let the reader read memo.txt once.")
        reviews = _observe(main)
        worker = MockLLM()
        child = await main.require(SESSIONS).open_thread(OpenThread(
            "approval", "worker", "main", str(workspace), None, "new", False,
            selected_agent="reader", model_override=worker,
        ))
        assert isinstance(await _execute(child, "read", path="memo.txt"), ToolDenied)
        assert isinstance(await _execute(child, "request_sandbox_access", path="memo.txt",
                                         reason="Read the designated file."), ToolSucceeded)
        assert model.call_count == 2 and worker.call_count == 0
        selection = main.require(AGENT_RUNTIME).current_selection()
        assert model.request_history[-1].selection.route.model == selection.model
        assert [(item.thread_id, item.status) for item in reviews] == [
            ("worker", "reviewing"), ("worker", "approved"),
        ]
        assert isinstance(await _execute(child, "read", path="other.txt"), ToolDenied)
        outcome = await _execute(child, "read", path="memo.txt")
        assert isinstance(outcome, ToolSucceeded), outcome
        assert "allowed once" in str(outcome.output)
        assert isinstance(await _execute(child, "read", path="memo.txt"), ToolDenied)
        outside = tmp_path / "outside.txt"
        blocked = await _execute(child, "request_sandbox_access", path=str(outside), access="readwrite",
                                 reason="Write outside the parent sandbox.")
        assert isinstance(blocked, ToolFailed)
        assert model.call_count == 2
    finally:
        await main.root.close()


async def test_timeout_opens_one_human_pending_and_late_answers_fail(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    model = MockLLM([
        {"tool_calls": [{"name": "shell", "args": {
            "command": "pwd", "sandbox_permissions": "require_escalated", "justification": "Show cwd.",
        }}]},
        {"content": APPROVE, "chunks": [APPROVE], "chunk_delay_ms": 250},
        {"content": "Done."},
    ])
    scope = await _open(tmp_path, model, timeout=0.05)
    try:
        router = scope.require(CLIENT_EVENTS)
        reviews = _observe(scope)
        async with asyncio.TaskGroup() as group:
            group.create_task(_run_turn(scope, "Run pwd outside the sandbox once."))
            async with asyncio.timeout(5):
                while not router.pending_interactions():
                    await asyncio.sleep(0.005)
            [pending] = router.pending_interactions()
            assert pending.review_reason == "Automatic review timed out."
            sessions = scope.require(SESSIONS)
            await respond(sessions, "approval", "main", pending.interaction_id, Allowed())
            with pytest.raises(InteractionNotPending):
                await respond(sessions, "approval", "main", pending.interaction_id, Allowed())
        assert str(scope.thread_info.workspace_root) in str(model.request_history[-1].messages[-1])
        assert [item.status for item in reviews] == ["reviewing", "needs_human"]
        assert "timed out" in reviews[-1].reason
        assert scope.require(CLIENT_EVENTS).pending_interactions() == []
    finally:
        await scope.root.close()


@pytest.mark.parametrize(("failure", "reason"), [
    ("http_error", "Review provider returned HTTP 503."),
    ("output_limit", "The review model reached its output limit before completing a decision."),
])
async def test_failed_review_leaves_one_pending_request_with_a_safe_reason(tmp_path, failure, reason):
    class FailingReview(MockLLM):
        async def _astream_once(self, request):
            if "Review one pending XBot action" in request.messages[0].parts[0].text:
                if failure == "http_error":
                    yield ModelFailed(error=ProviderError(
                        code="http_503", message="Raw upstream diagnostic may contain credentials",
                        retryable=False, category="provider", provider_details={"status_code": 503},
                    ))
                else:
                    response = self.to_response({"content": APPROVE})
                    yield ModelCompleted(response=response.model_copy(update={
                        "stop": LengthLimitedStop(limit_kind="output_tokens"),
                    }))
                return
            async for event in super()._astream_once(request):
                yield event

    scope = await _open(tmp_path, FailingReview([
        {"tool_calls": [{"name": "lookup", "args": {"entry": "report"}}]},
        {"content": "Done."},
    ]))
    try:
        reviews = _observe(scope)
        calls = []

        async def lookup(entry: str) -> str:
            calls.append(entry)
            return entry

        scope.require(TOOLS).register(Tool.from_function(lookup), owner=scope)
        router = scope.require(CLIENT_EVENTS)
        async with asyncio.TaskGroup() as group:
            group.create_task(_run_turn(scope, "Read the public entry report once."))
            async with asyncio.timeout(4):
                while not router.pending_interactions():
                    await asyncio.sleep(0.005)
            [pending] = router.pending_interactions()
            assert pending.review_reason == reason
            assert not calls
            await respond(scope.require(SESSIONS), "approval", "main", pending.interaction_id, Allowed())
        assert calls == ["report"]
        assert [event.status for event in reviews] == ["reviewing", "needs_human"]
        assert reviews[-1].reason == pending.review_reason
    finally:
        await scope.root.close()


async def test_named_permission_uses_current_main_route_or_explicit_judge(tmp_path):
    models = {
        "normal": "Ready.",
        "switched": APPROVE,
        "judge": '{"decision":"deny","reason":"The fixed reviewer refused access to credentials."}',
    }
    main = await thread_scope(
        session_id="approval", paths=RuntimePaths.from_data_dir(tmp_path / "data"),
        extra_plugins=[{"id": "llm", "config": {
            "default_provider": "approval-fixture", "providers": {"approval-fixture": {
                "protocol": "mock", "default_model": "normal", "models": [
                    {"model": name, "max_output_tokens": 256, "mock_responses": [{"content": reply}]}
                    for name, reply in models.items()
                ],
            }},
        }}],
    )
    try:
        await _run_turn(main, "Allow lookup of the public entry report once.")
        reviews = _observe(main)

        async def lookup(name: str) -> str:
            return "Public entry " + name

        tools = main.require(TOOLS)
        tools.register(Tool.from_function(lookup), owner=main)
        command = main.require(COMMANDS).get("permission")
        assert (await command.handler("review auto_review")).status == "ok"
        await main.require(AGENT_RUNTIME).select_provider("approval-fixture", "switched")
        grant = await _execute(main, "request_permission", tool="lookup", params={"name": "report"},
                               reason="Read the public entry.")
        assert isinstance(grant, ToolSucceeded), grant
        assert reviews[-1].status == "approved"
        assert isinstance(await _execute(main, "lookup", name="report"), ToolSucceeded)

        settings = main.settings
        snapshot = settings.plugin_config("permissions")
        await settings.replace_plugin_config("permissions", snapshot.revision, {
            "review": {"mode": "auto_review", "model_route": {"provider": "approval-fixture", "model": "judge"}},
        })
        assert isinstance(await _execute(main, "lookup", name="report"), ToolDenied)
        assert reviews[-1].status == "denied" and "fixed reviewer" in reviews[-1].reason
        assert "switched" == main.require(AGENT_RUNTIME).current_selection().model
    finally:
        await main.root.close()


async def test_cancelling_inflight_review_never_runs_the_tool(tmp_path):
    model = MockLLM([
        {"content": "Ready."},
        {"content": APPROVE, "chunks": [APPROVE], "chunk_delay_ms": 500},
    ])
    scope = await _open(tmp_path, model)
    try:
        await _run_turn(scope, "Read the public entry report.")
        reviews = _observe(scope)
        lookups = []

        async def lookup(entry: str) -> str:
            lookups.append(entry)
            return entry

        scope.require(TOOLS).register(Tool.from_function(lookup), owner=scope)
        call = asyncio.create_task(_execute(scope, "lookup", entry="report"))
        try:
            async with asyncio.timeout(4):
                while not reviews:
                    await asyncio.sleep(0.005)
        finally:
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        assert [item.status for item in reviews] == ["reviewing", "cancelled"]
        assert lookups == []
        assert scope.require(CLIENT_EVENTS).pending_interactions() == []
    finally:
        await scope.root.close()


async def test_child_escape_can_receive_an_exact_human_session_grant(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    main = await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"), session_id="approval",
        llm_override=MockLLM(), extra_plugins=[{"id": "permissions", "config": {"rules": [
            {"tool_pattern": "shell", "decision": "ask"},
        ]}}],
    )
    try:
        args = {"command": "pwd", "sandbox_permissions": "require_escalated", "justification": "Show cwd."}
        worker = MockLLM([{"tool_calls": [{"name": "shell", "args": args}]}, {"content": "Done."}])
        sessions = main.require(SESSIONS)
        child = await sessions.open_thread(OpenThread(
            "approval", "worker", "main", str(main.thread_info.workspace_root), None, "new", False,
            selected_agent="default", model_override=worker,
        ))
        assert main.sandbox.enabled and child.sandbox.enabled
        assert main.permissions.check("shell", args) == child.permissions.check("shell", args) == "ask"
        router = child.require(CLIENT_EVENTS)
        async with asyncio.TaskGroup() as group:
            group.create_task(_run_turn(child, "Show the working directory from the host."))
            async with asyncio.timeout(5):
                while not router.pending_interactions():
                    await asyncio.sleep(0.005)
            [pending] = router.pending_interactions()
            assert pending.approval_kind == "sandbox_escape"
            assert main.require(CLIENT_EVENTS).pending_interactions() == []
            await respond(sessions, "approval", "worker", pending.interaction_id, Allowed(scope="session"))
        workspace = main.thread_info.workspace_root
        assert str(workspace) in str(worker.request_history[-1].messages[-1])
        assert isinstance(await _execute(child, "shell", **args, cwd=str(workspace)), ToolSucceeded)
        (workspace / "different").mkdir()
        assert isinstance(await _execute(child, "shell", **args, cwd="different"), ToolDenied)
        assert isinstance(await _execute(child, "shell", **{**args, "command": "printf changed"}), ToolDenied)
        assert isinstance(await _execute(main, "shell", **args), ToolDenied)

        await sessions.close_thread("approval", "worker")
        child = await sessions.open_thread(OpenThread(
            "approval", "worker", "main", str(workspace), None, "resume", False,
            model_override=MockLLM(),
        ))
        assert isinstance(await _execute(child, "shell", **args), ToolSucceeded)

        command = main.require(COMMANDS).get("permission")
        assert (await command.handler("set shell deny")).status == "ok"
        assert isinstance(await _execute(child, "shell", **args), ToolDenied)
    finally:
        await main.root.close()


async def test_sandbox_off_leaves_tool_rules_in_force(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    scope = await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"), session_id="approval",
        llm_override=MockLLM(), extra_plugins=[{"id": "sandbox", "config": {
            "enabled": False, "network": False, "workspace_read": "deny", "resources": [
                {"path": "$${workspace}/memo.txt", "access": "deny"},
            ],
        }}],
    )
    try:
        (scope.thread_info.workspace_root / "memo.txt").write_text("normal host file", encoding="utf-8")
        assert isinstance(await _execute(scope, "read", path="memo.txt"), ToolSucceeded)
        result = await _execute(scope, "request_sandbox_access", path="memo.txt", reason="Read the file.")
        assert isinstance(result, ToolFailed) and result.error.code == "sandbox_inactive"
        args = {"command": "pwd", "sandbox_permissions": "require_escalated", "justification": "Show cwd."}
        assert isinstance(await _execute(scope, "shell", **args), ToolSucceeded)
        command = scope.require(COMMANDS).get("permission")
        assert (await command.handler("set shell deny")).status == "ok"
        assert isinstance(await _execute(scope, "shell", **args), ToolDenied)
    finally:
        await scope.root.close()
