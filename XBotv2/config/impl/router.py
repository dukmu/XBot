"""Configuration C/S wire models and route contribution."""

from __future__ import annotations

from fastapi import APIRouter, Query
from XBotv2.config.api.contracts import (
    PluginConfigCatalog,
    PluginConfigConflict,
    PluginConfigScope,
    PluginConfigUnavailable,
)
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.tree import OverlayYamlError
from XBotv2.config.impl.plugin_catalog import plugin_config_catalog, prepare_plugin_configs
from XBotv2.config.impl.session_overlay import save_overlay
from XBotv2.protocol.api.http_util import HttpServerError
from XBotv2.session.api.contracts import SessionsPort
from XBotv2.config.api.resources import ConfigurationCatalog, ConfigurationDocument, ConfigurationResourceNotFound
from XBotv2.config.api.protocol import (
    PluginConfigPatchRequest,
    PluginConfigsPatchRequest,
)

def build_router(*, sessions: SessionsPort, paths: RuntimePaths, loader, resources) -> APIRouter:
    router = APIRouter()

    @router.get("/sessions/{session_id}/threads/{thread_id}/configuration", operation_id="list_configuration")
    async def list_configuration(session_id: str, thread_id: str) -> ConfigurationCatalog:
        ctx = await sessions.locate(session_id, thread_id)
        return await resources.catalog(ctx)

    @router.get("/sessions/{session_id}/threads/{thread_id}/configuration/{resource_id}", operation_id="read_configuration")
    async def read_configuration(session_id: str, thread_id: str, resource_id: str, scope: PluginConfigScope = Query(default="workspace")) -> ConfigurationDocument:
        ctx = await sessions.locate(session_id, thread_id)
        try:
            return await resources.read(ctx, resource_id, scope)
        except ConfigurationResourceNotFound as exc:
            raise HttpServerError("configuration_not_found", str(exc), status=404) from exc
        except (ValueError, OverlayYamlError) as exc:
            raise HttpServerError("invalid_configuration", str(exc), status=400) from exc

    @router.put("/sessions/{session_id}/threads/{thread_id}/configuration/{resource_id}", operation_id="save_configuration")
    async def save_configuration(session_id: str, thread_id: str, resource_id: str, payload: ConfigurationDocument, scope: PluginConfigScope = Query(default="workspace")) -> ConfigurationDocument:
        if payload.id != resource_id or payload.scope != scope:
            raise HttpServerError("invalid_configuration", "Resource id or scope does not match request", status=400)
        ctx = await sessions.locate(session_id, thread_id)
        try:
            return await resources.save(ctx, payload)
        except (PluginConfigConflict, FileExistsError) as exc:
            raise HttpServerError("configuration_conflict", str(exc), status=409) from exc
        except ConfigurationResourceNotFound as exc:
            raise HttpServerError("configuration_not_found", str(exc), status=404) from exc
        except (ValueError, OverlayYamlError) as exc:
            raise HttpServerError("invalid_configuration", str(exc), status=400) from exc

    @router.get(
        "/sessions/{session_id}/threads/{thread_id}/plugin-config",
        operation_id="list_plugin_config",
    )
    async def list_plugin_config(
        session_id: str,
        thread_id: str,
        scope: PluginConfigScope = Query(default="workspace"),
    ) -> PluginConfigCatalog:
        thread = await sessions.thread_summary(session_id, thread_id)
        try:
            return plugin_config_catalog(
                paths, thread.workspace_root, scope, session_id, loader=loader
            )
        except (ValueError, OverlayYamlError) as exc:
            raise HttpServerError("invalid_plugin_config", str(exc), status=400) from exc

    async def patch_configuration(session_id, thread_id, scope, revision, configs):
        thread = await sessions.thread_summary(session_id, thread_id)
        try:
            draft = prepare_plugin_configs(
                paths, thread.workspace_root, scope, revision, configs,
                session_id, loader=loader
            )
            await save_overlay(
                paths, thread.workspace_root, draft, session_id, thread_id, sessions,
                changed_plugins=tuple(configs),
            )
            return plugin_config_catalog(paths, thread.workspace_root, scope, session_id, loader=loader)
        except PluginConfigConflict as exc:
            raise HttpServerError("plugin_config_conflict", str(exc), status=409) from exc
        except PluginConfigUnavailable as exc:
            raise HttpServerError("plugin_config_unavailable", str(exc), status=400) from exc
        except (ValueError, OverlayYamlError) as exc:
            raise HttpServerError("invalid_plugin_config", str(exc), status=400) from exc

    @router.patch(
        "/sessions/{session_id}/threads/{thread_id}/plugin-config",
        operation_id="update_plugin_configs",
    )
    async def patch_plugin_configs(
        session_id: str,
        thread_id: str,
        payload: PluginConfigsPatchRequest,
        scope: PluginConfigScope = Query(default="workspace"),
    ) -> PluginConfigCatalog:
        return await patch_configuration(session_id, thread_id, scope, payload.revision, payload.configs)

    @router.patch(
        "/sessions/{session_id}/threads/{thread_id}/plugin-config/{plugin_id}",
        operation_id="update_plugin_config",
    )
    async def patch_plugin_config(
        session_id: str,
        thread_id: str,
        plugin_id: str,
        payload: PluginConfigPatchRequest,
        scope: PluginConfigScope = Query(default="workspace"),
    ) -> PluginConfigCatalog:
        return await patch_configuration(session_id, thread_id, scope, payload.revision, {plugin_id: payload.config})

    return router
