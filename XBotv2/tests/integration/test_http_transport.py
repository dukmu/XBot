"""End-to-end integration tests for the HTTP/SSE transport.

These tests build a FastAPI app with a ``MockLLM`` injected, then drive
it via ``httpx.AsyncClient`` + ``ASGITransport`` (no real socket).
The tests cover:

- /health round-trip
- /hello + /sessions handshake
- shared GET /events stream with a real engine
- live permission_request round-trip via the interaction endpoints
- Chinese payload byte-level preservation through HTTP
- ESC interrupt: POST /sessions/{sid}/interrupt mid-turn yields
  ``turn_cancelled`` on the SSE stream (v1.2)

See ``XBotv2/docs/http-api.md`` and the bundled
``xbot-plugin-development`` skill for the current transport and client
contract.
"""

from __future__ import annotations

import asyncio
import json
import re
import xml.etree.ElementTree as ET
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Literal
import httpx
import pytest
import pytest_asyncio
import XBotv2.client as client_module
import yaml
from openai.types.chat import ChatCompletionChunk
from pydantic import BaseModel, ValidationError
from XBotv2.jobs.api.contracts import Running
from XBotv2.jobs.api.protocol import JobCompletedEvent
from XBotv2.config.api.events import PLUGIN_CONFIG_CHANGED
from XBotv2.config.api.protocol import OVERLAY_RESOURCE
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.errors import OperationError
from XBotv2.loader.api.contracts import PluginOverlay
from XBotv2.agentloop.api.contracts import AGENT_LOOP, TOOLS, INBOX, AllTools, InboxItem, RuntimeInput
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.session.api.contracts import THREAD_INFO, THREAD_EVENTS
from XBotv2.interactions.api.contracts import CLIENT_EVENTS
from xcore.api.context import Context
from XBotv2.llm.api.contracts import LLM
from XBotv2.usage.api.service import USAGE
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.session.api.storage import THREAD_REPOSITORY
from XBotv2.core.api.artifacts import ArtifactKind
from XBotv2.permissions.api.models import PERMISSIONS
from XBotv2.sandbox.api.models import SANDBOX
from XBotv2.permissions.api.paths import PATH_PERMISSIONS
from XBotv2.commands.api.contracts import COMMANDS
from XBotv2.core.api.tools import (
    Tool,
    ToolCall,
    ToolCancelled,
    ToolDenied,
    ToolFailed,
    ToolSucceeded,
)
from XBotv2.client import XBotClient, XBotClientError
from XBotv2.jobs.impl.shell import ShellJobResult, ShellJobSpec, ShellRunner, start_shell
from httpx import ASGITransport
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.llm.impl.openai import OpenAICompatibleProvider
from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.agentloop.api.events import RuntimeEvent
from XBotv2.runtime import open_runtime
from XBotv2.protocol.api.version import PROTOCOL_VERSION
from XBotv2.session.api.contracts import OpenSession, OpenThread
from XBotv2.agentloop.api.models import SendMessage
from XBotv2.session.api.contracts import SessionEvent, SessionResourceChanged
from XBotv2.agentloop.api.outputs import (
    AssistantCompleted,
    LoopError,
    LoopTurnEnded,
    LoopTurnStarted,
)
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import ProviderUser
from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.domain import InboxTarget, TokenCounters, TurnScope, UsageSnapshot
from XBotv2.session.api.events import (
    InputAcceptedEvent,
    InputClaimedEvent,
    InputConsumedEvent,
    MessagePublishedEvent,
    QueueReplacedEvent,
)
from XBotv2.session.api.records import AssistantRecord, HumanInputRecord, ToolRecord
from XBotv2.session.api.records import project_message
from XBotv2.core.api.messages import AssistantMessage, HumanInputMessage, RuntimeNoticeMessage
from XBotv2.permissions.api.models import PermissionPolicy, PermissionRule
from XBotv2.interactions.api.models import ClientNotice
from XBotv2.usage.api.events import UsageUpdated


SSE_DATA_RE = re.compile(r"^data: ?(.*)$", re.MULTILINE)


async def _drain_stream(stream):
    return [event async for event in stream]


def _ends_turn(event: SessionEvent) -> bool:
    return isinstance(event, LoopTurnEnded) or (
        isinstance(event, LoopError) and event.code == "turn_failed"
    )


async def _submit_turn(
    client: httpx.AsyncClient,
    app,
    session_id: str,
    thread_id: str,
    payload: dict[str, Any],
) -> list[SessionEvent]:
    """Submit one message and wait for its turn to terminate.

    The message endpoints only acknowledge the command; every frame arrives on
    the shared session event stream, so the subscription opens before the POST.
    """
    runtime = await app.state.manager.locate(session_id, thread_id)
    events = runtime.require(THREAD_EVENTS).subscribe()
    collected: list[SessionEvent] = []
    try:
        response = await client.post(
            f"/sessions/{session_id}/threads/{thread_id}/messages",
            json=payload,
        )
        assert response.status_code == 202, response.text
        async with asyncio.timeout(10):
            async for frame in events:
                collected.append(frame.event)
                if _ends_turn(frame.event):
                    assert not runtime.require(AGENT_LOOP).busy
                    break
    finally:
        await events.aclose()
    return collected


async def _await_turn_end(events, *, timeout: float = 5.0) -> None:
    """Consume the shared stream until one turn reaches a terminal frame."""
    async with asyncio.timeout(timeout):
        async for frame in events:
            if _ends_turn(frame.event):
                return


def _runtime_command(runtime, content: str, request_id: str, *, delivery="steer"):
    """Issue a runtime command while consuming the central event stream."""
    async def stream():
        events = runtime.require(THREAD_EVENTS).subscribe()
        try:
            await runtime.require(AGENT_LOOP).send_message(
                content, request_id, delivery=delivery,
            )
            async for frame in events:
                yield frame.event
                if _ends_turn(frame.event):
                    break
        finally:
            await events.aclose()
    return stream()


async def _wait_for_pending_input_count(
    runtime,
    expected: int,
    timeout: float = 1.0,
) -> None:
    async with asyncio.timeout(timeout):
        while runtime.require(AGENT_LOOP).pending_input_count != expected:
            await asyncio.sleep(0)


async def _collect_turn(runtime, content: str, request_id: str, *, delivery="steer"):
    """Submit a runtime command and collect its central event frames."""
    events = runtime.require(THREAD_EVENTS).subscribe()
    await runtime.require(AGENT_LOOP).send_message(content, request_id, delivery=delivery)
    collected = []
    async for frame in events:
        collected.append(frame.event)
        if _ends_turn(frame.event):
            break
    await events.aclose()
    return collected


async def _collect_sdk_turn(stream):
    events = []
    async for event in stream:
        events.append(event)
        if _ends_turn(event):
            break
    return events


async def _wait_for_sdk_messages(sdk, session_id: str, thread_id: str, count: int):
    async with asyncio.timeout(3):
        while True:
            page = await sdk.list_messages(session_id, thread_id)
            if len(page.items) >= count:
                return page
            await asyncio.sleep(0)


async def _start_background_shell(application: Any, command: str) -> str:
    spec = ShellJobSpec(
        command=command,
        cwd=None,
        escalated=False,
        label=command,
    )
    job = await application.jobs.create(spec=spec, owner="integration-test")
    application.jobs.start(
        job.id,
        ShellRunner(spec, artifacts=application.artifacts),
    )
    return job.id










