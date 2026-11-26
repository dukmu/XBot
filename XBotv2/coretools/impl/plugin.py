"""Core tools component: base tools and core event listeners as a plugin.

Registers the always-available filesystem and shell tools plus
startup-configured workspace hooks -- all through the shared services, so
even "core" setup is a plugin in the tree. Large-text externalization belongs
to the content_cache plugin.
"""

from __future__ import annotations

from XBotv2.jobs.api.contracts import JOBS
from XBotv2.permissions.api.models import PERMISSIONS
from XBotv2.sandbox.api.models import SANDBOX

from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.agentloop.api.storage import FILE_CHANGE_SCOPE, TOOL_RECOVERY
from dataclasses import dataclass, replace
from collections.abc import Callable
from pathlib import Path
from xcore.api.context import Context
from XBotv2.agentloop.api.events import Events
from XBotv2.core.api.tools import Tool, ToolOutcome, failed_text, succeeded_text
from XBotv2.coretools.api.models import CoreToolsConfig, HookConfig, WorkspaceToolConfig

class CoreToolsComponent:
    inject = {
        "required": [TOOLS, "thread_info", "artifacts", SANDBOX, JOBS, "workspace_root"],
        # The approval layer is optional: without it, escalating shell calls
        # fail closed at call time instead of running unsandboxed.
        "optional": [PERMISSIONS, FILE_CHANGE_SCOPE, TOOL_RECOVERY],
    }
    """Register base tools and core event listeners (mounted after tools)."""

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
        from XBotv2.coretools.impl.shell import shell_tools

        def review_workspace() -> Path | None:
            info = ctx.thread_info
            accepts = ctx.get(FILE_CHANGE_SCOPE, strict=False)
            if accepts is not None and accepts(info.session_id, info.thread_id):
                return Path(info.workspace_root)
            return None

        # ``read(mode=media)`` is the single model-facing content tool; it
        # covers path, URL, and base64 media input (images today).
        tools = (
            *filesystem_tools(ctx.require(SANDBOX), artifacts, review_workspace=review_workspace),
            *shell_tools(
                ctx.require(SANDBOX),
                ctx.require(JOBS),
                str(ctx.workspace_root),
                artifacts,
                # Resolved lazily per call: order-independent whether or not
                # the permissions plugin mounts.
                approval_layer=lambda: ctx.get(PERMISSIONS, strict=False),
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
                    None if tool.name == "shell"
                    else config.tool_timeouts.get(tool.name, config.tool_timeout_seconds)
                ),
            )

        recovery = ctx.get(TOOL_RECOVERY, strict=False)
        info = ctx.thread_info
        if recovery is not None and recovery.accepts(info.session_id, info.thread_id):

            async def recover_tools(id: str = "", offset: int = 0) -> ToolOutcome:
                """Review saved tool results from stopped turns in this shared thread.

                Omit id to list executions. Specify an execution id to read its
                saved result from a byte offset. Check the workspace before
                retrying any execution with an unknown outcome.
                """
                if not 0 <= offset < 2**63 or (offset and not id):
                    return failed_text(
                        "invalid_arguments", "Use a non-negative byte offset and an execution ID"
                    )
                result = await recovery.review(info.thread_id, id, offset)
                if not result.ok:
                    return failed_text("tool_recovery_unavailable", result.message)
                return succeeded_text(result.message)

            ctx.require(TOOLS).register(
                replace(Tool.from_function(recover_tools), kind="read", disclosure_group="planning")
            )

        for declaration in hooks:
            ctx.on(
                declaration.stage,
                _resolve_hook_target(declaration),
            )
        for declaration in workspace_tools:
            exported = _resolve_workspace_target(declaration, directory="tools")
            tools = exported if isinstance(exported, (list, tuple)) else (exported,)
            if not tools:
                raise ValueError(
                    f"Workspace Tool export is empty: {declaration.target}"
                )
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
            raise ImportError(
                f"Hook target {declaration.target!r} does not exist"
            ) from exc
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
        raise ImportError(
            f"Workspace target {declaration.target!r} does not exist"
        ) from exc


def mount_thread(ctx, config):
    CoreToolsComponent().apply(ctx, config)


mount_thread.inject = getattr(CoreToolsComponent, "inject", ())
mount_thread.provide = ()
mount_thread.Config = getattr(CoreToolsComponent, "Config", None)
