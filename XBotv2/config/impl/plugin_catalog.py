"""Schema-driven plugin configuration discovery and layered overlay writes."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import yaml
from pydantic import BaseModel, JsonValue
from XBotv2.loader.api.configuration import plugin_config_json_schema, validate_plugin_config
from XBotv2.loader.api.tree import resolve_agent_tree
from XBotv2.config.api.contracts import (
    PatchPluginConfig,
    PluginConfigCatalog,
    PluginConfigConflict,
    PluginConfigDescriptor,
    PluginConfigScope,
    PluginConfigUnavailable,
)
from XBotv2.persistence.api.files import write_text_atomic
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.contracts import PluginEntry, PluginOverlay, load_plugin_yaml

try:
    import fcntl
except ImportError:
    fcntl = None


@dataclass(frozen=True)
class PluginOverlayDocument:
    scope: PluginConfigScope
    revision: str
    text: str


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
    )
    plugins = [
        _descriptor(entry, scope_configs.get(entry.id, {}), loader)
        for entry in tree.entries
    ]
    return PluginConfigCatalog(
        scope=scope,
        workspace_root=str(workspace),
        revision=_revision(overlay_path),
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
    workspace = Path(workspace_root).resolve()
    path = _overlay_path(paths, workspace, patch.scope, session_id)
    actual_revision = _revision(path)
    if patch.revision != actual_revision:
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

    document = _overlay_document(path)
    rows = _document_rows(document)
    _replace_config(rows, plugin_id, patch.config)
    PluginOverlay.parse(document)
    _publish_overlay(
        path,
        patch.revision,
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
    )
    return plugin_config_catalog(paths, workspace, patch.scope, session_id, loader=loader)


def read_overlay_document(paths: RuntimePaths, workspace_root: Path | str, scope: PluginConfigScope, session_id: str | None) -> PluginOverlayDocument:
    path = _overlay_path(paths, Path(workspace_root).resolve(), scope, session_id)
    content = _read_overlay(path)
    return PluginOverlayDocument(
        scope=scope,
        revision=hashlib.sha256(content or b"").hexdigest(),
        text=content.decode("utf-8") if content is not None else "plugins: []\n",
    )


def write_overlay_document(paths: RuntimePaths, workspace_root: Path | str, document: PluginOverlayDocument, session_id: str | None) -> PluginOverlayDocument:
    path = _overlay_path(paths, Path(workspace_root).resolve(), document.scope, session_id)
    try:
        value = load_plugin_yaml(document.text)
        PluginOverlay.parse(value)
    except (TypeError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"Invalid plugin overlay: {exc}") from exc
    _publish_overlay(path, document.revision, document.text)
    return read_overlay_document(paths, workspace_root, document.scope, session_id)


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


def _revision(path: Path) -> str:
    return hashlib.sha256(_read_overlay(path) or b"").hexdigest()


def _read_overlay(path: Path) -> bytes | None:
    if path.is_symlink():
        raise ValueError("Configuration documents must be regular files")
    try:
        if not path.is_file() and path.exists():
            raise ValueError("Configuration documents must be regular files")
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _publish_overlay(path: Path, revision: str, content: str) -> None:
    if fcntl is None:
        raise ValueError("Configuration editing requires POSIX file locking")
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PluginConfigConflict("The configuration document is in use") from exc
        if _revision(path) != revision:
            raise PluginConfigConflict("Plugin overlay changed on disk; reload before saving.")
        write_text_atomic(path, content)
    finally:
        os.close(descriptor)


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


def _replace_config(
    rows: list[dict[str, JsonValue]],
    plugin_id: str,
    config: dict[str, JsonValue],
) -> None:
    for row in rows:
        if row.get("id", row.get("name")) == plugin_id:
            row["config"] = dict(config)
            return
    rows.append({"id": plugin_id, "config": dict(config)})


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