@pytest.mark.asyncio
async def test_message_cursor_rejects_invalid_positions(
    client: httpx.AsyncClient,
) -> None:
    await client.post(
        "/sessions", json={"session_id": "bad-cursor", "thread_id": "main"}
    )
    response = await client.get(
        "/sessions/bad-cursor/threads/main/messages",
        params={"limit": 10, "cursor": "not-a-cursor"},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_cursor"


@pytest.mark.asyncio
async def test_plugin_overlay_api_preserves_raw_content_and_rejects_invalid_writes(http_app) -> None:
    async with XBotClient("http://test", transport=ASGITransport(app=http_app)) as sdk:
        await sdk.open_session(session_id="overlay-document", thread_id="main")
        original = await sdk.get_configuration("overlay-document", "main", OVERLAY_RESOURCE, scope="workspace")
        raw = "# Local text\r\nplugins:\r\n  - id: sandbox\r\n    config: {network: false}\r\n"
        saved = await sdk.save_configuration("overlay-document", "main", original.model_copy(update={"content": raw}))
        assert saved.content == raw
        with pytest.raises(XBotClientError) as conflict:
            await sdk.save_configuration("overlay-document", "main", original.model_copy(update={"content": raw}))
        assert conflict.value.status_code == 409
        with pytest.raises(XBotClientError):
            await sdk.save_configuration("overlay-document", "main", saved.model_copy(update={"content": "plugins: wrong"}))
        assert (await sdk.get_configuration("overlay-document", "main", OVERLAY_RESOURCE, scope="workspace")).content == raw


@pytest.mark.asyncio
async def test_agent_document_api_saves_validates_and_refreshes_catalog(http_app) -> None:
    async with XBotClient("http://test", transport=ASGITransport(app=http_app)) as sdk:
        await sdk.open_session(session_id="agent-document", thread_id="main")
        catalog = await sdk.list_agents("agent-document", "main")
        name = catalog.active
        resource_id = f"agent:{name}"
        document = await sdk.get_configuration("agent-document", "main", resource_id, scope="workspace")
        assert isinstance(document.content, str)
        _, frontmatter, _ = document.content.split("---", 2)
        metadata = yaml.safe_load(frontmatter)
        metadata["description"] = "Edited Agent definition"
        source = f"---\n{yaml.safe_dump(metadata, sort_keys=False)}---\nUpdated prompt.\n"
        changed = document.model_copy(update={"content": source})
        saved = await sdk.save_configuration("agent-document", "main", changed)
        assert saved.content == source
        updated_catalog = await sdk.list_agents("agent-document", "main")
        assert next(agent for agent in updated_catalog.agents if agent.name == name).description == "Edited Agent definition"
        with pytest.raises(XBotClientError) as conflict:
            await sdk.save_configuration("agent-document", "main", changed)
        assert conflict.value.status_code == 409
        invalid = saved.model_copy(update={"content": "---\nmode: invalid\n---\nBad prompt.\n"})
        with pytest.raises(XBotClientError):
            await sdk.save_configuration("agent-document", "main", invalid)
        assert await sdk.get_configuration("agent-document", "main", resource_id, scope="workspace") == saved



@pytest.mark.asyncio
async def test_session_permission_and_sandbox_settings_are_owned_and_apply_on_resume(http_app) -> None:
    from XBotv2.config.api.contracts import PatchPluginConfig

    session_id = "separate-plugin-settings"
    async with XBotClient("http://test", transport=ASGITransport(app=http_app)) as sdk:
        await sdk.open_session(session_id=session_id, thread_id="main")
        original = await sdk.list_plugin_config(session_id, "main", scope="session")
        permissions = {"default_decision": "deny", "rules": [], "paths": {"external_read": "deny"}}
        saved_permissions = await sdk.update_plugin_config(
            session_id,
            "main",
            "permissions",
            PatchPluginConfig(scope="session", revision=original.revision, config=permissions),
        )
        sandbox = {"enabled": True, "network": False}
        saved = await sdk.update_plugin_config(
            session_id,
            "main",
            "sandbox",
            PatchPluginConfig(scope="session", revision=saved_permissions.revision, config=sandbox),
        )
        entries = {plugin.plugin_id: plugin.scope_config for plugin in saved.plugins}
        assert entries["permissions"] == permissions
        assert entries["sandbox"] == sandbox

        active = await http_app.state.manager.locate(session_id, "main")
        paths = active.require(PATH_PERMISSIONS)
        assert paths.config.external_read == "deny"
        command = active.require(COMMANDS).get("permission")
        assert (await command.handler("add readonly /probe-reference")).status == "ok"
        assert paths.check_filesystem_access("read", {"path": "/probe-reference"}) == []

        await sdk.close_session(session_id)
        await sdk.open_session(session_id=session_id, thread_id="main", mode="resume")
        active = await http_app.state.manager.locate(session_id, "main")
        assert active.require(PERMISSIONS).check("shell") == "deny"
        assert active.require(SANDBOX).network is False
        paths = active.require(PATH_PERMISSIONS)
        assert paths.config.external_read == "deny"
        assert paths.check_filesystem_access("read", {"path": "/probe-reference"}) == []
        command = active.require(COMMANDS).get("permission")
        assert (await command.handler("remove 1")).status == "ok"
        assert paths.check_filesystem_access("read", {"path": "/probe-reference"})

        reset = await sdk.update_plugin_config(
            session_id,
            "main",
            "sandbox",
            PatchPluginConfig(scope="session", revision=saved.revision, config={}),
        )
        entries = {plugin.plugin_id: plugin.scope_config for plugin in reset.plugins}
        assert entries["sandbox"] == {}
        assert entries["permissions"] == permissions

        await sdk.close_session(session_id)
        await sdk.open_session(session_id=session_id, thread_id="main", mode="resume")
        active = await http_app.state.manager.locate(session_id, "main")
        assert active.require(PERMISSIONS).check("shell") == "deny"
        assert active.require(SANDBOX).network is True


@pytest.mark.asyncio
async def test_closing_turn_stream_keeps_session_owned_turn_running(http_app) -> None:
    runtime = await http_app.state.manager.open_session(
        session_id="disconnect",
        thread_id="main",
        provider_name="default",
        workspace_root=str(http_app.state.workspace_root),
        no_plugins=True,
        llm_override=MockLLM(responses=[{
            "chunks": ["partial", "completion"],
            "chunk_delay_ms": 500,
        }]),
    )
    stream = runtime.require(THREAD_EVENTS).subscribe()
    await runtime.require(AGENT_LOOP).send_message("wait", "disconnect-request")
    loop = runtime.require(AGENT_LOOP)
    async with asyncio.timeout(2):
        while not loop.busy:
            await asyncio.sleep(0)
    await stream.aclose()
    assert loop.busy
    await http_app.state.manager.close_session("disconnect")
    assert not loop.busy


def _parse_sse(payload: str) -> list[dict[str, Any]]:
    """Parse a raw SSE payload into a list of event dicts."""

    events: list[dict[str, Any]] = []
    for raw_frame in payload.split("\n\n"):
        if not raw_frame.strip():
            continue
        data_match = SSE_DATA_RE.search(raw_frame)
        if not data_match:
            continue
        text = data_match.group(1).strip()
        if not text:
            continue
        try:
            events.append(json.loads(text))
        except json.JSONDecodeError:
            events.append({"type": "decode_error", "raw": text})
    return events


@pytest_asyncio.fixture
async def http_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A FastAPI app whose engine uses a mock LLM (no real network)."""

    data_dir = tmp_path / "data"
    (data_dir / "config").mkdir(parents=True)

    # Tree overlays: llm provider definitions + user context live in plugin
    # config, not separate providers.yaml / user.yaml documents.
    (data_dir / "config" / "plugins.yaml").write_text(
        yaml.safe_dump([
            {
                "id": "llm",
                "name": "llm",
                "config": {
                    "default_provider": "default",
                    "providers": {
                        "default": {
                            "protocol": "openai",
                            "base_url": "http://test",
                            "api_key": "test",
                            "default_model": "test",
                            "models": [
                                {
                                    "model": "test",
                                    "max_context_tokens": 4096,
                                    "max_output_tokens": 1024,
                                },
                            ],
                        },
                    },
                },
            },
            {
                "id": "config",
                "name": "config",
                "config": {
                    "user": {
                        "user_id": "test",
                        "user_name": "Tester",
                        "platform": "tui",
                        "session_type": "interactive",
                    },
                },
            },
            {
                "id": "sandbox",
                "name": "sandbox",
                "config": {"enabled": False},
            },
            {
                "id": "permissions",
                "name": "permissions",
                "config": {
                    "default_decision": "allow",
                    "rules": [
                        {"tool_pattern": "ask_user", "decision": "ask"},
                        {"tool_pattern": "request_access", "decision": "ask"},
                        {"tool_pattern": "edit", "decision": "ask"},
                    ],
                },
            },
        ], sort_keys=False),
        encoding="utf-8",
    )

    # Isolate the workspace from the ambient checkout so a workspace
    # ``.xbot/config.yaml`` cannot override session policy in these tests.
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    server = await open_runtime(
        paths=RuntimePaths.from_data_dir(data_dir),
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "provider_name": "default", "workspace_root": str(workspace), "no_plugins": True,
        }}]),
    )
    app = server.server
    # Integration setup needs runtime capabilities that HTTP consumers reach
    # only through routes. Keep these test-only handles out of the carrier.
    app.state.test_context = server
    app.state.manager = server.sessions
    app.state.paths = server.runtime_paths
    app.state.workspace_root = server.workspace_root
    # Inject a mock LLM that returns one canned response per turn.
    server.require(LLM).unregister("openai")
    server.require(LLM).register("openai", lambda *_: MockLLM(responses=[{"content": "hello from mock"} for _ in range(20)]))
    try:
        yield app
    finally:
        await server.close()


@pytest_asyncio.fixture
async def client(http_app) -> AsyncIterator[httpx.AsyncClient]:
    transport = ASGITransport(app=http_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as ac:
        yield ac


@pytest_asyncio.fixture
async def full_http_app(http_app):
    """HTTP app whose Agent sessions include optional built-in plugins."""
    server = await open_runtime(
        paths=http_app.state.paths,
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "provider_name": "default", "workspace_root": str(http_app.state.workspace_root),
            "no_plugins": False,
        }}]),
    )
    server.server.state.test_context = server
    server.server.state.manager = server.sessions
    try:
        yield server.server
    finally:
        await server.close()


@pytest_asyncio.fixture
async def full_client(full_http_app) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=full_http_app), base_url="http://test"
    ) as ac:
        yield ac


@pytest.mark.asyncio
async def test_http_health_returns_ok(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["protocol_version"] == PROTOCOL_VERSION
    assert body["server_name"] == "xbotv2"


@pytest.mark.asyncio
async def test_blank_session_projection_tracks_turn_and_clear(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    opened = await client.post(
        "/sessions",
        json={"session_id": "blank-summary", "thread_id": "main"},
    )
    assert opened.status_code == 200
    listed = (await client.get("/sessions")).json()["sessions"]
    assert all(item["session_id"] != "blank-summary" for item in listed)
    workspace_listing = (await client.get("/workspaces")).json()["items"]
    for workspace in workspace_listing:
        members = await client.get(f"/workspaces/{workspace['workspace_id']}/sessions")
        assert members.status_code == 200
        assert all(item["session_id"] != "blank-summary" for item in members.json()["sessions"])

    workspace_events = http_app.state.test_context.workspace_events
    cursor = workspace_events.sequence
    subscription = workspace_events.subscribe(cursor)
    await _submit_turn(client, http_app, "blank-summary", "main", {
        "request_id": "blank-turn",
        "content": "engage this session",
    })
    changes = [
        (await asyncio.wait_for(anext(subscription), timeout=1)).change
        for _ in range(workspace_events.sequence - cursor)
    ]
    updates = [change for change in changes if isinstance(change, SessionResourceChanged)]
    assert updates[0].session.blank is False and updates[0].added
    listed = (await client.get("/sessions")).json()["sessions"]
    summary = next(item for item in listed if item["session_id"] == "blank-summary")
    assert summary["blank"] is False
    assert updates[-1].session.last_interaction_at == summary["last_interaction_at"]

    cleared = await client.post(
        "/sessions/blank-summary/threads/main/history/clear",
    )
    assert cleared.status_code == 200
    blank_again = await asyncio.wait_for(anext(subscription), timeout=1)
    assert isinstance(blank_again.change, SessionResourceChanged)
    assert blank_again.change.session.blank is True
    await subscription.aclose()




@pytest.mark.asyncio
async def test_http_hello_returns_protocol_info(client: httpx.AsyncClient) -> None:
    response = await client.post("/hello", json={"session_id": "s1", "thread_id": "t1"})
    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == "s1"
    assert body["thread_id"] == "t1"
    assert body["protocol_version"] == PROTOCOL_VERSION


@pytest.mark.asyncio
async def test_http_hello_rejects_unknown_protocol(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/hello",
        json={"protocol_version": "xbotv2.v999", "client_name": "future"},
    )
    assert response.status_code == 426
    assert response.json()["code"] == "unsupported_protocol"


@pytest.mark.asyncio
async def test_shared_http_input_wait_and_retry_use_one_turn(client: httpx.AsyncClient) -> None:
    scope = {"session_id": "shared-input", "thread_id": "main"}

    async def call(name, request):
        return await client.post("/operations", json={"operation": name, "request": request})

    opened = await call("session.scope.open", scope)
    assert opened.status_code == 200
    text = "Review the release manifest"
    request = {
        "scope": scope,
        "message_id": "input-first",
        "input": {"kind": "human", "content": text},
    }
    accepted = await call("agent.input.submit", request)
    assert accepted.status_code == 200 and accepted.json()["target"] == "next-turn"
    result = await call(
        "agent.input.wait", {"scope": scope, "message_id": "input-first", "timeout_seconds": 5}
    )
    assert result.status_code == 200
    assert result.json()["status"] == "succeeded" and result.json()["result"]["final_text"]
    duplicate = await call("agent.input.submit", request)
    assert duplicate.json()["duplicate"] and duplicate.json()["target"] == "completed"
    request["input"]["content"] = "Attempt a different input with the same identity"
    conflict = await call("agent.input.submit", request)
    assert conflict.status_code == 409 and conflict.json()["code"] == "input_id_conflict"
    cursors = (await call("server.stream.inspect", scope)).json()
    assert cursors["first_cursor"] < cursors["last_event_id"]
    stream = "/sessions/shared-input/threads/main/events?protocol_version=xbot.v4&snapshot=1"
    replay = await client.get(stream)
    assert replay.status_code == 200
    frames = [
        json.loads(line.removeprefix("data: "))
        for line in replay.text.splitlines()
        if line.startswith("data: ")
    ]
    assert {item["protocol_version"] for item in frames} == {"xbot.v4"}
    phases = [item for item in frames if item["kind"] in {"turn/start", "turn/end"}]
    assert [item["kind"] for item in phases] == ["turn/start", "turn/end"]
    assert phases[1]["payload"] == {**scope, "event": {"status": "idle"}}
    resumed = await client.get(stream, headers={"Last-Event-ID": str(phases[0]["sequence"])})
    assert "event: turn/start" not in resumed.text and "event: turn/end" in resumed.text
    expired = await client.get(stream, headers={"Last-Event-ID": "9223372036854775807"})
    assert expired.status_code == 409 and expired.json()["code"] == "stream_cursor_expired"


@pytest.mark.asyncio
async def test_http_open_session_returns_agent_name(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/sessions", json={"session_id": "s1", "thread_id": "t1"}
    )
    assert response.status_code == 200
    opened = response.json()["data"]
    selection = opened["metadata"]["runtime_selection"]
    assert opened["key"]["session_id"] == "s1"
    assert selection["agent_name"]
    assert selection["model"]["route"]["model"] == "test"
    assert selection["model"]["context_window"] == 4096

    providers = (await client.get("/providers")).json()
    assert providers["default"] == "default"
    configured = next(
        item for item in providers["providers"] if item["name"] == "default"
    )
    assert configured == {
        "name": "default",
        "provider": "openai",
        "default_model": "test",
        "models": [
            {
                "model": "test",
                "max_context_tokens": 4096,
                "max_output_tokens": 1024,
                "reasoning_effort": "",
                "effort": [],
                "thinking": "",
                "tool_discovery": "portable",
                "cache_control": "automatic",
                "input_modalities": ["text"],
            }
        ],
    }
    assert "api_key" not in str(providers)

    tools = (
        await client.get("/sessions/s1/threads/t1/tools")
    ).json()["tools"]
    ask_user = next(item for item in tools if item["name"] == "ask_user")
    assert ask_user["parameters"]["required"] == ["question"]
    assert ask_user["description"]
    request_access = next(item for item in tools if item["name"] == "request_access")
    assert request_access["parameters"]["properties"]["access"]["enum"] == ["readonly", "readwrite"]
    assert {item["name"] for item in tools}.isdisjoint({"request_permission", "request_sandbox_access"})






@pytest.mark.asyncio
async def test_idle_runtime_is_reaped_after_timeout(http_app) -> None:
    manager = http_app.state.manager
    workspace_root = http_app.state.workspace_root
    # Start reaping only after the runtime has opened, so startup latency cannot
    # race the assertion that it was registered.
    manager.idle_timeout = 3600.0
    manager.reap_interval = 0.02
    runtime = await manager.open_session(
        session_id="idle-reap", thread_id="main", provider_name="default",
        workspace_root=str(workspace_root), no_plugins=True,
        llm_override=MockLLM(responses=[{"content": "hi"}]),
    )
    assert await manager.locate("idle-reap", "main") is not None
    manager.idle_timeout = 0.05
    runtime.require(AGENT_LOOP).touch()
    async with asyncio.timeout(2):
        while ("idle-reap", "main") in await manager.active_threads():
            await manager._reap_idle()
            await asyncio.sleep(.02)
    assert ("idle-reap", "main") not in await manager.active_threads()
    assert not manager.session_exists("idle-reap")
    # restore defaults so other tests are unaffected
    manager.idle_timeout = 3600.0
    manager.reap_interval = 60.0


@pytest.mark.asyncio
async def test_open_event_cursor_replays_later_shared_runtime_events(http_app) -> None:
    manager = http_app.state.manager
    opened = await manager.open(OpenSession(
        session_id="runtime-event-replay",
        thread_id="main",
        provider_name="default",
        workspace_root=str(http_app.state.workspace_root),
        mode="new",
        no_plugins=True,
        model_override=MockLLM(responses=[]),
    ))
    runtime = opened
    cursor = runtime.require(THREAD_EVENTS).sequence
    await runtime.emit(RUNTIME_EVENT, RuntimeEvent(event=ClientNotice(
        message="Task task-1 completed",
        source="test",
    )))

    events = runtime.require(THREAD_EVENTS).subscribe(after=cursor)
    frame = await asyncio.wait_for(anext(events), timeout=1)

    assert frame.sequence == cursor + 1
    assert frame.event == ClientNotice(
        message="Task task-1 completed",
        source="test",
    )
    await events.aclose()


@pytest.mark.asyncio
async def test_main_turn_uses_the_resumable_session_event_sequence(http_app) -> None:
    manager = http_app.state.manager
    opened = await manager.open(OpenSession(
        session_id="main-turn-replay",
        thread_id="main",
        provider_name="default",
        workspace_root=str(http_app.state.workspace_root),
        mode="new",
        no_plugins=True,
        model_override=MockLLM(responses=[{"content": "shared reply"}]),
    ))
    runtime = opened
    cursor = runtime.require(THREAD_EVENTS).sequence
    shared = runtime.require(THREAD_EVENTS).subscribe(after=cursor)
    runtime = opened
    await runtime.require(AGENT_LOOP).send_message("hello", "shared-request")

    frames = []
    async with asyncio.timeout(1):
        async for frame in shared:
            frames.append(frame)
            if isinstance(frame.event, LoopTurnEnded):
                break

    events = [frame.event for frame in frames]
    assert sum(isinstance(event, InputAcceptedEvent) for event in events) == 1
    published_inputs = [
        event.record.root for event in events
        if isinstance(event, MessagePublishedEvent)
    ]
    assert [(record.content, record.id) for record in published_inputs] == [
        ("hello", "shared-request"),
    ]
    assert sum(isinstance(event, LoopTurnStarted) for event in events) == 1
    assert sum(isinstance(event, AssistantCompleted) for event in events) == 1
    terminals = [event for event in events if isinstance(event, LoopTurnEnded)]
    assert len(terminals) == 1
    assert all(isinstance(frame.scope, TurnScope) for frame in frames if isinstance(
        frame.event, (LoopTurnStarted, AssistantCompleted, LoopTurnEnded)
    ))
    assert [frame.sequence for frame in frames] == list(range(
        cursor + 1,
        cursor + len(frames) + 1,
    ))
    await shared.aclose()


@pytest.mark.asyncio
async def test_session_event_endpoint_rejects_expired_and_future_cursors(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    opened = await client.post(
        "/sessions",
        json={"session_id": "event-cursor-errors", "thread_id": "main"},
    )
    runtime = await http_app.state.manager.locate("event-cursor-errors", "main")
    for index in range(513):
        await runtime.emit(RUNTIME_EVENT, RuntimeEvent(event=ClientNotice(
            message=f"Task task-{index} completed",
            source="test",
        )))

    expired = await client.get(
        "/sessions/event-cursor-errors/threads/main/events",
        params={"after": opened.json()["data"]["event_cursor"]},
    )
    future = await client.get(
        "/sessions/event-cursor-errors/threads/main/events",
        params={"after": runtime.require(THREAD_EVENTS).sequence + 1},
    )

    assert expired.status_code == 409
    assert expired.json()["code"] == "session_event_cursor_expired"
    assert expired.json()["retryable"] is True
    assert future.status_code == 400
    assert future.json()["code"] == "invalid_session_event_cursor"

    # The SDK stream path must surface that 409 as a typed error instead of an
    # httpx ResponseNotRead raised from the unread streaming body.
    async with XBotClient(
        "http://test",
        transport=ASGITransport(app=http_app),
    ) as sdk:
        with pytest.raises(XBotClientError) as raised:
            async for _event in sdk.stream_events(
                "event-cursor-errors",
                "main",
                after=opened.json()["data"]["event_cursor"],
            ):
                pass
    assert raised.value.status_code == 409
    assert raised.value.code == "session_event_cursor_expired"
    assert int(raised.value.details["oldest_sequence"]) > 0


@pytest.mark.asyncio
async def test_session_open_rejects_a_missing_workspace_before_registration(
    client: httpx.AsyncClient,
    http_app,
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing-workspace"
    response = await client.post(
        "/sessions",
        json={
            "session_id": "missing-workspace",
            "thread_id": "main",
            "workspace_root": str(missing),
        },
    )

    assert response.status_code == 404
    assert response.json()["code"] == "workspace_not_found"
    assert not http_app.state.manager.session_exists("missing-workspace")






@pytest.mark.asyncio
async def test_http_open_session_without_id_creates_generated_session(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post("/sessions", json={"thread_id": "t1"})

    assert response.status_code == 200
    opened = response.json()["data"]
    assert opened["key"]["session_id"]
    assert "-" in opened["key"]["session_id"]


@pytest.mark.asyncio
async def test_http_resume_missing_session_returns_404(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/sessions",
        json={"session_id": "missing", "thread_id": "t1", "mode": "resume"},
    )

    assert response.status_code == 404
    assert response.json()["code"] == "session_not_found"


@pytest.mark.asyncio
async def test_http_resume_leftover_thread_dir_does_not_create_empty_session(
    http_app,
    tmp_path: Path,
) -> None:
    """A leftover state directory without metadata must not reopen empty."""
    data_dir = RuntimePaths.from_data_dir(http_app.state.paths.data_dir)
    leftover = (
        data_dir.session("leftover").thread("main").root
    )
    leftover.mkdir(parents=True)

    async with httpx.AsyncClient(
        transport=ASGITransport(app=http_app), base_url="http://test"
    ) as ac:
        response = await ac.post(
            "/sessions",
            json={
                "session_id": "leftover",
                "thread_id": "main",
                "mode": "resume",
            },
        )

    assert response.status_code == 404
    assert response.json()["code"] == "session_not_found"


@pytest.mark.asyncio
async def test_http_new_existing_session_returns_409(client: httpx.AsyncClient) -> None:
    payload = {"session_id": "duplicate", "thread_id": "t1", "mode": "new"}
    first = await client.post("/sessions", json=payload)
    assert first.status_code == 200

    second = await client.post("/sessions", json=payload)
    assert second.status_code == 409
    assert second.json()["code"] == "session_exists"


@pytest.mark.asyncio
async def test_http_server_hosts_sessions_from_multiple_workspaces(
    client: httpx.AsyncClient,
    tmp_path: Path,
) -> None:
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    workspace_a.mkdir()
    workspace_b.mkdir()

    response_a = await client.post(
        "/sessions",
        json={"session_id": "ws-a", "thread_id": "t", "workspace_root": str(workspace_a)},
    )
    response_b = await client.post(
        "/sessions",
        json={"session_id": "ws-b", "thread_id": "t", "workspace_root": str(workspace_b)},
    )

    assert response_a.status_code == 200
    assert response_b.status_code == 200
    assert response_a.json()["data"]["metadata"]["workspace_root"] == str(
        workspace_a.resolve()
    )
    assert response_b.json()["data"]["metadata"]["workspace_root"] == str(
        workspace_b.resolve()
    )


@pytest.mark.asyncio
async def test_http_session_listing_and_resume_preserve_main_thread_workspace(
    client: httpx.AsyncClient,
    http_app,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "history-workspace"
    workspace.mkdir()
    opened = await client.post(
        "/sessions",
        json={
            "session_id": "history-main",
            "thread_id": "main",
            "workspace_root": str(workspace),
        },
    )
    assert opened.status_code == 200

    sessions_before_input = await client.get("/sessions")
    assert "history-main" not in {
        item["session_id"] for item in sessions_before_input.json()["sessions"]
    }
    assert not RuntimePaths.from_data_dir(http_app.state.paths.data_dir).session(
        "history-main"
    ).root.exists()
    threads = await client.get("/sessions/history-main/threads")
    await _submit_turn(
        client,
        http_app,
        "history-main",
        "main",
        {"content": "Create durable session evidence", "request_id": "history-main-1"},
    )
    sessions = await client.get("/sessions")
    committed = next(item for item in sessions.json()["sessions"] if item["session_id"] == "history-main")
    assert not committed["blank"]
    resumed = await client.post(
        "/sessions",
        json={"session_id": "history-main", "thread_id": "main", "mode": "resume"},
    )

    assert committed["workspace_root"] == str(workspace.resolve())
    assert threads.json()["threads"][0]["workspace_root"] == str(workspace.resolve())
    assert resumed.status_code == 200
    assert resumed.json()["data"]["key"]["thread_id"] == "main"
    assert resumed.json()["data"]["metadata"]["workspace_root"] == str(
        workspace.resolve()
    )


@pytest.mark.asyncio
async def test_cold_resume_uses_one_persisted_workspace(
    client: httpx.AsyncClient,
    http_app,
    tmp_path: Path,
) -> None:
    persisted = tmp_path / "persisted-workspace"
    requested = tmp_path / "requested-workspace"
    persisted.mkdir()
    requested.mkdir()
    manager = http_app.state.manager
    runtime = await manager.open_session(
        session_id="workspace-resume",
        thread_id="main",
        provider_name="default",
        workspace_root=str(persisted),
        no_plugins=True,
        llm_override=MockLLM(responses=[{"content": "stored"}]),
    )
    await _drain_stream(_runtime_command(runtime, "persist", "workspace-persist"))
    await manager.close_session("workspace-resume", reason="test")

    resumed = await manager.open_session(
            session_id="workspace-resume",
            thread_id="main",
            provider_name="default",
            workspace_root=None,
            mode="resume",
            no_plugins=True,
            llm_override=MockLLM(responses=[]),
    )
    assert str(resumed.require(THREAD_INFO).workspace_root) == str(persisted.resolve())
    await manager.close_session("workspace-resume", reason="test")
    response = await client.post(
        "/sessions",
        json={
            "session_id": "workspace-resume",
            "thread_id": "main",
            "workspace_root": None,
            "mode": "resume",
        },
    )
    assert response.status_code == 200
    assert response.json()["data"]["metadata"]["workspace_root"] == str(persisted.resolve())


@pytest.mark.asyncio
async def test_http_open_then_close_without_input_leaves_no_session_data(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    """An idle TUI attachment must not create a durable empty conversation."""
    session_id = "unused-no-input"
    paths = RuntimePaths.from_data_dir(http_app.state.paths.data_dir)
    session_root = paths.session(session_id).root

    opened = await client.post(
        "/sessions",
        json={
            "session_id": session_id,
            "thread_id": "main",
            "mode": "new",
            "history_limit": 100,
        },
    )
    assert opened.status_code == 200
    assert not session_root.exists(), "opening an idle session must remain in memory"

    closed = await client.post(f"/sessions/{session_id}/close")
    assert closed.status_code == 200
    assert not session_root.exists(), "closing an unused session must not leave data"
    listed = await client.get("/sessions")
    assert session_id not in {
        item["session_id"] for item in listed.json()["sessions"]
    }


@pytest.mark.asyncio
async def test_http_command_plane_exposes_platform_builtins(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    """The command wire lists platform built-ins and executes them."""
    assert (await client.get("/commands")).status_code == 404

    open_response = await client.post(
        "/sessions", json={"session_id": "cmds", "thread_id": "t"}
    )
    assert open_response.status_code == 200

    commands_response = await client.get(
        "/sessions/cmds/threads/t/commands"
    )
    assert commands_response.status_code == 200
    entries = {item["name"]: item for item in commands_response.json()["commands"]}
    names = set(entries)
    assert entries["clear"]["effects"] == ["history", "thread", "sessions"], (
        "a client can tell what a command touches before running it"
    )
    assert entries["status"]["effects"] == []
    assert entries["permission"]["effects"] == ["policy", "commands"]
    assert {"status", "provider", "model", "effort",
            "clear", "undo", "fork", "jobs",
            "permission", "sandbox"} <= names
    # no_plugins excludes capability plugins: goal/skills/compact/agents
    # commands must not leak into the directory.
    assert not (names & {"goal", "compact"})

    result_response = await client.post(
        "/sessions/cmds/threads/t/commands",
        json={"raw": "/status"},
    )
    assert result_response.status_code == 200
    body = result_response.json()
    assert body["type"] == "command_result"
    assert body["data"]["status"] == "ok"
    assert body["data"]["effects"] == []
    assert "Provider: default" in body["data"]["message"]
    assert "Workspace:" in body["data"]["message"]
    assert "History: 0 turns, 0 messages" in body["data"]["message"]
    messages_response = await client.get("/sessions/cmds/threads/t/messages")
    assert messages_response.status_code == 200
    assert messages_response.json()["items"] == []


@pytest.mark.asyncio
async def test_http_builtin_commands_execute_through_command_plane(
    client: httpx.AsyncClient,
) -> None:
    """Exercise built-in commands through the session command endpoint."""
    opened = await client.post(
        "/sessions", json={"session_id": "builtin", "thread_id": "t"}
    )
    assert opened.status_code == 200, opened.text

    async def run(raw: str) -> dict:
        response = await client.post(
            "/sessions/builtin/threads/t/commands", json={"raw": raw}
        )
        assert response.status_code == 200
        return response.json()["data"]

    status = await run("/provider status")
    assert status["status"] == "ok"
    assert status["message"] == "Provider: default (test)"

    listed = await run("/model list")
    assert listed["status"] == "ok"
    assert "default: test*" in listed["message"]

    switched = await run("/model use test")
    assert switched["status"] == "ok"
    assert switched["message"] == "Model switched to default (test)."
    assert switched["effects"] == ["thread"]

    effort = await run("/effort")
    assert effort["status"] == "ok"
    assert "no effort tiers" in effort["message"]

    tasks = await run("/jobs")
    assert tasks["status"] == "ok"
    assert "No active background jobs." in tasks["message"]
    assert "/jobs history" in tasks["message"]

    unknown = await run("/provider use nope")
    assert unknown["status"] == "error"
    assert "Unknown provider" in unknown["message"]

    usage = await run("/undo many")
    assert usage["status"] == "error"
    assert "Undo count must be a positive integer." in usage["message"]

    policy = await run("/permission status")
    assert policy["status"] == "ok"
    assert "Permission policy" in policy["message"]
    assert "Approved grants: 0" in policy["message"]

    sandbox = await run("/sandbox status")
    assert sandbox["status"] == "ok"
    assert sandbox["message"].startswith("Sandbox disabled.")

    assert (await run("/sandbox set enabled true"))["status"] == "ok"
    sandbox = await run("/sandbox status")
    assert sandbox["status"] == "ok"
    assert sandbox["message"].startswith("Sandbox enabled (bwrap:")
    assert "Workspace access:" in sandbox["message"]
    assert "External access:" in sandbox["message"]

    added = await run("/permission add readonly /tmp/reference")
    assert added["status"] == "ok"
    resources = await run("/permission paths")
    assert "readonly /tmp/reference" in resources["message"]
    removed = await run("/permission remove 1")
    assert removed["status"] == "ok"
    resources = await run("/permission paths")
    assert "/tmp/reference" not in resources["message"]

    assert (await run("/sandbox reset enabled"))["status"] == "ok"
    assert (await run("/sandbox status"))["message"].startswith("Sandbox disabled.")


@pytest.mark.asyncio
async def test_undo_rejects_invalid_or_excessive_counts(client: httpx.AsyncClient) -> None:
    await client.post("/sessions", json={"session_id": "undo-errors", "thread_id": "t"})

    for count in (0, "two", 2):
        response = await client.post(
            "/sessions/undo-errors/threads/t/history/undo",
            json={"count": count},
        )
        assert response.status_code == 400


@pytest.mark.asyncio
async def test_delete_session_closes_runtime_and_removes_persisted_state(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    opened = await client.post(
        "/sessions",
        json={"session_id": "delete-me", "thread_id": "main"},
    )
    assert opened.status_code == 200
    session_root = http_app.state.paths.session("delete-me").root
    assert not session_root.exists()
    await _submit_turn(client, http_app, "delete-me", "main", {
        "content": "persist before deletion",
    })
    messages = await client.get("/sessions/delete-me/threads/main/messages")
    assert messages.status_code == 200
    assert messages.json()["items"]

    deleted = await client.delete("/sessions/delete-me")
    assert deleted.status_code == 200
    assert deleted.json() == {"session_id": "delete-me", "status": "deleted"}
    assert not session_root.exists()
    assert (await client.get("/sessions/delete-me")).status_code == 404
    assert (await client.delete("/sessions/delete-me")).status_code == 404
    with pytest.raises(OperationError) as removed:
        await http_app.state.test_context.require(ARCHIVE).surface("delete-me", "main")
    assert removed.value.code == "scope_conflict"




@pytest.mark.asyncio
async def test_http_provider_list_reads_tree_config(client: httpx.AsyncClient) -> None:
    open_response = await client.post(
        "/sessions", json={"session_id": "providers", "thread_id": "t"}
    )
    assert open_response.status_code == 200

    list_response = await client.get("/providers")
    assert list_response.status_code == 200
    body = list_response.json()
    assert body["default"] == "default"
    assert "default" in {
        item["name"] for item in body["providers"]
    }


@pytest.mark.asyncio
async def test_typed_provider_selection_persists_across_resume(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    plugins_file = http_app.state.paths.config_dir / "plugins.yaml"
    tree = yaml.safe_load(plugins_file.read_text(encoding="utf-8"))
    llm_entry = next(item for item in tree if item["id"] == "llm")
    llm_entry["config"]["providers"]["alternate"] = {
        "protocol": "openai",
        "base_url": "http://alternate",
        "api_key": "test",
        "default_model": "alternate-model",
        "models": [
            {
                "model": "alternate-model",
                "max_output_tokens": 1024,
            },
        ],
    }
    plugins_file.write_text(
        yaml.safe_dump(tree, sort_keys=False),
        encoding="utf-8",
    )
    await client.post(
        "/sessions", json={"session_id": "provider-switch", "thread_id": "t"}
    )

    selected = await client.put(
        "/sessions/provider-switch/threads/t/provider",
        json={"name": "alternate"},
    )
    assert selected.status_code == 200
    assert selected.json()["provider"] == "alternate"
    assert selected.json()["model"] == "alternate-model"

    resumed = await client.post(
        "/sessions",
        json={
            "session_id": "provider-switch",
            "thread_id": "t",
            "mode": "resume",
        },
    )
    assert resumed.status_code == 200
    resumed_selection = resumed.json()["data"]["metadata"]["runtime_selection"]
    assert resumed_selection["model"]["route"]["provider"] == "alternate"
    assert resumed_selection["model"]["route"]["model"] == "alternate-model"


@pytest.mark.asyncio
async def test_http_selects_model_within_provider(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    """Catalog model selection: /provider accepts a model within the provider."""
    plugins_file = http_app.state.paths.config_dir / "plugins.yaml"
    tree = yaml.safe_load(plugins_file.read_text(encoding="utf-8"))
    llm_entry = next(item for item in tree if item["id"] == "llm")
    llm_entry["config"]["providers"]["alternate"] = {
        "protocol": "openai",
        "base_url": "http://alternate",
        "api_key": "test",
        "default_model": "alternate-model",
        "models": [
            {"model": "alternate-model", "max_output_tokens": 1024},
            {
                "model": "alternate-model-2",
                "max_context_tokens": 8192,
                "max_output_tokens": 1024,
                "reasoning_effort": "high",
                "effort": ["high"],
            },
        ],
    }
    plugins_file.write_text(
        yaml.safe_dump(tree, sort_keys=False),
        encoding="utf-8",
    )
    await client.post(
        "/sessions", json={"session_id": "model-switch", "thread_id": "t"}
    )

    selected = await client.put(
        "/sessions/model-switch/threads/t/provider",
        json={"name": "alternate", "model": "alternate-model-2"},
    )
    assert selected.status_code == 200
    assert selected.json()["provider"] == "alternate"
    assert selected.json()["model"] == "alternate-model-2"
    assert selected.json()["model_mode"] == "high"

    unknown = await client.put(
        "/sessions/model-switch/threads/t/provider",
        json={"name": "alternate", "model": "missing-model"},
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "model_not_found"
    assert "Unknown model" in unknown.json()["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [False, True])
async def test_session_creation_defaults_use_yaml_then_memory_overlay(http_app, override):
    paths = http_app.state.paths
    config_file = paths.config_dir / "plugins.yaml"
    entries = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    entries.append({"id": "session", "config": {
        "provider_name": "missing-provider" if override else "default",
        "no_plugins": True,
        "workspace_root": str(http_app.state.workspace_root / "unused")
        if override else str(http_app.state.workspace_root),
    }})
    config_file.write_text(yaml.safe_dump(entries), encoding="utf-8")
    original_config = config_file.read_bytes()
    host = await open_runtime(
        paths=paths,
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "workspace_root": str(http_app.state.workspace_root),
            "provider_name": "default", "no_plugins": False,
        }}]) if override else None,
    )
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=host.server), base_url="http://test"
        ) as client:
            response = await client.post("/sessions", json={"session_id": "defaults"})
            assert response.status_code == 200, response.text
            commands = await client.get("/sessions/defaults/threads/main/commands")
            assert commands.status_code == 200
            names = {command["name"] for command in commands.json()["commands"]}
            assert ("goal" in names) is override
            summary = await host.sessions.thread_summary("defaults", "main")
            assert summary.workspace_root == str(http_app.state.workspace_root)
        assert config_file.read_bytes() == original_config
        assert not host.has("server_options")
    finally:
        await host.stop()


@pytest.mark.asyncio
async def test_new_session_reads_updated_global_plugin_config(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    plugins_file = http_app.state.paths.config_dir / "plugins.yaml"
    tree = yaml.safe_load(plugins_file.read_text(encoding="utf-8"))
    await client.post(
        "/sessions", json={"session_id": "before-config", "thread_id": "t"}
    )
    before = await http_app.state.manager.locate("before-config", "t")
    assert before.require(SANDBOX).enabled is False

    sandbox_entry = next(item for item in tree if item["id"] == "sandbox")
    sandbox_entry["config"]["enabled"] = True
    plugins_file.write_text(
        yaml.safe_dump(tree, sort_keys=False),
        encoding="utf-8",
    )
    await client.post(
        "/sessions", json={"session_id": "after-config", "thread_id": "t"}
    )
    after = await http_app.state.manager.locate("after-config", "t")

    assert before.require(SANDBOX).enabled is False
    assert after.require(SANDBOX).enabled is True


@pytest.mark.asyncio
async def test_workspace_overlay_applies_when_session_starts(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    overlay_dir = Path(http_app.state.workspace_root) / ".xbot"
    overlay_dir.mkdir()
    (overlay_dir / "plugins.yaml").write_text(
        yaml.safe_dump([{
            "id": "sandbox",
            "name": "sandbox",
            "config": {"enabled": True},
        }], sort_keys=False),
        encoding="utf-8",
    )

    response = await client.post(
        "/sessions", json={"session_id": "workspace-overlay", "thread_id": "t"}
    )
    ctx = await http_app.state.manager.locate("workspace-overlay", "t")

    assert response.status_code == 200
    assert ctx.require(SANDBOX).enabled is True


@pytest.mark.asyncio
async def test_http_effort_switches_only_advertised_tiers(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    """/effort switches among the active model's advertised tiers."""
    plugins_file = http_app.state.paths.config_dir / "plugins.yaml"
    tree = yaml.safe_load(plugins_file.read_text(encoding="utf-8"))
    llm_entry = next(item for item in tree if item["id"] == "llm")
    await client.post(
        "/sessions", json={"session_id": "effort", "thread_id": "t"}
    )

    no_tiers = await client.put(
        "/sessions/effort/threads/t/effort", json={"effort": "high"}
    )
    assert no_tiers.status_code == 400
    assert no_tiers.json()["code"] == "unsupported_effort"

    model = llm_entry["config"]["providers"]["default"]["models"][0]
    model["reasoning_effort"] = "high"
    model["effort"] = ["low", "medium", "high"]
    plugins_file.write_text(
        yaml.safe_dump(tree, sort_keys=False),
        encoding="utf-8",
    )
    opened = await client.post(
        "/sessions",
        json={"session_id": "effort-configured", "thread_id": "t"},
    )
    assert opened.status_code == 200

    switched = await client.put(
        "/sessions/effort-configured/threads/t/effort",
        json={"effort": "low"},
    )
    assert switched.status_code == 200
    body = switched.json()
    assert body["provider"] == "default"
    assert body["model"] == "test"
    assert body["reasoning_effort"] == "low"
    assert body["model_mode"] == "low"
    assert body["available"] == ["low", "medium", "high"]

    unsupported = await client.put(
        "/sessions/effort-configured/threads/t/effort",
        json={"effort": "max"},
    )
    assert unsupported.status_code == 400
    assert unsupported.json()["code"] == "unsupported_effort"
    assert "available: low, medium, high" in unsupported.json()["message"]


@pytest.mark.parametrize(
    ("event_type", "request_id", "expected_value"),
    [
        ("permission_request", "permission:fast", "allow"),
        ("user_input_required", "user_input:fast", "continue"),
    ],
)
@pytest.mark.asyncio
async def test_live_interaction_is_pending_before_event_is_published(
    event_type: str,
    request_id: str,
    expected_value: str,
) -> None:
    from XBotv2.interactions.impl.router import ClientEventRouter
    from XBotv2.interactions.api.contracts import InteractionRegistration
    from XBotv2.interactions.impl.interactions import InteractionWaiter
    from XBotv2.interactions.api.models import Answered, InputCancelled, InputTimedOut, UserInputRecorded, UserInputRequest
    from XBotv2.permissions.api.models import Allowed, Denied, NamedPermission, PermissionRequest
    from XBotv2.permissions.api.protocol import PermissionResponseRecorded

    permission_waiter = InteractionWaiter(
        timed_out=lambda reason: Denied(reason=reason),
        cancelled=lambda reason: Denied(reason=reason),
    )
    user_input_waiter = InteractionWaiter(
        timed_out=lambda reason: InputTimedOut(reason=reason),
        cancelled=lambda reason: InputCancelled(reason=reason),
    )
    if event_type == "permission_request":
        waiter = permission_waiter
        request = PermissionRequest(
            interaction_id=request_id,
            source="test",
            subject=NamedPermission(tool="shell"),
            reason="test approval",
        )
        resolution = Allowed(scope="once")
        registration = InteractionRegistration(
            kind=event_type,
            request_type=PermissionRequest,
            resolution_types=(Allowed, Denied),
            waiter=waiter,
            timeout_seconds=lambda _request: None,
            recorded_event=lambda receipt: PermissionResponseRecorded(
                interaction_id=receipt.interaction_id,
                approval=receipt.resolution,
                pending_ids=receipt.pending_ids,
            ),
        )
    else:
        waiter = user_input_waiter
        request = UserInputRequest(
            interaction_id=request_id,
            source="test",
            question="continue?",
        )
        resolution = Answered(answer=expected_value)
        registration = InteractionRegistration(
            kind=event_type,
            request_type=UserInputRequest,
            resolution_types=(Answered, InputTimedOut, InputCancelled),
            waiter=waiter,
            timeout_seconds=lambda _request: None,
            recorded_event=lambda receipt: UserInputRecorded(
                interaction_id=receipt.interaction_id,
                resolution=receipt.resolution,
                pending_ids=receipt.pending_ids,
            ),
        )
    owner = Context()
    await owner.start()
    try:
        router = ClientEventRouter(owner=owner)
        router.interactive = True
        router.register_interaction(registration)
        emitted = []

        async def respond(frame: RuntimeEvent) -> None:
            emitted.append(frame.event)
            if frame.event == request:
                assert request_id in waiter.pending_request_ids()
                router.resolve(request_id, resolution)

        owner.on(RUNTIME_EVENT, respond)
        result = await router.request(request)
    finally:
        await owner.close()
    assert result == resolution
    assert emitted[0] == request
    assert emitted[1].interaction_id == request_id
    if isinstance(result, Allowed):
        assert expected_value == "allow"
    elif isinstance(result, Answered):
        assert result.answer == expected_value


@pytest.mark.asyncio
async def test_http_permission_response_rejects_always_scope() -> None:
    from XBotv2.permissions.api.protocol import PermissionResponseRequest

    with pytest.raises(ValidationError, match="scope"):
        PermissionResponseRequest(
            request_id="permission:scope",
            decision="allow",
            scope="always",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plugin_id", "invalid"), [
        ("permissions", {"default_decision": "sometimes"}),
        ("permissions", {"paths": {"external_read": "ask"}}),
    ],
)
async def test_http_config_edit_validates_the_owning_plugin_schema(http_app, plugin_id, invalid) -> None:
    from XBotv2.config.api.contracts import PatchPluginConfig

    session_id = "invalid-plugin-config"
    async with XBotClient("http://test", transport=ASGITransport(app=http_app)) as sdk:
        await sdk.open_session(session_id=session_id, thread_id="main")
        before = await sdk.list_plugin_config(session_id, "main", scope="session")
        with pytest.raises(XBotClientError) as error:
            await sdk.update_plugin_config(
                session_id, "main", plugin_id,
                PatchPluginConfig(scope="session", revision=before.revision, config=invalid),
            )
        assert error.value.status_code == 400
        assert error.value.code == "invalid_plugin_config"
        assert (await sdk.list_plugin_config(session_id, "main", scope="session")).revision == before.revision
        assert not http_app.state.paths.session(session_id).config_file.exists()


@pytest.mark.asyncio
async def test_http_open_session_failure_returns_stable_json_error(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    (data_dir / "config").mkdir(parents=True)
    (data_dir / "config" / "plugins.yaml").write_text(
        yaml.safe_dump([
            {
                "id": "llm",
                "name": "llm",
                "config": {
                    "default_provider": "default",
                    "providers": {
                        "default": {
                            "protocol": "openai",
                            "base_url": "http://test",
                            "default_model": "test",
                            "models": [
                                {
                                    "model": "test",
                                    "max_output_tokens": 1024,
                                },
                            ],
                        },
                    },
                },
            },
            {
                "id": "config",
                "name": "config",
                "config": {
                    "user": {
                        "user_id": "test",
                        "user_name": "Tester",
                        "platform": "tui",
                        "session_type": "interactive",
                    },
                },
            },
            {
                "id": "sandbox",
                "name": "sandbox",
                "config": {"enabled": False},
            },
            {
                "id": "permissions",
                "name": "permissions",
                "config": {
                    "default_decision": "allow",
                    "rules": [
                        {"tool_pattern": "ask_user", "decision": "ask"},
                        {"tool_pattern": "request_access", "decision": "ask"},
                        {"tool_pattern": "edit", "decision": "ask"},
                    ],
                },
            },
        ], sort_keys=False),
        encoding="utf-8",
    )
    server = await open_runtime(
        paths=RuntimePaths.from_data_dir(data_dir),
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "provider_name": "default", "workspace_root": str(tmp_path), "no_plugins": True,
        }}]),
    )
    app = server.server

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        response = await ac.post("/sessions", json={"session_id": "bad", "thread_id": "t"})

    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "provider_config_invalid"
    assert "requires api_key" in body["message"]
    await server.close()




