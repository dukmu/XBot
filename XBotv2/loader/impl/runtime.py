"""Import and mount one resolved plugin tree before application startup."""

from __future__ import annotations

import importlib
import inspect
import logging
from importlib.metadata import entry_points
from pathlib import Path
from types import ModuleType
from typing import Any
from xcore.api.plugins import FiberState
from xcore.api.plugins import resolve_plugin
from XBotv2.loader.api.contracts import LoadError, PluginEntry
from XBotv2.sdk import PluginFacet

logger = logging.getLogger("xbotv2.loader")
_PACKAGE_PLUGINS = "xbot.plugins.v1"


def _packaged_module(plugin_id: str) -> ModuleType:
    matches = entry_points(group=_PACKAGE_PLUGINS, name=plugin_id)
    if not matches:
        raise ImportError(
            f"Plugin {plugin_id!r} is not installed. Install its wheel into this XBot environment."
        )
    if len(matches) != 1:
        distributions = sorted({match.dist.name for match in matches if match.dist is not None})
        raise ImportError(f"Plugin {plugin_id!r} is declared by multiple packages: {', '.join(distributions)}")
    match, = matches
    module = match.load()
    if not isinstance(module, ModuleType):
        raise ImportError(f"Plugin entry point {plugin_id!r} must name a module")
    return module


def _module(name: str) -> ModuleType:
    """Resolve a built-in, installed entry point, or explicitly imported module."""
    if name.startswith("pip:"):
        module = _packaged_module(name.removeprefix("pip:"))
    else:
        builtin = Path(__file__).resolve().parents[2] / name
        module_name = f"XBotv2.{name}.impl.plugin" if builtin.is_dir() else name
        module = importlib.import_module(module_name)
    if not any(hasattr(module, f"mount_{kind}") for kind in ("process", "session", "thread")):
        raise ImportError(f"plugin module {module.__name__!r} declares no scope facets")
    return module


def _facet(module: ModuleType, kind: str) -> Any:
    facet = getattr(module, f"mount_{kind}", None)
    if facet is not None and not (isinstance(facet, PluginFacet) or inspect.isfunction(facet)):
        raise TypeError(f"{module.__name__}.mount_{kind} must be a PluginFacet or function")
    return facet


class Loader:
    """Discover declared facets and mount them in independently owned scopes."""

    def __init__(self, *, plugin_dirs=()):
        import sys
        self._import_paths = []
        self._modules: dict[str, ModuleType] = {}
        for directory in plugin_dirs:
            path = str(Path(directory).resolve())
            if path not in sys.path:
                sys.path.insert(0, path)
                self._import_paths.append(path)

    def close(self):
        import sys
        for path in self._import_paths:
            sys.path.remove(path)
        self._import_paths.clear()
        self._modules.clear()

    def _module(self, name: str) -> ModuleType:
        module = self._modules.get(name)
        if module is None:
            module = self._modules[name] = _module(name)
        return module

    def config_schema(self, entry, *, loaded_only=False):
        module = self._modules.get(entry.name) if loaded_only else self._module(entry.name)
        if module is None:
            return None
        for kind in ("thread", "session", "process"):
            facet = _facet(module, kind)
            if facet is not None:
                definition = resolve_plugin(facet)
                if definition is None:
                    raise TypeError(f"plugin {entry.id!r} has no XCore plugin definition")
                return definition.config_schema
        raise ImportError(f"plugin {entry.name!r} declares no mount_process/session/thread facet")

    def scope(self, parent, name, *, kind, tree, provides=()):
        declared = list(provides)
        for entry in tree.entries:
            if entry.disabled and entry.name.startswith("pip:"):
                continue
            try:
                facet = _facet(self._module(entry.name), kind)
            except Exception as error:
                if not entry.optional:
                    raise LoadError(f"Cannot discover {entry.id} ({kind}): {error}") from error
                logger.warning("optional facet discovery failed entry=%s kind=%s: %s", entry.id, kind, error)
                continue
            if facet is not None:
                declared.extend(getattr(facet, "provide", ()))
        return parent.scope(name, provides=tuple(declared))

    async def mount(self, ctx, tree, *, kind, required=()):
        handles = {}
        try:
            for entry in tree.entries:
                if entry.disabled:
                    continue
                try:
                    facet = _facet(self._module(entry.name), kind)
                    if facet is None:
                        continue
                    if not hasattr(facet, "inject") or not hasattr(facet, "provide"):
                        raise TypeError("facets must declare inject and provide")
                    handles[entry.id] = ctx.plugin(facet, entry.config), tuple(facet.provide)
                except Exception as error:
                    if not entry.optional:
                        raise LoadError(f"Cannot mount {entry.id} ({kind}): {error}") from error
                    logger.warning("optional facet mount failed entry=%s kind=%s: %s", entry.id, kind, error)
            await ctx.start()
            failures = []
            errors = []
            for entry in tree.entries:
                installed = handles.get(entry.id)
                if installed is None:
                    continue
                handle, promised = installed
                absent = [str(key) for key in promised if not ctx.has(key)]
                activation_errors = handle.activation_errors
                if handle.state is FiberState.RUNNING and not absent and not activation_errors:
                    continue
                error = activation_errors[0][1] if activation_errors else handle.error
                if error is not None and not isinstance(error, Exception):
                    raise error
                if activation_errors:
                    detail = f"{entry.id}: " + "; ".join(f"{owner}: {type(failure).__name__}: {failure}" for owner, failure in activation_errors)
                elif error is not None:
                    detail = f"{entry.id}: {type(error).__name__}: {error}"
                else:
                    detail = f"{entry.id}: unresolved dependencies {tuple(handle.missing_dependencies)}, absent provides {absent} (missing or cyclic)"
                if entry.optional:
                    logger.warning("optional facet unavailable scope=%s kind=%s: %s", ctx.name, kind, detail)
                    await handle.dispose()
                else:
                    failures.append(detail)
                    if error is not None:
                        errors.append(error)
            missing = [str(key) for key in required if not ctx.has(key)]
            if failures or missing:
                raise LoadError(f"Cannot open {kind} scope: " + "; ".join([*failures, *([f"missing required services: {missing}"] if missing else [])])) from (errors[0] if errors else None)
        except BaseException:
            await ctx.close()
            raise
