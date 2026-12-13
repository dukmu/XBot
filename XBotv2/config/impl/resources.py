"""Configuration resource registry and config-owned resources."""
from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from xcore.api.plugins import bound_effect
from XBotv2.config.api.contracts import PatchPluginConfig, PluginConfigUnavailable
from XBotv2.config.api.resources import (
    ConfigurationCatalog,
    ConfigurationDocument,
    ConfigurationProvider,
    ConfigurationResource,
    ConfigurationResourceNotFound,
    ResourceResolver,
    ResourceValidator,
)
from XBotv2.config.api.overlay import PluginOverlayDocument
from XBotv2.config.impl.plugin_catalog import (
    SCOPES,
    declared_schema,
    plugin_layer,
    plugin_layers,
    prepare_plugin_config,
    read_overlay_document,
)
from XBotv2.config.impl.session_overlay import save_overlay
from XBotv2.loader.api.configuration import plugin_config_json_schema
from XBotv2.loader.api.tree import OverlayYamlError
from XBotv2.session.api.contracts import SESSIONS


@dataclass(frozen=True, slots=True)
class _Registration:
    owner: ConfigurationProvider
    resolve: ResourceResolver | None
    validate: ResourceValidator | None


class ConfigurationResources:
    def __init__(self):
        self._providers: dict[str, _Registration] = {}

    def register(self, namespace, provider, *, resolve=None, validate=None):
        if not namespace or ":" in namespace or namespace in self._providers:
            raise ValueError(f"Invalid or duplicate configuration namespace: {namespace}")
        registration = _Registration(provider, resolve, validate)
        self._providers[namespace] = registration
        if bound_effect(partial(self._remove, namespace, registration)) is False:
            self._remove(namespace, registration)
            raise RuntimeError("Configuration resources must be registered by a plugin")

    def _remove(self, namespace, registration):
        if self._providers.get(namespace) is registration:
            del self._providers[namespace]

    async def catalog(self, ctx):
        resources = []
        identities = set()
        for namespace, registration in self._providers.items():
            for resource in await registration.owner.catalog(ctx):
                if not resource.id.startswith(namespace + ":") or resource.id in identities:
                    raise ValueError(f"Invalid configuration resource id: {resource.id}")
                identities.add(resource.id)
                resources.append(resource)
        return ConfigurationCatalog(resources=tuple(resources))

    async def _resolve(self, ctx, resource_id, scope, *, writable=False):
        registration = self._providers.get(resource_id.partition(":")[0])
        if registration is None:
            raise ConfigurationResourceNotFound(f"Unknown configuration resource: {resource_id}")
        resource = await registration.resolve(ctx, resource_id) if registration.resolve else None
        if resource is None:
            resource = next(
                (entry for entry in await registration.owner.catalog(ctx) if entry.id == resource_id),
                None,
            )
        if resource is None:
            raise ConfigurationResourceNotFound(f"Unknown configuration resource: {resource_id}")
        if scope not in resource.scopes:
            raise ValueError(f"Unsupported scope for {resource_id}: {scope}")
        if writable and resource.read_only:
            raise ValueError(f"{resource.title} is read-only")
        return registration

    async def read(self, ctx, resource_id, scope):
        registration = await self._resolve(ctx, resource_id, scope)
        return await registration.owner.read(ctx, resource_id, scope)

    async def save(self, ctx, document):
        registration = await self._resolve(ctx, document.id, document.scope, writable=True)
        return await registration.owner.save(ctx, document)

    async def validate(self, ctx, document):
        registration = await self._resolve(ctx, document.id, document.scope, writable=True)
        if registration.validate is None:
            raise ConfigurationResourceNotFound(f"Validation is unavailable for {document.id}")
        return await registration.validate(ctx, document)


_REFERENCES: tuple[ConfigurationResource, ...] = (
    ConfigurationResource(
        id="config:runtime_variables", title="Runtime variables", scopes=("session",),
        format="table", description="Values available to this thread as $${name}.", read_only=True,
    ),
    ConfigurationResource(
        id="config:overlay", title="Plugin overlay", scopes=SCOPES,
        format="yaml", description="Edit plugin settings in YAML. Changes apply on reload.",
    ),
)


def _plugin_resource(plugin_id, name, scopes):
    return ConfigurationResource(
        id=f"config:plugin.{plugin_id}", title=name.replace("_", " ").replace("-", " ").capitalize(),
        scopes=tuple(scopes), format="json", description="Changes apply on reload.",
    )


class ConfigResources:
    def __init__(self, paths, loader):
        self.paths, self.loader = paths, loader

    async def resolve_resource(self, ctx, resource_id):
        for reference in _REFERENCES:
            if reference.id == resource_id:
                return reference
        if resource_id.startswith("config:plugin."):
            plugin_id = resource_id.removeprefix("config:plugin.")
            return _plugin_resource(plugin_id, plugin_id, SCOPES)
        return None

    async def catalog(self, ctx):
        info = ctx.thread_info
        plugins = {}
        editable = {}
        try:
            for layer in plugin_layers(self.paths, info.workspace_root, info.session_id):
                for entry in layer.effective.entries:
                    if (entry.id, entry.name) not in editable:
                        try:
                            declared_schema(entry, self.loader)
                        except (ImportError, TypeError, ValueError):
                            editable[entry.id, entry.name] = False
                        else:
                            editable[entry.id, entry.name] = True
                    if editable[entry.id, entry.name]:
                        _, scopes = plugins.setdefault(entry.id, (entry.name, []))
                        scopes.append(layer.document.scope)
        except OverlayYamlError:
            # A malformed layer prevents constructing its dependent forms.
            # The raw overlay remains editable so the user can repair it.
            pass
        forms = tuple(
            _plugin_resource(plugin_id, name, scopes)
            for plugin_id, (name, scopes) in plugins.items()
        )
        return (*forms[:1], *_REFERENCES, *forms[1:])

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
            try:
                layer = plugin_layer(self.paths, workspace, scope, session_id)
                entry = layer.effective.entry(plugin_id)
                if entry is None:
                    raise ConfigurationResourceNotFound(f"Unknown configuration resource: {resource_id}")
                schema = declared_schema(entry, self.loader)
            except (OverlayYamlError, PluginConfigUnavailable) as error:
                raise ValueError(str(error)) from error
            inherited = layer.inherited.entry(plugin_id)
            return ConfigurationDocument(
                id=resource_id, scope=scope, revision=layer.document.revision,
                content=layer.overrides.get(plugin_id, {}),
                config_schema=plugin_config_json_schema(schema),
                inherited_config=inherited.config if inherited is not None else {},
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
            ctx.require(SESSIONS), changed_plugins=(changed_plugin,) if changed_plugin else (),
        )
        return await self.read(ctx, document.id, document.scope)