@pytest.mark.asyncio
async def test_http_events_stream_turn_events(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    open_resp = await client.post(
        "/sessions", json={"session_id": "stream1", "thread_id": "t"}
    )
    assert open_resp.status_code == 200

    runtime = await http_app.state.manager.locate("stream1", "t")
    shared = runtime.require(THREAD_EVENTS).subscribe()
    response = await client.post(
        "/sessions/stream1/threads/t/messages",
        json={"content": "hi there", "request_id": "req-1"},
    )
    assert response.status_code == 202
    frames = []
    async with asyncio.timeout(1):
        async for frame in shared:
            frames.append(frame)
            if isinstance(frame.event, LoopTurnEnded):
                break
    await shared.aclose()
    events = [frame.event for frame in frames]
    assert any(isinstance(event, LoopTurnStarted) for event in events)
    assert any(isinstance(event, LoopTurnEnded) for event in events)
    assistant = next(
        event.message for event in events if isinstance(event, AssistantCompleted)
    )
    timing = assistant.exchange.timing
    assert timing.total_ms >= 0
    assert timing.first_delta_ms is None or 0 <= timing.first_delta_ms <= timing.total_ms
    assert timing.decode_ms is None or timing.decode_ms >= 0
    assert "".join(
        part.text for part in assistant.parts if isinstance(part, TextPart)
    ) == "hello from mock"
    snapshot = await client.get(
        "/sessions/stream1/threads/t/events",
        params={"protocol_version": "xbot.v4", "snapshot": 1},
    )
    assert snapshot.status_code == 200
    deltas = [
        frame["payload"]["event"]
        for frame in _parse_sse(snapshot.text)
        if frame["kind"] == "assistant.delta"
    ]
    buffer = bytearray()
    for delta in deltas:
        assert delta["message_id"] == assistant.id
        assert delta["offset"] == len(buffer)
        buffer.extend(delta["text"].encode())
    assert buffer.decode() == "hello from mock"


@pytest.mark.asyncio
async def test_http_message_request_id_reaches_engine_hooks_and_sse(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    from XBotv2.agentloop.api.events import Events

    open_resp = await client.post(
        "/sessions",
        json={"session_id": "request-context", "thread_id": "t"},
    )
    assert open_resp.status_code == 200
    session = await http_app.state.manager.locate("request-context", "t")
    observed = []

    async def record(ctx):
        observed.append(type(ctx))

    session.on(Events.TURN_START, record)
    session.on(Events.STATE_CHANGED, record)

    shared = session.require(THREAD_EVENTS).subscribe()
    response = await client.post(
        "/sessions/request-context/threads/t/messages",
        json={"content": "hello", "request_id": "request-http-1"},
    )
    assert response.status_code == 202
    events = []
    async for frame in shared:
        events.append(frame)
        if isinstance(frame.event, LoopTurnEnded):
            break
    await shared.aclose()
    assistant = next(
        frame.event.message for frame in events
        if isinstance(frame.event, AssistantCompleted)
    )
    assert assistant.exchange.observation.purpose.turn_id == "request-http-1"
    assert all(
        isinstance(frame.scope, TurnScope)
        for frame in events
        if isinstance(frame.event, (LoopTurnStarted, AssistantCompleted, LoopTurnEnded))
    )
    assert len(observed) == 2


@pytest.mark.asyncio
async def test_http_generated_request_id_reaches_engine_and_sse(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    from XBotv2.agentloop.api.events import Events

    open_resp = await client.post(
        "/sessions",
        json={"session_id": "generated-request", "thread_id": "t"},
    )
    assert open_resp.status_code == 200
    session = await http_app.state.manager.locate("generated-request", "t")
    observed = []

    async def record(ctx):
        observed.append(type(ctx))

    session.on(Events.TURN_START, record)

    shared = session.require(THREAD_EVENTS).subscribe()
    response = await client.post(
        "/sessions/generated-request/threads/t/messages",
        json={"content": "hello"},
    )
    assert response.status_code == 202
    events = []
    async for frame in shared:
        events.append(frame)
        if isinstance(frame.event, LoopTurnEnded):
            break
    await shared.aclose()
    assistant = next(
        frame.event.message for frame in events
        if isinstance(frame.event, AssistantCompleted)
    )
    generated_id = assistant.exchange.observation.purpose.turn_id
    assert generated_id.startswith("req-")
    assert len(observed) == 1




@pytest.mark.asyncio
async def test_http_messages_empty_content_rejected(client: httpx.AsyncClient) -> None:
    open_resp = await client.post(
        "/sessions", json={"session_id": "empty", "thread_id": "t"}
    )
    assert open_resp.status_code == 200

    response = await client.post(
        "/sessions/empty/threads/t/messages", json={"content": "   ", "request_id": "x"}
    )
    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_http_messages_unknown_session_returns_404(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post(
        "/sessions/does-not-exist/threads/t/messages",
        json={"content": "hi", "request_id": "r"},
    )
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "session_not_found"


@pytest.mark.asyncio
async def test_http_interactions_endpoint_validates_request_id(
    client: httpx.AsyncClient,
) -> None:
    open_resp = await client.post(
        "/sessions", json={"session_id": "validate", "thread_id": "t"}
    )
    assert open_resp.status_code == 200

    response = await client.post(
        "/sessions/validate/threads/t/interactions/permission-response",
        json={"decision": "allow", "scope": "once"},
    )
    assert response.status_code == 400
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}
    assert body["code"] == "invalid_request"
    assert body["details"]["errors"]
    assert body["retryable"] is False


# ----------------------------------------------------------------------
# ESC interrupt — v1.2 (§10.5.6.1)
# ----------------------------------------------------------------------


class _GatedMockLLM(MockLLM):
    """A ``MockLLM`` whose stream blocks on an ``asyncio.Event``.

    The test sets ``release`` *after* verifying the SSE stream is open
    and the interrupt endpoint has been hit; the engine's
    ``asyncio.CancelledError`` (triggered by ``/interrupt``) will fire
    first and tear the turn down before the LLM is unblocked.
    """

    def __init__(
        self,
        release: asyncio.Event,
        responses: list[dict[str, Any]] | None = None,
        **kwargs,
    ):
        super().__init__(
            responses=responses or [{"content": "late reply"}],
            **kwargs,
        )
        object.__setattr__(self, "_gated_release", release)
        object.__setattr__(self, "_gated_calls", 0)

    @property
    def calls(self) -> int:
        return self._gated_calls  # type: ignore[has-type]

    async def astream(
        self,
        messages: list,
        **kwargs: Any,
    ):
        object.__setattr__(
            self, "_gated_calls", self._gated_calls + 1  # type: ignore[has-type]
        )
        # Block until released. If the engine gets cancelled mid-turn,
        # this ``await`` will raise ``CancelledError`` and abort the
        # turn before the event is set.
        await self._gated_release.wait()  # type: ignore[has-type]
        async for chunk in super().astream(messages, **kwargs):
            yield chunk








@pytest.mark.asyncio
async def test_queued_user_message_enters_after_complete_tool_batch(http_app) -> None:
    tool_started = asyncio.Event()
    release_tool = asyncio.Event()

    async def wait_for_release(value: str) -> str:
        """Return a value after the test releases this Tool."""
        tool_started.set()
        await release_tool.wait()
        return value

    llm = MockLLM(responses=[
        {
            "tool_calls": [{
                "id": "wait-1",
                "name": "wait_for_release",
                "args": {"value": "ready"},
            }],
        },
        {"content": "handled both requests"},
    ])
    ctx = await http_app.state.manager.open_session(
        session_id="mailbox-steer",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        no_plugins=True,
        plugin_configs={"permissions": {"rules": [{"tool_pattern": ".*", "decision": "allow"}]}},
        llm_override=llm,
    )
    ctx.require(TOOLS).register(Tool.from_function(wait_for_release), owner=ctx)
    ctx.require(TOOLS).restrict(AllTools())

    async def collect(stream):
        return [event async for event in stream]

    # This subscriber must exist before the turn starts; the event stream is
    # live and a new subscription after completion does not replay history.
    ev_stream = ctx.require(THREAD_EVENTS).subscribe()
    first_task = asyncio.create_task(collect(
        _runtime_command(ctx, "start the tool", "req-1")
    ))
    await asyncio.wait_for(tool_started.wait(), timeout=5)
    second_task = asyncio.create_task(collect(
        _runtime_command(ctx, "also include this", "req-2")
    ))
    await _wait_for_pending_input_count(ctx, 1)

    release_tool.set()
    first_events, second_events = await asyncio.gather(first_task, second_task)

    assert llm.call_count == 2
    user_parts = [
        [part.text for part in message.parts if isinstance(part, TextPart)]
        for message in llm.request_history[1].messages
        if isinstance(message, ProviderUser)
    ]
    assert user_parts[0] == ["start the tool"]
    assert user_parts[1][1:] == ["also include this"]
    assert "temporary" in user_parts[1][0].lower()
    assert "unless" in user_parts[1][0].lower()
    # The folded-in request is notified on the shared event stream (id +
    # content), and both request subscriptions observe the response events.
    async with asyncio.timeout(1):
        while True:
            msg = (await anext(ev_stream)).event
            if (
                isinstance(msg, MessagePublishedEvent)
                and msg.record.root.content == "also include this"
            ):
                break
    await ev_stream.aclose()
    assert msg.record.root.id
    assert any(
        isinstance(event, AssistantCompleted)
        and any(
            isinstance(part, TextPart) and part.text == "handled both requests"
            for part in event.message.parts
        )
        for event in second_events
    )
    assert any(
        isinstance(event, AssistantCompleted)
        and any(
            isinstance(part, TextPart) and part.text == "handled both requests"
            for part in event.message.parts
        )
        for event in first_events
    )










@pytest.mark.asyncio
async def test_typed_task_stop_is_idempotent(
    client: httpx.AsyncClient,
    http_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr("XBotv2.jobs.impl.shell.run_shell_command", run)
    await client.post(
        "/sessions", json={"session_id": "task-stop", "thread_id": "t"}
    )
    ctx = await http_app.state.manager.locate("task-stop", "t")
    job_id = await _start_background_shell(ctx, "sleep forever")
    await asyncio.sleep(0)

    busy_fork = await client.post("/sessions/task-stop/fork")
    first = await client.post(
        f"/sessions/task-stop/threads/t/jobs/{job_id}/stop"
    )
    second = await client.post(
        f"/sessions/task-stop/threads/t/jobs/{job_id}/stop"
    )

    assert busy_fork.status_code == 409
    assert busy_fork.json()["code"] == "thread_busy"
    assert first.status_code == 200
    assert first.json()["matched_count"] == 1
    assert first.json()["jobs"][0]["state"] == "cancelled_running"
    assert second.status_code == 200
    assert second.json()["jobs"][0]["state"] == "cancelled_running"


@pytest.mark.asyncio
async def test_jobs_command_lists_stops_and_reports_unknown_job(
    http_app,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()

    async def run(*_args: object, **_kwargs: object) -> str:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("XBotv2.jobs.impl.shell.run_shell_command", run)
    await client.post(
        "/sessions", json={"session_id": "jobs-command", "thread_id": "t"}
    )
    ctx = await http_app.state.manager.locate("jobs-command", "t")
    job_id = await _start_background_shell(
        ctx,
        "wait for command stop",
    )
    await asyncio.wait_for(started.wait(), timeout=1)

    listed = await client.post(
        "/sessions/jobs-command/threads/t/commands",
        json={"raw": "/jobs ps"},
    )
    assert listed.status_code == 200
    assert listed.json()["data"]["status"] == "ok"
    assert job_id in listed.json()["data"]["message"]
    assert "running" in listed.json()["data"]["message"]

    stopped = await client.post(
        "/sessions/jobs-command/threads/t/commands",
        json={"raw": f"/jobs stop {job_id}"},
    )
    assert stopped.status_code == 200
    assert stopped.json()["data"]["status"] == "ok"
    job = ctx.jobs.get_or_none(job_id)
    assert job is not None
    assert job.status == "cancelled_running"

    unknown = await client.post(
        "/sessions/jobs-command/threads/t/commands",
        json={"raw": "/jobs stop missing-job"},
    )
    assert unknown.status_code == 200
    assert unknown.json()["data"]["status"] == "error"
    assert "Unknown job" in unknown.json()["data"]["message"]




@pytest.mark.asyncio
async def test_session_close_preserves_passive_inbox_for_the_next_turn(http_app) -> None:
    llm = MockLLM(responses=[{"content": "seeded"}, {"content": "resumed input"}])
    ctx = await http_app.state.manager.open_session(
        session_id="fold-resume",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    await _drain_stream(_runtime_command(ctx, "seed history", "seed-request"))
    await ctx.require(AGENT_LOOP).submit_input(
        InboxItem(
            id="f-1",
            target=InboxTarget.NEXT_STEP,
            input=RuntimeInput(
                source="test",
                event="completion",
                content="accepted during tool",
            ),
        ),
        wake=False,
    )

    await http_app.state.manager.close_session(
        "fold-resume", reason="client_disconnected"
    )
    resumed = await http_app.state.manager.open_session(
        session_id="fold-resume",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        mode="resume",
        no_plugins=True,
        llm_override=llm,
    )

    assert [item.message_id for item in resumed.require(AGENT_LOOP).pending_inputs()] == ["f-1"]
    assert not resumed.require(AGENT_LOOP).busy
    assert llm.call_count == 1
    await asyncio.wait_for(
        _drain_stream(_runtime_command(resumed, "continue", "continue-request")), timeout=5,
    )
    records = await http_app.state.test_context.require(ARCHIVE).surface("fold-resume", "t")
    assert sum(isinstance(item, RuntimeNoticeMessage) and item.id == "f-1" for item in records) == 1
    assert not resumed.require(AGENT_LOOP).pending_inputs()


@pytest.mark.asyncio
async def test_resume_active_session_attaches_without_rebuilding(http_app) -> None:
    llm = MockLLM(responses=[{"content": "unused"}])
    runtime = await http_app.state.manager.open_session(
        session_id="active-attach",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )

    attached = await http_app.state.manager.open_session(
        session_id="active-attach",
        thread_id="t",
        provider_name="different-request-does-not-reconfigure",
        workspace_root=None,
        mode="resume",
        no_plugins=True,
    )

    assert attached is runtime
    assert str(attached.require(THREAD_INFO).workspace_root) == str(http_app.state.paths.data_dir)




@pytest.mark.asyncio
async def test_workspace_sse_updates_and_replays_across_http_clients(http_app) -> None:
    """A resource commit reaches another client and remains cursor-replayable."""
    import socket
    import threading

    import uvicorn

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        http_app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        ws="none",
    ))
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()
    base_url = f"http://127.0.0.1:{port}"

    async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as probe:
        for _ in range(50):
            try:
                if (await probe.get("/health")).status_code == 200:
                    break
            except httpx.RequestError:
                await asyncio.sleep(0.1)
        else:
            raise RuntimeError("uvicorn server failed to start")

    try:
        async with (
            httpx.AsyncClient(base_url=base_url, timeout=5.0) as stream_client,
            httpx.AsyncClient(base_url=base_url, timeout=5.0) as mutation_client,
        ):
            cursor = (await mutation_client.get("/sessions")).json()["event_cursor"]
            async with stream_client.stream(
                "GET", f"/workspaces/events?after={cursor}"
            ) as response:
                assert response.status_code == 200
                created = await mutation_client.post(
                    "/sessions",
                    json={"session_id": "host-sync", "thread_id": "main"},
                )
                assert created.status_code == 200
                submitted = await mutation_client.post(
                    "/sessions/host-sync/threads/main/messages",
                    json={
                        "content": "Make this session durable",
                        "request_id": "host-sync-1",
                    },
                )
                assert submitted.status_code == 202
                live = await _read_workspace_frames(
                    response,
                    {"catalog/session-added", "catalog/workspace-changed"},
                )

            async with stream_client.stream(
                "GET", f"/workspaces/events?after={cursor}"
            ) as response:
                replayed = await _read_workspace_frames(
                    response,
                    {"catalog/session-added", "catalog/workspace-changed"},
                )

            workspaces = (await mutation_client.get("/workspaces")).json()["items"]
            workspace = next(
                item for item in workspaces
                if item["workspace_id"]
                == live["catalog/workspace-changed"]["payload"]["workspace"]["workspace_id"]
            )
            members = await mutation_client.get(
                f"/workspaces/{workspace['workspace_id']}/sessions"
            )
            members.raise_for_status()
    finally:
        server.should_exit = True
        server_thread.join(timeout=3.0)

    assert live["catalog/session-added"]["payload"]["session"]["session_id"] == "host-sync"
    assert members.json()["sessions"][0]["session_id"] == "host-sync"
    assert {
        event_type: frame["sequence"] for event_type, frame in replayed.items()
    } == {
        event_type: frame["sequence"] for event_type, frame in live.items()
    }


async def _read_workspace_frames(
    response: httpx.Response,
    expected_types: set[str],
) -> dict[str, dict[str, Any]]:
    frames: dict[str, dict[str, Any]] = {}
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        frame = json.loads(line.removeprefix("data:").strip())
        if frame["kind"] in expected_types:
            frames[frame["kind"]] = frame
        if frames.keys() >= expected_types:
            return frames
    raise AssertionError(
        f"Workspace stream ended before frames arrived: {sorted(frames)}"
    )


@pytest.mark.asyncio
async def test_http_interrupt_when_idle_returns_no_op(
    client: httpx.AsyncClient,
) -> None:
    """``POST /sessions/{sid}/interrupt`` with no turn in flight is a
    no-op success — pressing ESC on the TUI should never 4xx."""

    open_resp = await client.post(
        "/sessions", json={"session_id": "idle", "thread_id": "t"}
    )
    assert open_resp.status_code == 200

    response = await client.post("/sessions/idle/threads/t/interrupt")
    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == "idle"
    assert body["cancelled"] is False
    assert body["status"] == "idle"


@asynccontextmanager
async def _real_client(
    tmp_path: Path,
    *,
    llm: MockLLM,
    sandbox_enabled: bool,
    timeout: float = 30.0,
    no_plugins: bool = True,
    plugin_overlays: tuple[dict[str, Any], ...] = (),
    initial_runtime_event: BaseModel | None = None,
) -> AsyncIterator[tuple[XBotClient, str, str]]:
    """A real local HTTP server and a connected ``XBotClient``.

    Yields ``(client, session_id, thread_id)``. The default request timeout is
    generous: ``open_session`` cold-starts a full XBot application, which can
    exceed a 100 ms client budget under load; 30 s matches the production client.
    """
    import uvicorn

    data_dir = tmp_path / "data"
    config_dir = data_dir / "config"
    config_dir.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    plugin_configs = [
        {
            "id": "llm",
            "name": "llm",
            "config": {
                "default_provider": "default",
                "providers": {
                    "default": {
                        "protocol": "openai",
                        "base_url": "http://test",
                        "api_key": "test",
                        "default_model": "test",
                        "models": [
                            {
                                "model": "test",
                                "max_context_tokens": 4096,
                                "max_output_tokens": 1024,
                            },
                        ],
                    },
                },
            },
        },
        {
            "id": "config",
            "name": "config",
            "config": {
                "user": {
                    "user_id": "test",
                    "user_name": "Tester",
                    "platform": "tui",
                    "session_type": "interactive",
                },
            },
        },
        {
            "id": "sandbox",
            "name": "sandbox",
            "config": {
                "enabled": sandbox_enabled,
            },
        },
        {
            "id": "permissions",
            "name": "permissions",
            "config": {
                "default_decision": "allow",
                "rules": [
                    {
                        "tool_pattern": tool,
                        "param_patterns": {},
                        "decision": "ask",
                    }
                    for tool in ("read", "ask_user", "request_access", "edit")
                ],
            },
        },
    ]
    plugin_configs.extend(plugin_overlays)
    (config_dir / "plugins.yaml").write_text(
        yaml.safe_dump(
            plugin_configs,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    application = await open_runtime(
        paths=RuntimePaths.from_data_dir(data_dir),
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "provider_name": "default", "workspace_root": str(workspace), "no_plugins": no_plugins,
        }}]),
    )
    app = application.server
    application.require(LLM).unregister("openai")
    application.require(LLM).register("openai", lambda *_: llm)

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            ws="none",
        )
    )
    serving = asyncio.create_task(server.serve(), name="http-integration-server")
    client: XBotClient | None = None
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if serving.done():
                    await serving
                    raise RuntimeError("uvicorn exited before startup")
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        client = XBotClient(base_url, timeout=timeout)
        client.test_context = application
        await client.open_session(
            session_id="default",
            thread_id="main",
            workspace_root=str(workspace),
            mode="new",
        )
        if initial_runtime_event is not None:
            runtime = await application.sessions.locate("default", "main")
            await runtime.emit(
                RUNTIME_EVENT,
                RuntimeEvent(event=initial_runtime_event),
            )
        yield client, "default", "main"
    finally:
        try:
            if client is not None:
                await client.close()
        finally:
            server.should_exit = True
            try:
                await asyncio.wait_for(serving, timeout=10)
            finally:
                await application.root.close()


@pytest.mark.asyncio
async def test_real_http_stream_forwards_external_plugin_runtime_event(tmp_path: Path) -> None:
    class WeatherNotice(BaseModel):
        kind: Literal["weather_notice"] = "weather_notice"
        city: str
        temperatures: list[int]

    async with _real_client(
        tmp_path,
        llm=MockLLM(responses=[]),
        sandbox_enabled=False,
        initial_runtime_event=WeatherNotice(
            city="Hangzhou",
            temperatures=[19, 23],
        ),
    ) as (client, session_id, thread_id):
        frames = []
        async with asyncio.timeout(10):
            async for frame in client.stream_events(
                session_id, thread_id, after=0,
            ):
                frames.append(frame)
                if frame.kind == "weather_notice":
                    break

        notice = next(frame for frame in frames if frame.kind == "weather_notice")
        assert notice.payload == {
            "city": "Hangzhou",
            "temperatures": [19, 23],
        }


@pytest.mark.asyncio
async def test_real_http_stream_uses_provider_resources_on_the_owning_loop(tmp_path):
    from XBotv2.core.api.stream import TextDelta

    response_ready = asyncio.get_running_loop().create_future()

    class GatedProvider(MockLLM):
        async def _astream_once(self, request):
            yield TextDelta(text="waiting for resource")
            await response_ready
            async for event in super()._astream_once(request):
                yield event

    provider = GatedProvider(responses=[{"content": "resource completed"}])
    async with _real_client(
        tmp_path, llm=provider, sandbox_enabled=False,
    ) as (client, session_id, thread_id):
        await client.send_message(session_id, thread_id, "continue", request_id="loop-resource")
        frames = []
        async with asyncio.timeout(10):
            async for frame in client.stream_events(session_id, thread_id, after=0):
                frames.append(frame)
                if frame.kind == "assistant_text_delta" and not response_ready.done():
                    response_ready.set_result(None)
                if frame.kind == "turn_ended":
                    break
        assert not [frame for frame in frames if frame.kind == "error"]
        history = await client.list_messages(session_id, thread_id)
        assert history.items[-1].content == "resource completed"




@pytest.mark.asyncio
async def test_real_http_timing_and_usage_are_identical_across_live_history_and_resume(
    tmp_path: Path,
) -> None:
    """One canonical exchange feeds SSE, history, stats, usage, and resume."""
    llm = MockLLM(responses=[
        {
            "tool_calls": [{
                "id": "timing-shell",
                "name": "shell",
                "args": {"command": "printf timing-tool"},
            }],
            "usage_metadata": {"input_tokens": 2, "output_tokens": 1},
        },
        {
            "content": "alpha beta",
            "chunks": ["alpha ", "beta"],
            "chunk_delay_ms": 10,
            "usage_metadata": {
                "input_tokens": 13,
                "output_tokens": 7,
                "cache_read_input_tokens": 5,
                "cache_creation_input_tokens": 3,
                "prompt_cache_write_tokens": 2,
            },
        },
    ])
    async with _real_client(
        tmp_path,
        llm=llm,
        sandbox_enabled=False,
    ) as (client, session_id, thread_id):
        submitted = asyncio.create_task(client.send_message(
            session_id,
            thread_id,
            "measure this turn",
            request_id="timing-turn",
        ))
        live = []
        async with asyncio.timeout(5):
            async for event in client.stream_events(
                session_id,
                thread_id,
                after=0,
            ):
                live.append(event)
                if event.kind == "turn_ended":
                    break
        await submitted

        assistant_events = [
            event for event in live if event.kind == "assistant_completed"
        ]
        assert len(assistant_events) == 2
        live_timing = assistant_events[-1].payload["timing"]
        assert live_timing["total_ms"] >= live_timing["first_delta_ms"] > 0
        tool_event = next(event for event in live if event.kind == "tool_completed")

        history = await client.list_messages(session_id, thread_id)
        assistants = [
            item for item in history.items if isinstance(item, AssistantRecord)
        ]
        assert len(assistants) == 2
        assistant = assistants[-1]
        assert assistant.timing.model_dump(mode="json") == live_timing
        tool = next(item for item in history.items if isinstance(item, ToolRecord))
        assert tool.timing.model_dump(mode="json") == tool_event.payload["timing"]

        active = await client.get_thread(session_id, thread_id)
        timing = assistant.timing
        assert active.session_stats.turns == 1
        assert active.session_stats.steps == 2
        assert active.session_stats.llm_ms == round(
            sum(item.timing.total_ms for item in assistants), 3
        )
        assert active.session_stats.tool_ms == tool.timing.duration_ms
        assert active.session_stats.ttft_ms == timing.first_delta_ms
        assert active.session_stats.ttft_steps == 1
        assert active.session_stats.decode_ms == timing.decode_ms
        assert active.session_stats.decode_tokens == 7
        assert active.usage.total_counters == TokenCounters(
            input=15,
            output=8,
            cache_read=5,
            cache_create=3,
            prompt_cache_write=2,
        )

        await client.close_thread(session_id, thread_id)
        inactive = await client.get_thread(session_id, thread_id)
        assert inactive.session_stats == active.session_stats
        assert inactive.usage == active.usage

        reopened = await client.open_session(
            session_id=session_id,
            thread_id=thread_id,
            mode="resume",
        )
        assert reopened.data.history.items == history.items
        resumed = await client.get_thread(session_id, thread_id)
        assert resumed.session_stats == active.session_stats
        assert resumed.usage == active.usage


@pytest.mark.asyncio
async def test_real_http_filesystem_permission_wait_does_not_read_timeout(
    tmp_path: Path,
) -> None:
    """Real socket SSE must stay open while a permission request waits.

    This reproduces the user's pending ``filesystem_list`` case: the tool
    reaches ``permission_request`` and waits for the TUI.  The transport uses
    a tiny 0.1s default timeout; the permission provider waits longer than
    that. If SSE uses the regular read timeout, this test fails before the
    provider can answer and no ``tool_result`` is emitted.
    """

    workspace = tmp_path / "workspace"
    llm = MockLLM(responses=[
        {
            "content": "listing",
            "tool_calls": [
                {"name": "read", "args": {"path": ".", "mode": "list"}, "id": "call_list"},
            ],
        },
        {"content": "done"},
    ])
    async with _real_client(
        tmp_path,
        llm=llm,
        sandbox_enabled=True,
    ) as (client, session_id, thread_id):
        (workspace / "hello.txt").write_text("hello", encoding="utf-8")

        events = []
        submitted = asyncio.create_task(
            client.send_message(session_id, thread_id, "list workspace", request_id="perm")
        )
        async for frame in client.stream_events(session_id, thread_id):
            events.append(frame)
            if frame.kind == "permission_request":
                await asyncio.sleep(0.2)
                await client.respond_permission(
                    session_id,
                    thread_id,
                    request_id=frame.payload["interaction_id"],
                    decision="allow",
                )
            if frame.kind == "turn_ended":
                break
        await submitted

    assert "permission_request" in [event.kind for event in events]
    assert any(
        event.kind == "tool_completed"
        and event.payload.get("kind") == "tool"
        and event.payload.get("call", {}).get("id") == "call_list"
        and event.payload.get("outcome", {}).get("kind") == "succeeded"
        for event in events
    ), [(event.kind, event.payload) for event in events]


@pytest.mark.asyncio
async def test_real_http_multi_tool_denial_preserves_batch_order_and_continues(
    tmp_path: Path,
) -> None:
    target = tmp_path / "workspace" / "denied.txt"
    source = tmp_path / "workspace" / "source.txt"
    llm = MockLLM(responses=[
        {
            "content": "writing",
            "tool_calls": [
                {
                    "name": "edit",
                    "args": {
                        "path": "denied.txt",
                        "mode": "write",
                        "content": "must not be written",
                    },
                    "id": "call-denied-write",
                },
                {
                    "name": "read",
                    "args": {"path": "source.txt", "mode": "utf8"},
                    "id": "call-read-source",
                },
            ],
        },
        {"content": "The write was denied; source content was read."},
    ])
    async with _real_client(
        tmp_path,
        llm=llm,
        sandbox_enabled=True,
    ) as (client, session_id, thread_id):
        source.write_text("source content", encoding="utf-8")
        events = []
        requested_interactions = []
        submitted = asyncio.create_task(client.send_message(
            session_id,
            thread_id,
            "write the file",
            request_id="deny-write",
        ))
        async for frame in client.stream_events(session_id, thread_id):
            events.append(frame)
            if frame.kind == "permission_request":
                interaction_id = frame.payload["interaction_id"]
                requested_interactions.append(interaction_id)
                decisions = {
                    "call-denied-write": "deny",
                    "call-read-source": "allow",
                }
                await client.respond_permission(
                    session_id,
                    thread_id,
                    request_id=interaction_id,
                    decision=decisions[frame.payload["subject"]["tool_call"]["id"]],
                )
            if frame.kind == "turn_ended":
                break
        await submitted

        recorded = [
            event for event in events
            if event.kind == "permission_response_recorded"
        ]
        tool_completions = [
            event for event in events
            if event.kind == "tool_completed"
            and event.payload["call"]["id"] in {
                "call-denied-write",
                "call-read-source",
            }
        ]
        assistant_completed = [
            event for event in events if event.kind == "assistant_completed"
        ]
        turn_ended = [event for event in events if event.kind == "turn_ended"]
        assert len(requested_interactions) == len(set(requested_interactions)) == 2
        assert len(recorded) == len(tool_completions) == 2
        assert len(assistant_completed) == 2
        assert len(turn_ended) == 1
        assert [
            (event.payload["interaction_id"], event.payload["approval"]["kind"])
            for event in recorded
        ] == [
            (requested_interactions[0], "denied"),
            (requested_interactions[1], "allowed"),
        ]
        assert [
            (event.payload["call"]["id"], event.payload["outcome"]["kind"])
            for event in tool_completions
        ] == [
            ("call-denied-write", "denied"),
            ("call-read-source", "succeeded"),
        ]
        assert [event.payload["content"] for event in assistant_completed] == [
            "writing",
            "The write was denied; source content was read.",
        ]
        assert events.index(assistant_completed[0]) < events.index(recorded[0])
        assert events.index(recorded[0]) < events.index(tool_completions[0])
        assert events.index(tool_completions[0]) < events.index(recorded[1])
        assert events.index(recorded[1]) < events.index(tool_completions[1])
        assert events.index(tool_completions[1]) < events.index(assistant_completed[1])
        assert events.index(assistant_completed[1]) < events.index(turn_ended[0])
        page = await client.list_messages(session_id, thread_id)
        assert [record.kind for record in page.items] == [
            "human_input", "assistant", "tool", "tool", "assistant",
        ]
        assert all(isinstance(record, ToolRecord) for record in page.items[2:4])
        denied_record = page.items[2]
        read_record = page.items[3]
        assert isinstance(denied_record, ToolRecord)
        assert denied_record.call.id == "call-denied-write"
        assert isinstance(denied_record.outcome, ToolDenied)
        assert isinstance(read_record, ToolRecord)
        assert read_record.call.id == "call-read-source"
        assert isinstance(read_record.outcome, ToolSucceeded)
        assert "source content" in "".join(
            part.text for part in read_record.outcome.output.parts
        )
        assert not target.exists()


