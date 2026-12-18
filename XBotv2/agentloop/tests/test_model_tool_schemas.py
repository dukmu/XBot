from dataclasses import replace
from types import SimpleNamespace

from XBotv2.agentloop.api.contracts import AllTools
from XBotv2.agentloop.impl.engine import Engine
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.agentloop.impl.tools import ToolsService
from XBotv2.core.api.domain import (
    GenerationSettings, ModelRoute, ResolvedModelSelection, StandardGenerationMode,
)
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
        model_client=object(), tools=tools,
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
    assert tools.presentation.discover_tools(query="browser_open") == (
        "Schemas available on the next model step: browser_open"
    )
    revealed = tools.schemas()
    assert [schema.name for schema in revealed] == ["discover_tools", "read", "browser_open"]
    assert revealed[1] is initial[1]

    tools.restrict(("discover_tools", "read", "browser_close"))
    assert "browser_open" not in tools.presentation.discover_tools("browser")
    assert [schema.name for schema in tools.schemas()] == ["discover_tools", "read", "browser_close"]
    tools.restrict(("read", "browser_open"))
    assert [schema.name for schema in tools.schemas()] == ["browser_open", "read"]


def test_discovery_browses_larger_groups_without_loading_and_appends_ranked_schemas():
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
    assert tools.presentation.discover_tools(query="browser_screenshot").endswith(
        "browser_screenshot"
    )
    after = tools.schemas()
    result = tools.presentation.discover_tools(query="Click a button on a page")
    assert result == "Schemas available on the next model step: browser_click"
    final = tools.schemas()
    assert final[: len(after)] == after
    assert len(final) == len(after) + 1

    assert (
        tools.presentation.discover_tools(
            group="browser", query="browser_open browser_read, browser_close browser_click"
        )
        == "Schemas available on the next model step: browser_open, browser_read, browser_close, browser_click"
    )
    expanded = tools.schemas()
    assert expanded[: len(final)] == final
    assert [schema.name for schema in expanded[len(final):]] == [
        "browser_open", "browser_read", "browser_close",
    ]
    assert (
        tools.presentation.discover_tools(
            group="browser", query="browser_close browser_open, browser_read"
        )
        == "Schemas available on the next model step: browser_close, browser_open, browser_read"
    )
    assert tools.schemas() == expanded
