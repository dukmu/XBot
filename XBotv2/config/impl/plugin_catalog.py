"""Schema-driven plugin configuration discovery and layered overlay writes."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from pydantic import BaseModel, JsonValue
from XBotv2.loader.api.configuration import plugin_config_json_schema, validate_plugin_config
from XBotv2.loader.api.tree import DEFAULT_TREE, OverlayYamlError, parse_overlay_yaml
from XBotv2.config.api.collection_edit import YamlOverlayDraft
from XBotv2.config.api.contracts import (
    PatchPluginConfig,
    PluginConfigCatalog,
    PluginConfigConflict,
    PluginConfigDescriptor,
    PluginConfigScope,
    PluginConfigUnavailable,
)
from XBotv2.config.api.overlay import (
    PluginOverlayDocument,
    read_overlay_file,
    write_overlay_file,
)
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.domain import merge_json_objects
from XBotv2.loader.api.contracts import PluginEntry, PluginOverlay, PluginTree, load_plugin_yaml, plugin_document_entries


SCOPES: tuple[PluginConfigScope, ...] = ("global", "workspace", "session")


@dataclass(frozen=True, slots=True)
class PluginLayer:
    document: PluginOverlayDocument
    inherited: PluginTree
    effective: PluginTree
    overrides: dict[str, dict[str, JsonValue]]


def plugin_layers(paths, workspace, session_id, *, through: PluginConfigScope = "session",
                  expand_env: bool = False, target: PluginOverlayDocument | None = None):
    workspace = Path(workspace).resolve()
    tree = PluginTree.from_yaml(DEFAULT_TREE, expand_env=expand_env)
    for scope in SCOPES:
        path = _overlay_path(paths, workspace, scope, session_id)
        document = target if target is not None and target.scope == scope else read_overlay_file(path, scope)
        overlay = PluginOverlay.parse(
            parse_overlay_yaml(document.text, path, scope),
            expand_env=expand_env and document is not target,
        )
        effective = tree.patched_with(overlay)
        overrides = {patch.id: patch.config for patch in overlay.patches if isinstance(patch.config, dict)}
        yield PluginLayer(document, tree, effective, overrides)
        if scope == through:
            break
        tree = effective


def plugin_layer(paths, workspace, scope, session_id, *, expand_env=False, target=None) -> PluginLayer:
    for layer in plugin_layers(paths, workspace, session_id, through=scope,
                               expand_env=expand_env, target=target):
        if layer.document.scope == scope:
            return layer
    raise ValueError(f"Unknown configuration scope: {scope!r}")


def plugin_config_catalog(
    paths: RuntimePaths,
    workspace_root: Path | str,
    scope: PluginConfigScope,
    session_id: str | None = None,
    *, loader,
) -> PluginConfigCatalog:
    """Describe resolved plugin declarations without mounting their lifecycles."""
    workspace = Path(workspace_root).resolve()
    layer = plugin_layer(paths, workspace, scope, session_id)
    plugins = [
        _descriptor(entry, layer.overrides.get(entry.id, {}), loader)
        for entry in layer.effective.entries
    ]
    return PluginConfigCatalog(
        scope=scope,
        workspace_root=str(workspace),
        revision=layer.document.revision,
        applies_to="new_sessions",
        plugins=plugins,
    )


def prepare_plugin_config(
    paths: RuntimePaths,
    workspace_root: Path | str,
    plugin_id: str,
    patch: PatchPluginConfig,
    session_id: str | None,
    *, loader,
) -> PluginOverlayDocument:
    return prepare_plugin_configs(
        paths, workspace_root, patch.scope, patch.revision, {plugin_id: patch.config},
        session_id, loader=loader,
    )


def prepare_plugin_configs(
    paths: RuntimePaths,
    workspace_root: Path | str,
    scope: PluginConfigScope,
    revision: str,
    configs: dict[str, dict[str, JsonValue]],
    session_id: str | None,
    *, loader,
) -> PluginOverlayDocument:
    """Validate every change against the same overlay revision."""
    workspace = Path(workspace_root).resolve()
    document = read_overlay_document(paths, workspace, scope, session_id)
    if revision != document.revision:
        raise PluginConfigConflict(
            "Plugin configuration changed on disk; reload before saving."
        )

    try:
        layer = plugin_layer(paths, workspace, scope, session_id, expand_env=True, target=document)
    except OverlayYamlError as error:
        raise PluginConfigUnavailable(str(error)) from error
    for plugin_id, config in configs.items():
        inherited = layer.inherited.entry(plugin_id)
        entry = layer.effective.entry(plugin_id)
        if entry is None:
            raise PluginConfigUnavailable(f"Unknown plugin id: {plugin_id}")
        schema = declared_schema(entry, loader)
        validate_plugin_config(schema, merge_json_objects(inherited.config if inherited else {}, config))
        document = edit_plugin_overrides(document, plugin_id, config)
    return document


def read_overlay_document(
    paths: RuntimePaths,
    workspace_root: Path | str,
    scope: PluginConfigScope,
    session_id: str | None,
) -> PluginOverlayDocument:
    path = _overlay_path(paths, Path(workspace_root).resolve(), scope, session_id)
    return read_overlay_file(path, scope)


def write_overlay_document(
    paths: RuntimePaths,
    workspace_root: Path | str,
    document: PluginOverlayDocument,
    session_id: str | None,
) -> PluginOverlayDocument:
    path = _overlay_path(paths, Path(workspace_root).resolve(), document.scope, session_id)
    return write_overlay_file(path, document)


def _descriptor(
    entry: PluginEntry,
    scope_config: dict[str, JsonValue],
    loader,
) -> PluginConfigDescriptor:
    try:
        schema = declared_schema(entry, loader)
    except (ImportError, TypeError, ValueError) as exc:
        return PluginConfigDescriptor(
            plugin_id=entry.id,
            name=entry.name,
            editable=False,
            scope_config=scope_config,
            effective_config=entry.config,
            unavailable_reason=str(exc),
        )
    return PluginConfigDescriptor(
        plugin_id=entry.id,
        name=entry.name,
        editable=True,
        config_schema=plugin_config_json_schema(schema),
        scope_config=scope_config,
        effective_config=entry.config,
    )


def declared_schema(entry: PluginEntry, loader) -> type[BaseModel]:
    schema = loader.config_schema(entry)
    if not (isinstance(schema, type) and issubclass(schema, BaseModel)):
        raise PluginConfigUnavailable(
            "This plugin does not declare a Pydantic Config model."
        )
    return schema


def _overlay_path(
    paths: RuntimePaths,
    workspace: Path,
    scope: PluginConfigScope,
    session_id: str | None,
) -> Path:
    if scope == "global":
        return paths.config_dir / "plugins.yaml"
    if scope == "workspace":
        return workspace / ".xbot" / "plugins.yaml"
    if not session_id:
        raise ValueError("session scope requires a session id")
    return paths.session(session_id).config_file


def _source_entry(text, plugin_id):
    document = load_plugin_yaml(text)
    if document is None:
        return ("plugins",), (), None
    rows = plugin_document_entries(document)
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("Plugin overlay entries must be mappings.")
    prefix = tuple(document) if isinstance(document, dict) else ()
    index = next(
        (i for i, row in enumerate(rows) if row.get("id", row.get("name")) == plugin_id),
        None,
    )
    return prefix, rows, index


def overrides_from(document: PluginOverlayDocument, plugin_id: str) -> dict:
    _, rows, index = _source_entry(document.text, plugin_id)
    return dict(rows[index].get("config", {})) if index is not None else {}


def edit_plugin_overrides(
    document: PluginOverlayDocument,
    plugin_id: str,
    overrides: dict,
) -> PluginOverlayDocument:
    prefix, rows, index = _source_entry(document.text, plugin_id)
    if (rows[index].get("config", {}) if index is not None else {}) == overrides:
        return document
    draft = YamlOverlayDraft(document.text)
    if index is not None:
        target = (*prefix, f"[{index}]")
        draft.remove((*target, "config"))
        if overrides:
            draft.put(target, "config", overrides)
    else:
        if load_plugin_yaml(draft.text) is None:
            newline = "\r\n" if "\r\n" in draft.text else "\n"
            if draft.text and not draft.text.endswith("\n"):
                draft.text += newline
            draft.text += "plugins: []" + newline
        draft.add_plugin(prefix, rows, {"id": plugin_id, "config": overrides})
    _, saved_rows, saved_index = _source_entry(draft.text, plugin_id)
    if saved_index is None or saved_rows[saved_index].get("config", {}) != overrides:
        raise ValueError("Plugin configuration edit could not be applied")
    return replace(document, text=draft.text)


__all__ = [
    "PluginConfigConflict",
    "PluginConfigUnavailable",
    "plugin_config_catalog",
]