@pytest.mark.asyncio
async def test_real_http_interrupt_while_permission_waits(
    tmp_path: Path,
) -> None:
    llm = MockLLM(responses=[
        {
            "content": "listing",
            "tool_calls": [
                {"name": "read", "args": {"path": ".", "mode": "list"}, "id": "call_wait"},
            ],
        },
    ])
    async with _real_client(
        tmp_path,
        llm=llm,
        sandbox_enabled=True,
    ) as (client, session_id, thread_id):
        async def collect_events() -> list[dict[str, Any]]:
            collected = []
            submitted = asyncio.create_task(
                client.send_message(session_id, thread_id, "list workspace", request_id="wait")
            )
            async for frame in client.stream_events(session_id, thread_id):
                collected.append(frame)
                if frame.kind == "permission_request":
                    response = await client.interrupt(session_id, thread_id)
                    assert response.cancelled is True
                if frame.kind == "turn_ended":
                    break
            await submitted
            return collected

        events = await asyncio.wait_for(collect_events(), timeout=5.0)
        request = next(
            event for event in events if event.kind == "permission_request"
        )
        with pytest.raises(RuntimeError, match="interaction_no_longer_pending"):
            await client.respond_permission(
                session_id,
                thread_id,
                request_id=request.payload["interaction_id"],
                decision="allow",
            )
        page = await client.list_messages(session_id, thread_id)

    event_types = [event.kind for event in events]
    assert "permission_request" in event_types
    assert "permission_response_recorded" not in event_types
    assert "turn_ended" in event_types
    ended = next(event for event in events if event.kind == "turn_ended")
    assert ended.payload["outcome"]["kind"] == "cancelled"
    cancelled_result = next(
        event
        for event in events
        if event.kind == "tool_completed"
        and event.payload.get("call", {}).get("id") == "call_wait"
    )
    assert cancelled_result.payload["outcome"]["kind"] == "cancelled"
    assert event_types.index("tool_completed") < event_types.index("turn_ended")
    assert [record.kind for record in page.items] == [
        "human_input", "assistant", "tool",
    ]
    cancelled_record = page.items[-1]
    assert isinstance(cancelled_record, ToolRecord)
    assert cancelled_record.call.id == "call_wait"
    assert isinstance(cancelled_record.outcome, ToolCancelled)


@pytest.mark.asyncio
async def test_real_http_interrupt_while_ask_user_waits(tmp_path: Path) -> None:
    llm = MockLLM(responses=[
        {
            "content": "asking",
            "tool_calls": [
                {
                    "name": "ask_user",
                    "args": {
                        "question": "Continue?",
                        "options": [
                            {"label": "yes", "description": "Continue."},
                            {"label": "no", "description": "Stop."},
                        ],
                    },
                    "id": "call_wait",
                },
            ],
        },
    ])

    async with _real_client(
        tmp_path,
        llm=llm,
        sandbox_enabled=False,
    ) as (client, session_id, thread_id):
        events = []
        submitted = asyncio.create_task(
            client.send_message(session_id, thread_id, "ask before continuing", request_id="ask")
        )
        async for frame in client.stream_events(session_id, thread_id):
            events.append(frame)
            if frame.kind == "permission_request":
                await client.respond_permission(
                    session_id,
                    thread_id,
                    request_id=frame.payload["interaction_id"],
                    decision="allow",
                )
            elif frame.kind == "user_input_required":
                response = await client.interrupt(session_id, thread_id)
                assert response.cancelled is True
            if frame.kind == "turn_ended":
                break
        await submitted

        request = next(
            event for event in events if event.kind == "user_input_required"
        )
        with pytest.raises(RuntimeError, match="interaction_no_longer_pending"):
            await client.respond_user_input(
                session_id,
                thread_id,
                request_id=request.payload["interaction_id"],
                answer="yes",
            )
        page = await client.list_messages(session_id, thread_id)

    event_types = [event.kind for event in events]
    assert "user_input_required" in event_types
    assert event_types.count("permission_response_recorded") == 1
    assert "user_input_recorded" not in event_types
    assert "turn_ended" in event_types
    ended = next(event for event in events if event.kind == "turn_ended")
    assert ended.payload["outcome"]["kind"] == "cancelled"
    cancelled_result = next(
        event
        for event in events
        if event.kind == "tool_completed"
        and event.payload.get("call", {}).get("id") == "call_wait"
    )
    assert cancelled_result.payload["outcome"]["kind"] == "cancelled"
    assert event_types.index("tool_completed") < event_types.index("turn_ended")
    assert [record.kind for record in page.items] == [
        "human_input", "assistant", "tool",
    ]
    cancelled_record = page.items[-1]
    assert isinstance(cancelled_record, ToolRecord)
    assert cancelled_record.call.id == "call_wait"
    assert isinstance(cancelled_record.outcome, ToolCancelled)


@pytest.mark.asyncio
async def test_real_http_ask_user_timeout_is_recorded_and_turn_continues(
    tmp_path: Path,
) -> None:
    llm = MockLLM(responses=[
        {
            "content": "asking",
            "tool_calls": [{
                "name": "ask_user",
                "args": {
                    "question": "Continue?",
                    "options": [
                        {"label": "yes", "description": "Continue."},
                        {"label": "no", "description": "Stop."},
                    ],
                    "timeout_seconds": 0.05,
                },
                "id": "call_timeout",
            }],
        },
        {"content": "continued after timeout"},
    ])

    async with _real_client(
        tmp_path,
        llm=llm,
        sandbox_enabled=False,
    ) as (client, session_id, thread_id):
        events = []
        submitted = asyncio.create_task(client.send_message(
            session_id,
            thread_id,
            "ask with a deadline",
            request_id="ask-timeout",
        ))
        async for frame in client.stream_events(session_id, thread_id, after=0):
            events.append(frame)
            if frame.kind == "permission_request":
                await client.respond_permission(
                    session_id,
                    thread_id,
                    request_id=frame.payload["interaction_id"],
                    decision="allow",
                )
            if frame.kind == "turn_ended":
                break
        await submitted
        page = await client.list_messages(session_id, thread_id)

    recorded = next(
        event for event in events if event.kind == "user_input_recorded"
    )
    assert recorded.payload["interaction_id"] == next(event.payload["interaction_id"] for event in events if event.kind == "user_input_required")
    assert recorded.payload["resolution"] == {
        "kind": "timeout",
        "reason": "timeout",
    }
    completed = next(
        event
        for event in events
        if event.kind == "tool_completed"
        and event.payload["call"]["id"] == "call_timeout"
    )
    assert completed.payload["outcome"]["kind"] == "failed"
    assert completed.payload["outcome"]["error"]["code"] == "interaction_not_answered"
    assert any(
        event.kind == "assistant_completed"
        and event.payload["content"] == "continued after timeout"
        for event in events
    )
    assert [record.kind for record in page.items] == [
        "human_input", "assistant", "tool", "assistant",
    ]
    timed_out = page.items[2]
    assert isinstance(timed_out, ToolRecord)
    assert timed_out.outcome.kind == "failed"
    assert timed_out.outcome.error.code == "interaction_not_answered"


@pytest.mark.asyncio
async def test_real_http_open_session_replays_an_unanswered_interaction(
    tmp_path: Path,
) -> None:
    """A resumed session returns the question its client never answered.

    The request otherwise exists only in the bounded event-replay window, so a
    client that reloads or reconnects would lose the dialog and the turn would
    look stuck.
    """
    llm = MockLLM(responses=[
        {
            "content": "asking",
            "tool_calls": [
                {
                    "name": "ask_user",
                    "args": {
                        "question": "Continue?",
                        "options": [
                            {"label": "continue", "description": "Keep working."},
                            {"label": "stop", "description": "Stop now."},
                        ],
                    },
                    "id": "call_ask",
                },
            ],
        },
        {"content": "continued"},
    ])

    async with _real_client(
        tmp_path,
        llm=llm,
        sandbox_enabled=False,
    ) as (client, session_id, thread_id):
        events = []
        submitted = asyncio.create_task(
            client.send_message(session_id, thread_id, "ask before continuing", request_id="ask")
        )
        request_id = ""

        async def wait_for_question() -> None:
            nonlocal request_id
            async for frame in client.stream_events(session_id, thread_id):
                events.append(frame)
                if frame.kind == "permission_request":
                    # The configured policy asks before `ask_user` runs.
                    await client.respond_permission(
                        session_id,
                        thread_id,
                        request_id=frame.payload["interaction_id"],
                        decision="allow",
                    )
                elif frame.kind == "user_input_required":
                    request_id = str(frame.payload["interaction_id"])
                    return

        try:
            await asyncio.wait_for(wait_for_question(), timeout=20.0)
        except TimeoutError:
            pytest.fail(f"wait_for_question timed out; events={events!r}")

        assert request_id
        snapshot_response = await asyncio.wait_for(
            client.open_session(
                session_id=session_id,
                thread_id=thread_id,
                mode="resume",
            ),
            timeout=20.0,
        )
        snapshot = snapshot_response.data
        pending = snapshot.pending_interactions
        assert [item["kind"] for item in pending] == ["user_input_required"]
        assert pending[0]["interaction_id"] == request_id
        assert pending[0]["question"] == "Continue?"
        assert pending[0]["resume_supported"] is False

        await client.respond_user_input(
            session_id, thread_id, request_id=request_id, answer="continue"
        )
        with pytest.raises(RuntimeError, match="interaction_no_longer_pending"):
            await client.respond_user_input(
                session_id, thread_id, request_id=request_id, answer="stop"
            )

        reconnected_events = []

        async def wait_for_turn_end() -> None:
            async for frame in client.stream_events(
                session_id, thread_id, after=snapshot.event_cursor
            ):
                events.append(frame)
                reconnected_events.append(frame)
                if frame.kind == "turn_ended":
                    return

        try:
            await asyncio.wait_for(wait_for_turn_end(), timeout=20.0)
        except TimeoutError:
            pytest.fail(f"wait_for_turn_end timed out; events={events!r}")
        await submitted

        recorded = [
            event for event in reconnected_events
            if event.kind == "user_input_recorded"
        ]
        tool_completed = [
            event for event in reconnected_events
            if event.kind == "tool_completed"
            and event.payload["call"]["id"] == "call_ask"
        ]
        assistant_completed = [
            event for event in reconnected_events
            if event.kind == "assistant_completed"
        ]
        turn_ended = [
            event for event in reconnected_events
            if event.kind == "turn_ended"
        ]
        assert len(recorded) == len(tool_completed) == 1
        assert len(assistant_completed) == len(turn_ended) == 1
        assert recorded[0].payload["interaction_id"] == request_id
        assert recorded[0].payload["resolution"] == {
            "kind": "answered",
            "answer": "continue",
        }
        assert assistant_completed[0].payload["content"] == "continued"
        assert reconnected_events.index(recorded[0]) < reconnected_events.index(
            tool_completed[0]
        ) < reconnected_events.index(assistant_completed[0]) < reconnected_events.index(
            turn_ended[0]
        )
        page = await client.list_messages(session_id, thread_id)
        assert [record.kind for record in page.items] == [
            "human_input",
            "assistant",
            "tool",
            "assistant",
        ]
        assert page.items[0].content == "ask before continuing"
        assert page.items[1].content == "asking"
        assert isinstance(page.items[2], ToolRecord)
        assert page.items[2].call.id == "call_ask"
        assert isinstance(page.items[2].outcome, ToolSucceeded)
        assert "continue" in "".join(
            part.text for part in page.items[2].outcome.output.parts
        )
        assert page.items[3].content == "continued"

    assert "user_input_required" in [event.kind for event in events]
    assert "turn_ended" in [event.kind for event in events]


@pytest.mark.asyncio
async def test_real_http_ask_user_round_trip(tmp_path: Path) -> None:
    llm = MockLLM(responses=[
        {
            "content": "asking",
            "tool_calls": [
                {
                    "name": "ask_user",
                    "args": {
                        "question": "Continue?",
                        "options": [
                            {"label": "continue", "description": "Keep working."},
                            {"label": "stop", "description": "Stop now."},
                        ],
                    },
                    "id": "call_ask",
                },
            ],
        },
        {"content": "continued"},
    ])
    seen_payloads = []
    seen_permissions = []

    async with _real_client(
        tmp_path,
        llm=llm,
        sandbox_enabled=False,
    ) as (client, session_id, thread_id):

        async def collect_events() -> list[Any]:
            collected = []
            submitted = asyncio.create_task(
                client.send_message(session_id, thread_id, "ask before continuing", request_id="ask")
            )
            async for frame in client.stream_events(session_id, thread_id):
                collected.append(frame)
                if frame.kind == "permission_request":
                    seen_permissions.append(frame.payload)
                    await client.respond_permission(
                        session_id,
                        thread_id,
                        request_id=frame.payload["interaction_id"],
                        decision="allow",
                    )
                elif frame.kind == "user_input_required":
                    seen_payloads.append(frame.payload)
                    await asyncio.sleep(0.2)
                    await client.respond_user_input(
                        session_id,
                        thread_id,
                        request_id=frame.payload["interaction_id"],
                        answer="continue",
                    )
                if frame.kind == "turn_ended":
                    break
            await submitted
            return collected

        try:
            events = await asyncio.wait_for(collect_events(), timeout=5.0)
        except TimeoutError:
            pytest.fail(
                f"ask_user stream did not finish; provider payloads={seen_payloads!r}"
            )

    assert len(seen_permissions) == 1
    assert seen_permissions[0]["subject"]["tool_call"]["id"] == "call_ask"
    assert len(seen_payloads) == 1
    assert seen_payloads[0]["tool_call_id"] == "call_ask"
    assert seen_payloads[0]["interaction_id"] != seen_permissions[0]["interaction_id"]
    assert seen_payloads[0]["question"] == "Continue?"
    assert seen_payloads[0]["options"] == [
        {"label": "continue", "description": "Keep working."},
        {"label": "stop", "description": "Stop now."},
    ]
    assert any(event.kind == "user_input_recorded" for event in events)
    assert any(
        event.kind == "tool_completed"
        and event.payload.get("call", {}).get("id") == "call_ask"
        and event.payload.get("outcome", {}).get("kind") == "succeeded"
        for event in events
    )
    assert any(
        event.kind == "assistant_completed"
        and event.payload.get("content") == "continued"
        for event in events
    )


# ------------------------------------------------------------------
# Skills + MCP integration (server-side)
# ------------------------------------------------------------------


