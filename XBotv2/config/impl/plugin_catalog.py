"""Schema-driven plugin configuration discovery and layered overlay writes."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from pydantic import BaseModel, JsonValue
from XBotv2.loader.api.configuration import plugin_config_json_schema, validate_plugin_config
from XBotv2.loader.api.tree import resolve_agent_tree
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
from XBotv2.loader.api.contracts import PluginEntry, PluginOverlay, load_plugin_yaml, plugin_document_entries


def _layer_tree(paths, workspace, scope, session_id, *, expand_env):
    return resolve_agent_tree(
        paths=paths,
        workspace_root=workspace,
        no_plugins=False,
        plugin_dirs=None,
        extra_plugins=None,
        session_id=session_id,
        include_global=scope != "global",
        include_workspace=scope == "session",
        include_session=False,
        profile=None,
        expand_env=expand_env,
    )


def read_inherited_plugin_config(paths, workspace, scope, session_id, plugin_id):
    entry = _layer_tree(
        paths, workspace, scope, session_id, expand_env=False,
    ).entry(plugin_id)
    return entry.config if entry is not None else {}


def plugin_config_catalog(
    paths: RuntimePaths,
    workspace_root: Path | str,
    scope: PluginConfigScope,
    session_id: str | None = None,
    *, loader,
) -> PluginConfigCatalog:
    """Describe resolved plugin declarations without mounting their lifecycles."""
    workspace = Path(workspace_root).resolve()
    document = read_overlay_document(paths, workspace, scope, session_id)
    overlay = PluginOverlay.parse(load_plugin_yaml(document.text), expand_env=False)
    scope_configs = {
        patch.id: patch.config for patch in overlay.patches if isinstance(patch.config, dict)
    }
    tree = _layer_tree(paths, workspace, scope, session_id, expand_env=False).patched_with(overlay)
    plugins = [
        _descriptor(entry, scope_configs.get(entry.id, {}), loader)
        for entry in tree.entries
    ]
    return PluginConfigCatalog(
        scope=scope,
        workspace_root=str(workspace),
        revision=document.revision,
        # Session-scope overlays are read live by the settings service
        # (policy/user_context), but a mounted plugin keeps the config it
        # applied with until it is next mounted: the catalog therefore does
        # not promise current-session application.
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
    """Resolve the schema and prepare a complete replacement document."""
    workspace = Path(workspace_root).resolve()
    document = read_overlay_document(paths, workspace, patch.scope, session_id)
    if patch.revision != document.revision:
        raise PluginConfigConflict(
            "Plugin configuration changed on disk; reload before saving."
        )

    lower_tree = _layer_tree(paths, workspace, patch.scope, session_id, expand_env=True)
    entry = lower_tree.entry(plugin_id)
    if entry is not None:
        base_config = entry.config
    else:
        # A plugin may first be declared in the layer being edited.
        overlay = PluginOverlay.parse(load_plugin_yaml(document.text))
        entry = lower_tree.patched_with(overlay).entry(plugin_id)
        if entry is None:
            raise PluginConfigUnavailable(f"Unknown plugin id: {plugin_id}")
        base_config = {}
    schema = _declared_schema(entry, loader)
    validate_plugin_config(schema, merge_json_objects(base_config, patch.config))
    return edit_plugin_overrides(document, plugin_id, patch.config)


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
        schema = _declared_schema(entry, loader)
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


def _declared_schema(entry: PluginEntry, loader) -> type[BaseModel]:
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
