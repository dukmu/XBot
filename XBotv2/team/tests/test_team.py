"""Exercise the common teams contract through the product plugin and routes."""

import json
from dataclasses import replace

import httpx
import pytest

from XBotv2.agentloop.api.contracts import AGENT_LOOP, TOOLS
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.tools import ToolCall
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.permissions.api.models import PermissionPolicy
from XBotv2.core.api.domain import OperationThreadScope
from XBotv2.session.api.contracts import SESSIONS, OpenThread
from XBotv2.team.api.service import TEAM
from XBotv2.tests.runtime import thread_scope


def actor(thread_id="main", session_id="team-session"):
    return OperationThreadScope(session_id=session_id, thread_id=thread_id).model_dump()


async def operation(client, action, request, *, status=200):
    response = await client.post(
        "/operations", json={"operation": f"teams.{action}", "request": request}
    )
    assert response.status_code == status, (response.status_code, response.text)
    return response.json()


@pytest.mark.asyncio
async def test_board_management_publication_and_fork(temp_data_dir, temp_workspace):
    paths = RuntimePaths.from_data_dir(temp_data_dir)
    scope = await thread_scope(
        paths=paths,
        session_id="team-session",
        workspace_root=temp_workspace,
        llm_override=MockLLM(responses=[{"content": "received"}]),
        extra_plugins=[{"id": "caption", "config": {"auto": False}}],
    )
    try:
        sessions = scope.require(SESSIONS)
        child_request = OpenThread(
            session_id="team-session",
            thread_id="child",
            parent_thread_id="main",
            workspace_root=str(temp_workspace),
            mode="new",
            provider_name=None,
            no_plugins=False,
            model_override=MockLLM(responses=[{"content": "received"}]),
        )
        await sessions.open_thread(child_request)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=scope.root.server), base_url="http://test"
        ) as client:
            create = {
                "actor": actor(),
                "action": "create",
                "name": "release",
                "members": ["child"],
                "operation_id": "create-once",
            }
            team = await operation(client, "manage", create)
            identity = team["team_id"]
            assert team["manager"] == "main" and team["members"] == ["main", "child"]
            assert team["revision"] == 1
            assert await operation(client, "manage", create) == team
            conflict = await operation(client, "manage", {**create, "name": "changed"}, status=409)
            assert conflict["code"] == "operation_conflict"
            assert (
                await operation(
                    client,
                    "manage",
                    {
                        "actor": actor("child"),
                        "action": "update",
                        "team_id": identity,
                        "members": ["missing"],
                    },
                    status=403,
                )
            )["code"] == "not_team_manager"
            assert (
                await operation(
                    client,
                    "manage",
                    {
                        "actor": actor(),
                        "action": "update",
                        "team_id": identity,
                        "expected_revision": 8,
                    },
                    status=409,
                )
            )["code"] == "team_changed"
            updated = await operation(
                client,
                "manage",
                {
                    "actor": actor(),
                    "action": "update",
                    "team_id": identity,
                    "name": "release proof",
                    "expected_revision": 1,
                },
            )
            assert updated["name"] == "release proof" and updated["revision"] == 2

            await sessions.close_thread("team-session", "child")
            notice = {
                "actor": actor(),
                "team_id": identity,
                "text": "Verify the release file.",
                "mentions": ["child"],
                "delivery": "queue",
                "operation_id": "publish-once",
            }
            rejected = await operation(
                client, "publish",
                {**notice, "actor": actor("child"), "operation_id": "closed-publish"},
                status=409,
            )
            assert rejected["code"] == "thread_closed"
            first = await operation(client, "publish", notice)
            message = first["message"]
            assert first["deliveries"][0]["accepted"] is False
            assert (await operation(client, "list", actor("child")))["teams"] == [updated]
            assert (
                await operation(
                    client,
                    "read",
                    {
                        "actor": actor("child"),
                        "team_id": identity,
                        "selection": {"latest": 1},
                    },
                )
            )["messages"] == [message]

            child = await sessions.open_thread(replace(child_request, mode="resume"))
            for _ in range(2):
                replay = await operation(client, "publish", notice)
                assert replay["message"] == message
                assert replay["deliveries"] == [{"thread_id": "child", "accepted": True}]
            runtime = child.require(AGENT_LOOP)
            if runtime.wakeup_task is not None:
                await runtime.wakeup_task
            history = child.loop_state.history.snapshot()
            assert (
                sum(
                    message["message_id"] in getattr(part, "text", "")
                    for record in history
                    for part in getattr(record, "parts", ())
                )
                == 1
            )
            conflict = await operation(
                client, "publish", {**notice, "text": "different"}, status=409
            )
            assert conflict["code"] == "operation_conflict"
            assert (
                await operation(
                    client,
                    "read",
                    {
                        "actor": actor(),
                        "team_id": identity,
                        "selection": {"ids": [message["message_id"], "missing"]},
                    },
                )
            ) == {"total": 1, "messages": [message], "missing_ids": ["missing"]}

            fork = await sessions.fork_session("team-session")
            copied = await operation(
                client,
                "read",
                {
                    "actor": actor(session_id=fork),
                    "team_id": identity,
                    "selection": {"latest": 1},
                },
            )
            assert copied["messages"] == [message]
            await operation(
                client,
                "manage",
                {
                    "actor": actor(),
                    "action": "dissolve",
                    "team_id": identity,
                    "expected_revision": 2,
                    "operation_id": "dissolve-once",
                },
            )
            assert (await operation(client, "list", actor()))["teams"] == []
            assert (
                await operation(
                    client,
                    "read",
                    {
                        "actor": actor(session_id=fork),
                        "team_id": identity,
                        "selection": {"total": True},
                    },
                )
            )["total"] == 1
    finally:
        await scope.root.close()