@pytest_asyncio.fixture
async def skills_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A FastAPI app with plugins enabled and skills discoverable."""
    data_dir = tmp_path / "data"
    (data_dir / "config").mkdir(parents=True)
    (data_dir / "config" / "plugins.yaml").write_text(
        yaml.safe_dump([
            {
                "id": "llm",
                "name": "llm",
                "config": {
                    "default_provider": "default",
                    "providers": {
                        "default": {
                            "protocol": "openai",
                            "base_url": "http://test",
                            "api_key": "test",
                            "default_model": "test",
                            "models": [
                                {
                                    "model": "test",
                                    "max_context_tokens": 4096,
                                    "max_output_tokens": 1024,
                                },
                            ],
                        },
                    },
                },
            },
            {
                "id": "config",
                "name": "config",
                "config": {
                    "user": {
                        "user_id": "test",
                        "user_name": "Tester",
                        "platform": "tui",
                        "session_type": "interactive",
                    },
                },
            },
            {
                "id": "sandbox",
                "name": "sandbox",
                "config": {"enabled": False},
            },
            {
                "id": "permissions",
                "name": "permissions",
                "config": {
                    "default_decision": "allow",
                    "rules": [
                        {
                            "tool_pattern": tool,
                            "param_patterns": {},
                            "decision": "ask",
                        }
                        for tool in ("ask_user", "request_access", "edit")
                    ],
                },
            },
        ], sort_keys=False),
        encoding="utf-8",
    )

    server = await open_runtime(
        paths=RuntimePaths.from_data_dir(data_dir),
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "provider_name": "default", "workspace_root": str(tmp_path), "no_plugins": False,
        }}]),
    )
    app = server.server
    app.state.test_context = server
    app.state.manager = server.sessions
    app.state.paths = server.runtime_paths
    app.state.workspace_root = server.workspace_root
    server.require(LLM).unregister("openai")
    server.require(LLM).register("openai", lambda *_: MockLLM(responses=[{"content": "ok"}]))
    try:
        yield app
    finally:
        await server.close()


@pytest_asyncio.fixture
async def skills_client(skills_app) -> AsyncIterator[httpx.AsyncClient]:
    transport = ASGITransport(app=skills_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac






@pytest.mark.asyncio
async def test_http_server_commands_include_kind(
    skills_client: httpx.AsyncClient,
) -> None:
    """Server commands now include kind field."""
    await skills_client.post(
        "/sessions", json={"session_id": "command-kind", "thread_id": "t"}
    )
    resp = await skills_client.get(
        "/sessions/command-kind/threads/t/commands"
    )
    assert resp.status_code == 200
    body = resp.json()
    cmds = body.get("commands", [])
    assert len(cmds) >= 4  # status, provider, permission, sandbox
    kinds = {c.get("kind", "") for c in cmds}
    assert "server" in kinds


@pytest.mark.asyncio
@pytest.mark.parametrize("drop_response", [False, True])
async def test_http_compact_command_commits_history_and_streams_typed_events(
    tmp_path: Path, monkeypatch, drop_response,
) -> None:
    """The command, durable history, and real SSE event wire stay aligned."""
    llm = MockLLM(responses=(
        [{"content": f"answer {index}"} for index in range(5)]
        + [{"content": "summary of the earlier discussion"}] * 2
        + [{"content": "continued after compact"}] * 3
    ))
    async with _real_client(
        tmp_path,
        llm=llm,
        sandbox_enabled=False,
        no_plugins=False,
        plugin_overlays=(
            {
                "id": "compact",
                "name": "compact",
                "config": {"automatic": False, "keep_recent_turns": 4},
            },
        ),
    ) as (client, session_id, thread_id):
        commands = await client.list_commands(session_id, thread_id)
        compact = next(command for command in commands.commands if command.name == "compact")
        assert compact.kind == "server"
        assert compact.usage == "/compact"

        cursor = 0
        for index in range(5):
            submitted = asyncio.create_task(
                client.send_message(
                    session_id,
                    thread_id,
                    f"question {index}",
                    request_id=f"turn-{index}",
                )
            )
            turn_events = []
            async with asyncio.timeout(5):
                async for event in client.stream_events(
                    session_id, thread_id, after=cursor
                ):
                    turn_events.append(event)
                    cursor = max(cursor, event.sequence)
                    if event.kind == "turn_ended":
                        break
            await submitted
            assert any(event.kind == "assistant_completed" for event in turn_events)

        requests = []
        send = client._http.request

        async def lose_reply(method, path, **kwargs):
            response = await send(method, path, **kwargs)
            requests.append(response.request)
            if drop_response and method == "POST":
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            return response

        with monkeypatch.context() as patch:
            patch.setattr(client._http, "request", lose_reply)
            result = await client.run_command(session_id, thread_id, raw="/compact")
        assert [r.method for r in requests] == (["POST", "GET"] if drop_response else ["POST"])
        if drop_response:
            receipt = requests[0].headers["X-Command-Receipt"]
            assert requests[1].url.path.endswith("/results/" + receipt)
            wrong_thread = requests[1].url.path.replace(f"/threads/{thread_id}/", "/threads/other/")
            assert (await client._http.get(wrong_thread)).status_code == 404
        assert result.data.status == "ok", result.data.message
        assert result.data.effects == ("history", "thread")
        assert result.data.message.startswith("Replaced 2 messages")

        streamed = []
        async with asyncio.timeout(5):
            async for event in client.stream_events(
                session_id, thread_id, after=cursor
            ):
                streamed.append(event)
                cursor = max(cursor, event.sequence)
                if event.kind == "compaction_completed":
                    break

        started = next(event for event in streamed if event.kind == "compaction_started")
        completed = next(
            event for event in streamed if event.kind == "compaction_completed"
        )
        assert started.payload["reason"] == "manual"
        assert completed.payload["reason"] == "manual"
        assert completed.payload["metrics"]["messages_removed"] > 0
        summary = completed.payload["summary"]["summary"]
        assert "summary of the earlier discussion" in summary
        assert not any(event.kind == "compaction_failed" for event in streamed)

        history = await client.list_messages(session_id, thread_id)
        assert not [item for item in history.items if item.kind == "compaction_summary"]
        assert any(item.kind == "human_input" and item.content == "question 0" for item in history.items)
        persisted = await client.test_context.require(ARCHIVE).surface(session_id, thread_id)
        from XBotv2.core.api.messages import CompactionSummaryMessage
        summaries = [item for item in persisted if isinstance(item, CompactionSummaryMessage)]
        assert len(summaries) == 1
        assert "summary of the earlier discussion" in summaries[0].summary
        assert any(
            item.kind == "human_input" and item.content == "question 4"
            for item in history.items
        )
        before_followup = len(llm.request_history)
        await client.send_message(session_id, thread_id, "continue after compact", request_id="after-compact")
        async with asyncio.timeout(5):
            async for event in client.stream_events(session_id, thread_id, after=cursor):
                if event.kind == "turn_ended":
                    break
        assert any("summary of the earlier discussion" in "\n".join(part.text for message in request.messages for part in message.parts if isinstance(part, TextPart)) for request in llm.request_history[before_followup:])
        canonical = (await client.list_messages(session_id, thread_id)).items
        await client.close_session(session_id)
        await client.open_session(session_id=session_id, thread_id=thread_id, mode="resume")
        assert (await client.list_messages(session_id, thread_id)).items == canonical



def _goal_request_text(request) -> str:
    return "\n".join(
        part.text
        for message in request.messages
        for part in message.parts
        if isinstance(part, TextPart)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["complete", "blocked"])
async def test_goal_agent_tools_create_read_and_complete_real_state(
    skills_client: httpx.AsyncClient,
    skills_app,
    terminal_status: str,
) -> None:
    from XBotv2.core.api.stream import ModelCompleted
    from XBotv2.goal.api.models import BlockedGoal, CompleteGoal

    class GoalToolsLLM(MockLLM):
        phase = 0

        async def _astream_once(self, request):
            self._state.request_history.append(request)
            if not any(tool.name == "goal" for tool in request.tools):
                yield ModelCompleted(response=self.to_response({
                    "content": "Goal session",
                }))
                return
            self.phase += 1
            if self.phase == 1:
                response = {"tool_calls": [{
                    "id": "create", "name": "goal",
                    "args": {"action": "start", "objective": "verify the API"},
                }], "usage_metadata": {"input_tokens": 2, "output_tokens": 1}}
            elif self.phase == 2:
                response = {"tool_calls": [{
                    "id": "read", "name": "goal", "args": {"action": "snapshot"},
                }]}
            elif self.phase == 3:
                text = _goal_request_text(request)
                identity = re.findall(
                    r"Goal: ([a-f0-9]+) revision (\d+)", text
                )[-1]
                response = {"tool_calls": [{
                    "id": "stale", "name": "goal",
                    "args": {
                        "goal_id": identity[0],
                        "revision": int(identity[1]) + 1,
                        "action": "block" if terminal_status == "blocked" else "complete",
                        "reason": "Deliberately stale update.",
                    },
                }]}
            elif self.phase == 4:
                text = _goal_request_text(request)
                assert "Tool error [stale_goal]" in text
                assert "Goal id or revision is no longer current" in text
                identity = re.findall(
                    r"Goal: ([a-f0-9]+) revision (\d+)", text
                )[-1]
                response = {"tool_calls": [{
                    "id": "complete", "name": "goal",
                    "args": {
                        "goal_id": identity[0],
                        "revision": int(identity[1]),
                        "action": "block" if terminal_status == "blocked" else "complete",
                        "reason": "Verified by the requested checks.",
                    },
                }]}
            else:
                response = {"content": "Goal complete."}
            yield ModelCompleted(response=self.to_response(response))

    llm = GoalToolsLLM(responses=[])
    runtime = await skills_app.state.manager.open_session(
        session_id="goal-agent-tools", thread_id="t",
        provider_name="default", workspace_root=skills_app.state.workspace_root,
        no_plugins=False, llm_override=llm,
    )
    goal_service = runtime.require("goal")
    try:
        await _submit_turn(
            skills_client, skills_app, "goal-agent-tools", "t",
            {"content": "Keep working until the API is verified."},
        )
        snapshot = await goal_service.snapshot()
        expected_type = CompleteGoal if terminal_status == "complete" else BlockedGoal
        assert isinstance(snapshot.state, expected_type)
        messages = (
            await skills_client.get("/sessions/goal-agent-tools/threads/t/messages")
        ).json()["items"]
        assert [
            item["call"]["name"] for item in messages if item["kind"] == "tool"
        ] == ["goal"] * 4
        if terminal_status == "blocked":
            resumed = await skills_client.post(
                "/sessions/goal-agent-tools/threads/t/commands",
                json={"raw": "/goal resume"},
            )
            assert resumed.status_code == 200
            resumed_snapshot = await goal_service.snapshot()
            assert resumed_snapshot.state.kind == "active"
            assert resumed_snapshot.state.revision == snapshot.state.revision + 1
    finally:
        await skills_app.state.manager.close_session(
            "goal-agent-tools", reason="test_cleanup"
        )


@pytest.mark.asyncio
async def test_http_goal_continues_in_session_until_model_marks_it_complete(
    skills_client: httpx.AsyncClient,
    skills_app,
) -> None:
    from XBotv2.core.api.stream import ModelCompleted
    from XBotv2.goal.api.models import CompleteGoal

    class CompletingGoalLLM(MockLLM):
        async def _astream_once(self, request):
            self._state.request_history.append(request)
            call = len(self.request_history)
            if call in {1, 3}:
                goal_id, revision = re.findall(
                    r'goal_id="([a-f0-9]+)", revision=(\d+)', _goal_request_text(request),
                )[-1]
                if call == 1:
                    action = {"action": "checkpoint", "progress": "Initial checks passed.",
                              "next_action": "Verify the release result."}
                else:
                    action = {"action": "complete", "reason": "API verification passed."}
                response = {"tool_calls": [{
                    "id": f"goal-{action['action']}",
                    "name": "goal",
                    "args": {"goal_id": goal_id, "revision": int(revision), **action},
                }], "usage_metadata": {"input_tokens": 7, "output_tokens": 2}}
            else:
                response = {
                    "content": "Completion recorded.",
                    "usage_metadata": {"input_tokens": 5, "output_tokens": 1},
                }
            yield ModelCompleted(response=self.to_response(response))

    llm = CompletingGoalLLM(responses=[])
    runtime = await skills_app.state.manager.open_session(
        session_id="goal-same-session",
        thread_id="t",
        provider_name="default",
        workspace_root=skills_app.state.workspace_root,
        no_plugins=False,
        llm_override=llm,
    )
    events = runtime.require(THREAD_EVENTS).subscribe()
    try:
        created = await skills_client.post(
            "/sessions/goal-same-session/threads/t/commands",
            json={"raw": "/goal ship the API"},
        )
        assert created.status_code == 200
        goal_service = runtime.require("goal")
        ended = 0
        async with asyncio.timeout(5):
            while ended < 2:
                if _ends_turn((await anext(events)).event):
                    ended += 1
        async with asyncio.timeout(3):
            while runtime.require(AGENT_LOOP).busy:
                await asyncio.sleep(0)
        snapshot = await goal_service.snapshot()
        assert isinstance(snapshot.state, CompleteGoal)
        assert snapshot.state.reason == "API verification passed."
        assert snapshot.activation == "none"
        assert snapshot.state.stats.rounds_started == 2
        assert len(llm.request_history) == 4
        assert "Verify the release result." in _goal_request_text(llm.request_history[2])
        assert runtime.require(AGENT_LOOP).pending_input_count == 0
        assert snapshot.state.stats.input_tokens == 24
        assert snapshot.state.stats.output_tokens == 6
        assert snapshot.state.stats.tool_calls == 2
        terminal_stats = snapshot.state.stats
        usage_at_completion = runtime.require(USAGE).snapshot().total_counters
        await _submit_turn(
            skills_client,
            skills_app,
            "goal-same-session",
            "t",
            {"content": "unrelated follow-up"},
        )
        frozen = await goal_service.snapshot()
        assert frozen.state.stats == terminal_stats
        assert (
            runtime.require(USAGE).snapshot().total_counters
            != usage_at_completion
        )
    finally:
        await events.aclose()
        await skills_app.state.manager.close_session(
            "goal-same-session", reason="test_cleanup"
        )


@pytest.mark.asyncio
async def test_completed_todos_do_not_implicitly_complete_goal(
    skills_client: httpx.AsyncClient,
    skills_app,
) -> None:
    from XBotv2.core.api.stream import ModelCompleted
    from XBotv2.goal.api.models import ActiveGoal

    class TodoGoalLLM(MockLLM):
        async def _astream_once(self, request):
            self._state.request_history.append(request)
            call = len(self.request_history)
            if call == 1:
                response = {"tool_calls": [{
                    "id": "create-task", "name": "todo",
                    "args": {"action": "add", "subject": "verify API"},
                }]}
            elif call == 2:
                response = {"tool_calls": [{
                    "id": "complete-task", "name": "todo",
                    "args": {"action": "update", "id": "1", "status": "completed"},
                }]}
            else:
                response = {"content": "The checklist is complete."}
            yield ModelCompleted(response=self.to_response(response))

    llm = TodoGoalLLM(responses=[])
    runtime = await skills_app.state.manager.open_session(
        session_id="goal-todo-not-terminal", thread_id="t",
        provider_name="default", workspace_root=skills_app.state.workspace_root,
        no_plugins=False, llm_override=llm,
    )
    events = runtime.require(THREAD_EVENTS).subscribe()
    try:
        created = await skills_client.post(
            "/sessions/goal-todo-not-terminal/threads/t/commands",
            json={"raw": "/goal verify the API"},
        )
        assert created.status_code == 200
        async with asyncio.timeout(3):
            while not _ends_turn((await anext(events)).event):
                pass
        snapshot = await runtime.require("goal").snapshot()
        assert isinstance(snapshot.state, ActiveGoal)
        assert snapshot.activation == "armed"
        assert runtime.require(AGENT_LOOP).pending_input_count == 0
        todos = await skills_client.get(
            "/sessions/goal-todo-not-terminal/threads/t/todos"
        )
        assert todos.json()["tasks"] == []
        assert todos.json()["completed_count"] == 1
        completed = await skills_client.get(
            "/sessions/goal-todo-not-terminal/threads/t/todos/completed"
        )
        assert completed.json()["tasks"][0]["status"] == "completed"
    finally:
        await events.aclose()
        await skills_client.post(
            "/sessions/goal-todo-not-terminal/threads/t/interrupt"
        )
        await skills_app.state.manager.close_session(
            "goal-todo-not-terminal", reason="test_cleanup"
        )


@pytest.mark.asyncio
async def test_goal_interrupt_and_cold_resume_do_not_restart_stale_work(
    skills_client: httpx.AsyncClient,
    skills_app,
) -> None:
    from XBotv2.core.api.stream import ModelCompleted
    from XBotv2.goal.api.models import PausedGoal

    class BlockingContinuationLLM(MockLLM):
        def __init__(self):
            super().__init__(responses=[])
            self.started = asyncio.Event()

        async def _astream_once(self, request):
            self._state.request_history.append(request)
            self.started.set()
            await asyncio.Event().wait()
            yield ModelCompleted(response=self.to_response({"content": "unused"}))

    llm = BlockingContinuationLLM()
    manager = skills_app.state.manager
    launch = dict(
        session_id="goal-interrupt-resume", thread_id="t",
        provider_name="default", workspace_root=skills_app.state.workspace_root,
        no_plugins=False, llm_override=llm,
    )
    runtime = await manager.open_session(**launch)
    created = await skills_client.post(
        "/sessions/goal-interrupt-resume/threads/t/commands",
        json={"raw": "/goal ship the API"},
    )
    assert created.status_code == 200
    await asyncio.wait_for(llm.started.wait(), timeout=3)
    interrupted = await skills_client.post(
        "/sessions/goal-interrupt-resume/threads/t/interrupt"
    )
    assert interrupted.json()["cancelled"] is True
    async with asyncio.timeout(3):
        while runtime.require(AGENT_LOOP).busy:
            await asyncio.sleep(0)
    before = await runtime.require("goal").snapshot()
    assert isinstance(before.state, PausedGoal)
    assert before.activation == "none"
    calls = len(llm.request_history)
    await manager.close_session("goal-interrupt-resume", reason="test")
    resumed = await manager.open_session(**(launch | {"mode": "resume"}))
    try:
        await asyncio.sleep(0.05)
        after = await resumed.require("goal").snapshot()
        assert isinstance(after.state, PausedGoal)
        assert after.state.goal_id == before.state.goal_id
        assert after.state.revision == before.state.revision
        assert after.state.stats == before.state.stats
        assert after.activation == "none"
        assert len(llm.request_history) == calls
        assert resumed.require(AGENT_LOOP).pending_input_count == 0
        llm.started.clear()
        resumed_command = await skills_client.post(
            "/sessions/goal-interrupt-resume/threads/t/commands",
            json={"raw": "/goal resume"},
        )
        assert resumed_command.status_code == 200
        await asyncio.wait_for(llm.started.wait(), timeout=3)
        resumed_snapshot = await resumed.require(
            "goal"
        ).snapshot()
        assert resumed_snapshot.activation == "armed"
    finally:
        await skills_client.post(
            "/sessions/goal-interrupt-resume/threads/t/interrupt"
        )
        await manager.close_session("goal-interrupt-resume", reason="test_cleanup")


@pytest.mark.asyncio
async def test_goal_clear_during_claimed_turn_drops_stale_continuation(
    skills_client: httpx.AsyncClient,
    skills_app,
) -> None:
    from XBotv2.core.api.stream import ModelCompleted
    from XBotv2.goal.api.models import NoGoal

    class ClaimedGoalLLM(MockLLM):
        def __init__(self):
            super().__init__(responses=[])
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def _astream_once(self, request):
            self._state.request_history.append(request)
            self.started.set()
            await self.release.wait()
            yield ModelCompleted(response=self.to_response({"content": "old work"}))

    llm = ClaimedGoalLLM()
    manager = skills_app.state.manager
    runtime = await manager.open_session(
        session_id="goal-clear-claimed", thread_id="t",
        provider_name="default", workspace_root=skills_app.state.workspace_root,
        no_plugins=False, llm_override=llm,
    )
    try:
        await skills_client.post(
            "/sessions/goal-clear-claimed/threads/t/commands",
            json={"raw": "/goal old objective"},
        )
        await asyncio.wait_for(llm.started.wait(), timeout=3)
        cleared = await skills_client.post(
            "/sessions/goal-clear-claimed/threads/t/commands",
            json={"raw": "/goal clear"},
        )
        assert cleared.status_code == 200
        llm.release.set()
        async with asyncio.timeout(3):
            while runtime.require(AGENT_LOOP).busy:
                await asyncio.sleep(0)
        snapshot = await runtime.require("goal").snapshot()
        assert isinstance(snapshot.state, NoGoal)
        assert runtime.require(AGENT_LOOP).pending_input_count == 0
        assert len(llm.request_history) == 1
    finally:
        llm.release.set()
        await manager.close_session("goal-clear-claimed", reason="test_cleanup")


@pytest.mark.asyncio
async def test_goal_identity_survives_compaction_and_explicit_resume(
    skills_client: httpx.AsyncClient,
    skills_app,
) -> None:
    from XBotv2.core.api.stream import ModelCompleted
    from XBotv2.goal.api.models import CompleteGoal, PausedGoal

    class CompactGoalLLM(MockLLM):
        goal_updates = 0

        async def _astream_once(self, request):
            self._state.request_history.append(request)
            text = _goal_request_text(request)
            identity = re.search(
                r'goal_id="([a-f0-9]+)", revision=(\d+)', text
            )
            revision = int(identity.group(2)) if identity is not None else 0
            if any(
                isinstance(part, TextPart) and part.text.startswith("<summary_request>")
                for part in request.messages[-1].parts
            ):
                response = {
                    "content": "Durable API goal context.",
                    "usage_metadata": {"input_tokens": 2, "output_tokens": 1},
                }
            elif identity is not None and any(tool.name == "goal" for tool in request.tools) and (
                (revision == 1 and self.goal_updates == 0)
                or (revision >= 2 and self.goal_updates == 1)
            ):
                self.goal_updates += 1
                status = "paused" if self.goal_updates == 1 else "complete"
                response = {"tool_calls": [{
                    "id": f"goal-{status}", "name": "goal",
                    "args": {
                        "goal_id": identity.group(1),
                        "revision": revision,
                        "action": "pause" if status == "paused" else "complete",
                        "reason": f"Goal {status} around compaction.",
                    },
                }], "usage_metadata": {"input_tokens": 2, "output_tokens": 1}}
            else:
                response = {
                    "content": "ordinary response",
                    "usage_metadata": {"input_tokens": 2, "output_tokens": 1},
                }
            yield ModelCompleted(response=self.to_response(response))

    llm = CompactGoalLLM(responses=[])
    runtime = await skills_app.state.manager.open_session(
        session_id="goal-compact", thread_id="t", provider_name="default",
        workspace_root=skills_app.state.workspace_root, no_plugins=False,
        llm_override=llm,
    )
    goal_service = runtime.require("goal")
    try:
        await skills_client.post(
            "/sessions/goal-compact/threads/t/commands",
            json={"raw": "/goal verify the API"},
        )
        async with asyncio.timeout(10):
            while True:
                paused = await goal_service.snapshot()
                if isinstance(paused.state, PausedGoal):
                    break
                await asyncio.sleep(0.001)
        assert isinstance(paused.state, PausedGoal)
        async with asyncio.timeout(10):
            while runtime.require(AGENT_LOOP).busy:
                await asyncio.sleep(0.001)
        paused = await goal_service.snapshot()
        assert paused.state.stats.input_tokens == 4
        assert paused.state.stats.output_tokens == 2
        assert paused.state.stats.tool_calls == 1
        paused_stats = paused.state.stats
        for index in range(5):
            await _submit_turn(
                skills_client, skills_app, "goal-compact", "t",
                {"content": f"context {index}"},
            )
        compacted = await skills_client.post(
            "/sessions/goal-compact/threads/t/commands",
            json={"raw": "/compact"},
        )
        assert compacted.status_code == 200
        assert compacted.json()["data"]["status"] == "ok", compacted.json()["data"]["message"]
        after_compact = await goal_service.snapshot()
        assert after_compact.state.goal_id == paused.state.goal_id
        assert after_compact.state.revision == paused.state.revision
        assert after_compact.state.stats == paused_stats
        usage_before_resume = (
            runtime.require(USAGE).snapshot().total_counters
        )
        calls_before_resume = len(llm.request_history)

        await skills_client.post(
            "/sessions/goal-compact/threads/t/commands",
            json={"raw": "/goal resume"},
        )
        async with asyncio.timeout(10):
            while True:
                complete = await goal_service.snapshot()
                if isinstance(complete.state, CompleteGoal):
                    break
                await asyncio.sleep(0.001)
        assert isinstance(complete.state, CompleteGoal)
        assert complete.state.goal_id == paused.state.goal_id
        async with asyncio.timeout(10):
            while runtime.require(AGENT_LOOP).busy:
                await asyncio.sleep(0.001)
        complete = await goal_service.snapshot()
        usage_after_resume = runtime.require(USAGE).snapshot().total_counters
        resumed_input = usage_after_resume.input - usage_before_resume.input
        resumed_output = usage_after_resume.output - usage_before_resume.output
        assert len(llm.request_history) - calls_before_resume == 2
        assert (resumed_input, resumed_output) == (4, 2)
        assert complete.state.stats.input_tokens == (
            paused_stats.input_tokens + resumed_input
        )
        assert complete.state.stats.output_tokens == (
            paused_stats.output_tokens + resumed_output
        )
        assert complete.state.stats.tool_calls == 2
    finally:
        await skills_app.state.manager.close_session(
            "goal-compact", reason="test_cleanup"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["manual", "automatic"])
async def test_goal_restates_identity_after_compaction_during_continuation(
    skills_client: httpx.AsyncClient,
    skills_app,
    trigger: str,
) -> None:
    from XBotv2.core.api.domain import ProviderMeasured
    from XBotv2.core.api.stream import ModelCompleted
    from XBotv2.goal.api.models import CompleteGoal

    class CompactionGoalLLM(MockLLM):
        def __init__(self) -> None:
            super().__init__(responses=[])
            self.goal_step = 0

        async def _astream_once(self, request):
            self._state.request_history.append(request)
            text = _goal_request_text(request)
            is_summary = "<summary_request>" in text
            if is_summary:
                response = {
                    "content": "Earlier goal work was summarized.",
                    "usage_metadata": {"input_tokens": 2, "output_tokens": 1},
                }
            elif self.goal_step == 0:
                self.goal_step += 1
                response = {
                    "tool_calls": [{
                        "id": "snapshot-1",
                        "name": "goal",
                        "args": {"action": "snapshot"},
                    }],
                    "usage_metadata": {"input_tokens": 2, "output_tokens": 1},
                }
            elif self.goal_step == 1:
                self.goal_step += 1
                if trigger == "manual":
                    tool_call = {
                        "id": "compact",
                        "name": "compact",
                        "args": {},
                    }
                else:
                    tool_call = {
                        "id": "snapshot-2",
                        "name": "goal",
                        "args": {"action": "snapshot"},
                    }
                response = {
                    "tool_calls": [tool_call],
                    "usage_metadata": {"input_tokens": 2, "output_tokens": 1},
                }
            elif self.goal_step == 2:
                self.goal_step += 1
                assert "Earlier goal work was summarized." in text
                identity = re.search(
                    r'goal_id="([a-f0-9]+)", revision=(\d+)', text,
                )
                if identity is None:
                    response = {"content": "Missing goal identity after compaction."}
                else:
                    response = {
                        "tool_calls": [{
                            "id": "complete-after-compaction",
                            "name": "goal",
                            "args": {
                                "goal_id": identity.group(1),
                                "revision": int(identity.group(2)),
                                "action": "complete",
                                "reason": "Completed after compaction.",
                            },
                        }],
                        "usage_metadata": {"input_tokens": 2, "output_tokens": 1},
                    }
            else:
                response = {
                    "content": "Goal completed after compaction.",
                    "usage_metadata": {"input_tokens": 2, "output_tokens": 1},
                }
            completed = self.to_response(response)
            if trigger == "automatic" and not is_summary:
                completed = completed.model_copy(
                    update={"observed_context": ProviderMeasured(tokens=4000)}
                )
            yield ModelCompleted(response=completed)

    llm = CompactionGoalLLM()
    session_id = f"goal-compaction-continuation-{trigger}"
    runtime = await skills_app.state.manager.open_session(
        session_id=session_id, thread_id="t",
        provider_name="default", workspace_root=skills_app.state.workspace_root,
        no_plugins=False, llm_override=llm,
    )
    goal_service = runtime.require("goal")
    loop = runtime.require(AGENT_LOOP)
    try:
        await skills_client.post(
            f"/sessions/{session_id}/threads/t/commands",
            json={"raw": "/goal verify the API"},
        )
        async with asyncio.timeout(10):
            while llm.goal_step < 3 or loop.busy or loop.pending_input_count:
                await asyncio.sleep(0.001)
        snapshot = await goal_service.snapshot()
        assert isinstance(snapshot.state, CompleteGoal), snapshot.state
        assert snapshot.state.reason == "Completed after compaction."
        assert not loop.busy
        assert loop.pending_input_count == 0
    finally:
        await skills_app.state.manager.close_session(
            session_id, reason="test_cleanup"
        )


@pytest.mark.asyncio
async def test_goal_context_survives_restart_and_compaction_while_disarmed(
    skills_client: httpx.AsyncClient,
    skills_app,
) -> None:
    from XBotv2.agentloop.api.state import LOOP_STATE
    from XBotv2.core.api.messages import RuntimeNoticeMessage
    from XBotv2.core.api.stream import ModelCompleted

    class RestoreGoalLLM(MockLLM):
        def __init__(self) -> None:
            super().__init__(responses=[])

        async def _astream_once(self, request):
            self._state.request_history.append(request)
            yield ModelCompleted(response=self.to_response({"content": "ok"}))

    llm = RestoreGoalLLM()
    session_id = "goal-restart-compaction"
    runtime = await skills_app.state.manager.open_session(
        session_id=session_id, thread_id="t",
        provider_name="default", workspace_root=skills_app.state.workspace_root,
        no_plugins=False, llm_override=llm,
    )
    try:
        await skills_client.post(
            f"/sessions/{session_id}/threads/t/commands",
            json={"raw": "/goal start verify after restart"},
        )
        await skills_app.state.manager.close_session(session_id, reason="restart test")
        runtime = await skills_app.state.manager.open_session(
            session_id=session_id, thread_id="t", mode="resume",
            provider_name="default", workspace_root=skills_app.state.workspace_root,
            no_plugins=False, llm_override=llm,
        )
        restored = await runtime.require("goal").snapshot()
        assert restored.activation == "disarmed"
        await _submit_turn(
            skills_client, skills_app, session_id, "t",
            {"content": "check the restored goal"},
        )
        first = _goal_request_text(llm.request_history[-1])
        assert "verify after restart" in first
        assert restored.state.goal_id in first

        for index in range(5):
            await _submit_turn(
                skills_client, skills_app, session_id, "t",
                {"content": f"filler turn {index}"},
            )
        compacted = await skills_client.post(
            f"/sessions/{session_id}/threads/t/commands",
            json={"raw": "/compact"},
        )
        assert compacted.status_code == 200
        assert compacted.json()["data"]["status"] == "ok", compacted.json()["data"]["message"]
        assert not any(
            isinstance(message, RuntimeNoticeMessage) and message.source == "goal"
            for message in runtime.require(LOOP_STATE).history.snapshot()
        )

        await skills_app.state.manager.close_session(session_id, reason="restart test")
        runtime = await skills_app.state.manager.open_session(
            session_id=session_id, thread_id="t", mode="resume",
            provider_name="default", workspace_root=skills_app.state.workspace_root,
            no_plugins=False, llm_override=llm,
        )
        await _submit_turn(
            skills_client, skills_app, session_id, "t",
            {"content": "check the goal after compaction"},
        )
        final = _goal_request_text(llm.request_history[-1])
        assert "verify after restart" in final
        assert restored.state.goal_id in final
        assert "revision=1" in final
    finally:
        await skills_app.state.manager.close_session(session_id, reason="test_cleanup")


@pytest.mark.asyncio
async def test_goal_waits_for_background_job_and_running_steer_then_continues_once(
    skills_client: httpx.AsyncClient,
    skills_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from XBotv2.core.api.stream import ModelCompleted
    from XBotv2.goal.api.models import CompleteGoal

    release_job = asyncio.Event()

    async def run_shell(*_args, **_kwargs):
        await release_job.wait()
        ref = await _kwargs["artifacts"].put(ArtifactKind.TOOL_RESULT, b"job result")
        return ShellJobResult(ref, 0)

    monkeypatch.setattr("XBotv2.jobs.impl.shell.run_shell_command", run_shell)

    class JobGoalLLM(MockLLM):
        goal_requests = 0

        def __init__(self):
            super().__init__(responses=[])
            self.user_turn_started = asyncio.Event()
            self.release_user_turn = asyncio.Event()
            self.gated_user_turn = False

        async def _astream_once(self, request):
            self._state.request_history.append(request)
            text = _goal_request_text(request)
            identity = re.search(
                r'goal_id="([a-f0-9]+)", revision=(\d+)', text
            )
            if identity is not None and self.goal_requests == 0 and "job_completed" in text:
                self.goal_requests += 1
                assert "additional user context" in text
                response = {"tool_calls": [{
                    "id": "job-goal-complete", "name": "goal",
                    "args": {
                        "goal_id": identity.group(1),
                        "revision": int(identity.group(2)),
                        "action": "complete",
                        "reason": "Background verification finished.",
                    },
                }]}
            else:
                if not self.gated_user_turn:
                    self.gated_user_turn = True
                    self.user_turn_started.set()
                    await self.release_user_turn.wait()
                response = {"content": "Handled user steering."}
            yield ModelCompleted(response=self.to_response(response))

    llm = JobGoalLLM()
    runtime = await skills_app.state.manager.open_session(
        session_id="goal-job-steer", thread_id="t", provider_name="default",
        workspace_root=skills_app.state.workspace_root, no_plugins=False,
        llm_override=llm,
    )
    goal_service = runtime.require("goal")
    try:
        job_id = await _start_background_shell(
            runtime, "printf verified"
        )
        await skills_client.post(
            "/sessions/goal-job-steer/threads/t/commands",
            json={"raw": "/goal verify background work"},
        )
        assert runtime.require(AGENT_LOOP).pending_input_count == 0

        running = asyncio.create_task(
            _collect_turn(runtime, "start user work", "user-work")
        )
        await asyncio.wait_for(llm.user_turn_started.wait(), timeout=3)
        await runtime.require(AGENT_LOOP).send_message(
            "additional user context", "steer-1", delivery="steer"
        )
        llm.release_user_turn.set()
        await asyncio.wait_for(running, timeout=3)
        active = await goal_service.snapshot()
        assert active.state.kind == "active"
        assert active.activation == "armed"

        release_job.set()
        await runtime.jobs.wait([job_id], timeout=2)
        async with asyncio.timeout(5):
            while True:
                complete = await goal_service.snapshot()
                if isinstance(complete.state, CompleteGoal):
                    break
                await asyncio.sleep(0)
        assert llm.goal_requests == 1
        assert runtime.require(AGENT_LOOP).pending_input_count == 0
    finally:
        llm.release_user_turn.set()
        release_job.set()
        await skills_app.state.manager.close_session(
            "goal-job-steer", reason="test_cleanup"
        )


@pytest.mark.asyncio
async def test_http_goal_command_remains_available_during_active_turn(
    skills_client: httpx.AsyncClient,
    skills_app,
) -> None:
    await skills_client.post("/sessions", json={"session_id": "busy-command", "thread_id": "t"})
    ctx = await skills_app.state.manager.locate("busy-command", "t")
    async with ctx.require(AGENT_LOOP).idle("hold test operation"):
        response = await asyncio.create_task(
            skills_client.post(
                "/sessions/busy-command/threads/t/commands",
                json={"raw": "/goal\tstatus"},
            )
        )
        remote = await asyncio.create_task(
            skills_client.post(
                "/operations",
                json={
                    "operation": "command.execute_raw",
                    "request": {
                        "session_id": "busy-command",
                        "thread_id": "t",
                        "raw": " \tGoAl\tstatus ",
                    },
                },
            )
        )

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "ok"
    assert remote.status_code == 200
    assert remote.json() == {**response.json()["data"], "include_client_commands": False}


@pytest.mark.asyncio
async def test_http_command_reports_its_own_usage_error(
    skills_client: httpx.AsyncClient,
) -> None:
    """A line the command cannot parse is the command's answer, not a crash.

    The route resolves the *name* and hands the rest over untouched; parsing the
    arguments belongs to the command that understands them, and its failure is
    reported as a result the client can show (``guard_command``).
    """
    await skills_client.post(
        "/sessions", json={"session_id": "invalid-command", "thread_id": "t"}
    )

    response = await skills_client.post(
        "/sessions/invalid-command/threads/t/commands",
        json={"raw": "/permission set \"unterminated"},
    )

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["status"] == "error"
    assert "syntax" in body["message"].lower()




@pytest.mark.asyncio
async def test_http_plugin_config_persists_sandbox_to_yaml(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    session_id = "sandbox-persist"
    opened = await client.post("/sessions", json={"session_id": session_id, "thread_id": "t"})
    assert opened.status_code == 200
    base = f"/sessions/{session_id}/threads/t/plugin-config"
    scope = {"scope": "session"}
    sandbox_path = http_app.state.paths.session(session_id).config_file

    async def replace_sandbox(config):
        catalog = (await client.get(base, params=scope)).json()
        response = await client.patch(
            f"{base}/sandbox", params=scope,
            json={"revision": catalog["revision"], "config": config},
        )
        assert response.status_code == 200, response.text
        document = yaml.safe_load(sandbox_path.read_text(encoding="utf-8"))
        entry = next(row for row in document["plugins"] if row["id"] == "sandbox")
        assert entry["config"] == config

    await replace_sandbox({"enabled": True, "network": False})
    ctx = await http_app.state.manager.locate(session_id, "t")
    assert ctx.require(SANDBOX).network is False

    def fail_refresh(_event):
        raise RuntimeError("temporary sandbox refresh failure")

    current = (await client.get(base, params=scope)).json()["revision"]
    payload = {"revision": current, "config": {"enabled": True}}
    remove = ctx.on(PLUGIN_CONFIG_CHANGED, fail_refresh, prepend=True)
    try:
        incomplete = await client.patch(f"{base}/sandbox", params=scope, json=payload)
    finally:
        remove()
    assert incomplete.status_code == 503
    error = incomplete.json()
    assert error["code"] == "configuration_refresh_failed"
    assert error["retryable"]
    saved_revision = error["details"]["revision"]
    assert saved_revision != current
    assert ctx.require(SANDBOX).network is False
    assert (await client.patch(f"{base}/sandbox", params=scope, json=payload)).status_code == 409
    refreshed = await client.patch(
        f"{base}/sandbox", params=scope, json={**payload, "revision": saved_revision},
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["revision"] == saved_revision
    assert ctx.require(SANDBOX).network is True

    await http_app.state.manager.close_session(session_id)
    resumed = await client.post(
        "/sessions", json={"session_id": session_id, "thread_id": "t", "mode": "resume"},
    )
    assert resumed.status_code == 200
    resumed_ctx = await http_app.state.manager.locate(session_id, "t")
    assert resumed_ctx.require(SANDBOX).network is True



@pytest.mark.asyncio
async def test_http_plugin_config_catalog_is_schema_driven_and_revisioned(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    # A carrier has no conversation: configuration routes must not require a
    # fabricated session or register thread-local policy handlers on the host.
    host = http_app.state.test_context
    assert not host.has("session_launch")
    assert not host.has("settings")
    opened = await client.post(
        "/sessions", json={"session_id": "plugin-config", "thread_id": "t"}
    )
    assert opened.status_code == 200

    listed = await client.get(
        "/sessions/plugin-config/threads/t/plugin-config",
        params={"scope": "global"},
    )
    assert listed.status_code == 200
    catalog = listed.json()
    compact = next(item for item in catalog["plugins"] if item["plugin_id"] == "compact")
    assert compact["editable"] is True
    assert compact["config_schema"]["type"] == "object"
    llm = next(item for item in catalog["plugins"] if item["plugin_id"] == "llm")
    assert llm["editable"] is True
    assert llm["config_schema"]["type"] == "object"

    updated = await client.patch(
        "/sessions/plugin-config/threads/t/plugin-config/compact",
        params={"scope": "global"},
        json={"revision": catalog["revision"], "config": {"automatic": False}},
    )
    assert updated.status_code == 200
    compact = next(item for item in updated.json()["plugins"] if item["plugin_id"] == "compact")
    assert compact["scope_config"] == {"automatic": False}

    conflict = await client.patch(
        "/sessions/plugin-config/threads/t/plugin-config/compact",
        params={"scope": "global"},
        json={"revision": catalog["revision"], "config": {"automatic": True}},
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "plugin_config_conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [{"external_read": "garbage"}, {"network": "maybe"}])
async def test_http_plugin_config_rejects_invalid_sandbox_values(
    client: httpx.AsyncClient, invalid: dict,
) -> None:
    await client.post("/sessions", json={"session_id": "sandbox-validate", "thread_id": "t"})
    base = "/sessions/sandbox-validate/threads/t/plugin-config"
    scope = {"scope": "session"}
    catalog = (await client.get(base, params=scope)).json()
    bad = await client.patch(
        f"{base}/sandbox", params=scope,
        json={"revision": catalog["revision"], "config": invalid},
    )
    assert bad.status_code == 400
    assert bad.json()["code"] == "invalid_plugin_config"
    assert (await client.get(base, params=scope)).json() == catalog



@pytest.mark.asyncio
async def test_bounded_attach_on_a_brand_new_session(
    client: httpx.AsyncClient,
) -> None:
    """The windowed client always attaches with a limit.

    Older pages are read from the persisted transcript, so a bounded attach has
    to work before any transcript exists; otherwise every new session would open
    with a not-found error.
    """
    response = await client.post(
        "/sessions",
        json={
            "session_id": "bounded-fresh",
            "thread_id": "t",
            "history_limit": 50,
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["history"]["items"] == []
    assert response.json()["data"]["history"]["older_cursor"] is None




@pytest.mark.asyncio
async def test_python_sdk_uses_typed_resources_and_events(http_app) -> None:
    assert client_module.XBotClient is XBotClient
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: MockLLM(responses=[{'content': 'sdk answer'}, {'content': 'sdk regenerated'}]))
    async with XBotClient(
        "http://test",
        transport=ASGITransport(app=http_app),
    ) as sdk:
        health = await sdk.health()
        opened = await sdk.open_session(
            session_id="sdk-client",
            thread_id="main",
        )
        runtime = await http_app.state.manager.locate("sdk-client", "main")
        events = runtime.require(THREAD_EVENTS).subscribe()
        await sdk.send_message(
            "sdk-client", "main", "sdk question",
            request_id="sdk-request", delivery="queue",
        )
        await _await_turn_end(events)
        messages = await _wait_for_sdk_messages(sdk, "sdk-client", "main", 2)
        pending = await sdk.list_pending_inputs("sdk-client", "main")
        messages = await sdk.list_messages("sdk-client", "main")
        latest = await sdk.list_messages("sdk-client", "main", limit=1)
        older = await sdk.list_messages(
            "sdk-client", "main", limit=1, cursor=latest.older_cursor
        )
        trajectory = await sdk.list_trajectory("sdk-client", "main")
        # A windowed client anchors its next page on the oldest position it
        # still holds, and reads the tail from the same response.
        anchored = await sdk.list_trajectory(
            "sdk-client",
            "main",
            limit=1,
            before=trajectory.newest_position,
        )
        await sdk.regenerate_message(
            "sdk-client", "main", request_id="sdk-regenerate"
        )
        await _await_turn_end(events)
        await events.aclose()
        regenerated_messages = await _wait_for_sdk_messages(sdk, "sdk-client", "main", 2)
        regenerated_messages = await sdk.list_messages("sdk-client", "main")
        undone = await sdk.undo_history("sdk-client", "main")

        assert health.status == "ok"
        assert pending.items == []
        assert trajectory.newest_position >= 1
        assert anchored.page.items
        assert anchored.newest_position == trajectory.newest_position
        assert anchored.page.items[-1].position <= trajectory.newest_position - 1
        assert opened.data.key.session_id == "sdk-client"
        assert any(
            item.content == "sdk answer" for item in messages.items
        )
        assert [item.content for item in messages.items] == [
            "sdk question",
            "sdk answer",
        ]
        assert [item.content for item in latest.items] == ["sdk answer"]
        assert [item.content for item in older.items] == ["sdk question"]
        assert [item.kind for item in trajectory.page.items] == [
            "message_appended", "message_appended",
        ]
        assert [item.content for item in regenerated_messages.items] == [
            "sdk question", "sdk regenerated",
        ]
        assert undone.removed_turns == 1
        assert undone.history.items == ()
        # The command plane is part of the SDK now: one client procedure for
        # every client, instead of each re-implementing the HTTP call.
        assert hasattr(sdk, "list_commands") and hasattr(sdk, "run_command")

        with pytest.raises(XBotClientError) as raised:
            await sdk.get_thread("sdk-client", "missing")
        assert raised.value.status_code == 404
        assert raised.value.code == "session_not_found"
        assert raised.value.retryable is False

@pytest.mark.asyncio
async def test_python_sdk_submit_uses_only_the_shared_session_stream(http_app) -> None:
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: MockLLM(responses=[{'content': 'submitted answer'}, {'content': 'regenerated answer'}]))
    async with XBotClient(
        "http://test",
        transport=ASGITransport(app=http_app),
    ) as sdk:
        opened = await sdk.open_session(
            session_id="sdk-submit",
            thread_id="main",
        )
        runtime = await http_app.state.manager.locate("sdk-submit", "main")
        events = runtime.require(THREAD_EVENTS).subscribe()
        await sdk.send_message(
            "sdk-submit", "main", "submitted question",
            request_id="submit-request",
        )
        await _await_turn_end(events)
        first_messages = await _wait_for_sdk_messages(sdk, "sdk-submit", "main", 2)

        await sdk.regenerate_message(
            "sdk-submit",
            "main",
            request_id="submit-regenerate",
        )
        await _await_turn_end(events)
        await events.aclose()
        second_messages = await _wait_for_sdk_messages(sdk, "sdk-submit", "main", 2)
    assert [item.content for item in first_messages.items] == [
        "submitted question", "submitted answer",
    ]
    assert [item.content for item in second_messages.items] == [
        "submitted question", "regenerated answer",
    ]

@pytest.mark.asyncio
async def test_http_media_upload_preserves_full_reference_and_bytes(http_app) -> None:
    llm = MockLLM(responses=[{"content": "received"}], input_modalities=["text", "image"])
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    async with XBotClient("http://test", transport=ASGITransport(app=http_app)) as sdk:
        await sdk.open_session(session_id="media-upload", thread_id="main")
        await sdk.send_message("media-upload", "main", "", media=[{
            "data": "aW1hZ2U=", "media_type": "image/png", "name": "diagram.png",
        }])
        history = await _wait_for_sdk_messages(sdk, "media-upload", "main", 2)
        ref = history.items[0].media[0]
        assert await sdk.read_artifact("media-upload", "main", ref.id) == b"image"
        assert ref.kind == ArtifactKind.MEDIA
        assert ref.media_type == "image/png"
        assert ref.name == "diagram.png"
        assert ref.size == 5
        assert ref.sha256
        assert not history.items[0].artifacts


@pytest.mark.asyncio
async def test_http_media_upload_rejects_invalid_base64(client: httpx.AsyncClient) -> None:
    await client.post("/sessions", json={"session_id": "bad-media", "thread_id": "main"})
    response = await client.post("/sessions/bad-media/threads/main/messages", json={
        "media": [{"data": "!!!", "media_type": "image/png"}],
    })
    assert response.status_code == 400
    assert "base64" in str(response.json()).lower()


@pytest.mark.asyncio
async def test_python_sdk_uploads_attachment_as_session_artifact(http_app) -> None:
    llm = MockLLM(responses=[{"content": "attachment received"}])
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    async with XBotClient(
        "http://test",
        transport=ASGITransport(app=http_app),
    ) as sdk:
        opened = await sdk.open_session(session_id="sdk-attachment", thread_id="main")
        await sdk.send_message(
            "sdk-attachment",
            "main",
            "inspect this",
            attachments=[{
                "name": "sample.bin",
                "media_type": "application/octet-stream",
                "data": "YmluYXJ5",
            }],
        )
        messages = await _wait_for_sdk_messages(sdk, "sdk-attachment", "main", 2)
        downloaded = await sdk.read_artifact(
            "sdk-attachment",
            "main",
            messages.items[0].artifacts[0].id,
        )

    assert downloaded == b"binary"
    artifact = messages.items[0].artifacts[0]
    assert artifact.name == "sample.bin"
    assert not artifact.id.startswith("/")
    runtime = await http_app.state.manager.locate("sdk-attachment", "main")
    model_path = runtime.artifacts.model_path(artifact)
    user = next(
        message for message in llm.request_history[0].messages
        if isinstance(message, ProviderUser)
    )
    user_text = "".join(part.text for part in user.parts if isinstance(part, TextPart))
    assert f'path="{model_path}"' in user_text
    assert 'name="sample.bin"' in user_text

@pytest.mark.asyncio
async def test_message_pages_artifact_download_and_regenerate_are_authoritative(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    llm = MockLLM(responses=[
        {"content": "first answer"},
        {"content": "second answer"},
        {"content": "regenerated answer"},
    ])
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    await client.post(
        "/sessions", json={"session_id": "message-api", "thread_id": "main"}
    )
    await _submit_turn(client, http_app, "message-api", "main", {
        "content": "first question",
        "attachments": [{
            "name": "context.txt",
            "media_type": "text/plain",
            "data": "Y29udGV4dA==",
        }],
    })
    await _submit_turn(client, http_app, "message-api", "main", {
        "content": "second question",
        "attachments": [{
            "name": "latest.txt",
            "media_type": "text/plain",
            "data": "bGF0ZXN0",
        }],
    })

    reopened = await client.post(
        "/sessions",
        json={
            "session_id": "message-api",
            "thread_id": "main",
            "mode": "resume",
            "history_limit": 2,
        },
    )
    opened_data = reopened.json()["data"]
    assert [item["content"] for item in opened_data["history"]["items"]] == [
        "second question", "second answer",
    ]
    assert opened_data["history"]["older_cursor"]

    latest = await client.get(
        "/sessions/message-api/threads/main/messages", params={"limit": 2}
    )
    assert [item["content"] for item in latest.json()["items"]] == [
        "second question", "second answer",
    ]
    assert latest.json()["older_cursor"] == opened_data["history"]["older_cursor"]

    older = await client.get(
        "/sessions/message-api/threads/main/messages",
        params={"limit": 2, "cursor": latest.json()["older_cursor"]},
    )
    assert [item["content"] for item in older.json()["items"]] == [
        "first question", "first answer",
    ]
    assert older.json()["older_cursor"] is None

    artifact = older.json()["items"][0]["artifacts"][0]
    downloaded = await client.get(
        "/sessions/message-api/threads/main/artifacts/" + artifact["id"]
    )
    assert downloaded.status_code == 200
    assert downloaded.content == b"context"
    assert downloaded.headers["content-type"].startswith("text/plain")
    assert "context.txt" in downloaded.headers["content-disposition"]

    events = (await http_app.state.manager.locate("message-api", "main")).require(THREAD_EVENTS).subscribe(after=opened_data["event_cursor"])
    regenerated = await client.post(
        "/sessions/message-api/threads/main/history/regenerate",
        json={"request_id": "regen-1"},
    )
    assert regenerated.status_code == 202
    async with asyncio.timeout(2):
        async for frame in events:
            if isinstance(frame.event, LoopTurnEnded):
                break
    await events.aclose()

    stale_page = await client.get(
        "/sessions/message-api/threads/main/messages",
        params={"limit": 2, "cursor": latest.json()["older_cursor"]},
    )
    assert stale_page.status_code == 400
    assert stale_page.json()["code"] == "invalid_cursor"

    current = await client.get("/sessions/message-api/threads/main/messages")
    assert [item["content"] for item in current.json()["items"]] == [
        "first question",
        "first answer",
        "second question",
        "regenerated answer",
    ]
    runtime = await http_app.state.manager.locate("message-api", "main")
    latest_artifact = latest.json()["items"][0]["artifacts"][0]
    latest_model_path = runtime.artifacts.model_path(
        ArtifactRef.model_validate(latest_artifact)
    )
    regenerated_text = "\n".join(
        "".join(part.text for part in message.parts if isinstance(part, TextPart))
        for message in llm.request_history[-1].messages
        if isinstance(message, ProviderUser)
    )
    assert "second question" in regenerated_text
    assert latest_model_path in regenerated_text
    assert 'name="latest.txt"' in regenerated_text
    closed = await client.post("/sessions/message-api/close")
    assert closed.status_code == 200
    offline = await client.get(
        "/sessions/message-api/threads/main/artifacts/" + artifact["id"]
    )
    assert offline.status_code == 200
    assert offline.content == b"context"

@pytest.mark.asyncio
async def test_session_close_cancels_turn_before_closing_engine(http_app):
    scope = await http_app.state.manager.open_session(session_id="closing", thread_id="main", provider_name="default", workspace_root=str(http_app.state.workspace_root), no_plugins=True, llm_override=MockLLM([{"chunks": ["partial", "completion"], "chunk_delay_ms": 500}]))
    loop = scope.require(AGENT_LOOP)
    state = scope.require(LOOP_STATE)
    await loop.send_message("wait", "close-request")
    async with asyncio.timeout(2):
        while not loop.busy:
            await asyncio.sleep(0)
    await http_app.state.manager.close_session("closing")
    assert not loop.busy
    assert not scope.is_active
    assert state.session.status == "closed"

@pytest.mark.asyncio
async def test_session_close_rejects_input_accepted_during_teardown(http_app):
    scope = await http_app.state.manager.open_session(session_id="closing-input-race", thread_id="main", provider_name="default", workspace_root=str(http_app.state.workspace_root), no_plugins=True, llm_override=MockLLM())
    loop = scope.require(AGENT_LOOP)
    state = scope.require(LOOP_STATE)
    started, release = asyncio.Event(), asyncio.Event()
    async def pause():
        started.set()
        await release.wait()
    scope.pre_stop(pause)
    closing = asyncio.create_task(http_app.state.manager.close_session("closing-input-race"))
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert not scope.is_active
        assert not closing.done()
        with pytest.raises(OperationError) as rejected:
            await loop.send_message("too late", "closing-race")
        assert rejected.value.code == "session_closing"
    finally:
        release.set()
        await asyncio.wait_for(closing, 5)
    assert state.session.status == "closed"
    assert not loop.busy

@pytest.mark.asyncio
async def test_resumed_history_preserves_assistant_reasoning(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: MockLLM(responses=[{'reasoning': 'inspect persisted context', 'content': 'restored answer'}]))
    await client.post(
        "/sessions",
        json={"session_id": "reasoning-resume", "thread_id": "main"},
    )
    await _submit_turn(client, http_app, "reasoning-resume", "main", {
        "request_id": "reasoning-turn",
        "content": "reason first",
    })
    closed = await client.post("/sessions/reasoning-resume/close")
    assert closed.status_code == 200

    resumed = await client.post(
        "/sessions",
        json={
            "session_id": "reasoning-resume",
            "thread_id": "main",
            "mode": "resume",
        },
    )

    assert resumed.status_code == 200
    assistant = next(
        item for item in resumed.json()["data"]["history"]["items"]
        if item["kind"] == "assistant"
    )
    assert assistant["content"] == "restored answer"
    assert assistant["reasoning"] == "inspect persisted context"

@pytest.mark.asyncio
async def test_http_session_exposes_independent_thread_resources(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: MockLLM(responses=[{'content': 'main reply'}, {'content': 'child reply'}]))
    opened = await client.post(
        "/sessions",
        json={"session_id": "thread-resources", "thread_id": "main"},
    )
    child = await client.post(
        "/sessions/thread-resources/threads",
        json={"thread_id": "child"},
    )

    assert opened.status_code == 200
    assert child.status_code == 200
    session = (await client.get("/sessions/thread-resources")).json()
    assert session == {
        "session_id": "thread-resources",
        "status": "active",
        "active_threads": 2,
        "thread_count": 2,
        "workspace_root": str(http_app.state.workspace_root),
        "title": "thread-resources",
        "last_interaction_at": None,
        "blank": True,
        "unreadable": False,
    }
    threads = (
        await client.get("/sessions/thread-resources/threads")
    ).json()["threads"]
    assert {item["thread_id"] for item in threads} == {"main", "child"}
    assert all(item["status"] == "active" for item in threads)
    assert {item["thread_id"]: item["kind"] for item in threads} == {
        "main": "main",
        "child": "subagent",
    }

    await _submit_turn(client, http_app, "thread-resources", "main", {
        "content": "main message",
    })
    await _submit_turn(client, http_app, "thread-resources", "child", {
        "content": "child message",
    })
    main_messages = (
        await client.get(
            "/sessions/thread-resources/threads/main/messages"
        )
    ).json()["items"]
    child_messages = (
        await client.get(
            "/sessions/thread-resources/threads/child/messages"
        )
    ).json()["items"]
    assert [item["content"] for item in main_messages] == [
        "main message",
        "main reply",
    ]
    assert [item["content"] for item in child_messages] == [
        "child message",
        "child reply",
    ]

    closed = await client.post(
        "/sessions/thread-resources/threads/child/close"
    )
    assert closed.json() == {
        "session_id": "thread-resources",
        "thread_id": "child",
        "status": "closed",
    }
    assert (
        await client.get("/sessions/thread-resources/threads/child")
    ).json()["status"] == "inactive"
    assert (
        await client.get("/sessions/thread-resources/threads/main")
    ).json()["status"] == "active"
    inactive_tasks = await client.get(
        "/sessions/thread-resources/threads/child/jobs"
    )
    assert inactive_tasks.status_code == 409
    assert inactive_tasks.json()["code"] == "thread_not_active"

@pytest.mark.asyncio
async def test_todo_and_usage_survive_http_close_resume(
    full_client: httpx.AsyncClient,
    full_http_app,
) -> None:
    from XBotv2.todolist.api.events import TaskChanged

    client = full_client

    # Exercise the production OpenAI adapter with actual typed SDK chunks, then
    # carry its normalized usage through the HTTP/runtime/persistence lifecycle.
    sdk_responses = [
        {
            "content": "Planning.",
            "tool_calls": [{
                "id": "todo-create",
                "name": "todo",
                "args": {
                    "action": "add",
                    "subject": "implement",
                    "activeForm": "Implementing",
                },
            }],
            "usage": {
                "prompt_tokens": 13,
                "completion_tokens": 2,
                "total_tokens": 15,
                "prompt_tokens_details": {"cached_tokens": 1},
                "cache_creation_input_tokens": 2,
                "prompt_cache_write_tokens": 3,
            },
        },
        {
            "content": "Plan saved.",
            "usage": {
                "prompt_tokens": 21,
                "completion_tokens": 3,
                "total_tokens": 24,
                "prompt_tokens_details": {"cached_tokens": 4},
                "cache_creation_input_tokens": 5,
                "prompt_cache_write_tokens": 6,
            },
        },
        {
            "content": "Finishing.",
            "tool_calls": [{
                "id": "todo-complete",
                "name": "todo",
                "args": {"action": "update", "id": "1", "status": "completed"},
            }],
            "usage": {
                "prompt_tokens": 29,
                "completion_tokens": 2,
                "total_tokens": 31,
                "prompt_tokens_details": {"cached_tokens": 7},
                "cache_creation_input_tokens": 8,
                "prompt_cache_write_tokens": 9,
            },
        },
        {
            "content": "Checklist complete.",
            "usage": {
                "prompt_tokens": 37,
                "completion_tokens": 3,
                "total_tokens": 40,
                "prompt_tokens_details": {"cached_tokens": 10},
                "cache_creation_input_tokens": 11,
                "prompt_cache_write_tokens": 12,
            },
        },
    ]

    class SDKStream:
        def __init__(self, iterator):
            self.iterator = iterator

        def __aiter__(self):
            return self.iterator

        async def close(self):
            await self.iterator.aclose()

    class SDKCompletions:
        def __init__(self):
            self.responses = iter(sdk_responses)

        async def create(self, **_kwargs):
            response = next(self.responses)

            def chunk(*, choices, usage=None):
                payload = {
                    "id": "completion-1",
                    "choices": choices,
                    "created": 1,
                    "model": "test-model",
                    "object": "chat.completion.chunk",
                }
                if usage is not None:
                    payload["usage"] = usage
                return ChatCompletionChunk.model_validate(payload)

            delta = {"content": response["content"]}
            tool_calls = response.get("tool_calls", [])
            if tool_calls:
                delta["tool_calls"] = [{
                    "index": index,
                    "id": call["id"],
                    "type": "function",
                    "function": {
                        "name": call["name"],
                        "arguments": json.dumps(call["args"]),
                    },
                } for index, call in enumerate(tool_calls)]
            finish_reason = "tool_calls" if tool_calls else "stop"
            async def chunks():
                yield chunk(choices=[{
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish_reason,
                }])
                if "usage" in response:
                    yield chunk(choices=[], usage=response["usage"])

            return SDKStream(chunks())

    class SDKClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SDKCompletions())

        async def close(self):
            pass

    sdk_provider = OpenAICompatibleProvider(api_key="test", base_url=None)
    await sdk_provider.client.close()
    sdk_provider.client = SDKClient()
    full_http_app.state.test_context.require(LLM).unregister("openai")
    full_http_app.state.test_context.require(LLM).register("openai", lambda *_: sdk_provider)
    opened = await client.post(
        "/sessions", json={"session_id": "todo-recovery", "thread_id": "main"}
    )
    assert opened.status_code == 200

    first_turn_events = await _submit_turn(
        client,
        full_http_app,
        "todo-recovery",
        "main",
        {"content": "make a plan"},
    )
    created_events = [
        event for event in first_turn_events if isinstance(event, TaskChanged)
    ]
    assert len(created_events) == 1
    assert created_events[0].snapshot.version == 1
    assert [task.subject for task in created_events[0].snapshot.tasks] == [
        "implement"
    ]
    runtime = await full_http_app.state.manager.locate("todo-recovery", "main")

    assistant_messages = [
        message
        for message in runtime.require(LOOP_STATE).history.snapshot()
        if isinstance(message, AssistantMessage)
    ]
    assert [message.exchange.usage.counters for message in assistant_messages] == [
        TokenCounters(
            input=10,
            output=2,
            cache_read=1,
            cache_create=2,
            prompt_cache_write=3,
        ),
        TokenCounters(
            input=12,
            output=3,
            cache_read=4,
            cache_create=5,
            prompt_cache_write=6,
        ),
    ]
    usage_updates = [
        event for event in first_turn_events if isinstance(event, UsageUpdated)
    ]
    assert usage_updates
    active = (
        await client.get("/sessions/todo-recovery/threads/main")
    ).json()
    usage = active["usage"]
    assert usage["total_counters"]["input"] == 22
    assert usage["total_counters"]["output"] == 5
    assert usage["total_counters"]["cache_read"] == 5
    assert usage["total_counters"]["cache_create"] == 7
    assert usage["total_counters"]["prompt_cache_write"] == 9
    assert runtime.require(USAGE).snapshot() == UsageSnapshot.model_validate(usage)
    assert usage_updates[-1].snapshot == runtime.require(USAGE).snapshot()
    assert "requests" not in usage
    assert usage["latest_turn_observation"]["observed_context"] == {
        "kind": "provider_measured",
        "tokens": 21,
    }
    messages = (
        await client.get("/sessions/todo-recovery/threads/main/messages")
    ).json()["items"]
    todo_tool_results = [
        "".join(part["text"] for part in item["outcome"]["output"]["parts"])
        for item in messages
        if item["kind"] == "tool"
        and item["call"]["name"] == "todo"
        and item["call"]["id"] == "todo-create"
    ]
    assert [json.loads(result)["subject"] for result in todo_tool_results] == ["implement"]
    todo_state = await client.get(
        "/sessions/todo-recovery/threads/main/todos"
    )
    assert todo_state.status_code == 200
    created_tasks = todo_state.json()["tasks"]
    assert created_tasks[0]["subject"] == "implement"
    assert created_tasks[0]["status"] == "pending"
    assert created_tasks[0]["activeForm"] == "Implementing"

    closed = await client.post(
        "/sessions/todo-recovery/threads/main/close"
    )
    assert closed.status_code == 200
    inactive = (
        await client.get("/sessions/todo-recovery/threads/main")
    ).json()
    assert inactive["status"] == "inactive"
    assert inactive["usage"]["total_counters"] == active["usage"]["total_counters"]
    assert (
        inactive["usage"]["latest_turn_observation"]
        == active["usage"]["latest_turn_observation"]
    )
    assert "requests" not in inactive["usage"]

    resumed = await client.post(
        "/sessions",
        json={
            "session_id": "todo-recovery",
            "thread_id": "main",
            "mode": "resume",
        },
    )
    assert resumed.status_code == 200
    resumed_thread = (
        await client.get("/sessions/todo-recovery/threads/main")
    ).json()
    assert resumed_thread["usage"] == inactive["usage"]
    assert any(
        item["kind"] == "tool"
        and item["call"]["name"] == "todo"
        and item["call"]["id"] == "todo-create"
        and json.loads(item["outcome"]["output"]["parts"][0]["text"])["subject"] == "implement"
        for item in resumed.json()["data"]["history"]["items"]
    )
    resumed_todos = await client.get(
        "/sessions/todo-recovery/threads/main/todos"
    )
    assert resumed_todos.json()["tasks"] == created_tasks

    second_turn_events = await _submit_turn(
        client,
        full_http_app,
        "todo-recovery",
        "main",
        {"content": "finish it"},
    )
    completed_events = [
        event for event in second_turn_events if isinstance(event, TaskChanged)
    ]
    assert len(completed_events) == 1
    assert completed_events[0].snapshot.version == 2
    assert completed_events[0].snapshot.tasks == ()
    assert completed_events[0].snapshot.completed_count == 1
    active_todos = (await client.get("/sessions/todo-recovery/threads/main/todos")).json()
    assert active_todos["tasks"] == []
    assert active_todos["completed_count"] == 1
    page = await client.get("/sessions/todo-recovery/threads/main/todos/completed", params={"limit": 1})
    assert page.status_code == 200
    assert [task["id"] for task in page.json()["tasks"]] == ["1"]
    assert page.json()["next_after"] is None
    assert (await client.get("/sessions/todo-recovery/threads/main/todos/completed", params={"after": 1})).json()["tasks"] == []
    assert (await client.get("/sessions/todo-recovery/threads/main/todos/completed", params={"limit": 401})).status_code == 400
    final_updates = [
        event for event in second_turn_events if isinstance(event, UsageUpdated)
    ]
    assert final_updates
    final_usage = (
        await client.get("/sessions/todo-recovery/threads/main")
    ).json()["usage"]
    expected_counters = TokenCounters(
        input=52,
        output=10,
        cache_read=22,
        cache_create=26,
        prompt_cache_write=30,
    )
    assert (
        UsageSnapshot.model_validate(final_usage).total_counters
        == expected_counters
    )
    assert final_updates[-1].snapshot.total_counters == expected_counters
    final_messages = (
        await client.get("/sessions/todo-recovery/threads/main/messages")
    ).json()["items"]
    projections = [
        "".join(part["text"] for part in message["outcome"]["output"]["parts"])
        for message in final_messages
        if message["kind"] == "tool"
        and message["call"]["name"] == "todo"
        and message["call"]["id"] == "todo-complete"
    ]
    assert json.loads(projections[-1])["status"] == "completed"
    assert (
        await client.get("/sessions/todo-recovery/threads/main/todos/completed")
    ).json()["tasks"][0]["status"] == "completed"

@pytest.mark.asyncio
async def test_http_selects_primary_agent_and_resumes_it_from_thread_metadata(
    http_app, tmp_path: Path
) -> None:
    workspace = tmp_path / "agent-workspace"
    agents_dir = workspace / ".agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "builder.md").write_text(
        "---\n"
        "description: Build focused changes\n"
        "mode: primary\n"
        "tool_policy:\n  enabled: []\n"
        "---\n"
        "Follow the builder workflow.",
        encoding="utf-8",
    )
    server = await open_runtime(
        paths=http_app.state.paths,
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "provider_name": "default", "workspace_root": str(workspace), "no_plugins": False,
        }}]),
    )
    app = server.server
    app.state.test_context = server
    app.state.manager = server.sessions
    app.state.paths = server.runtime_paths
    app.state.workspace_root = server.workspace_root
    server.require(LLM).unregister("openai")
    server.require(LLM).register("openai", lambda *_: MockLLM(responses=[]))
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        opened = await ac.post(
            "/sessions",
            json={
                "session_id": "primary-http",
                "thread_id": "agent",
                "agent": "builder",
            },
        )
        agents = await ac.get(
            "/sessions/primary-http/threads/agent/agents"
        )
        resumed = await ac.post(
            "/sessions",
            json={
                "session_id": "primary-http",
                "thread_id": "agent",
                "mode": "resume",
            },
        )

    assert opened.status_code == 200
    assert opened.json()["data"]["metadata"]["runtime_selection"]["agent_name"] == "builder"
    assert agents.json()["active"] == "builder"
    assert any(
        item["name"] == "builder" for item in agents.json()["agents"]
    )
    assert resumed.status_code == 200
    assert resumed.json()["data"]["metadata"]["runtime_selection"]["agent_name"] == "builder"
    await server.close()

@pytest.mark.asyncio
async def test_http_switches_primary_agent_without_replacing_thread_history(
    http_app, tmp_path: Path
) -> None:
    workspace = tmp_path / "switch-agent-workspace"
    agents_dir = workspace / ".agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "builder.md").write_text(
        "---\ndescription: Build changes\nmode: primary\n"
        "tool_policy:\n  enabled: []\n---\nBuild.",
        encoding="utf-8",
    )
    explorer_path = agents_dir / "Explorer.md"
    explorer_path.write_text(
        "---\n"
        "description: Read-only exploration\n"
        "mode: all\n"
        "model_policy:\n"
        "  route:\n    provider: default\n    model: test\n"
        "  context_window: 64000\n"
        "tool_policy:\n  enabled:\n    - read\n"
        "---\nExplore only.",
        encoding="utf-8",
    )
    (agents_dir / "worker.md").write_text(
        "---\ndescription: Child only\nmode: subagent\n---\nWork.",
        encoding="utf-8",
    )
    server = await open_runtime(
        paths=http_app.state.paths,
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "provider_name": "default", "workspace_root": str(workspace), "no_plugins": False,
        }}]),
    )
    app = server.server
    app.state.test_context = server
    app.state.manager = server.sessions
    app.state.paths = server.runtime_paths
    app.state.workspace_root = server.workspace_root
    server.require(LLM).unregister("openai")
    server.require(LLM).register("openai", lambda *_: MockLLM(responses=[{"content": "existing answer"}]))
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        await ac.post(
            "/sessions",
            json={
                "session_id": "switch-primary",
                "thread_id": "main",
                "agent": "builder",
            },
        )
        await _submit_turn(ac, app, "switch-primary", "main", {
            "content": "keep this history",
        })
        switched = await ac.put(
            "/sessions/switch-primary/threads/main/agent",
            json={"name": "Explorer"},
        )
        ctx = await app.state.manager.locate("switch-primary", "main")

        assert switched.status_code == 200
        assert switched.json()["agent"] == "Explorer"
        assert switched.json()["model"] == "test"
        assert switched.json()["context_window"] == 64000
        assert ctx.require(THREAD_INFO).session_id == "switch-primary"
        assert ctx.require(THREAD_INFO).thread_id == "main"

        assert [
            record.content
            for record in map(project_message, ctx.require(LOOP_STATE).history.snapshot())
            if isinstance(record, (HumanInputRecord, AssistantRecord))
        ] == [
            "keep this history",
            "existing answer",
        ]
        assert ctx.require(TOOLS).resolve("read") is not None
        assert ctx.require(TOOLS).resolve("edit") is None
        selection = ctx.require(LOOP_STATE).metadata.value.runtime_selection
        assert selection.model.route.model == "test"
        assert selection.model.context_window == 64000
        # History was written before the switch, so the deferred metadata sink
        # flushed on that first record and the disk is authoritative again.
        assert (await ctx.require(THREAD_REPOSITORY).load()).agent_ref == "Explorer"
        child_only = await ac.put(
            "/sessions/switch-primary/threads/main/agent",
            json={"name": "worker"},
        )
        assert child_only.status_code == 404
        assert child_only.json()["code"] == "agent_not_found"
        assert ctx.require(LOOP_STATE).metadata.value.runtime_selection.agent_name == "Explorer"

        async with ctx.require(AGENT_LOOP).idle("hold test operation"):
            busy = await asyncio.create_task(ac.put(
                "/sessions/switch-primary/threads/main/agent",
                json={"name": "builder"},
            ))
        assert busy.status_code == 409
        assert busy.json()["code"] == "thread_busy"
        assert busy.json()["retryable"] is True
        assert ctx.require(LOOP_STATE).metadata.value.runtime_selection.agent_name == "Explorer"

        resumed = await ac.post(
            "/sessions",
            json={
                "session_id": "switch-primary",
                "thread_id": "main",
                "mode": "resume",
            },
        )

    assert resumed.status_code == 200
    resumed_data = resumed.json()["data"]
    selection = resumed_data["metadata"]["runtime_selection"]
    assert selection["agent_name"] == "Explorer"
    assert selection["model"]["route"]["model"] == "test"
    assert selection["model"]["context_window"] == 64000
    assert [item["content"] for item in resumed_data["history"]["items"]] == [
        "keep this history",
        "existing answer",
    ]
    await server.close()

@pytest.mark.asyncio
async def test_typed_history_undo_fork_and_clear_persist_atomically(
    client: httpx.AsyncClient,
    http_app,
    tmp_path: Path,
) -> None:
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: MockLLM(responses=[{'content': 'first answer'}, {'content': 'second answer'}]))
    await client.post("/sessions", json={"session_id": "history", "thread_id": "t"})
    await _submit_turn(client, http_app, "history", "t", {"content": "first"})
    await _submit_turn(client, http_app, "history", "t", {"content": "second"})

    undone = await client.post(
        "/sessions/history/threads/t/history/undo",
        json={"count": 1},
    )

    assert undone.status_code == 200
    payload = undone.json()
    assert set(payload) == {"removed_turns", "history", "stats"}
    assert set(payload["history"]) == {"items", "older_cursor", "newer_cursor"}
    messages = payload["history"]["items"]
    timing = messages[1].pop("timing")
    assert timing["total_ms"] >= 0
    assert timing["first_delta_ms"] is None or (
        timing["total_ms"] >= timing["first_delta_ms"] >= 0
    )
    assert payload["stats"]["turns"] == 1
    assert payload["stats"]["steps"] == 1
    replayed = [message.pop("id") for message in messages]
    assert all(replayed), "a replayed item must carry the id its live frame published"
    assert [
        (message["kind"], message["content"])
        for message in messages
    ] == [("human_input", "first"), ("assistant", "first answer")]
    current = await client.get("/sessions/history/threads/t/messages")
    # The same messages read back through the paging endpoint name themselves
    # exactly as the mutation response did: that agreement is what lets a client
    # merge history with frames it already holds.
    assert [message["id"] for message in current.json()["items"]] == replayed
    assert [message["content"] for message in current.json()["items"]] == [
        "first", "first answer",
    ]

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    source_session = paths.session("history")
    async def trajectory(session_id):
        response = await client.get(f"/sessions/{session_id}/threads/t/trajectory")
        assert response.status_code == 200, response.text
        return response.json()["page"]["items"]

    source_records = await trajectory("history")
    assert any(
        record["kind"] == "message_appended"
        and record["message"]["kind"] == "human_input"
        and record["message"]["parts"][0]["text"] == "second"
        for record in source_records
    )
    assert source_records[-1]["kind"] == "surface_replaced"
    assert source_records[-1]["operation"] == "undo"
    source = await http_app.state.manager.locate("history", "t")
    rule = PermissionRule(tool_pattern="read", decision="allow")
    await source.require(PERMISSIONS).grant_session(rule)
    artifact = await source.artifacts.put(ArtifactKind.CONTEXT, b"cached")
    source_session.config_file.write_text(
        "plugins:\n- id: permissions\n  config: {}\n",
        encoding="utf-8",
    )
    forked = await client.post("/sessions/history/fork")
    assert forked.status_code == 200, forked.text
    fork_id = forked.json()["session_id"]
    fork_session = paths.session(fork_id)

    assert source.require(PERMISSIONS).session_grants() == (rule,)
    artifact_copy = await client.get(f"/sessions/{fork_id}/threads/t/artifacts/{artifact.id}")
    assert artifact_copy.status_code == 200 and artifact_copy.content == b"cached"
    assert fork_session.config_file.read_text(encoding="utf-8") == (
        "plugins:\n- id: permissions\n  config: {}\n"
    )
    fork_records = await trajectory(fork_id)
    assert fork_records[:len(source_records)] == source_records
    resumed = await client.post(
        "/sessions",
        json={"session_id": fork_id, "thread_id": "t", "mode": "resume"},
    )
    fork_thread = await http_app.state.manager.locate(fork_id, "t")
    assert not fork_thread.require(PERMISSIONS).session_grants()
    assert [
        item["content"]
        for item in resumed.json()["data"]["history"]["items"]
    ] == [
        "first", "first answer",
    ]

    cleared = await client.post(
        "/sessions/history/threads/t/history/clear",
    )
    assert cleared.json()["removed_turns"] == 1
    assert cleared.json()["history"]["items"] == []
    current = await client.get("/sessions/history/threads/t/messages")
    assert current.json()["items"] == []
    cleared_records = await trajectory("history")
    assert cleared_records[:len(source_records)] == source_records
    assert cleared_records[-1]["kind"] == "surface_replaced"
    assert cleared_records[-1]["operation"] == "clear"

    await client.post("/sessions/history/close")
    inactive_fork = await client.post("/sessions/history/fork")
    assert inactive_fork.status_code == 200
    assert inactive_fork.json()["source_session_id"] == "history"

@pytest.mark.asyncio
async def test_typed_history_mutations_validate_and_reject_busy_threads(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: MockLLM(responses=[{'content': 'answer'}]))
    await client.post(
        "/sessions", json={"session_id": "typed-history", "thread_id": "t"}
    )
    await _submit_turn(client, http_app, "typed-history", "t", {
        "content": "question",
    })

    invalid = await client.post(
        "/sessions/typed-history/threads/t/history/undo",
        json={"count": 0},
    )
    excessive = await client.post(
        "/sessions/typed-history/threads/t/history/undo",
        json={"count": 2},
    )
    assert invalid.status_code == 400
    assert invalid.json()["code"] == "invalid_request"
    assert excessive.status_code == 400
    assert excessive.json()["code"] == "invalid_undo_count"

    ctx = await http_app.state.manager.locate("typed-history", "t")
    async with ctx.require(AGENT_LOOP).idle('hold test operation'):
        busy = await asyncio.create_task(client.post('/sessions/typed-history/threads/t/history/clear'))
        busy_fork = await asyncio.create_task(client.post('/sessions/typed-history/fork'))
        busy_delete = await asyncio.create_task(client.delete('/sessions/typed-history'))
    assert busy.status_code == 409
    assert busy.json()["code"] == "thread_busy"
    assert busy.json()["retryable"] is True
    assert busy_fork.status_code == 409
    assert busy_fork.json()["code"] == "thread_busy"
    assert busy_delete.status_code == 409
    assert busy_delete.json()["code"] == "thread_busy"
    read = await client.get("/sessions/typed-history/threads/t/messages")
    assert read.status_code == 200
    assert read.json()["items"]

    undone = await client.post(
        "/sessions/typed-history/threads/t/history/undo",
        json={"count": 1},
    )
    assert undone.status_code == 200
    assert undone.json()["removed_turns"] == 1
    assert undone.json()["history"]["items"] == []
    assert not ctx.require(LOOP_STATE).history.snapshot()

@pytest.mark.asyncio
async def test_http_messages_preserves_chinese_payload_in_request(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    llm = MockLLM(responses=[{"content": "received unicode"}])
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    open_resp = await client.post(
        "/sessions", json={"session_id": "zh", "thread_id": "t"}
    )
    assert open_resp.status_code == 200

    runtime = await http_app.state.manager.locate("zh", "t")
    shared = runtime.require(THREAD_EVENTS).subscribe()
    response = await client.post(
        "/sessions/zh/threads/t/messages",
        json={"content": "当前磁盘用了多少", "request_id": "req-zh"},
    )
    assert response.status_code == 202
    events = []
    async for frame in shared:
        events.append(frame.event)
        if isinstance(frame.event, LoopTurnEnded):
            break
    await shared.aclose()
    assert any(isinstance(event, AssistantCompleted) for event in events)
    [user_message] = [
        message
        for message in llm.request_history[-1].messages
        if isinstance(message, ProviderUser)
    ]
    assert any(part.text == "当前磁盘用了多少" for part in user_message.parts)

@pytest.mark.asyncio
async def test_next_step_input_waits_for_the_current_model_reply(
    http_app,
) -> None:
    release = asyncio.Event()
    llm = _GatedMockLLM(
        release,
        responses=[{"content": "first reply"}, {"content": "second reply"}],
    )
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    ctx = await http_app.state.manager.open_session(
        session_id="fold-end",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    first_task = asyncio.create_task(
        _drain_stream(_runtime_command(ctx, "first", "req-1"))
    )
    async with asyncio.timeout(5):
        while llm.calls == 0:
            await asyncio.sleep(0.001)
    # While the LLM is busy the input is held in the pending fold, not
    # dropped or processed out of band.
    ev_stream = ctx.require(THREAD_EVENTS).subscribe()
    second_task = asyncio.create_task(
        _drain_stream(_runtime_command(ctx, "second", "req-2", delivery="next-step"))
    )
    await _wait_for_pending_input_count(ctx, 1)

    release.set()
    first_events = await asyncio.wait_for(first_task, timeout=3)
    second_events = await asyncio.wait_for(second_task, timeout=3)
    def assistant_text(events):
        return [
            "".join(
                part.text for part in event.message.parts
                if isinstance(part, TextPart)
            )
            for event in events
            if isinstance(event, AssistantCompleted)
        ]

    assert assistant_text(first_events) == ["first reply", "second reply"]
    # With no tool boundary, the turn-end fold still fuses the held input into
    # the same turn. Both request subscriptions observe the central stream.
    found = None
    async with asyncio.timeout(1):
        while found is None:
            event = (await anext(ev_stream)).event
            if (
                isinstance(event, MessagePublishedEvent)
                and event.record.root.content == "second"
            ):
                found = event.record.root
    assert found.id
    assert assistant_text(second_events) == ["first reply", "second reply"]

    assert [
        "".join(part.text for part in message.parts if isinstance(part, TextPart))
        for message in ctx.require(LOOP_STATE).history.snapshot()
        if isinstance(message, HumanInputMessage)
    ] == [
        "first", "second",
    ]

@pytest.mark.asyncio
async def test_pending_queue_is_authoritative_editable_and_removable_over_http(
    http_app,
    client: httpx.AsyncClient,
) -> None:
    release = asyncio.Event()
    llm = _GatedMockLLM(release, responses=[{"content": "Steered reply"}])
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    ctx = await http_app.state.manager.open_session(
        session_id="queue-resource",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    first_task = asyncio.create_task(
        _drain_stream(_runtime_command(ctx, "first", "req-first"))
    )
    await asyncio.sleep(0)
    await ctx.require(AGENT_LOOP).submit_message(SendMessage(
        session_id="queue-resource",
        thread_id="t",
        content="queued draft",
        request_id="req-queued",
        delivery="queue",
    ))
    await ctx.require(AGENT_LOOP).submit_message(SendMessage(
        session_id="queue-resource",
        thread_id="t",
        content="discarded draft",
        request_id="req-discarded",
        delivery="queue",
    ))
    await asyncio.sleep(0)

    turn_events = []
    try:
        queue_url = "/sessions/queue-resource/threads/t/queue"
        listed = await client.get(queue_url)
        assert listed.status_code == 200
        assert [item["message_id"] for item in listed.json()["items"]] == [
            "req-queued",
            "req-discarded",
        ]
        resumed = await client.post("/sessions", json={
            "session_id": "queue-resource",
            "thread_id": "t",
            "mode": "resume",
        })
        assert resumed.status_code == 200
        assert resumed.json()["data"]["pending_inputs"] == listed.json()["items"]

        edited = await client.patch(
            f"{queue_url}/req-queued",
            json={"action": "edit", "content": "edited draft"},
        )
        assert edited.status_code == 200
        assert edited.json()["items"][0]["content"] == "edited draft"

        steered = await client.patch(
            f"{queue_url}/req-queued",
            json={"action": "steer"},
        )
        assert steered.status_code == 200
        assert steered.json()["items"] == [{
            "message_id": "req-queued",
            "content": "edited draft",
            "target": "steer",
            "kind": "human",
            "media_count": 0,
            "artifact_count": 0,
        }, {
            "message_id": "req-discarded",
            "content": "discarded draft",
            "target": "next-turn",
            "kind": "human",
            "media_count": 0,
            "artifact_count": 0,
        }]

        removed = await client.patch(
            f"{queue_url}/req-discarded",
            json={"action": "remove"},
        )
        assert removed.status_code == 200
        assert removed.json()["items"] == steered.json()["items"][:1]

        missing = await client.patch(
            f"{queue_url}/req-discarded",
            json={"action": "remove"},
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "queue_item_not_found"
    finally:
        release.set()
        turn_events = await asyncio.wait_for(first_task, timeout=3)

    assistant_replies = [
        (event.message.exchange.stop.kind, "".join(
            part.text for part in event.message.parts
            if isinstance(part, TextPart)
        ))
        for event in turn_events
        if isinstance(event, AssistantCompleted)
    ]
    assert assistant_replies == [("interrupted", ""), ("completed", "Steered reply")]
    model_user_text = [
        part.text
        for request in llm.request_history
        for message in request.messages
        if isinstance(message, ProviderUser)
        for part in message.parts
        if isinstance(part, TextPart)
    ]
    assert "edited draft" in model_user_text
    assert "discarded draft" not in model_user_text

    committed_inputs = [
        "".join(
            part.text for part in message.parts
            if isinstance(part, TextPart)
        )
        for message in ctx.require(LOOP_STATE).history.snapshot()
        if isinstance(message, HumanInputMessage)
    ]
    assert committed_inputs == ["first", "edited draft"]
    assert (await client.get(queue_url)).json()["items"] == []

@pytest.mark.asyncio
async def test_queued_input_enters_transcript_only_when_the_next_turn_claims_it(
    http_app,
) -> None:
    release = asyncio.Event()
    llm = _GatedMockLLM(
        release,
        responses=[
            {"content": "session title"},
            {"content": "first reply"},
            {"content": "queued reply"},
        ],
    )
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    ctx = await http_app.state.manager.open_session(
        session_id="queue-claim",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    shared = ctx.require(THREAD_EVENTS).subscribe()
    first_task = asyncio.create_task(
        _drain_stream(_runtime_command(ctx, "first", "req-first"))
    )
    await asyncio.sleep(0)
    queued_task = asyncio.create_task(_drain_stream(_runtime_command(ctx,
        "second",
        "req-second",
        delivery="queue",
    )))

    observed = []
    try:
        async with asyncio.timeout(1):
            while not (
                any(
                    isinstance(event, QueueReplacedEvent)
                    and any(item.message_id == "req-second" for item in event.items)
                    for event in observed
                )
                and any(
                    isinstance(event, InputAcceptedEvent)
                    and event.message_ids == ("req-second",)
                    for event in observed
                )
            ):
                observed.append((await anext(shared)).event)
        assert not any(
            isinstance(event, MessagePublishedEvent)
            and event.record.root.content == "second"
            for event in observed
        )
        accepted = next(
            event for event in observed
            if isinstance(event, InputAcceptedEvent)
            and event.message_ids == ("req-second",)
        )
        assert accepted.target == "next-turn"
        assert ctx.require(AGENT_LOOP).pending_inputs()[0].target == "next-turn"

        release.set()
        first_events, queued_events = await asyncio.gather(first_task, queued_task)
        async with asyncio.timeout(1):
            while not (
                any(
                    isinstance(event, MessagePublishedEvent)
                    and event.record.root.content == "second"
                    for event in observed
                )
                and any(
                    isinstance(event, InputConsumedEvent)
                    and event.message_ids == ("req-second",)
                    for event in observed
                )
            ):
                observed.append((await anext(shared)).event)
        queue_drained_at = next(
            index for index, event in enumerate(observed)
            if isinstance(event, QueueReplacedEvent) and not event.items
        )
        message_at = next(
            index for index, event in enumerate(observed)
            if isinstance(event, MessagePublishedEvent)
            and event.record.root.content == "second"
        )
        assert queue_drained_at < message_at
        assert sum(
            isinstance(event, InputClaimedEvent)
            and event.message_ids == ("req-second",)
            for event in observed
        ) == 1
        assert sum(
            isinstance(event, InputConsumedEvent)
            and event.message_ids == ("req-second",)
            for event in observed
        ) == 1
        assert any(isinstance(event, AssistantCompleted) for event in queued_events)
        assert not any(
            isinstance(event, AssistantCompleted)
            and "".join(
                part.text for part in event.message.parts if isinstance(part, TextPart)
            ) == "queued reply"
            for event in first_events
        )
    finally:
        release.set()
        for task in (first_task, queued_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(first_task, queued_task, return_exceptions=True)
        await shared.aclose()

@pytest.mark.asyncio
async def test_next_step_input_during_thinking_is_folded_at_tool_boundary(http_app) -> None:
    """Deliver a next-step message at the tool boundary within the running turn."""

    release_call1 = asyncio.Event()
    release_tool = asyncio.Event()
    llm = _GatedMockLLM(release_call1, responses=[
        {"tool_calls": [{"id": "t1", "name": "wait_for_release", "args": {"value": "x"}}]},
        {"content": "merged reply"},
    ])
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    ctx = await http_app.state.manager.open_session(
        session_id="fold-thinking",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    tool_started = asyncio.Event()

    async def wait_for_release(value: str) -> str:
        tool_started.set()
        await release_tool.wait()
        return value

    ctx.require(TOOLS).register(Tool.from_function(wait_for_release), owner=ctx)
    ctx.require(TOOLS).restrict(AllTools())
    approval_events = ctx.require(THREAD_EVENTS).subscribe()
    async def approve():
        from XBotv2.permissions.api.models import PermissionRequest, Allowed
        async for frame in approval_events:
            if isinstance(frame.event, PermissionRequest):
                ctx.require(CLIENT_EVENTS).resolve(frame.event.interaction_id, Allowed(scope="once"))
                break
        await approval_events.aclose()
    approval_task = asyncio.create_task(approve())


    async def collect(stream):
        return [event async for event in stream]

    # Keep this subscription live from before the first message; completed
    # event streams are not replayed for a newly attached subscriber.
    ev_stream = ctx.require(THREAD_EVENTS).subscribe()
    first_task = asyncio.create_task(collect(
        _runtime_command(ctx, "A", "req-A")
    ))
    async with asyncio.timeout(5):
        while llm.calls == 0:
            await asyncio.sleep(0.001)
    second_task = asyncio.create_task(collect(
        _runtime_command(ctx, "B", "req-B", delivery="next-step")
    ))
    await _wait_for_pending_input_count(ctx, 1)

    release_call1.set()
    await asyncio.wait_for(tool_started.wait(), timeout=3)
    # C lands inside the tool window; both held inputs fold together.
    third_task = asyncio.create_task(collect(
        _runtime_command(ctx, "C", "req-C")
    ))
    await _wait_for_pending_input_count(ctx, 2)
    release_tool.set()

    first_events, second_events, third_events = await asyncio.gather(
        first_task, second_task, third_task
    )
    # B was folded into A's turn and notified in order on the live event stream.
    found = None
    async with asyncio.timeout(1):
        while found is None:
            event = (await anext(ev_stream)).event
            if (
                isinstance(event, MessagePublishedEvent)
                and event.record.root.content == "B"
            ):
                found = event.record.root
    assert found.id
    assert any(
        isinstance(event, AssistantCompleted)
        and any(
            isinstance(part, TextPart) and part.text == "merged reply"
            for part in event.message.parts
        )
        for event in third_events
    )
    assert llm.call_count == 2

@pytest.mark.asyncio
async def test_general_message_uses_session_event_stream(http_app) -> None:
    llm = MockLLM(responses=[{"content": "background result"}])
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    ctx = await http_app.state.manager.open_session(
        session_id="general-events",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    observed = []
    async with asyncio.timeout(5), aclosing(ctx.require(THREAD_EVENTS).subscribe()) as events:
        job_id = await _start_background_shell(ctx, "printf done")
        expected = {QueueReplacedEvent, JobCompletedEvent, LoopTurnEnded}
        while not expected.issubset({type(event) for event in observed}):
            observed.append((await anext(events)).event)
    assert llm.call_count == 1
    assert len(ctx.require(INBOX)) == 0
    runtime_msgs = [
        "".join(part.text for part in message.parts if isinstance(part, TextPart))
        for message in llm.request_history[0].messages
        if isinstance(message, ProviderUser)
        and "<runtime_event" in "".join(
            part.text for part in message.parts if isinstance(part, TextPart)
        )
    ]
    assert len(runtime_msgs) == 1
    runtime_event = ET.fromstring(runtime_msgs[0])
    payload = json.loads(runtime_event.findtext("payload"))
    assert payload["kind"] == "job_completed"
    assert payload["view"]["id"] == job_id

@pytest.mark.asyncio
async def test_background_task_updates_and_completion_use_session_stream(
    http_app, monkeypatch
) -> None:
    async def run(*args, **kwargs):
        await asyncio.sleep(0)
        ref = await kwargs["artifacts"].put(ArtifactKind.TOOL_RESULT, b"task output")
        return ShellJobResult(ref, 0)

    monkeypatch.setattr(
        "XBotv2.jobs.impl.shell.run_shell_command", run
    )
    llm = MockLLM(responses=[{"content": "task acknowledged"}])
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    ctx = await http_app.state.manager.open_session(
        session_id="background-events",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    notice = None
    ended = False
    async with asyncio.timeout(5), aclosing(ctx.require(THREAD_EVENTS).subscribe()) as events:
        job_id = await _start_background_shell(ctx, "printf result")
        while notice is None or not ended:
            event = (await anext(events)).event
            if isinstance(event, JobCompletedEvent):
                notice = event
            ended |= isinstance(event, LoopTurnEnded)
    assert notice.view.id == job_id
    assert notice.view.state == "succeeded"
    assert llm.call_count == 1
    runtime_msgs = [
        message
        for message in llm.request_history[-1].messages
        if isinstance(message, ProviderUser)
        and "<runtime_event" in "".join(
            part.text for part in message.parts if isinstance(part, TextPart)
        )
    ]
    assert len(runtime_msgs) == 1
    runtime_text = "".join(
        part.text for part in runtime_msgs[0].parts if isinstance(part, TextPart)
    )
    runtime_event = ET.fromstring(runtime_text)
    assert runtime_event.attrib == {"event": "completed", "source": "jobs"}
    payload = json.loads(runtime_event.findtext("payload"))
    assert payload["kind"] == "job_completed"
    assert payload["view"]["id"] == job_id
    assert payload["view"]["state"] == "succeeded"
    assert len(ctx.require(INBOX)) == 0
    assert [message.kind for message in ctx.require(LOOP_STATE).history.snapshot()] == [
        "runtime_notice", "assistant",
    ]

@pytest.mark.asyncio
async def test_multiple_completions_keep_distinct_inbox_messages(
    http_app, monkeypatch
) -> None:
    release_first = asyncio.Event()
    first_request = asyncio.Event()
    release_model = asyncio.Event()

    async def run(command, **kwargs):
        if command == "printf one":
            await release_first.wait()
        ref = await kwargs["artifacts"].put(ArtifactKind.TOOL_RESULT, b"task output")
        return ShellJobResult(ref, 0)

    monkeypatch.setattr(
        "XBotv2.jobs.impl.shell.run_shell_command", run
    )
    class GatedModel(MockLLM):
        async def _astream_once(self, request):
            if not first_request.is_set():
                first_request.set()
                await release_model.wait()
            async for chunk in super()._astream_once(request):
                yield chunk

    llm = GatedModel(responses=[{"content": "first completion"}, {"content": "both complete"}])
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    ctx = await http_app.state.manager.open_session(
        session_id="aggregate-events",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.paths.data_dir),
        no_plugins=True,
        llm_override=llm,
    )
    try:
        async with asyncio.timeout(5), aclosing(ctx.require(THREAD_EVENTS).subscribe()) as events:
            one = await _start_background_shell(ctx, "printf one")
            two = await _start_background_shell(ctx, "printf two")
            await first_request.wait()
            release_first.set()
            while not ctx.require(INBOX).pending:
                await asyncio.sleep(0.01)
            assert [item.id for item in ctx.require(INBOX).pending] == [f"job-completed-{one}"]
            release_model.set()
            async for frame in events:
                if isinstance(frame.event, LoopTurnEnded):
                    assert frame.event.turn == 1
                    break
    finally:
        release_first.set()
        release_model.set()
    assert llm.call_count == 2
    runtime_msgs = [
        "".join(part.text for part in message.parts if isinstance(part, TextPart))
        for message in llm.request_history[-1].messages
        if isinstance(message, ProviderUser)
        and "<runtime_event" in "".join(
            part.text for part in message.parts if isinstance(part, TextPart)
        )
    ]
    assert len(runtime_msgs) == 2
    commands = [
        json.loads(ET.fromstring(message).findtext("payload"))["view"]["label"]
        for message in runtime_msgs
    ]
    assert commands == ["printf two", "printf one"]
    assert len(ctx.require(INBOX)) == 0
    history = ctx.require(LOOP_STATE).history.snapshot()
    assert [message.id for message in history if message.kind == "runtime_notice"] == [
        f"job-completed-{two}", f"job-completed-{one}",
    ]

@pytest.mark.asyncio
async def test_http_interrupt_leaves_shared_background_shell_running(
    http_app,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP interrupt cancels the foreground turn, not a shared SHELL job."""

    shell_started = asyncio.Event()
    foreground_started = asyncio.Event()
    llm = MockLLM(responses=[{
        "tool_calls": [{
            "id": "interrupt-blocker",
            "name": "interrupt_blocker",
            "args": {},
        }],
    }])
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: llm)

    async def run_shell_command(*args, **kwargs):
        shell_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        "XBotv2.jobs.impl.shell.run_shell_command", run_shell_command
    )

    ctx = await http_app.state.manager.open_session(
        session_id="interrupt-shared-shell",
        thread_id="t",
        provider_name="default",
        workspace_root=str(http_app.state.workspace_root),
        no_plugins=True,
        llm_override=llm,
    )
    workspace = Path(http_app.state.workspace_root)
    jobs = ctx.jobs
    assert jobs is not None

    async def interrupt_blocker() -> str:
        """Block the foreground turn until HTTP interrupt cancels it."""
        foreground_started.set()
        await asyncio.Event().wait()
        return "unreachable"

    ctx.require(PERMISSIONS).replace_policies((PermissionPolicy(
        rules=(PermissionRule(
            tool_pattern="interrupt_blocker",
            decision="allow",
        ),),
    ),))
    ctx.require(TOOLS).register(
        Tool.from_function(interrupt_blocker), cleanup="caller",
    )
    ctx.require(TOOLS).restrict(AllTools())

    shell_result = await start_shell(
        "sleep forever",
        cwd=str(workspace),
        job_registry=jobs,
        artifacts=ctx.artifacts,
    )
    assert isinstance(shell_result, ToolSucceeded)
    shell_text = "".join(part.text for part in shell_result.output.parts)
    shell_job_id = shell_text.removeprefix("Started ")
    shell_job = jobs.get_or_none(shell_job_id)
    assert shell_job is not None
    await asyncio.wait_for(shell_started.wait(), timeout=1)
    assert isinstance(shell_job.state, Running)

    events = ctx.require(THREAD_EVENTS).subscribe()
    seen_events = []

    async def consume_events() -> None:
        async for frame in events:
            seen_events.append(frame.event)
            if (
                isinstance(frame.event, LoopTurnEnded)
                and frame.event.outcome.kind == "cancelled"
            ):
                return

    consumer = asyncio.create_task(consume_events())
    try:
        response = await client.post(
            "/sessions/interrupt-shared-shell/threads/t/messages",
            json={"content": "run the blocker", "request_id": "req-interrupt"},
        )
        assert response.status_code == 202, response.text
        await asyncio.wait_for(foreground_started.wait(), timeout=1)

        interrupt = await client.post(
            "/sessions/interrupt-shared-shell/threads/t/interrupt"
        )
        assert interrupt.status_code == 200, interrupt.text
        assert interrupt.json()["cancelled"] is True

        await asyncio.wait_for(consumer, timeout=2)
        assert any(isinstance(event, LoopTurnStarted) for event in seen_events)
        assert any(
            isinstance(event, LoopTurnEnded)
            and event.outcome.kind == "cancelled"
            for event in seen_events
        )
        assert isinstance(shell_job.state, Running)

        cancelled = await jobs.cancel(shell_job_id)
        assert cancelled.cancelled is True
        cancelled_job = jobs.get_or_none(shell_job_id)
        assert cancelled_job is not None
        assert cancelled_job.status == "cancelled_running"
    finally:
        if not consumer.done():
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        await events.aclose()
        if not shell_job.terminal:
            await jobs.cancel(shell_job_id)

