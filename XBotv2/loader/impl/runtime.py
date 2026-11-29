"""Import and mount one resolved plugin tree before application startup."""

from __future__ import annotations

import importlib
import inspect
import logging
import sys
from threading import Lock
from time import perf_counter
from weakref import WeakKeyDictionary
from importlib.metadata import entry_points
from pathlib import Path
from types import ModuleType
from xcore.api.plugins import FiberState
from xcore.api.plugins import resolve_plugin
from XBotv2.loader.api.contracts import LoadError, PluginOverlay
from XBotv2.loader.api.facets import Facet

logger = logging.getLogger("xbotv2.loader")
_PACKAGE_PLUGINS = "xbot.plugins.v1"
_IMPORT_PATH_COUNTS: dict[str, int] = {}
_IMPORT_PATH_LOCK = Lock()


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


def _facet(module: ModuleType, kind: str) -> Facet | None:
    entry = getattr(module, f"mount_{kind}", None)
    if entry is None or isinstance(entry, Facet):
        return entry
    if not inspect.isfunction(entry) or not hasattr(entry, "inject") or not hasattr(entry, "provide"):
        raise TypeError(f"{module.__name__}.mount_{kind} must declare inject and provide")
    definition = resolve_plugin(entry)
    supports = bool(getattr(entry, "supports_subagents", False))
    required = bool(getattr(entry, "required_in_subagents", False))
    if required and not supports:
        raise TypeError(f"{module.__name__}.mount_{kind} must support required subagent mounting")
    return Facet(definition, supports, required)


