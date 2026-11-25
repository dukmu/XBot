"""Schema-driven plugin configuration discovery and layered overlay writes."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import yaml
from pydantic import BaseModel, JsonValue, ValidationError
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
from XBotv2.persistence.api.files import lock_text_document, read_text_document, write_text_atomic
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.contracts import PluginEntry, PluginOverlay, load_plugin_yaml
from XBotv2.loader.api.service import ScopeLoader


@dataclass(frozen=True)
class PluginOverlayDocument:
    scope: PluginConfigScope
    revision: str
    text: str
    source: Path | None = None


class InvalidOverlayDocument(ValueError):
    pass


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
    content = read_text_document(path)
    return PluginOverlayDocument(
        scope=scope,
        revision=hashlib.sha256(content or b"").hexdigest(),
        text=content.decode("utf-8") if content is not None else "plugins: []\n",
        source=path if content is not None else None,
    )


def write_overlay_document(
    paths: RuntimePaths,
    workspace_root: Path | str,
    document: PluginOverlayDocument,
    session_id: str | None,
    *,
    loader: ScopeLoader,
    plugin_dirs: Sequence[Path | str] = (),
) -> PluginOverlayDocument:
    path = _overlay_path(paths, Path(workspace_root).resolve(), document.scope, session_id)
    with _checked_overlay(path, document.revision):
        validate_overlay_document(
            paths, workspace_root, document, loader=loader, plugin_dirs=plugin_dirs
        )
        write_text_atomic(path, document.text)
        return read_overlay_document(paths, workspace_root, document.scope, session_id)


def validate_overlay_document(
    paths: RuntimePaths,
    workspace_root: Path | str,
    document: PluginOverlayDocument,
    *,
    loader: ScopeLoader,
    plugin_dirs: Sequence[Path | str] = (),
) -> None:
    try:
        overlay = PluginOverlay.parse(load_plugin_yaml(document.text))
        lower = resolve_agent_tree(
            paths=paths,
            workspace_root=workspace_root,
            no_plugins=False,
            plugin_dirs=list(plugin_dirs),
            extra_plugins=None,
            include_global=document.scope != "global",
            include_workspace=document.scope == "session",
            include_session=False,
            profile=None,
        )
        tree = lower.patched_with(overlay)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise InvalidOverlayDocument(f"Invalid plugin YAML{location}: {exc.problem}") from exc
    except (TypeError, ValueError, yaml.YAMLError) as exc:
        raise InvalidOverlayDocument(f"Invalid plugin overlay: {exc}") from exc

    edited = {patch.id for patch in overlay.patches}
    for entry in tree.entries:
        if entry.id not in edited or entry.disabled:
            continue
        schema = loader.config_schema(entry, loaded_only=True)
        try:
            validate_plugin_config(schema, entry.config)
        except ValidationError as exc:
            diagnostics = []
            for item in exc.errors(include_url=False, include_context=False, include_input=False):
                path = ".".join(("plugins", entry.id, "config", *map(str, item["loc"])))
                message = item["msg"].removeprefix("Value error, ")
                diagnostics.append(f"{path}: {message}")
            raise InvalidOverlayDocument("\n".join(diagnostics)) from exc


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
    return hashlib.sha256(read_text_document(path) or b"").hexdigest()


def _publish_overlay(path: Path, revision: str, content: str) -> None:
    with _checked_overlay(path, revision):
        write_text_atomic(path, content)


@contextmanager
def _checked_overlay(path: Path, revision: str):
    try:
        with lock_text_document(path):
            if _revision(path) != revision:
                raise PluginConfigConflict("Plugin overlay changed on disk; reload before saving.")
            yield
    except FileExistsError as exc:
        raise PluginConfigConflict(str(exc)) from exc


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
