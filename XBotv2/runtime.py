"""Compose a runtime over one XCore process scope."""

from __future__ import annotations

from time import perf_counter

from xcore.api.context import Context

from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG
from XBotv2.loader.api.contracts import PluginOverlay
from XBotv2.loader.api.service import LOADER, create_loader
from XBotv2.loader.api.tree import load_process_tree


CORE_PLUGINS = {
    "persistence": "persistence",
    "session": "session",
    "llm": "llm",
    "agentloop": "agentloop",
    "config": "config",
    "agents": "agents",
    "server": "server",
    "coretools": "coretools",
}


def compose_runtime(
    *,
    paths: RuntimePaths,
    profile: str,
    overrides: PluginOverlay | None = None,
    plugin_dirs=(),
    core_only: bool = False,
    client_url: str = "http://127.0.0.1:4096",
    client_uds_path: str | None = None,
):
    started = perf_counter()
    boot_log = DEFAULT_RUNTIME_LOG.bind("boot")
    try:
        tree = load_process_tree(
            paths=paths, profile=profile, overrides=overrides, plugin_dirs=plugin_dirs,
        )
    except Exception as error:
        boot_log.error(
            "runtime.config.failed", profile=profile, error_type=type(error).__name__,
            duration_ms=round((perf_counter() - started) * 1000, 1),
        )
        raise
    boot_log.info(
        "runtime.config.ready",
        profile=profile,
        declarations=len(tree.entries),
        duration_ms=round((perf_counter() - started) * 1000, 1),
    )
    ctx = Context(data_dir=paths.data_dir)
    ctx.set("runtime_paths", paths)
    ctx.set("runtime_log", DEFAULT_RUNTIME_LOG)
    ctx.set("client_profile", profile == "client")
    ctx.set("core_only", core_only)
    ctx.set("plugin_dirs", tuple(plugin_dirs))
    if profile == "client":
        from XBotv2.client import XBotClient

        client = XBotClient(client_url, uds_path=client_uds_path)
        ctx.set("client_api", client)
        ctx.dispose(client.close)
    loader = create_loader(
        plugin_dirs=plugin_dirs, allowed=CORE_PLUGINS if core_only else None,
        overrides=overrides,
    )
    ctx.dispose(loader.close)
    ctx.provide(LOADER, loader)
    return ctx, loader, tree


async def open_runtime(
    *,
    paths: RuntimePaths,
    profile: str = "server",
    overrides: PluginOverlay | None = None,
    plugin_dirs=(),
    core_only: bool = False,
    client_url: str = "http://127.0.0.1:4096",
    client_uds_path: str | None = None,
) -> Context:
    """Start an independently owned runtime. The caller closes its root scope."""
    ctx, loader, tree = compose_runtime(
        paths=paths, profile=profile, overrides=overrides, plugin_dirs=plugin_dirs,
        core_only=core_only, client_url=client_url, client_uds_path=client_uds_path,
    )
    await loader.mount(ctx, tree, kind="process")
    return ctx