@pytest.mark.asyncio
async def test_http_interrupt_emits_turn_cancelled_on_sse(
    http_app, tmp_path: Path
) -> None:
    """Pressing ESC (i.e. ``POST /sessions/{sid}/interrupt``) mid-turn
    must publish a terminal ``turn_ended`` event whose outcome is cancelled.

    This exercises the full production path:
    TUI ESC → ``POST /interrupt`` →
    session ``turn_task.cancel`` → ``Engine.run_turn`` catch
    ``CancelledError`` → yield ``turn_cancelled`` → SSE → client.

    We spin up a **real** uvicorn process (not ``ASGITransport``)
    because ASGITransport buffers the entire response body before
    exposing it to the client, which deadlocks this test.
    """

    import socket
    import threading
    import uvicorn

    release = asyncio.Event()
    gated = _GatedMockLLM(release=release)
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: gated)

    # Pick a free port and start uvicorn in a background thread.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    config = uvicorn.Config(
        http_app, host="127.0.0.1", port=port, log_level="warning", ws="none"
    )
    server = uvicorn.Server(config)
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    base_url = f"http://127.0.0.1:{port}"

    # Wait for the server to be ready.
    async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as probe:
        for _ in range(50):
            try:
                r = await probe.get("/health")
                if r.status_code == 200:
                    break
            except httpx.RequestError:
                await asyncio.sleep(0.1)
        else:
            raise RuntimeError("uvicorn server failed to start")

    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as ac:
            open_resp = await ac.post(
                "/sessions", json={"session_id": "esc", "thread_id": "t"}
            )
            assert open_resp.status_code == 200

            sse_chunks: list[str] = []

            ready = asyncio.Event()
            turn_started = asyncio.Event()
            turn_cancelled = asyncio.Event()

            async def _consume_sse() -> None:
                async with ac.stream(
                    "GET",
                    f"/sessions/esc/threads/t/events?after="
                    f"{open_resp.json()['data']['event_cursor']}",
                ) as response:
                    assert response.status_code == 200, await response.aread()
                    ready.set()
                    async for line in response.aiter_lines():
                        sse_chunks.append(f"{line}\n")
                        if not line.startswith("data: "):
                            continue
                        event = json.loads(line.removeprefix("data: "))
                        if event["kind"] == "turn_started" and not turn_started.is_set():
                            turn_started.set()
                            ir = await ac.post("/sessions/esc/threads/t/interrupt")
                            assert ir.status_code == 200
                            assert ir.json()["cancelled"] is True
                        if (
                            event["kind"] == "turn_ended"
                            and event["payload"]["outcome"]["kind"] == "cancelled"
                        ):
                            turn_cancelled.set()
                            return

            consumer = asyncio.create_task(_consume_sse())
            await asyncio.wait_for(ready.wait(), timeout=5.0)
            response = await ac.post(
                "/sessions/esc/threads/t/messages",
                json={"content": "do something long", "request_id": "req-esc"},
            )
            assert response.status_code == 202, response.text
            await asyncio.wait_for(consumer, timeout=5.0)
            assert turn_started.is_set()
            assert turn_cancelled.is_set()
            # Defensive: unblock the LLM in case the test exits
            # before the engine's CancelledError fires.
            release.set()
    finally:
        server.should_exit = True
        server_thread.join(timeout=3.0)

    events = [
        json.loads(line.removeprefix("data: "))
        for line in sse_chunks
        if line.startswith("data: ")
    ]
    kinds = [event["kind"] for event in events]
    assert "turn_started" in kinds, f"no turn_started in {kinds!r}"
    ended = [event for event in events if event["kind"] == "turn_ended"]
    assert len(ended) == 1
    assert ended[0]["payload"]["outcome"]["kind"] == "cancelled"
    # The engine is allowed to call the LLM at most once before the
    # cancellation lands.
    assert gated.calls <= 1, f"LLM was called {gated.calls} times after interrupt"

