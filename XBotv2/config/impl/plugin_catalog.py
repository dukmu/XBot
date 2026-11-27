"""Schema-driven plugin configuration discovery and layered overlay writes."""

from __future__ import annotations

from collections.abc import Mapping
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
    overlay_revision,
    read_overlay_file,
    write_overlay_file,
)
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.contracts import PluginEntry, load_plugin_yaml


def plugin_config_catalog(
    paths: RuntimePaths,
    workspace_root: Path | str,
    scope: PluginConfigScope,
    session_id: str | None = None,
    *, loader,
) -> PluginConfigCatalog:
    """Describe resolved plugin declarations without mounting their lifecycles."""
    workspace = Path(workspace_root).resolve()
    overlay_path = _overlay_path(paths, workspace, scope, session_id)
    scope_configs = _overlay_configs(overlay_path)
    tree = resolve_agent_tree(
        paths=paths,
        workspace_root=workspace,
        no_plugins=False,
        plugin_dirs=None,
        extra_plugins=None,
        session_id=session_id if scope == "session" else None,
        include_global=True,
        include_workspace=scope in {"workspace", "session"},
        include_session=scope == "session",
        runtime_overrides=loader.runtime_overrides,
    )
    plugins = [
        _descriptor(entry, scope_configs.get(entry.id, {}), loader)
        for entry in tree.entries
    ]
    return PluginConfigCatalog(
        scope=scope,
        workspace_root=str(workspace),
        revision=overlay_revision(overlay_path),
        # Session-scope overlays are read live by the settings service
        # (policy/user_context), but a mounted plugin keeps the config it
        # applied with until it is next mounted: the catalog therefore does
        # not promise current-session application.
        applies_to="new_sessions",
        plugins=plugins,
    )


def update_plugin_config(
    paths: RuntimePaths,
    workspace_root: Path | str,
    plugin_id: str,
    patch: PatchPluginConfig,
    session_id: str | None = None,
    *, loader,
) -> PluginConfigCatalog:
    """Validate and replace one layer's config object for a declared plugin."""
    draft = prepare_plugin_config(paths, workspace_root, plugin_id, patch, session_id, loader=loader)
    write_overlay_document(paths, workspace_root, draft, session_id)
    return plugin_config_catalog(paths, workspace_root, patch.scope, session_id, loader=loader)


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
    path = _overlay_path(paths, workspace, patch.scope, session_id)
    document = read_overlay_file(path, patch.scope)
    if patch.revision != document.revision:
        raise PluginConfigConflict(
            "Plugin configuration changed on disk; reload before saving."
        )

    lower_tree = resolve_agent_tree(
        paths=paths,
        workspace_root=workspace,
        no_plugins=False,
        plugin_dirs=None,
        extra_plugins=None,
        include_global=patch.scope != "global",
        include_workspace=patch.scope == "session",
        include_session=False,
    )
    try:
        entry = _entry(lower_tree.entries, plugin_id)
        base_config = entry.config
    except PluginConfigUnavailable:
        # A plugin may first be declared in the layer being edited.
        current_tree = resolve_agent_tree(
            paths=paths, workspace_root=workspace, no_plugins=False,
            plugin_dirs=None, extra_plugins=None,
            session_id=session_id if patch.scope == "session" else None,
            include_global=True,
            include_workspace=patch.scope in {"workspace", "session"},
            include_session=patch.scope == "session",
        )
        entry = _entry(current_tree.entries, plugin_id)
        base_config = {}
    schema = _declared_schema(entry, loader)
    effective = _merge_config(base_config, patch.config)
    try:
        validate_plugin_config(schema, effective)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc

    return edit_plugin_overrides(document, plugin_id, patch.config)


def read_overlay_document(paths: RuntimePaths, workspace_root: Path | str, scope: PluginConfigScope, session_id: str | None) -> PluginOverlayDocument:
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


def _entry(entries: list[PluginEntry], plugin_id: str) -> PluginEntry:
    for entry in entries:
        if entry.id == plugin_id:
            return entry
    raise PluginConfigUnavailable(f"Unknown plugin id: {plugin_id}")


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


def _overlay_configs(path: Path) -> dict[str, dict[str, JsonValue]]:
    document = _overlay_document(path)
    configs: dict[str, dict[str, JsonValue]] = {}
    for row in _document_rows(document):
        plugin_id = row.get("id", row.get("name"))
        config = row.get("config")
        if isinstance(plugin_id, str) and isinstance(config, dict):
            configs[plugin_id] = dict(config)
    return configs


def _overlay_document(path: Path) -> list[JsonValue] | dict[str, JsonValue]:
    if not path.exists():
        return []
    value = load_plugin_yaml(path.read_text(encoding="utf-8"))
    if value is None:
        return []
    if not isinstance(value, (list, dict)):
        raise ValueError(f"{path} must contain a plugin list or mapping")
    return value


def _document_rows(
    document: list[JsonValue] | dict[str, JsonValue],
) -> list[dict[str, JsonValue]]:
    values: JsonValue
    if isinstance(document, list):
        values = document
    else:
        present = [key for key in ("plugins", "entries") if key in document]
        if len(present) != 1:
            raise ValueError("plugin overlay must contain exactly one of plugins or entries")
        values = document[present[0]]
    if not isinstance(values, list) or not all(isinstance(row, dict) for row in values):
        raise ValueError("plugin overlay entries must be mappings")
    return values


def _source_entry(text, plugin_id):
    document = load_plugin_yaml(text)
    if document is None:
        return ("plugins",), (), None
    prefix = (
        ()
        if isinstance(document, list)
        else (("plugins",) if "plugins" in document else ("entries",))
    )
    rows = _document_rows(document)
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


def _merge_config(
    base: Mapping[str, JsonValue],
    overlay: Mapping[str, JsonValue],
) -> dict[str, JsonValue]:
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        merged[key] = (
            _merge_config(current, value)
            if isinstance(current, dict) and isinstance(value, dict)
            else value
        )
    return merged


__all__ = [
    "PluginConfigConflict",
    "PluginConfigUnavailable",
    "plugin_config_catalog",
    "update_plugin_config",
]
