import asyncio
import json
from uuid import uuid4

from XBotv2.agentloop.api.contracts import AGENT_LOOP, TOOLS
from XBotv2.agentloop.api.context import BuiltContext
from XBotv2.agentloop.api.context_events import CONTEXT_COMPONENTS_BUILT
from XBotv2.agents.api.contracts import AGENT_RUNTIME
from XBotv2.caption.api.models import CaptionConfig
from XBotv2.commands.api.contracts import COMMANDS
from XBotv2.compact.api.contracts import CompactConfig
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.tools import ToolCall, ToolFailed, ToolSucceeded
from XBotv2.llm.api.contracts import AUXILIARY_USAGE_OBSERVED
from XBotv2.loader.api.contracts import PluginOverlay, PluginTree
from XBotv2.loader.api.tree import DEFAULT_TREE
from XBotv2.session.api.contracts import SESSIONS
from XBotv2.tests.runtime import thread_scope


def provider(default, models, reply, context_window=8192):
    return {
        "protocol": "mock",
        "default_model": default,
        "models": [
            {
                "model": model, "max_context_tokens": context_window, "max_output_tokens": 256,
                "reasoning_effort": "low", "effort": ["low", "high"],
                "mock_responses": [{"content": reply}] * 12,
            }
            for model in models
        ],
    }


def configuration():
    return [
        {"id": "llm", "config": {"default_provider": "chat-probe", "providers": {
            "chat-probe": provider("first", ["first", "second"], "Conversation response"),
            "worker-probe": provider("worker", ["worker"], "Auxiliary response", context_window=2048),
        }}},
    ]


async def tool(scope, name, **args):
    [result] = await scope.require(TOOLS).execute_all([ToolCall(id=uuid4().hex, name=name, args=args)])
    return result.message.outcome


def payload(outcome):
    assert isinstance(outcome, ToolSucceeded), outcome
    return json.loads(outcome.output.parts[0].text)


async def send(scope, text):
    loop = scope.require(AGENT_LOOP)
    await loop.send_message(text, uuid4().hex)
    async with asyncio.timeout(8):
        while loop.busy:
            await asyncio.sleep(0.005)


def test_layered_configuration_can_clear_a_fixed_auxiliary_route():
    tree = PluginTree.from_yaml(DEFAULT_TREE)
    for name, config in (("caption", CaptionConfig), ("compact", CompactConfig)):
        route = {"provider": "worker-probe", "model": "worker"}
        fixed = tree.patched_with(PluginOverlay.parse([{"id": name, "config": {"model_route": route}}]))
        inherited = fixed.patched_with(PluginOverlay.parse([{"id": name, "config": {"model_route": None}}]))
        assert config.model_validate(fixed.entry(name).config).model_route.model == "worker"
        assert config.model_validate(inherited.entry(name).config).model_route is None