@pytest.mark.asyncio
async def test_model_tool_uses_structured_team_schema(temp_data_dir, temp_workspace):
    scope = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="team-session",
        workspace_root=temp_workspace,
        llm_override=MockLLM(responses=[{"content": "ready"}]),
    )
    try:
        scope.permissions.replace_policies((PermissionPolicy(default_decision="allow"),))
        tools = scope.require(TOOLS)
        assert "team" in tools.registered_names()
        assert not any(name.startswith("team_") for name in tools.registered_names())
        assert scope.require(TEAM)

        async def invoke(arguments, identity):
            execution = [
                item
                async for item in tools.execute_each(
                    [ToolCall(id=identity, name="team", args=arguments)],
                    assistant_message_id=f"assistant-{identity}",
                )
            ]
            result = execution[0].message.outcome
            assert result.kind == "succeeded", result
            return json.loads(result.output.parts[0].text)

        team = await invoke({"action": "create", "name": "review", "members": []}, "create")
        identity = team["team_id"]
        await invoke(
            {"action": "publish", "team_id": identity, "text": "proof", "notify": "none"}, "publish"
        )
        page = await invoke(
            {"action": "read", "team_id": identity, "selection": {"mode": "count"}}, "read"
        )
        assert page == {"total": 1, "messages": [], "missing_ids": []}
    finally:
        await scope.root.close()


@pytest.mark.asyncio
async def test_team_can_be_disabled_with_the_plugin_overlay(temp_data_dir, temp_workspace):
    scope = await thread_scope(
        paths=RuntimePaths.from_data_dir(temp_data_dir),
        session_id="team-disabled",
        workspace_root=temp_workspace,
        llm_override=MockLLM(responses=[{"content": "ready"}]),
        extra_plugins=[{"id": "teams", "disabled": True}],
    )
    try:
        assert "team" not in scope.require(TOOLS).registered_names()
        assert scope.get(TEAM, strict=False) is None
    finally:
        await scope.root.close()
