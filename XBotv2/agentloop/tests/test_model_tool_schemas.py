import json
from dataclasses import replace
from types import SimpleNamespace

from XBotv2.agentloop.api.contracts import AllTools
from XBotv2.agentloop.impl.engine import Engine
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.agentloop.impl.tools import ToolsService
from XBotv2.core.api.domain import (
    GenerationSettings,
    ModelRoute,
    ResolvedModelSelection,
    StandardGenerationMode,
)
from XBotv2.core.api.providers import ProviderCapabilities
from XBotv2.core.api.tools import Tool


async def test_requests_reuse_schemas_and_follow_tool_changes():
    def first(value: int) -> str:
        return str(value)

    def second(value: str) -> str:
        return value

    tools = ToolsService(ToolRegistry(), ownership="caller")
    original = Tool.from_function(first)
    tools.register(original)
    selection = ResolvedModelSelection(
        route=ModelRoute(provider="mock", model="test"),
        generation=GenerationSettings(mode=StandardGenerationMode(), max_output_tokens=128),
        context_window=4096,
    )
    state = SimpleNamespace(
        session=SimpleNamespace(),
        metadata=SimpleNamespace(value=SimpleNamespace(runtime_selection=SimpleNamespace(model=selection))),
        history=SimpleNamespace(surface_revision=0),
    )
    async def dispatch(*args, **kwargs):
        return None

    engine = Engine(
        model_client=SimpleNamespace(capabilities=ProviderCapabilities()), tools=tools,
        events=SimpleNamespace(serial=dispatch, emit=dispatch), state=state,
        user_identity=object(), memory="", inbox=object(),
    )

    async def request():
        return (await engine._prepare_model_request([], finalizing=False)).request

    one = await request()
    two = await request()
    assert one.tools[0] is two.tools[0]
    assert one.tools[0].parameters == original.parameters
    tools.register(Tool.from_function(second))
    both = await request()
    assert [item.name for item in both.tools] == ["first", "second"]
    assert both.tools[0] is one.tools[0]
    tools.restrict(("second",))
    assert [item.name for item in (await request()).tools] == ["second"]
    tools.restrict(AllTools())
    tools.exclude(["first"])
    assert [item.name for item in (await request()).tools] == ["second"]
    tools.restrict(AllTools())
    tools.unregister("second")
    assert [item.name for item in (await request()).tools] == ["first"]


def test_discovery_keeps_core_schemas_stable_and_respects_tool_selection():
    def read(path: str) -> str:
        return path

    def browser_open(url: str) -> str:
        return url

    def browser_close() -> None:
        pass

    tools = ToolsService(ToolRegistry(), ownership="caller")
    tools.register(Tool.from_function(tools.presentation.discover_tools))
    for function in (browser_open, browser_close):
        tools.register(
            replace(
                Tool.from_function(function),
                description="Manage a tab opened with browser_open",
                disclosure_group="browser",
            )
        )
    tools.register(Tool.from_function(read))
    initial = tools.schemas()
    assert [schema.name for schema in initial] == ["discover_tools", "read"]
    assert initial[0].description.endswith("Available families: browser.")
    assert tools.resolve("browser_open") is not None
    assert "browser (2)" in tools.presentation.discover_tools()
    result = json.loads(tools.presentation.discover_tools(query="browser_open"))
    assert [tool["name"] for tool in result["tools"]] == ["browser_open"]
    assert "url" in result["tools"][0]["parameters"]["properties"]
    assert tools.schemas() is initial

    tools.restrict(("discover_tools", "read", "browser_close"))
    matches = json.loads(tools.presentation.discover_tools("browser"))["tools"]
    assert [item["name"] for item in matches] == ["browser_close"]
    assert [schema.name for schema in tools.schemas()] == ["discover_tools", "read"]
    tools.restrict(("read", "browser_open"))
    assert [schema.name for schema in tools.schemas()] == ["browser_open", "read"]


def test_discovery_browses_larger_groups_and_returns_ranked_schemas_without_mutation():
    def helper() -> None:
        pass

    tools = ToolsService(ToolRegistry(), ownership="caller")
    tools.register(Tool.from_function(tools.presentation.discover_tools))
    definitions = {
        "browser_open": "Open a page",
        "browser_click": "Click a button on a page",
        "browser_screenshot": "Capture a page screenshot",
        "browser_read": "Read text from a page",
        "browser_close": "Close the page after a click",
        **{f"browser_custom_{i}": "Optional action" for i in range(10)},
    }
    for name, description in definitions.items():
        tools.register(
            replace(
                Tool.from_function(helper, name=name),
                description=description,
                disclosure_group="browser",
            )
        )
    before = tools.schemas()
    listing = tools.presentation.discover_tools(group="browser")
    assert all(name in listing for name in definitions)
    assert tools.schemas() == before

    def names(query):
        result = json.loads(tools.presentation.discover_tools(group="browser", query=query))
        return [item["name"] for item in result["tools"]]

    assert names("browser_screenshot") == ["browser_screenshot"]
    assert names("Click a button on a page") == ["browser_click"]
    assert names("browser_open browser_read, browser_close browser_click") == [
        "browser_open", "browser_read", "browser_close", "browser_click",
    ]
    assert names("browser_close browser_open, browser_read") == ["browser_close", "browser_open", "browser_read"]
    assert tools.schemas() is before
