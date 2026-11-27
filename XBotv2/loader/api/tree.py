"""Shared declarative plugin-tree resolution for application consumers."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import JsonValue
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.contracts import (
    LoadError,
    PluginEntry,
    PluginOverlay,
    PluginTree,
    load_plugin_yaml,
)


DEFAULT_TREE = Path(__file__).resolve().parents[2] / "xcore.yaml"
OverlayScope = Literal["global", "workspace", "session"]


class OverlayYamlError(LoadError):
    def __init__(self, path: Path, scope: OverlayScope, reason: str) -> None:
        super().__init__(f"{path}: {reason}")
        self.path = path
        self.scope = scope


def read_overlay_yaml(path: Path, scope: OverlayScope):
    """Read raw YAML before resolving any declaration or environment reference."""
    with path.open(encoding="utf-8") as stream:
        try:
            return load_plugin_yaml(stream)
        except yaml.MarkedYAMLError as exc:
            mark = exc.problem_mark
            location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
            raise OverlayYamlError(path, scope, f"Invalid YAML{location}: {exc.problem}") from exc
        except yaml.YAMLError as exc:
            raise OverlayYamlError(path, scope, f"Invalid YAML: {exc}") from exc


def resolve_agent_tree(
    *,
    paths: RuntimePaths,
    workspace_root: Path | str,
    no_plugins: bool,
    plugin_dirs: list[Path | str] | None,
    extra_plugins: list[dict[str, JsonValue]] | None,
    session_id: str | None = None,
    include_global: bool = True,
    include_workspace: bool = True,
    include_session: bool = True,
    runtime_overrides: PluginOverlay | None = None,
    profile: str | None = "agent",
    expand_env: bool = True,
) -> PluginTree:
    """Resolve base, global, workspace, session, then memory overlays."""
    external_entries = _external_entries(plugin_dirs, frozenset())
    tree = PluginTree([*PluginTree.from_yaml(DEFAULT_TREE, expand_env=expand_env).entries, *external_entries])
    excluded = frozenset(entry.id for entry in tree.entries if no_plugins and entry.optional)
    tree = tree.excluding(excluded)

    if include_global:
        tree = _patch_file(
            tree, paths.config_dir / "plugins.yaml", "global", excluded, not no_plugins, expand_env=expand_env
        )
    workspace = Path(workspace_root).resolve()
    if include_workspace:
        tree = _patch_file(
            tree, workspace / ".xbot" / "plugins.yaml", "workspace", excluded, not no_plugins, expand_env=expand_env
        )
    if include_session and session_id is not None:
        tree = _patch_file(
            tree,
            paths.session(session_id).config_file,
            "session",
            excluded,
            not no_plugins,
            expand_env=expand_env,
        )
    if extra_plugins:
        tree = tree.patched_with(
            PluginOverlay.parse(extra_plugins, expand_env=expand_env),
            excluded=excluded,
            allow_new=False,
        )
    if runtime_overrides is not None:
        tree = tree.patched_with(runtime_overrides, excluded=excluded, allow_new=False)
    return tree.for_profile(profile) if profile is not None else tree


def _patch_file(
    tree: PluginTree,
    path: Path,
    scope: OverlayScope,
    excluded: frozenset[str],
    allow_new: bool,
    *,
    expand_env: bool = True,
) -> PluginTree:
    try:
        document = read_overlay_yaml(path, scope)
    except FileNotFoundError:
        return tree
    overlay = PluginOverlay.parse(document, expand_env=expand_env)
    return tree.patched_with(overlay, excluded=excluded, allow_new=allow_new)


def _external_entries(
    plugin_dirs: list[Path | str] | None,
    excluded: frozenset[str],
) -> list[PluginEntry]:
    entries: list[PluginEntry] = []
    for plugin_dir in plugin_dirs or []:
        root = Path(plugin_dir)
        if not root.exists():
            continue
        for candidate in sorted(root.iterdir()):
            if not candidate.is_dir() or not (
                (candidate / "impl" / "plugin.py").is_file()
            ):
                continue
            if candidate.name not in excluded:
                entries.append(PluginEntry(id=candidate.name, name=f"{candidate.name}.impl.plugin", optional=True))
    return entries




def load_process_tree(*, paths: RuntimePaths, profile: str = "server", overrides: PluginOverlay | None = None, plugin_dirs=()) -> PluginTree:
    tree = PluginTree([*PluginTree.from_yaml(DEFAULT_TREE).entries, *_external_entries(plugin_dirs, frozenset())])
    tree = _patch_file(tree, paths.config_dir / "plugins.yaml", "global", frozenset(), True)
    # Carrier profile selects process facets; thread facets use scope overlays.
    entries = [entry for entry in tree.entries if (profile in (entry.profiles or ()) if profile == "client" else entry.profiles is None or profile in entry.profiles or "agent" in entry.profiles)]
    tree = PluginTree(entries)
    return tree.patched_with(overrides, allow_new=False) if overrides is not None else tree