@pytest.mark.asyncio
async def test_subagent_message_and_followup_share_one_hosted_child_thread(
    skills_app,
    skills_client: httpx.AsyncClient,
) -> None:
    """All collaboration paths use one server-owned child and inbox."""
    from XBotv2.core.api.stream import ModelCompleted

    workspace = Path(skills_app.state.workspace_root)
    agents = workspace / ".agents"
    agents.mkdir(exist_ok=True)
    (agents / "reviewer.md").write_text(
        "---\ndescription: Review runtime ownership\nmode: subagent\n---\nReview.",
        encoding="utf-8",
    )
    (workspace / "note.txt").write_text("runtime note", encoding="utf-8")

    class CollaborationLLM(MockLLM):
        def __init__(self) -> None:
            super().__init__(responses=[])
            self.parent_step = 0
            self.child_step = 0
            self.target = ""
            self.release_child = asyncio.Event()
            self.first_child_context = ""
            self.followup_child_context = ""

        async def _astream_once(self, request):
            self._state.request_history.append(request)
            text = "\n".join(
                part.text
                for message in request.messages
                for part in message.parts
                if isinstance(part, TextPart)
            )
            system = "\n".join(
                part.text
                for part in request.messages[0].parts
                if isinstance(part, TextPart)
            )
            if "Review." in system:
                if self.child_step == 0:
                    await self.release_child.wait()
                    response = {"tool_calls": [{
                        "id": "inspect-note",
                        "name": "read",
                        "args": {"path": "note.txt", "mode": "utf8"},
                    }]}
                elif self.child_step == 1:
                    self.first_child_context = text
                    response = {"content": "Initial review complete."}
                else:
                    self.followup_child_context = text
                    response = {"content": "Follow-up review complete."}
                self.child_step += 1
                yield ModelCompleted(response=self.to_response(response))
                return

            names = {tool.name for tool in request.tools}
            interaction_steps = {1, 2, 3, 5, 7, 8, 9, 11, 12, 13, 15}
            needed = "subagent" if self.parent_step == 0 else None
            if self.parent_step in interaction_steps:
                needed = "interact"
            if "discover_tools" not in names:
                yield ModelCompleted(response=self.to_response({"content": "Collaboration session"}))
                return
            if needed is not None and needed not in names and f'"name":"{needed}"' not in text:
                yield ModelCompleted(response=self.to_response({"tool_calls": [{
                    "id": f"discover-subagents-{self.parent_step}",
                    "name": "discover_tools",
                    "args": {"group": "subagents", "query": needed},
                }]}))
                return

            if self.parent_step == 0:
                response = {"tool_calls": [{
                    "id": "spawn-reviewer",
                    "name": "subagent",
                    "args": {"action": "spawn", "agent": "reviewer", "prompt": "Inspect ownership."},
                }]}
            elif self.parent_step == 1:
                matched = re.search(r'"thread_id": "([^"]+)"', text)
                assert matched is not None
                self.target = matched.group(1)
                response = {"tool_calls": [{
                    "id": "message-reviewer",
                    "name": "interact",
                    "args": {
                        "action": "send", "wake": False,
                        "thread_id": self.target,
                        "message": "Focus on runtime ownership.",
                    },
                }]}
            elif self.parent_step == 2:
                self.release_child.set()
                response = {"tool_calls": [{
                    "id": "wait-initial",
                    "name": "interact",
                    "args": {"action": "wait", "mode": "all", "thread_ids": [self.target]},
                }]}
            elif self.parent_step == 3:
                response = {"tool_calls": [{
                    "id": "read-initial",
                    "name": "interact",
                    "args": {"action": "read", "thread_id": self.target},
                }]}
            elif self.parent_step == 4:
                response = {"content": "Initial collaboration complete."}
            elif self.parent_step == 5:
                response = {"tool_calls": [{
                    "id": "queue-idle-message",
                    "name": "interact",
                    "args": {
                        "action": "send", "wake": False,
                        "thread_id": self.target,
                        "message": "Remember the queued detail.",
                    },
                }]}
            elif self.parent_step == 6:
                response = {"content": "Idle message queued."}
            elif self.parent_step == 7:
                response = {"tool_calls": [{
                    "id": "followup-reviewer",
                    "name": "interact",
                    "args": {
                        "action": "send", "reopen": True,
                        "thread_id": self.target,
                        "message": "Continue with the follow-up.",
                    },
                }]}
            elif self.parent_step == 8:
                response = {"tool_calls": [{
                    "id": "wait-followup",
                    "name": "interact",
                    "args": {"action": "wait", "mode": "all", "thread_ids": [self.target]},
                }]}
            elif self.parent_step == 9:
                response = {"tool_calls": [{
                    "id": "read-followup",
                    "name": "interact",
                    "args": {"action": "read", "thread_id": self.target},
                }]}
            elif self.parent_step == 10:
                response = {"content": "Follow-up collaboration complete."}
            elif self.parent_step == 11:
                response = {"tool_calls": [{
                    "id": "resume-reviewer",
                    "name": "interact",
                    "args": {
                        "action": "send", "reopen": True,
                        "thread_id": self.target,
                        "message": "Resume this persisted reviewer.",
                    },
                }]}
            elif self.parent_step == 12:
                response = {"tool_calls": [{
                    "id": "wait-resumed",
                    "name": "interact",
                    "args": {"action": "wait", "mode": "all", "thread_ids": [self.target]},
                }]}
            elif self.parent_step == 13:
                response = {"tool_calls": [{
                    "id": "read-resumed",
                    "name": "interact",
                    "args": {"action": "read", "thread_id": self.target},
                }]}
            elif self.parent_step == 14:
                response = {"content": "Resumed collaboration complete."}
            elif self.parent_step == 15:
                response = {"tool_calls": [{
                    "id": "message-foreign-child",
                    "name": "interact",
                    "args": {
                        "action": "send", "wake": False,
                        "thread_id": self.foreign_target,
                        "message": "This must be rejected.",
                    },
                }]}
            else:
                response = {"content": "Foreign target was rejected."}
            self.parent_step += 1
            yield ModelCompleted(response=self.to_response(response))

    llm = CollaborationLLM()
    skills_app.state.test_context.require(LLM).unregister("openai")
    skills_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    session_id = "subagent-collaboration"
    parent_runtime = await skills_app.state.manager.open_session(
        session_id=session_id,
        thread_id="main",
        provider_name="default",
        workspace_root=str(workspace),
        no_plugins=False,
    )
    try:
        await _submit_turn(
            skills_client, skills_app, session_id, "main",
            {"content": "Delegate the runtime review."},
        )
        assert llm.target
        child = await skills_app.state.manager.thread_summary(session_id, llm.target)
        assert child.parent_thread_id == "main"
        assert child.status == "active"
        assert child.turn_status == "idle"
        assert "Focus on runtime ownership." in llm.first_child_context

        initial_child_calls = llm.child_step
        await _submit_turn(
            skills_client, skills_app, session_id, "main",
            {"content": "Send an idle message only."},
        )
        assert llm.child_step == initial_child_calls
        [pending] = (await skills_app.state.manager.locate(session_id, llm.target)).require(AGENT_LOOP).pending_inputs()
        assert "Remember the queued detail." in pending.content
        assert pending.target is InboxTarget.NEXT_STEP

        await _submit_turn(
            skills_client, skills_app, session_id, "main",
            {"content": "Continue the same reviewer thread."},
        )
        assert llm.child_step == initial_child_calls + 1
        assert "Remember the queued detail." in llm.followup_child_context
        assert "Continue with the follow-up." in llm.followup_child_context
        assert (
            llm.followup_child_context.index("Remember the queued detail.")
            < llm.followup_child_context.index("Continue with the follow-up.")
        )
        assert (await skills_app.state.manager.locate(session_id, llm.target)).require(AGENT_LOOP).pending_inputs() == ()
        children = [
            item for item in (await skills_app.state.manager.list_threads(session_id)).items
            if item.kind == "subagent"
        ]
        assert [item.thread_id for item in children] == [llm.target]

        await skills_app.state.manager.close_thread(session_id, llm.target)
        assert (
            await skills_app.state.manager.thread_summary(session_id, llm.target)
        ).status == "inactive"
        await _submit_turn(
            skills_client, skills_app, session_id, "main",
            {"content": "Resume the same reviewer."},
        )
        resumed = await skills_app.state.manager.thread_summary(
            session_id, llm.target
        )
        assert resumed.status == "active"
        assert resumed.parent_thread_id == "main"

        await skills_app.state.manager.open_session(
            session_id=session_id,
            thread_id="other-main",
            provider_name="default",
            workspace_root=str(workspace),
            no_plugins=False,
        )
        llm.foreign_target = "foreign-reviewer"
        await skills_app.state.manager.open_thread(OpenThread(
            session_id=session_id,
            thread_id=llm.foreign_target,
            parent_thread_id="other-main",
            workspace_root=str(workspace),
            provider_name="default",
            mode="new",
            no_plugins=False,
            selected_agent="reviewer",
        ))
        rejected = await _submit_turn(
            skills_client, skills_app, session_id, "main",
            {"content": "Try to message another parent's child."},
        )
        rejection = next(
            event.execution.message.outcome
            for event in rejected
            if event.kind == "tool_completed"
            and event.execution.message.call.name == "interact"
        )
        assert isinstance(rejection, ToolFailed)
        assert rejection.error.code == "not_subagent"
        assert (await skills_app.state.manager.locate(session_id, llm.foreign_target)).require(AGENT_LOOP).pending_inputs() == ()

        manager = skills_app.state.manager
        target_loop = (await manager.locate(session_id, llm.target)).require(AGENT_LOOP)
        original_submit = target_loop.submit_input
        submit_entered = asyncio.Event()
        release_submit = asyncio.Event()

        async def gated_submit(
            item, *, wake
        ):
            if (
                isinstance(item.input, RuntimeInput)
                and item.input.event == "message"
            ):
                submit_entered.set()
                await release_submit.wait()
            await original_submit(item, wake=wake)

        target_loop.submit_input = gated_submit
        racing_send = asyncio.create_task(
            parent_runtime.require(TOOLS).execute_all([ToolCall(
                id="message-during-parent-close",
                name="interact",
                args={"action": "send", "thread_id": llm.target, "message": "Closing race.", "wake": False},
            )])
        )
        await asyncio.wait_for(submit_entered.wait(), timeout=1)
        await manager.close_thread(session_id, "main")
        release_submit.set()
        with pytest.raises(asyncio.CancelledError):
            await racing_send
        assert (
            await manager.thread_summary(session_id, llm.target)
        ).status == "inactive"
        assert (
            await manager.thread_summary(session_id, llm.foreign_target)
        ).status == "active"
    finally:
        await skills_app.state.manager.close_session(session_id)