class Loader:
    """Discover declared facets and mount them in independently owned scopes."""

    def __init__(self, *, plugin_dirs=(), allowed=None, overrides: PluginOverlay | None = None):
        self._import_paths = []
        self._modules: dict[str, ModuleType] = {}
        self._facets: dict[tuple[str, str], Facet | None] = {}
        self._allowed = dict(allowed) if allowed is not None else None
        self._overrides = overrides
        self._child_requirements = WeakKeyDictionary()
        paths = dict.fromkeys(str(Path(directory).resolve()) for directory in plugin_dirs)
        with _IMPORT_PATH_LOCK:
            for path in paths:
                if path not in _IMPORT_PATH_COUNTS:
                    if path in sys.path:
                        continue
                    sys.path.insert(0, path)
                    _IMPORT_PATH_COUNTS[path] = 0
                _IMPORT_PATH_COUNTS[path] += 1
                self._import_paths.append(path)

    @property
    def runtime_overrides(self) -> PluginOverlay | None:
        return self._overrides

    def close(self):
        with _IMPORT_PATH_LOCK:
            for path in self._import_paths:
                _IMPORT_PATH_COUNTS[path] -= 1
                if not _IMPORT_PATH_COUNTS[path]:
                    del _IMPORT_PATH_COUNTS[path]
                    if path in sys.path:
                        sys.path.remove(path)
            self._import_paths.clear()
        self._modules.clear()
        self._facets.clear()

    def _module(self, name: str) -> ModuleType:
        module = self._modules.get(name)
        if module is None:
            module = self._modules[name] = _module(name)
        return module

    def _facet(self, name: str, kind: str) -> Facet | None:
        key = name, kind
        if key not in self._facets:
            self._facets[key] = _facet(self._module(name), kind)
        return self._facets[key]

    def config_schema(self, entry):
        if not self._permits(entry):
            raise LoadError(f"Plugin {entry.id!r} is outside this runtime's composition")
        for kind in ("thread", "session", "process"):
            if facet := self._facet(entry.name, kind):
                return facet.definition.config_schema
        raise ImportError(f"plugin {entry.name!r} declares no mount_process/session/thread facet")

    def _permits(self, entry):
        return self._allowed is None or self._allowed.get(entry.id) == entry.name

    def scope(self, parent, name, *, kind, tree, provides=()):
        declared = list(provides)
        for entry in tree.entries:
            if not self._permits(entry):
                continue
            try:
                # Shadow parent services from already-discovered facets without
                # importing a module that is disabled at every mounted scope.
                if entry.disabled and entry.name not in self._modules:
                    continue
                facet = self._facet(entry.name, kind)
            except Exception as error:
                if not entry.optional:
                    raise LoadError(f"Cannot discover {entry.id} ({kind}): {error}") from error
                logger.warning("optional facet discovery failed entry=%s kind=%s: %s", entry.id, kind, error)
                continue
            if facet is not None:
                declared.extend(facet.definition.provided)
        return parent.scope(name, provides=tuple(declared))

    async def mount(self, ctx, tree, *, kind, required=(), parent_thread=None):
        handles = []
        started = perf_counter()
        phase = "registration"
        try:
            for entry in tree.entries:
                if entry.disabled or not self._permits(entry):
                    continue
                try:
                    facet = self._facet(entry.name, kind)
                    if facet is None:
                        continue
                    if parent_thread is not None and not facet.supports_subagents:
                        continue
                    handles.append((entry, facet, ctx.plugin(facet.definition, entry.config)))
                except Exception as error:
                    if not entry.optional:
                        raise LoadError(f"Cannot mount {entry.id} ({kind}): {error}") from error
                    logger.warning("optional facet mount failed entry=%s kind=%s: %s", entry.id, kind, error)
            registered = perf_counter()
            phase = "activation"
            await ctx.start()
            activated = perf_counter()
            phase = "verification"
            failures = []
            errors = []
            child_requirements = {}
            for entry, facet, handle in handles:
                absent = [key for key in facet.definition.provided if not ctx.has(key)]
                activation_errors = handle.activation_errors
                if handle.state is FiberState.RUNNING and not absent and not activation_errors:
                    if kind == "thread" and facet.required_in_subagents:
                        child_requirements[entry.id] = entry.name
                    continue
                error = activation_errors[0][1] if activation_errors else handle.error
                if error is not None and not isinstance(error, Exception):
                    raise error
                if activation_errors:
                    messages = (
                        f"{owner}: {type(failure).__name__}: {failure}"
                        for owner, failure in activation_errors
                    )
                    detail = f"{entry.id}: " + "; ".join(messages)
                elif error is not None:
                    detail = f"{entry.id}: {type(error).__name__}: {error}"
                else:
                    detail = (
                        f"{entry.id}: unresolved dependencies {handle.missing_dependencies}, "
                        f"absent provides {absent} (missing or cyclic)"
                    )
                if entry.optional:
                    logger.warning("optional facet unavailable scope=%s kind=%s: %s", ctx.name, kind, detail)
                    await handle.dispose()
                else:
                    failures.append(detail)
                    if error is not None:
                        errors.append(error)
            missing = [str(key) for key in required if not ctx.has(key)]
            if parent_thread is not None:
                missing.extend(
                    plugin_id for plugin_id, name in self._child_requirements.get(parent_thread, {}).items()
                    if child_requirements.get(plugin_id) != name
                )
            if missing:
                failures.append(f"missing required services: {missing}")
            if failures:
                cause = errors[0] if errors else None
                raise LoadError(f"Cannot open {kind} scope: " + "; ".join(failures)) from cause
            if child_requirements:
                self._child_requirements[ctx] = child_requirements
            log = logger.info if kind == "process" else logger.debug
            log(
                "plugins.ready scope=%s kind=%s facets=%d registration_ms=%.1f activation_ms=%.1f verification_ms=%.1f",
                ctx.name,
                kind,
                len(handles),
                (registered - started) * 1000,
                (activated - registered) * 1000,
                (perf_counter() - activated) * 1000,
            )
        except BaseException as error:
            if isinstance(error, Exception):
                logger.error(
                    "plugins.failed scope=%s kind=%s phase=%s error_type=%s duration_ms=%.1f",
                    ctx.name, kind, phase, type(error).__name__, (perf_counter() - started) * 1000,
                )
            await ctx.close()
            raise
