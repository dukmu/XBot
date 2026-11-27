"""Core tools component: base tools and core event listeners as a plugin.

Registers the always-available filesystem and shell tools plus
startup-configured workspace hooks -- all through the shared services, so
even "core" setup is a plugin in the tree. Large-text externalization belongs
to the content_cache plugin.
"""

from __future__ import annotations

from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.agentloop.api.context_events import (
    BUILD_CONTEXT,
    CONTEXT_BUILD_INPUTS_READY,
    CONTEXT_COMPONENTS_BUILT,
)
from XBotv2.agentloop.api.events import Events, RUNTIME_EVENT, THREAD_INITIALIZED
from dataclasses import dataclass
from collections.abc import Callable
from pathlib import Path
from xcore.api.context import Context
from xcore.api.events import EventKey
from XBotv2.core.api.tools import Tool
from XBotv2.coretools.api.models import CoreToolsConfig, HookConfig, WorkspaceToolConfig
from XBotv2.coretools.api.execution import (
    CHECK_NETWORK_ACCESS,
    SELECT_FILESYSTEM_EXECUTOR,
    SELECT_SHELL_EXECUTOR,
    SelectFilesystemExecutor,
    SelectShellExecutor,
    check_network_access,
)
from XBotv2.coretools.impl.shell import shell_tool

_HOOK_EVENTS = {
    event.name: event
    for event in (
        *vars(Events).values(),
        THREAD_INITIALIZED,
        RUNTIME_EVENT,
        BUILD_CONTEXT,
        CONTEXT_BUILD_INPUTS_READY,
        CONTEXT_COMPONENTS_BUILT,
        SELECT_FILESYSTEM_EXECUTOR,
        SELECT_SHELL_EXECUTOR,
        CHECK_NETWORK_ACCESS,
    )
    if isinstance(event, EventKey)
}


class CoreToolsComponent:
    """Register base tools and workspace extensions at thread scope."""

    inject = {"required": [TOOLS, "artifacts", "workspace_root"]}

    name = "xbot.coretools"

    Config = CoreToolsConfig

    def apply(self, ctx: Context, config: CoreToolsConfig) -> None:
        artifacts = ctx.artifacts
        workspace_xbot = Path(ctx.workspace_root) / ".xbot"
        hooks = [
            _declaration(
                item,
                base_dir=workspace_xbot,
                hook=True,
            )
            for item in config.hooks
        ]
        workspace_tools = [
            _declaration(
                item,
                base_dir=workspace_xbot,
            )
            for item in config.workspace_tools
        ]
        from XBotv2.coretools.impl.filesystem import filesystem_tools

        async def select_executor():
            return await ctx.serial(SELECT_FILESYSTEM_EXECUTOR, SelectFilesystemExecutor())

        async def select_shell_executor():
            return await ctx.serial(SELECT_SHELL_EXECUTOR, SelectShellExecutor())

        async def authorize_media_url(url: str) -> str | None:
            return await check_network_access(ctx, url)

        tools = filesystem_tools(
            None,
            artifacts,
            workspace=Path(ctx.workspace_root),
            select_executor=select_executor,
            authorize_media_url=authorize_media_url,
        ) + (
            shell_tool(
                default_cwd=str(ctx.workspace_root),
                artifacts=artifacts,
                select_executor=select_shell_executor,
                max_timeout_seconds=config.shell_max_timeout_seconds,
            ),
        )
        timed_tools = {tool.name for tool in tools if tool.name != "shell"}
        unknown = config.tool_timeouts.keys() - timed_tools
        if unknown:
            raise ValueError(
                f"tool_timeouts contains unsupported tools: {', '.join(sorted(unknown))}"
            )
        for tool in tools:
            ctx.require(TOOLS).register(
                tool,
                timeout_seconds=(
                    None
                    if tool.name == "shell"
                    else config.tool_timeouts.get(tool.name, config.tool_timeout_seconds)
                ),
            )

        for declaration in hooks:
            ctx.on(
                _HOOK_EVENTS.get(declaration.stage, declaration.stage),
                _resolve_hook_target(declaration),
            )
        for declaration in workspace_tools:
            exported = _resolve_workspace_target(declaration, directory="tools")
            tools = exported if isinstance(exported, (list, tuple)) else (exported,)
            if not tools:
                raise ValueError(f"Workspace Tool export is empty: {declaration.target}")
            for tool in tools:
                if not isinstance(tool, Tool):
                    raise TypeError(
                        f"Workspace Tool export {declaration.target!r} must contain "
                        "XBotv2.core.Tool values"
                    )
                ctx.require(TOOLS).register(tool, namespace="workspace")


@dataclass(frozen=True)
class _Declaration:
    target: str
    base_dir: Path
    stage: str = ""


def _declaration(
    raw: HookConfig | WorkspaceToolConfig,
    *,
    base_dir: Path,
    hook: bool = False,
) -> _Declaration:
    target = raw.target
    stage = raw.stage if isinstance(raw, HookConfig) else ""
    if hook and not stage:
        raise ValueError("hook stage must not be empty")
    return _Declaration(
        target=target,
        base_dir=base_dir,
        stage=stage,
    )


def _resolve_hook_target(declaration: _Declaration) -> Callable[..., object]:
    """Resolve a module or workspace script target without changing sys.path."""
    import importlib

    source, attr_name = declaration.target.split(":", 1)
    if source.endswith(".py") or "/" in source or "\\" in source:
        callback = _resolve_workspace_target(declaration, directory="hooks")
    else:
        module = importlib.import_module(source)
        try:
            callback = getattr(module, attr_name)
        except AttributeError as exc:
            raise ImportError(f"Hook target {declaration.target!r} does not exist") from exc
    if not callable(callback):
        raise TypeError(f"Hook target {declaration.target!r} is not callable")
    return callback


def _resolve_workspace_target(
    declaration: _Declaration,
    *,
    directory: str,
) -> Callable[..., object]:
    """Load one declared export from a standard workspace extension directory."""
    import importlib.util
    from pathlib import Path

    source, attr_name = declaration.target.split(":", 1)
    base_dir = declaration.base_dir
    extension_dir = (Path(base_dir) / directory).resolve()
    path = (Path(base_dir) / source).resolve()
    try:
        path.relative_to(extension_dir)
    except ValueError as exc:
        raise ValueError(
            f"Workspace {directory} scripts must stay inside .xbot/{directory}"
        ) from exc
    if not path.is_file():
        raise FileNotFoundError(f"Workspace {directory} script not found: {path}")
    spec = importlib.util.spec_from_file_location(
        f"xbotv2_workspace_{directory}_{abs(hash(path))}", path
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load workspace {directory} script: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        return getattr(module, attr_name)
    except AttributeError as exc:
        raise ImportError(f"Workspace target {declaration.target!r} does not exist") from exc


def mount_thread(ctx, config):
    CoreToolsComponent().apply(ctx, config)


mount_thread.supports_subagents = True
mount_thread.inject = getattr(CoreToolsComponent, "inject", ())
mount_thread.provide = ()
mount_thread.Config = getattr(CoreToolsComponent, "Config", None)