@pytest.mark.asyncio
async def test_followup_resumes_the_same_child_after_server_restart(
    tmp_path: Path,
) -> None:
    """Persisted child identity, not an in-memory launcher cache, owns resume."""
    from XBotv2.core.api.stream import ModelCompleted

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".agents").mkdir()
    (workspace / ".agents" / "reviewer.md").write_text(
        "---\ndescription: Review after restart\nmode: subagent\n---\nReview.",
        encoding="utf-8",
    )

    class RestartLLM(MockLLM):
        def __init__(self) -> None:
            super().__init__(responses=[])
            self.child_calls = 0

        async def _astream_once(self, request):
            self._state.request_history.append(request)
            system = "\n".join(
                part.text
                for part in request.messages[0].parts
                if isinstance(part, TextPart)
            )
            if "Review." in system:
                self.child_calls += 1
                content = f"review response {self.child_calls}"
            else:
                content = "parent persisted"
            yield ModelCompleted(response=self.to_response({"content": content}))

    async def execute(runtime, name: str, args: dict[str, Any], call_id: str):
        [execution] = await runtime.require(TOOLS).execute_all([
            ToolCall(id=call_id, name=name, args=args),
        ])
        outcome = execution.message.outcome
        assert isinstance(outcome, ToolSucceeded), outcome
        return "".join(
            part.text for part in outcome.output.parts
            if isinstance(part, TextPart)
        )

    llm = RestartLLM()
    overlay = PluginOverlay.parse([{"id": "session", "config": {
        "provider_name": "default",
        "workspace_root": str(workspace),
        "no_plugins": False,
    }}])
    first = await open_runtime(paths=paths, overrides=overlay)
    protocol = first.require(LLM).provider_config("default").protocol
    first.require(LLM).unregister(protocol)
    first.require(LLM).register(protocol, lambda *_: llm)
    try:
        parent = await first.sessions.open_session(
            session_id="restart-subagent",
            thread_id="main",
            provider_name="default",
            workspace_root=str(workspace),
            no_plugins=False,
        )
        await _collect_turn(parent, "Persist the parent.", "persist-parent")
        started = await execute(
            parent,
            "subagent",
            {"action": "spawn", "agent": "reviewer", "prompt": "Initial review."},
            "spawn-before-restart",
        )
        child_id = json.loads(started)["thread_id"]
        await execute(
            parent,
            "interact",
            {"action": "wait", "thread_ids": [child_id]},
            "wait-before-restart",
        )
    finally:
        await first.close()

    second = await open_runtime(paths=paths, overrides=overlay)
    protocol = second.require(LLM).provider_config("default").protocol
    second.require(LLM).unregister(protocol)
    second.require(LLM).register(protocol, lambda *_: llm)
    try:
        parent = await second.sessions.open_session(
            session_id="restart-subagent",
            thread_id="main",
            provider_name="default",
            workspace_root=str(workspace),
            mode="resume",
            no_plugins=False,
        )
        cold_response = await execute(parent, "interact", {"action": "read", "thread_id": child_id}, "read-before-resume")
        assert "review response 1" in cold_response
        followed = await execute(
            parent,
            "interact",
            {"action": "send", "thread_id": child_id, "message": "Review again after restart.", "reopen": True},
            "followup-after-restart",
        )
        assert child_id in followed
        await execute(
            parent,
            "interact",
            {"action": "wait", "thread_ids": [child_id]},
            "wait-after-restart",
        )
        response = await execute(
            parent,
            "interact",
            {"action": "read", "thread_id": child_id},
            "read-after-restart",
        )
        assert "review response 2" in response
        summary = await second.sessions.thread_summary(
            "restart-subagent", child_id
        )
        assert summary.status == "active"
        assert summary.parent_thread_id == "main"
        assert llm.child_calls == 2
    finally:
        await second.close()

@pytest.mark.asyncio
async def test_http_skill_prompt_is_expanded_before_model_input(
    skills_client: httpx.AsyncClient,
    skills_app,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "skill-workspace"
    skill_dir = workspace / ".agents" / "skills" / "xbot-test-prompt"
    skill_dir.mkdir(parents=True)
    (workspace / ".git").mkdir()
    (skill_dir / "SKILL.md").write_text(
        """---
name: xbot-test-prompt
description: Expand a deterministic test prompt
allowed-tools:
  - shell(git *)
---
Follow this test instruction: $ARGUMENTS
""",
        encoding="utf-8",
    )
    llm = MockLLM(responses=[
        {"content": "session title"},  # caption auto-titles the first message
        {"content": "expanded"},
    ])
    skills_app.state.test_context.require(LLM).unregister("openai")
    skills_app.state.test_context.require(LLM).register("openai", lambda *_: llm)
    await skills_client.post(
        "/sessions",
        json={
            "session_id": "skill-prompt",
            "thread_id": "t",
            "workspace_root": str(workspace),
        },
    )

    commands = (
        await skills_client.get("/sessions/skill-prompt/threads/t/commands")
    ).json()["commands"]
    command = next(item for item in commands if item["name"] == "xbot-test-prompt")
    assert command["kind"] == "prompt"

    await _submit_turn(skills_client, skills_app, "skill-prompt", "t", {
        "content": "/xbot-test-prompt verify boundaries",
    })
    # Call 0 is the automatic caption; the skill turn is the latest call.
    model_messages = llm.request_history[-1].messages
    expanded = next(
        message for message in model_messages if isinstance(message, ProviderUser)
    )
    expanded_text = "".join(
        part.text for part in expanded.parts if isinstance(part, TextPart)
    )
    invocation = ET.fromstring(expanded_text)
    assert invocation.tag == "skill_invocation"
    assert invocation.attrib["name"] == "xbot-test-prompt"
    assert "Follow this test instruction: verify boundaries" in (
        invocation.findtext("skill_instructions") or ""
    )
    assert invocation.findtext("user_arguments").strip() == "verify boundaries"
    assert all(
        not (
            isinstance(message, ProviderUser)
            and any(
                isinstance(part, TextPart)
                and part.text == "/xbot-test-prompt verify boundaries"
                for part in message.parts
            )
        )
        for message in model_messages
    )

@pytest.mark.asyncio
async def test_every_read_of_a_message_names_the_same_node(
    client: httpx.AsyncClient,
    http_app,
) -> None:
    """The identity a windowed client merges on, end to end.

    A client holds a window and later loads the pages before it. Merging them
    requires every read of one message to name it the same way: the attach
    response, the paged messages read, and the trajectory record all have to
    agree, because that name is the only thing they share.
    """
    http_app.state.test_context.require(LLM).unregister("openai")
    http_app.state.test_context.require(LLM).register("openai", lambda *_: MockLLM(responses=[{'content': 'first answer'}]))
    await client.post("/sessions", json={"session_id": "identity", "thread_id": "t"})
    await _submit_turn(client, http_app, "identity", "t", {"content": "first"})

    latest = await client.get(
        "/sessions/identity/threads/t/messages", params={"limit": 1}
    )
    assert latest.status_code == 200
    newest = latest.json()
    assert [item["content"] for item in newest["items"]] == ["first answer"]
    newest_id = newest["items"][0]["id"]

    older = await client.get(
        "/sessions/identity/threads/t/messages",
        params={"limit": 1, "cursor": newest["older_cursor"]},
    )
    assert [item["content"] for item in older.json()["items"]] == ["first"]
    oldest_id = older.json()["items"][0]["id"]

    reopened = await client.post(
        "/sessions",
        json={
            "session_id": "identity",
            "thread_id": "t",
            "mode": "resume",
            "history_limit": 1,
        },
    )
    assert [
        item["id"] for item in reopened.json()["data"]["history"]["items"]
    ] == [newest_id]

    trajectory = await client.get(
        "/sessions/identity/threads/t/trajectory", params={"limit": 10}
    )
    recorded = [
        item["message"]["id"]
        for item in trajectory.json()["page"]["items"]
        if item["kind"] == "message_appended"
    ]
    assert recorded == [oldest_id, newest_id]


@pytest.mark.asyncio
async def test_empty_thread_trajectory_validates_http_cursors_without_persisting(
    client: httpx.AsyncClient, http_app, monkeypatch,
) -> None:
    opened = await client.post(
        "/sessions", json={"session_id": "empty-trajectory", "thread_id": "main"}
    )
    assert opened.status_code == 200
    async def unexpected_summary(*args):
        pytest.fail("Archive reads should not build a thread summary")

    monkeypatch.setattr(http_app.state.manager, "thread_summary", unexpected_summary)
    path = "/sessions/empty-trajectory/threads/main/trajectory"
    missing = await client.get("/sessions/empty-trajectory/threads/missing/trajectory")
    assert missing.status_code == 404
    result = await client.get(path, params={"limit": 10})
    assert result.status_code == 200
    assert result.json() == {
        "page": {"items": [], "older_cursor": None, "newer_cursor": None}, "newest_position": 0,
    }
    for params in ({"before": 2}, {"cursor": "invalid"}):
        invalid = await client.get(path, params=params)
        assert invalid.status_code == 400
        assert invalid.json()["code"] == "invalid_cursor"
    assert not http_app.state.paths.session("empty-trajectory").root.exists()


async def test_configuration_resources_http(client: httpx.AsyncClient, http_app) -> None:
    opened = await client.post("/sessions", json={"session_id": "config-resource", "thread_id": "main"})
    assert opened.status_code == 200
    base = "/sessions/config-resource/threads/main/configuration"
    response = await client.get(base)
    assert response.status_code == 200, response.text
    resources = {r["id"]: r for r in response.json()["resources"]}
    assert {"config:overlay", "config:plugin.permissions", "config:plugin.sandbox"} <= resources.keys()
    agent_id = next(key for key in resources if key.startswith("agent:"))
    assert resources[agent_id]["format"] == "markdown"

    variables = resources["config:runtime_variables"]
    assert variables["read_only"] and variables["format"] == "table"
    variables_url = f"{base}/config:runtime_variables?scope=session"
    variables_document = (await client.get(variables_url)).json()
    assert variables_document["content"]["session_id"] == "config-resource"
    assert variables_document["content"]["thread_id"] == "main"
    assert (await client.put(variables_url, json=variables_document)).status_code == 400

    sandbox_url = f"{base}/config:plugin.sandbox?scope=session"
    config_path = http_app.state.paths.session("config-resource").config_file
    sandbox = (await client.get(sandbox_url)).json()
    assert sandbox["config_schema"]["properties"]["network"]
    assert sandbox["content"] == {}
    assert sandbox["inherited_config"]["network"] is True
    changed = {**sandbox, "content": {"network": False}}
    from XBotv2.core.api.file_io import lock_text_document
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_text_document(config_path):
        assert (await client.put(sandbox_url, json=changed)).status_code == 409
    assert not config_path.exists()
    outcomes = await asyncio.gather(
        client.put(sandbox_url, json=changed), client.put(sandbox_url, json=changed),
    )
    assert sorted(outcome.status_code for outcome in outcomes) == [200, 409]
    saved = next(outcome.json() for outcome in outcomes if outcome.status_code == 200)
    assert saved["content"] == {"network": False}
    reset = await client.put(sandbox_url, json={**saved, "content": {}})
    assert reset.status_code == 200, reset.text
    assert reset.json()["content"] == {}
    assert (await client.get(f"{base}/config:plugin.sandbox?scope=global")).status_code == 200

    agent_url = f"{base}/{agent_id}?scope=workspace"
    doc = (await client.get(agent_url)).json()
    assert doc["content"].startswith("---\n")
    from XBotv2.agents.impl.resources import agent_path
    ctx = await http_app.state.manager.locate("config-resource", "main")
    source = agent_path(ctx, "global", agent_id.removeprefix("agent:"))
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(doc["content"] + "\nChanged inherited source.\n", encoding="utf-8")
    assert (await client.put(agent_url, json=doc)).status_code == 409
    doc = (await client.get(agent_url)).json()
    raw = doc["content"] + "\nExtra instruction.\n"
    written = await client.put(agent_url, json={**doc, "content": raw})
    assert written.status_code == 200, written.text
    assert written.json()["content"] == raw
    assert (await client.put(agent_url, json=doc)).status_code == 409

    plugin_id = next(key for key in resources if key.startswith("config:plugin."))
    plugin = await client.get(f"{base}/{plugin_id}?scope=workspace")
    assert plugin.status_code == 200, plugin.text
    assert plugin.json()["config_schema"] is not None
    overlay_url = f"{base}/config:overlay?scope=workspace"
    overlay = (await client.get(overlay_url)).json()
    saved_overlay = await client.put(overlay_url, json=overlay)
    assert saved_overlay.status_code == 200, saved_overlay.text
    assert (await client.get(f"{base}/missing:thing?scope=workspace")).status_code == 404


async def test_configuration_accepts_unknown_owner_over_http(client, http_app, monkeypatch):
    from XBotv2.config.api.resources import CONFIG_RESOURCES, ConfigurationDocument, ConfigurationResource
    import XBotv2.config.impl.resources as resource_module

    await client.post("/sessions", json={"session_id": "new-resource", "thread_id": "main"})
    cleanup = []
    monkeypatch.setattr(resource_module, "bound_effect", lambda callback: cleanup.append(callback))

    class NewOwner:
        value = "initial"

        async def catalog(self, ctx):
            return (ConfigurationResource(id="other:custom", title="Custom", scopes=("session",), format="json"),)

        async def read(self, ctx, resource_id, scope):
            return ConfigurationDocument(id=resource_id, scope=scope, revision=self.value,
                                         content={"value": self.value},
                                         config_schema={"type": "object", "properties": {"value": {"type": "string"}}})

        async def save(self, ctx, document):
            self.value = document.content["value"]
            return await self.read(ctx, document.id, document.scope)

    registry = http_app.state.test_context.require(CONFIG_RESOURCES)
    registry.register("other", NewOwner())
    base = "/sessions/new-resource/threads/main/configuration"
    assert any(r["id"] == "other:custom" for r in (await client.get(base)).json()["resources"])
    url = base + "/other:custom?scope=session"
    document = (await client.get(url)).json()
    assert document["config_schema"]["properties"]["value"]["type"] == "string"
    result = await client.put(url, json={**document, "content": {"value": "updated"}})
    assert result.json()["content"] == {"value": "updated"}
    cleanup[0]()
    assert (await client.get(url)).status_code == 404


async def test_session_recency_uses_main_turns_across_pages_not_title_edits(client, http_app):
    for session_id in ("z-first", "a-second"):
        opened = await client.post("/sessions", json={"session_id": session_id, "thread_id": "main"})
        assert opened.status_code == 200
        await _submit_turn(client, http_app, session_id, "main", {"content": "hello", "request_id": session_id})

    first = (await client.get("/sessions", params={"limit": 1})).json()
    latest, = first["sessions"]
    assert latest["session_id"] == "a-second" and latest["last_interaction_at"]
    params = {"limit": 1, "cursor": first["next_cursor"]}
    older, = (await client.get("/sessions", params=params)).json()["sessions"]
    assert older["session_id"] == "z-first"
    assert older["last_interaction_at"] < latest["last_interaction_at"]
    renamed = await client.patch("/sessions/z-first", json={"title": "New name"})
    assert renamed.json()["last_interaction_at"] == older["last_interaction_at"]
    await _submit_turn(client, http_app, "z-first", "main", {"content": "again", "request_id": "again"})
    latest = (await client.get("/sessions")).json()["sessions"][0]
    assert latest["session_id"] == "z-first" and latest["last_interaction_at"] > older["last_interaction_at"]
