"""MCP plugin lifecycle and Tool registration."""

from __future__ import annotations
import asyncio
from XBotv2.interactions.api.contracts import INTERACTIONS
from XBotv2.llm.api.contracts import MODEL

from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.agentloop.api.state import LOOP_STATE
from dataclasses import replace
import json
from XBotv2.agentloop.api.events import THREAD_INITIALIZED
from XBotv2.agentloop.api.events import ThreadInitialized
from XBotv2.core.api.tools import Tool, ToolOutcome, failed_text, succeeded_text
from XBotv2.agentloop.api.events import Events, SessionLifecycle
from XBotv2.session.api.events import COLLECT_STATUS_SLOTS, StatusSlots
from xcore.api.context import Context
from pydantic import JsonValue
from typing import TYPE_CHECKING
from XBotv2.mcp_plugin.api.models import MCPConfig, MCP_PLUGIN_ID
import logging

if TYPE_CHECKING:
    from .mcp_client import MCPClient

logger = logging.getLogger("xbotv2.mcp")


class MCPResourceHandler:
    def __init__(self, client: MCPClient, server: str, *, subscriptions: bool) -> None:
        self._client = client
        self._server = server
        self.operations = ["list", "read"]
        if subscriptions:
            self.operations.extend(["subscribe", "unsubscribe"])

    async def invoke(self, operation: str, uri: str = "") -> ToolOutcome:
        """List, read, subscribe to, or unsubscribe from MCP resources."""
        if operation == "list":
            return _protocol_result(await self._client.list_resources(self._server))
        if operation == "read" and uri:
            return _protocol_result(await self._client.read_resource(self._server, uri))
        if operation == "subscribe" and "subscribe" in self.operations and uri:
            return _protocol_result(await self._client.subscribe_resource(self._server, uri))
        if operation == "unsubscribe" and "unsubscribe" in self.operations and uri:
            return _protocol_result(await self._client.unsubscribe_resource(self._server, uri))
        return failed_text(
            "invalid_mcp_resource_request",
            f"Unsupported resource operation or missing uri: {operation}",
        )


class MCPPromptHandler:
    def __init__(self, client: MCPClient, server: str) -> None:
        self._client = client
        self._server = server

    async def invoke(
        self,
        operation: str,
        name: str = "",
        arguments: dict[str, str] | None = None,
    ) -> ToolOutcome:
        """List MCP prompts or render one prompt with arguments."""
        if operation == "list":
            return _protocol_result({
                "prompts": await self._client.list_prompts(self._server),
            })
        if operation == "get" and name:
            return _protocol_result(
                await self._client.get_prompt(self._server, name, arguments)
            )
        return failed_text(
            "invalid_mcp_prompt_request",
            f"Unsupported prompt operation or missing name: {operation}",
        )


class MCPCompletionHandler:
    def __init__(self, client: MCPClient, server: str) -> None:
        self._client = client
        self._server = server

    async def invoke(
        self,
        reference_type: str,
        reference: str,
        argument: dict[str, str],
        context_arguments: dict[str, str] | None = None,
    ) -> ToolOutcome:
        """Complete an MCP prompt argument or resource-template argument."""
        ref = {
            "type": "ref/resource" if reference_type == "resource" else "ref/prompt",
            "uri" if reference_type == "resource" else "name": reference,
        }
        return _protocol_result(await self._client.complete(
            self._server,
            ref,
            argument,
            context_arguments,
        ))


