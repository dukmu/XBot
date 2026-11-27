"""Configuration resource registry and config-owned resources."""
from __future__ import annotations

from functools import partial
from xcore.api.plugins import bound_effect
from XBotv2.config.api.contracts import PatchPluginConfig
from XBotv2.config.api.resources import ConfigurationCatalog, ConfigurationDocument, ConfigurationResource, ConfigurationResourceNotFound
from XBotv2.config.api.overlay import PluginOverlayDocument
from XBotv2.config.impl.plugin_catalog import (
    plugin_config_catalog,
    prepare_plugin_config,
    read_inherited_plugin_config,
    read_overlay_document,
)
from XBotv2.config.impl.session_overlay import save_overlay
from XBotv2.loader.api.tree import OverlayYamlError
from XBotv2.session.api.contracts import SESSIONS


class ConfigurationResources:
    def __init__(self):
        self._providers = {}

    def register(self, namespace, provider):
        if not namespace or ":" in namespace or namespace in self._providers:
            raise ValueError(f"Invalid or duplicate configuration namespace: {namespace}")
        self._providers[namespace] = provider
        if bound_effect(partial(self._remove, namespace, provider)) is False:
            self._remove(namespace, provider)
            raise RuntimeError("Configuration resources must be registered by a plugin")

    def _remove(self, namespace, provider):
        if self._providers.get(namespace) is provider:
            del self._providers[namespace]

    async def catalog(self, ctx):
        resources = []
        for namespace, provider in self._providers.items():
            for resource in await provider.catalog(ctx):
                if not resource.id.startswith(namespace + ":") or resource.id in {r.id for r in resources}:
                    raise ValueError(f"Invalid configuration resource id: {resource.id}")
                resources.append(resource)
        return ConfigurationCatalog(resources=tuple(resources))

    async def _resolve(self, ctx, resource_id, scope):
        provider = self._providers.get(resource_id.partition(":")[0])
        if provider is None:
            raise ConfigurationResourceNotFound(f"Unknown configuration resource: {resource_id}")
        resource = next((r for r in await provider.catalog(ctx) if r.id == resource_id), None)
        if resource is None and (resolve := getattr(provider, "resolve_resource", None)):
            resource = await resolve(ctx, resource_id)
        if resource is None:
            raise ConfigurationResourceNotFound(f"Unknown configuration resource: {resource_id}")
        if scope not in resource.scopes:
            raise ValueError(f"Unsupported scope for {resource_id}: {scope}")
        return provider, resource

    async def read(self, ctx, resource_id, scope):
        owner, _ = await self._resolve(ctx, resource_id, scope)
        return await owner.read(ctx, resource_id, scope)

    async def save(self, ctx, document):
        owner, resource = await self._resolve(ctx, document.id, document.scope)
        if resource.read_only:
            raise ValueError(f"{resource.title} is read-only")
        return await owner.save(ctx, document)

    async def validate(self, ctx, document):
        owner, resource = await self._resolve(ctx, document.id, document.scope)
        if resource.read_only:
            raise ValueError(f"{resource.title} is read-only")
        validate = getattr(owner, "validate", None)
        if validate is None:
            raise ConfigurationResourceNotFound(f"Validation is unavailable for {document.id}")
        return await validate(ctx, document)


class ConfigResources:
    def __init__(self, paths, loader):
        self.paths, self.loader = paths, loader

    def _catalog(self, ctx, scope):
        return plugin_config_catalog(self.paths, ctx.thread_info.workspace_root, scope,
                                     ctx.thread_info.session_id, loader=self.loader)

    async def catalog(self, ctx):
        plugins = {}
        for scope in ("global", "workspace", "session"):
            try:
                catalog = self._catalog(ctx, scope)
            except OverlayYamlError:
                continue
            for plugin in catalog.plugins:
                if plugin.editable:
                    if plugin.plugin_id not in plugins:
                        plugins[plugin.plugin_id] = (plugin.name, [])
                    plugins[plugin.plugin_id][1].append(scope)
        reference_pages = (
            ConfigurationResource(
                id="config:runtime_variables", title="Runtime variables", scopes=("session",),
                format="table", description="Values available to this thread as $${name}.", read_only=True,
            ),
            ConfigurationResource(
                id="config:overlay", title="Plugin overlay", scopes=("global", "workspace", "session"),
                format="yaml", description="Edit plugin settings in YAML. Changes apply on reload.",
            ),
        )
        forms = tuple(
            ConfigurationResource(
                id=f"config:plugin.{plugin_id}", title=name.replace("_", " ").replace("-", " ").capitalize(),
                scopes=tuple(scopes), format="json", description="Changes apply on reload.",
            )
            for plugin_id, (name, scopes) in plugins.items()
        )
        return (*forms[:1], *reference_pages, *forms[1:])

    async def read(self, ctx, resource_id, scope):
        session_id, workspace = ctx.thread_info.session_id, ctx.thread_info.workspace_root
        if resource_id == "config:runtime_variables":
            variables = ctx.require("variables")
            names = sorted(variables, key=lambda name: name not in {"session_id", "thread_id"})
            return ConfigurationDocument(
                id=resource_id, scope=scope, revision=ctx.thread_info.thread_id,
                content={name: variables[name] for name in names},
            )
        if resource_id == "config:overlay":
            doc = read_overlay_document(self.paths, workspace, scope, session_id)
            return ConfigurationDocument(
                id=resource_id,
                scope=scope,
                revision=doc.revision,
                content=doc.text,
                source=str(doc.source) if doc.source is not None else None,
            )
        if resource_id.startswith("config:plugin."):
            plugin_id = resource_id.removeprefix("config:plugin.")
            catalog = self._catalog(ctx, scope)
            plugin = next(p for p in catalog.plugins if p.plugin_id == plugin_id)
            return ConfigurationDocument(
                id=resource_id, scope=scope, revision=catalog.revision, content=plugin.scope_config,
                config_schema=plugin.config_schema,
                inherited_config=read_inherited_plugin_config(self.paths, workspace, scope, session_id, plugin_id),
            )
        raise ConfigurationResourceNotFound(f"Unknown configuration resource: {resource_id}")

    async def save(self, ctx, document):
        session_id, workspace = ctx.thread_info.session_id, ctx.thread_info.workspace_root
        changed_plugin = None
        if document.id == "config:overlay":
            if not isinstance(document.content, str):
                raise ValueError("Plugin overlay must be YAML text")
            draft = PluginOverlayDocument(
                scope=document.scope, revision=document.revision, text=document.content,
            )
        elif document.id.startswith("config:plugin."):
            if not isinstance(document.content, dict):
                raise ValueError("Plugin configuration must be an object")
            changed_plugin = document.id.removeprefix("config:plugin.")
            draft = prepare_plugin_config(
                self.paths,
                workspace,
                changed_plugin,
                PatchPluginConfig(
                    scope=document.scope, revision=document.revision, config=document.content
                ),
                session_id,
                loader=self.loader,
            )
        else:
            raise ConfigurationResourceNotFound(f"Unknown configuration resource: {document.id}")
        await save_overlay(
            self.paths, workspace, draft, session_id, ctx.thread_info.thread_id,
            ctx.require(SESSIONS), changed_plugin=changed_plugin,
        )
        return await self.read(ctx, document.id, document.scope)