async def test_catalog_discovery_and_child_selection_through_tools(tmp_path, monkeypatch):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "workspace"
    definitions = workspace / ".agents"
    definitions.mkdir(parents=True)
    (definitions / "reviewer.md").write_text(
        "---\ndescription: Review a change\nmode: subagent\nmodel_policy:\n"
        "  route: {provider: chat-probe, model: first}\n"
        "  generation: {kind: reasoning, effort: high}\n---\nReview the change.\n",
        encoding="utf-8",
    )
    plugins = configuration()
    monkeypatch.delenv("XBOT_TEST_MISSING_KEY", raising=False)
    plugins[0]["config"]["providers"]["missing-key"] = {
        **provider("model", ["model"], ""), "protocol": "openai", "api_key_env": "XBOT_TEST_MISSING_KEY",
    }
    scope = await thread_scope(
        paths=paths, workspace_root=workspace, session_id="delegation",
        extra_plugins=[*plugins, {"id": "subagents", "config": {
            "allowed_model_routes": [{"provider": "worker-probe", "model": "worker"}],
        }}],
    )
    try:
        tools = scope.require(TOOLS)
        assert "list_models" not in {schema.name for schema in tools.schemas()}
        result = payload(await tool(scope, "discover_tools", query="list_models, subagent, interact"))
        assert [item["name"] for item in result["tools"]] == ["list_models", "subagent", "interact"]
        assert "list_models" not in {schema.name for schema in tools.schemas()}
        catalog = payload(await tool(scope, "list_models"))
        assert catalog["default"] == "chat-probe"
        assert all("models" not in entry for entry in catalog["providers"])
        entries = {entry["name"]: entry for entry in catalog["providers"]}
        assert "unavailable_reason" not in entries["chat-probe"]
        assert "XBOT_TEST_MISSING_KEY" in entries["missing-key"]["unavailable_reason"]
        details = payload(await tool(scope, "list_models", provider="chat-probe", model="second"))
        assert details["effort"] == ["low", "high"]

        runtime = scope.require(AGENT_RUNTIME)
        await runtime.select_provider("chat-probe", "second")
        await runtime.select_effort("high")
        inherited = payload(await tool(scope, "subagent", action="spawn", prompt="Inherit this model"))
        assert (inherited["provider"], inherited["model"], inherited["reasoning_effort"]) == (
            "chat-probe", "second", "high",
        )
        role = payload(await tool(scope, "subagent", action="inspect", agent="reviewer"))
        assert role["agent"]["model_policy"]["route"]["model"] == "first"
        assert role["allowed_model_routes"] == [{"provider": "worker-probe", "model": "worker"}]
        assert role["default_task_timeout_seconds"] == 0
        blocked = await tool(scope, "subagent", action="spawn", prompt="Blocked", provider="chat-probe", model="first")
        assert isinstance(blocked, ToolFailed)
        assert blocked.error.code == "model_route_not_allowed"
        fixed = payload(await tool(
            scope, "subagent", action="spawn", agent="reviewer", prompt="Use the role route",
            reasoning_effort="low",
        ))
        assert (fixed["provider"], fixed["model"], fixed["reasoning_effort"]) == ("chat-probe", "first", "low")

        child = payload(await tool(
            scope, "subagent", action="spawn", agent="reviewer", prompt="Use a specific worker",
            provider="worker-probe", model="worker",
        ))
        assert (child["provider"], child["model"], child["reasoning_effort"]) == (
            "worker-probe", "worker", "low",
        )
        identity = child["thread_id"]
        await tool(scope, "interact", action="wait", thread_ids=[identity], timeout_seconds=5)
        await tool(scope, "interact", action="close", thread_id=identity)
        cold = payload(await tool(scope, "subagent", action="inspect", thread_id=identity))
        assert (cold["state"], cold["provider"], cold["model"], cold["reasoning_effort"]) == (
            "closed", "worker-probe", "worker", "low",
        )
        await runtime.select_provider("chat-probe", "first")
        await tool(scope, "interact", action="resume", thread_id=identity)
        active = await scope.require(SESSIONS).locate("delegation", identity)
        assert active.require(AGENT_RUNTIME).current_selection().provider == "worker-probe"

        context = BuiltContext([])
        await scope.emit(CONTEXT_COMPONENTS_BUILT, context)
        prompts = {component.source: component.text for component in context.components}
        assert "list_models" in prompts["xbot.llm.model_catalog"]
        assert "interact(action='read'" in prompts["xbot.subagents"]
        tools.exclude(["interact", "list_models"])
        filtered = BuiltContext([])
        await scope.emit(CONTEXT_COMPONENTS_BUILT, filtered)
        prompts = {component.source: component.text for component in filtered.components}
        assert "xbot.llm.model_catalog" not in prompts
        assert "interact(" not in prompts["xbot.subagents"]
    finally:
        await scope.root.close()


async def test_caption_and_compact_use_fixed_routes_without_switching_the_thread(tmp_path):
    fixed = {"provider": "worker-probe", "model": "worker"}
    scope = await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"), session_id="auxiliary",
        extra_plugins=[*configuration(),
            {"id": "caption", "config": {"model_caption": True, "model_route": fixed}},
            {"id": "compact", "config": {"automatic": False, "keep_recent_turns": 1, "model_route": fixed}},
        ],
    )
    events = []

    async def observe(event):
        events.append(event.observation)

    scope.on(AUXILIARY_USAGE_OBSERVED, observe)
    try:
        for index in range(3):
            await send(scope, f"Conversation message {index}")
        assert scope.require("caption").title == "Auxiliary response"
        commands = scope.require(COMMANDS)
        compact = await commands.invoke(commands.get("compact"), "")
        assert compact.status == "ok", compact
        assert [(item.purpose.owner, item.selection.route.provider) for item in events] == [
            ("caption", "worker-probe"), ("compact", "worker-probe"),
        ]
        assert events[1].selection.context_window == 2048
        assert events[0].selection.generation.max_output_tokens == 256
        assert scope.require(AGENT_RUNTIME).current_selection().provider == "chat-probe"
        await send(scope, "Continue the main conversation")
        summary = await scope.require(SESSIONS).thread_summary("auxiliary", "main")
        assert summary.provider == "chat-probe"
    finally:
        await scope.root.close()


async def test_caption_uses_the_lowest_effort_and_keeps_the_main_model_selection(tmp_path):
    plugins = configuration()
    llm = plugins[0]["config"]["providers"]["chat-probe"]
    model = llm["models"][0]
    model.update(
        reasoning_effort="high", effort=["low", "none", "high"], max_output_tokens=8192,
        max_context_tokens=32768,
        mock_responses=[{"content": "Short title"}, {"content": "Full reply"}],
    )
    scope = await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"), session_id="caption-effort",
        extra_plugins=[*plugins, {"id": "caption", "config": {
            "model_caption": True, "model_route": None,
        }}],
    )
    observations = []

    async def observe(event):
        observations.append(event.observation)

    scope.on(AUXILIARY_USAGE_OBSERVED, observe)
    try:
        await send(scope, "Write a test for routing.")
        [observation] = observations
        assert observation.selection.generation.mode.effort == "none"
        assert observation.selection.generation.max_output_tokens == 4096
        assert scope.require(AGENT_RUNTIME).current_selection().model_mode == "high"
        assert scope.require("caption").title == "Short title"
    finally:
        await scope.root.close()
