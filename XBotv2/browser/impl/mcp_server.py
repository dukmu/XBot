"""Serve the read-only Web tools over MCP stdio without starting a Runtime."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from XBotv2.browser.api.models import NetworkPolicy, SearchPolicy
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.tools import ToolOutcome, ToolSucceeded, tool_outcome_parts

from .network import WebAccess


@asynccontextmanager
async def web_lifespan(_server: FastMCP) -> AsyncIterator[WebAccess]:
    web = WebAccess(NetworkPolicy())
    try:
        yield web
    finally:
        await web.close()


server = FastMCP("XBot Web", lifespan=web_lifespan)
_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)


def _mcp_result(outcome: ToolOutcome) -> CallToolResult:
    return CallToolResult(
        isError=not isinstance(outcome, ToolSucceeded),
        content=[
            TextContent(type="text", text=part.text)
            for part in tool_outcome_parts(outcome)
            if isinstance(part, TextPart)
        ],
    )


@server.tool(annotations=_READ_ONLY)
async def web_search(
    query: str,
    ctx: Context,
    max_results: int = 5,
    freshness: Literal["day", "week", "month", "year"] | None = None,
) -> CallToolResult:
    """Search the public Web and return titles, source URLs, and snippets (1–10 results)."""
    web: WebAccess = ctx.request_context.lifespan_context
    policy = SearchPolicy()
    return _mcp_result(
        await web.search(
            query,
            max_results=max_results,
            freshness=freshness,
            backend=policy.backend,
            region=policy.region,
            safesearch=policy.safesearch,
        )
    )


@server.tool(annotations=_READ_ONLY)
async def web_fetch(url: str, ctx: Context) -> CallToolResult:
    """Read one public HTTP(S) URL as Markdown, JSON, or text, with source metadata."""
    web: WebAccess = ctx.request_context.lifespan_context
    return _mcp_result(await web.fetch(url))


def main() -> None:
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
