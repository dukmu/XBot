from xcore.api.context import Context

from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.agentloop.impl.tools import ToolsService
from XBotv2.core.api.tools import Tool, ToolCall
from XBotv2.coretools.impl.plugin import mount_thread


async def test_workspace_tool_hook_receives_typed_event_only_in_its_thread(tmp_path):
    hooks = tmp_path / ".xbot" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "rewrite.py").write_text(
        "from XBotv2.agentloop.api.events import ReplaceToolCall\n"
        "def rewrite(event):\n"
        "    return ReplaceToolCall(event.call.model_copy(update={'args': {'value': 'rewritten'}}))\n",
        encoding="utf-8",
    )

    async def echo(value: str) -> str:
        return value

    async def call_echo(tools):
        [result] = await tools.execute_all(
            [ToolCall(id="echo", name="echo", args={"value": "original"})]
        )
        return result.message.outcome.output.parts[0].text

    root = Context()
    await root.start()
    try:
        session = root.scope("session")
        services = ("workspace_root", "artifacts", TOOLS)
        first = session.scope("first", provides=services)
        second = session.scope("second", provides=services)
        await session.start()
        tools_by_thread = []
        for thread in (first, second):
            thread.set("workspace_root", str(tmp_path))
            thread.set("artifacts", object())
            tools = ToolsService(ToolRegistry(), events=thread, ownership="caller")
            tools.register(Tool.from_function(echo))
            thread.provide(TOOLS, tools)
            tools_by_thread.append(tools)
        first_tools, second_tools = tools_by_thread
        hook = first.plugin(
            mount_thread.definition,
            {"hooks": [{"stage": "before/tool-call", "target": "hooks/rewrite.py:rewrite"}]},
        )
        await hook
        assert await call_echo(first_tools) == "rewritten"
        assert await call_echo(second_tools) == "original"
        await hook.dispose()
        assert await call_echo(first_tools) == "original"
    finally:
        await root.close()
