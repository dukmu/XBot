"""Session settings and independently mounted configuration HTTP routes."""

from __future__ import annotations

from xcore.api.context import Context
from XBotv2.config.api.contracts import (
    ConfigPluginConfig,
    SETTINGS,
)
from XBotv2.config.impl.service import ConfigService
from XBotv2.config.api.resources import CONFIG_RESOURCES
from XBotv2.config.impl.resources import ConfigurationResources, ConfigResources
from XBotv2.config.impl.seed import ensure_initial_config
from XBotv2.loader.api.service import LOADER
from XBotv2.config.impl.router import build_router
from XBotv2.config.impl.http import mount_operations
from XBotv2.server.api.contracts import contribute_router
from XBotv2.session.api.contracts import SESSIONS
from XBotv2.session.api.storage import COPY_SESSION, SESSION_DISCARDING, CopySession
from XBotv2.core.api.file_io import read_text_document, run_file_io, write_bytes_atomic


async def mount_http(ctx: Context) -> None:
    await mount_operations(ctx)
    await contribute_router(
        ctx,
        owner="xbot.config.http",
        router=build_router(
            sessions=ctx.sessions,
            paths=ctx.runtime_paths,
            loader=ctx.require(LOADER),
            resources=ctx.require(CONFIG_RESOURCES),
        ),
    )


def mount_settings(ctx: Context) -> None:
    """Mount policy operations only in an actual Agent session."""
    settings = ConfigService(
        ctx.runtime_paths,
        session_id=ctx.thread_info.session_id,
        thread_id=ctx.thread_info.thread_id,
        workspace_root=ctx.thread_info.workspace_root,
        events=ctx,
        runtime_log=ctx.runtime_log,
        extra_plugins=ctx.plugin_overrides,
        plugin_dirs=ctx.plugin_dirs,
        no_plugins=ctx.no_plugins,
        runtime_overrides=ctx.require(LOADER).runtime_overrides,
    )
    ctx.set(SETTINGS, settings)


def mount_resources(ctx: Context) -> None:
    ctx.require(CONFIG_RESOURCES).register(
        "config", ConfigResources(ctx.runtime_paths, ctx.require(LOADER))
    )


def mount_process(ctx, config):
    ctx.set(CONFIG_RESOURCES, ConfigurationResources())
    ctx.inject(["runtime_paths", LOADER, CONFIG_RESOURCES], mount_resources)
    ensure_initial_config(ctx.runtime_paths)

    async def copy_session(event: CopySession) -> None:
        origin = ctx.runtime_paths.session(event.source_session_id).config_file
        content = await run_file_io(read_text_document, origin)
        if content is not None:
            target = ctx.runtime_paths.session(event.target_session_id).config_file
            await run_file_io(write_bytes_atomic, target, content)

    async def discard_session(session_id: str) -> None:
        target = ctx.runtime_paths.session(session_id).config_file
        await run_file_io(target.unlink, True)

    ctx.on(COPY_SESSION, copy_session)
    ctx.on(SESSION_DISCARDING, discard_session)
    ctx.inject(
        ["server", "sessions", "runtime_paths", "workspace_root", LOADER, CONFIG_RESOURCES],
        mount_http,
    )


mount_process.inject = ("runtime_paths",)
mount_process.provide = (CONFIG_RESOURCES,)
mount_process.Config = ConfigPluginConfig


def mount_thread(ctx, config):
    mount_settings(ctx)


mount_thread.supports_subagents = True
mount_thread.inject = (
    "runtime_log",
    "runtime_paths",
    "thread_info",
    SESSIONS,
    LOADER,
    "plugin_overrides",
    "plugin_dirs",
    "no_plugins",
)
mount_thread.provide = (SETTINGS,)
mount_thread.Config = ConfigPluginConfig