class MCPPlugin:
    inject = (TOOLS, MODEL, "thread_info", LOOP_STATE)
    name = MCP_PLUGIN_ID
    Config = MCPConfig

    def __init__(self) -> None:
        from .mcp_client import MCPClient

        self._client = MCPClient()
        self._config = MCPConfig()
        self._server_status: dict[str, dict[str, JsonValue]] = {}
        self._server_tools: dict[str, list[tuple[str, Tool]]] = {}
        self._initialized = False

    def apply(self, ctx: Context, config: MCPConfig) -> None:
        self._owner = ctx
        self._tools = ctx.require(TOOLS)
        self._model = ctx.require(MODEL)
        self._session = ctx.thread_info
        self._loop_state = ctx.require(LOOP_STATE)
        self._config = config
        ctx.pre_stop(self._dispose)
        ctx.on(THREAD_INITIALIZED, self._on_session_init)
        ctx.on(Events.SESSION_CLOSE, self._on_session_close)
        ctx.on(COLLECT_STATUS_SLOTS, self._report_startup_warning)

    async def _on_session_init(self, _event: ThreadInitialized) -> None:
        from .callbacks import client_callbacks

        if self._initialized:
            return
        servers = self._config.servers
        concurrency = asyncio.Semaphore(4)

        async def connect(name, config):
            async with concurrency:
                return await self._client.connect_and_list(
                    name,
                    config.model_dump(mode="python"),
                    callbacks=client_callbacks(
                        self._model,
                        self._owner.get(INTERACTIONS, strict=False),
                        self._session,
                        self._owner,
                        lambda: self._loop_state.metadata.value.runtime_selection.model,
                    ),
                )

        enabled = {}
        for server_name, server_cfg in servers.items():
            if not server_name:
                raise ValueError("MCP server names must be non-empty strings")
            if not server_cfg.enabled:
                self._server_status[server_name] = {"status": "disabled"}
                continue
            enabled[server_name] = server_cfg
        results = await asyncio.gather(
            *(connect(name, config) for name, config in enabled.items()),
            return_exceptions=True,
        )
        for (server_name, server_cfg), result in zip(enabled.items(), results, strict=True):
            try:
                if isinstance(result, BaseException):
                    raise result
                registered_names = self._register_server_tools(server_name, result)
            except Exception as exc:
                await self._rollback_server(server_name)
                self._server_status[server_name] = {
                    "status": "error",
                    "error": str(exc),
                }
                log_failure = logger.error if server_cfg.required else logger.warning
                log_failure(
                    "MCP server %s initialization failed error_type=%s",
                    server_name,
                    type(exc).__name__,
                )
                logger.debug("MCP startup failure details server=%s", server_name, exc_info=exc)
                if server_cfg.required:
                    await self._rollback_all()
                    raise
                continue
            self._server_status[server_name] = {
                "status": "ready",
                "tools": len(result),
                "bridges": len(registered_names) - len(result),
            }
        self._initialized = True

    async def _on_session_close(self, ctx: SessionLifecycle) -> None:
        await self._rollback_all()
        self._server_status.clear()

    def _report_startup_warning(self, slots: StatusSlots) -> None:
        failed = [name for name, status in self._server_status.items() if status["status"] == "error"]
        if failed:
            first = " ".join(failed[0].split())[:32] or "(unnamed server)"
            others = f" +{len(failed) - 1}" if len(failed) > 1 else ""
            slots.add("warning(mcp)", f"{first}{others} unavailable")

    def _register_server_tools(
        self,
        server_name: str,
        tools: list[dict[str, JsonValue]],
    ) -> list[str]:
        from .tool import MCPTool

        self._server_tools.setdefault(server_name, [])
        registered_names: list[str] = []
        for tool_def in tools:
            tool_name = f"mcp__{server_name}__{tool_def['name']}"
            mcp_tool = MCPTool(self._client, server_name, tool_def)
            registered_name = self._register_tool(
                mcp_tool.as_tool(tool_name),
                server_name,
            )
            registered_names.append(registered_name)
        capabilities = self._client.server_capabilities(server_name)
        if "resources" in capabilities:
            registered_names.append(self._register_resource_bridge(
                server_name,
                capabilities["resources"],
            ))
        if "prompts" in capabilities:
            registered_names.append(self._register_prompt_bridge(server_name))
        if "completions" in capabilities:
            registered_names.append(self._register_completion_bridge(server_name))
        return registered_names

    def _register_tool(self, tool: Tool, server_name: str) -> str:
        """Register one MCP Tool through the public service."""
        tool = replace(tool, disclosure_group="mcp")
        name = self._tools.register(
            tool,
            namespace=f"mcp:{server_name}",
            owner=self._owner,
        )
        self._server_tools[server_name].append((name, tool))
        return name

    def _register_resource_bridge(
        self,
        server: str,
        capability: dict[str, JsonValue],
    ) -> str:
        handler = MCPResourceHandler(
            self._client,
            server,
            subscriptions=bool(capability.get("subscribe")),
        )

        return self._register_bridge(
            server,
            Tool(
                name=f"mcp__{server}__protocol_resources",
                description=handler.invoke.__doc__ or "",
                function=handler.invoke,
                parameters={
                    "type": "object",
                    "properties": {
                        "operation": {
                            "type": "string",
                            "enum": handler.operations,
                        },
                        "uri": {"type": "string"},
                    },
                    "required": ["operation"],
                },
            ),
        )

    def _register_prompt_bridge(
        self,
        server: str,
    ) -> str:
        handler = MCPPromptHandler(self._client, server)

        return self._register_bridge(
            server,
            Tool(
                name=f"mcp__{server}__protocol_prompts",
                description=handler.invoke.__doc__ or "",
                function=handler.invoke,
                parameters={
                    "type": "object",
                    "properties": {
                        "operation": {"type": "string", "enum": ["list", "get"]},
                        "name": {"type": "string"},
                        "arguments": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                        },
                    },
                    "required": ["operation"],
                },
            ),
        )

    def _register_completion_bridge(
        self,
        server: str,
    ) -> str:
        handler = MCPCompletionHandler(self._client, server)

        return self._register_bridge(
            server,
            Tool(
                name=f"mcp__{server}__protocol_complete",
                description=handler.invoke.__doc__ or "",
                function=handler.invoke,
                parameters={
                    "type": "object",
                    "properties": {
                        "reference_type": {
                            "type": "string",
                            "enum": ["prompt", "resource"],
                        },
                        "reference": {"type": "string"},
                        "argument": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                        },
                        "context_arguments": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                        },
                    },
                    "required": ["reference_type", "reference", "argument"],
                },
            ),
        )

    def _register_bridge(
        self,
        server: str,
        tool: Tool,
    ) -> str:
        return self._register_tool(tool, server)

    async def _rollback_server(
        self,
        server_name: str,
    ) -> None:
        for registered_name, tool in reversed(self._server_tools.pop(server_name, [])):
            if self._tools.resolve(registered_name, include_disabled=True) is tool:
                self._tools.unregister(registered_name)
        await self._client.disconnect(server_name)

    async def _rollback_all(self) -> None:
        for server_name in reversed(list(self._server_tools)):
            await self._rollback_server(server_name)
        await self._client.disconnect_all()
        self._initialized = False

    def diagnostics(self) -> dict[str, JsonValue]:
        statuses = list(self._server_status.values())
        return {
            "status": "degraded" if any(s.get("status") == "error" for s in statuses) else "ready",
            "servers": dict(self._server_status),
        }

    async def _dispose(self) -> None:
        await self._client.disconnect_all()
        self._server_status.clear()
        self._server_tools.clear()
        self._initialized = False


def _protocol_result(data: dict[str, JsonValue]) -> ToolOutcome:
    return succeeded_text(json.dumps(data, ensure_ascii=False))


def mount_thread(ctx, config):
    if any(server.enabled for server in config.servers.values()):
        MCPPlugin().apply(ctx, config)


mount_thread.supports_subagents = True
mount_thread.inject = getattr(MCPPlugin, "inject", ())
mount_thread.provide = ()
mount_thread.Config = getattr(MCPPlugin, "Config", None)
