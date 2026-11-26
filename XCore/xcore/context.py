"""Context: the central XCore object.

Composes the event bus, service store, plugin registry, lifecycle, middleware,
filters, and state service.  A root ``Context`` owns one EventBus, one
ServiceStore, one Registry, one StateService, and one root fiber; derived
contexts (``extend``/``select``/``isolate``/plugin fiber contexts) delegate to
the root and carry only their own filter chain and isolate labels.

Layering (design §2): ``context.py`` imports the leaf modules; nothing imports
``context.py``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar, overload

from xcore.api.events import Disposer, EventKey
from xcore.api.services import ServiceKey, service_name
from xcore.api.errors import InactiveEffectError, ServiceNotFoundError
from xcore.events import EventBus, _UNSET, _ReadyDispatch, _ready_dispatch
from xcore.plugin import (
    Fiber,
    FiberState,
    PluginHandle,
    Registry,
    RootFiber,
    _TARGET_CONVERGE,
    _TARGET_DISPOSED,
    _TARGET_PENDING,
)
from xcore.service import ServiceStore
from xcore.state import StateService

T = TypeVar("T")

logger = logging.getLogger("xcore.context")


@dataclass
class _MiddlewareRecord:
    callback: Callable[..., Any]
    seq: int
    filters: tuple[Callable[[Any], bool], ...]


def _get_session_field(session: Any, field: str) -> Any:
    if isinstance(session, dict):
        return session.get(field)
    return getattr(session, field, None)


class Context:
    """The central object: events, services, plugins, lifecycle, state."""

    def __init__(
        self,
        *,
        name: str = "root",
        config: Any = None,
        parent: "Context | None" = None,
        data_dir: Path | str | None = None,
        state_service: StateService | None = None,
    ) -> None:
        self._name = name
        self._config = config
        self._parent = parent
        self._data_dir = Path(data_dir) if data_dir is not None else Path(".")
        self._children: list[Context] = []
        self._destroyed = False
        self._closing = False
        self._scope = self if parent is None else parent._scope
        self._is_active = False
        self._ready_complete = False
        if parent is None:
            self._root = self
            self._services = ServiceStore()
            self._bus = EventBus(scope=self)
            self._registry = Registry(self)
            self._lifecycle_lock = asyncio.Lock()
            self._default_labels: dict[str, object] = {}
            self._middleware: list[_MiddlewareRecord] = []
            self._middleware_seq = 0
            self._state_service = state_service
            self._filters: list[Callable[[Any], bool]] = []
            self._isolate: dict[str, object] = {}
            self._fiber: RootFiber = RootFiber(self)
            self._install_internal_listener()
            if state_service is not None:
                self.set("state", state_service)
        else:
            if state_service is not None:
                raise ValueError("child contexts use the root state service")
            self._root = parent._root
            self._services = parent._services
            self._bus = parent._bus
            self._registry = parent._registry
            self._lifecycle_lock = parent._lifecycle_lock
            self._default_labels = parent._default_labels
            self._middleware = parent._middleware
            self._middleware_seq = parent._middleware_seq
            self._state_service = None  # delegated via root
            self._filters = list(parent._filters)
            self._isolate = dict(parent._isolate)
            self._fiber = parent._fiber
            parent._children.append(self)

    def _install_internal_listener(self) -> None:
        """Handle ``internal/listener``: run ``ready`` immediately when active.

        Cordis parity: the interception receives the *registering* context as
        its first argument, so listeners can react to who registers what.
        """

        def handle(
            ctx: Any, name: str, listener: Any, options: dict[str, Any]
        ) -> Any:
            if name == "ready" and ctx._scope._ready_complete and ctx.is_active:
                async def run() -> None:
                    try:
                        result = listener()
                        if inspect.isawaitable(result):
                            await result
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        fail = getattr(ctx.fiber, "_fail_ready", None)
                        if fail is None:
                            logger.exception("ready listener failed")
                        else:
                            await fail(error)
                task = asyncio.ensure_future(run())
                ctx.fiber._ready_tasks.add(task)
                task.add_done_callback(ctx.fiber._ready_tasks.discard)

                def cancel() -> bool:
                    if task is not asyncio.current_task():
                        task.cancel()
                    return True

                return cancel
            return None

        self._bus.register("internal/listener", handle, owner=self)

    # -- structure ----------------------------------------------------------

    @property
    def root(self) -> "Context":
        return self._root

    @property
    def parent(self) -> "Context | None":
        return self._parent

    @property
    def name(self) -> str:
        return self._name

    @property
    def config(self) -> Any:
        """This context's config.

        On a plugin fiber context this is the plugin's validated config
        (Cordis: ``ctx.config`` inside a plugin is the plugin's config);
        elsewhere it is the context's own ``config`` constructor value.
        """
        fiber = self._fiber
        if isinstance(fiber, Fiber) and fiber.ctx is self:
            return fiber.config
        return self._config

    @property
    def fiber(self) -> RootFiber | Fiber:
        return self._fiber

    @property
    def registry(self) -> Registry:
        return self._registry

    @property
    def is_active(self) -> bool:
        if self._parent is None:
            return self._is_active
        return not self._destroyed and not self._closing and self._root._is_active

    # -- service resolution -------------------------------------------------

    def _isolate_label(self, name: str) -> object:
        label = self._isolate.get(name)
        if label is not None:
            return label
        return self._default_labels.setdefault(name, object())

    @overload
    def get(self, name: ServiceKey[T], *, strict: bool = True) -> T | None: ...

    @overload
    def get(self, name: str, *, strict: bool = True) -> Any: ...

    def get(self, name: ServiceKey[T] | str, *, strict: bool = True) -> T | Any:
        """Resolve a service by name (``None`` when absent/inactive)."""
        name = service_name(name)
        if name.startswith("_"):
            return None
        return self._services.get(self._isolate_label(name), name, strict=strict)

    @overload
    def require(self, name: ServiceKey[T]) -> T: ...

    @overload
    def require(self, name: str) -> Any: ...

    def require(self, name: ServiceKey[T] | str) -> T | Any:
        """Resolve a service; raises :class:`ServiceNotFoundError` when absent."""
        value = self.get(name, strict=True)
        if value is None:
            raise ServiceNotFoundError(service_name(name))
        return value

    def has(self, name: ServiceKey | str) -> bool:
        """Whether the service exists in this scope (regardless of strictness)."""
        name = service_name(name)
        if name.startswith("_"):
            return False
        return self._services.has(self._isolate_label(name), name)

    def set(self, name: ServiceKey[T] | str, value: T) -> Disposer:
        """Provide a service (owned by the current fiber).

        Cordis v3 semantics: a service may be provided only once per scope;
        pass ``None`` to release it.  Re-providing a non-None value raises
        :class:`ServiceConflictError`.  Returns a disposer that releases the
        service; the fiber unload also releases it automatically.
        """
        name = service_name(name)
        self._assert_open()
        if self._scope is not self.root and name not in self._scope._scope_provides:
            raise ValueError(f"scope {self._scope.name!r} published undeclared service {name!r}")
        label = self._isolate_label(name)
        owner = self.fiber
        declaration = owner
        while hasattr(declaration, "definition"):
            if declaration.ctx._scope is declaration.ctx:
                break
            if hasattr(declaration.definition.key, "provide"):
                if name not in declaration.definition.provided:
                    raise ValueError(
                        f"plugin {declaration.name!r} published undeclared service {name!r}"
                    )
            declaration = declaration.parent.fiber
        self._services.set(label, name, value, owner=owner)
        logger.debug(
            "service.provided name=%s owner=%s type=%s",
            name,
            owner.name,
            type(value).__name__,
        )
        # Only an active context has fibers waiting on dependencies; on a
        # fresh (not-yet-started) context there is nothing to refresh and no
        # event loop to schedule on.
        if self.is_active and owner.is_running:
            asyncio.ensure_future(self._registry._refresh_dependents([(label, name)]))

        def release() -> bool:
            removed = self._services.unset(label, name, value)
            if removed and self.is_active:
                asyncio.ensure_future(self._registry._refresh_dependents([(label, name)]))
            return removed

        return self.fiber.effect(lambda: release, label=f"ctx.set({name!r})")

    def provide(self, key: ServiceKey[T], value: T) -> Disposer:
        """Provide a value using the same typed identity consumers require."""
        return self.set(key, value)

    def unset(self, name: ServiceKey | str, value: Any = None) -> bool:
        """Release a service; pass ``value`` to verify the current value's identity."""
        name = service_name(name)
        label = self._isolate_label(name)
        removed = self._services.unset(label, name, value)
        if removed:
            logger.debug("service.released name=%s", name)
            asyncio.ensure_future(self._registry._refresh_dependents([(label, name)]))
        return removed

    # -- attribute access ---------------------------------------------------

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name == "then":
            raise AttributeError(name)
        value = self.get(name, strict=True)
        if value is None:
            raise AttributeError(
                f"service {name!r} is not provided in this context"
            )
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            raise AttributeError(
                f"cannot set property {name!r} directly; use ctx.set({name!r}, ...)"
            )

    # -- events -------------------------------------------------------------

    @overload
    def on(
        self, event: EventKey[T], listener: Callable[[T], Any], *,
        prepend: bool = False, global_: bool = False, descendants: bool = False,
    ) -> Disposer: ...

    @overload
    def on(
        self, event: str, listener: Callable[..., Any], *,
        prepend: bool = False, global_: bool = False, descendants: bool = False,
    ) -> Disposer: ...

    def on(
        self,
        event: EventKey | str,
        listener: Callable[..., Any],
        *,
        prepend: bool = False,
        global_: bool = False,
        descendants: bool = False,
    ) -> Disposer:
        """Register a listener; returns a disposer (also removed on unload)."""
        self._assert_open()
        if isinstance(event, str) and event.startswith("internal/") and self._scope is not self.root:
            raise ValueError("internal events belong to the runtime root")
        options = {"prepend": prepend, "global_": global_}
        intercepted = self._bus._bail_sync(
            "internal/listener", self, event, listener, options
        )
        if intercepted is not None:
            return intercepted
        filters = tuple(self._filters)
        release = self.fiber.effect(
            lambda: self._bus.register(
                event,
                listener,
                owner=self,
                filters=filters,
                global_=global_,
                prepend=prepend,
                descendants=descendants,
                on_remove=lambda: release(),
            ),
            label=f"ctx.on({event!r})",
        )
        return release

    @overload
    def once(
        self, event: EventKey[T], listener: Callable[[T], Any], *,
        prepend: bool = False, global_: bool = False, descendants: bool = False,
    ) -> Disposer: ...

    @overload
    def once(
        self, event: str, listener: Callable[..., Any], *,
        prepend: bool = False, global_: bool = False, descendants: bool = False,
    ) -> Disposer: ...

    def once(
        self,
        event: EventKey | str,
        listener: Callable[..., Any],
        *,
        prepend: bool = False,
        global_: bool = False,
        descendants: bool = False,
    ) -> Disposer:
        """Register a listener that fires at most once (concurrency-safe)."""
        release: Disposer
        fired = False

        def wrapper(*args: Any) -> Any:
            nonlocal fired
            if fired:
                return None
            fired = True
            release()
            return listener(*args)

        release = self.on(event, wrapper, prepend=prepend, global_=global_, descendants=descendants)
        return release

    def off(self, event: EventKey | str, listener: Callable[..., Any]) -> bool:
        """Remove a listener by identity; returns whether it was removed."""
        return self._bus.unregister(event, listener, owner=self)

    def before(
        self,
        event: str,
        listener: Callable[..., Any],
        *,
        append: bool = False,
    ) -> Disposer:
        """Sugar: ``on("before-" + event, ..., prepend=not append)`` (koishi)."""
        return self.on(f"before-{event}", listener, prepend=not append)

    @overload
    async def emit(self, event: EventKey[T], payload: T) -> None: ...

    @overload
    async def emit(self, event: str, *args: Any) -> None: ...

    async def emit(self, event: EventKey | str, *args: Any) -> None:
        await self._bus.emit(event, *args, scope=self._scope)

    @overload
    async def parallel(self, event: EventKey[T], payload: T) -> None: ...

    @overload
    async def parallel(self, event: str, *args: Any) -> None: ...

    async def parallel(self, event: EventKey | str, *args: Any) -> None:
        await self._bus.parallel(event, *args, scope=self._scope)

    @overload
    async def serial(self, event: EventKey[T], payload: T) -> Any: ...

    @overload
    async def serial(self, event: str, *args: Any) -> Any: ...

    async def serial(self, event: EventKey | str, *args: Any) -> Any:
        return await self._bus.serial(event, *args, scope=self._scope)

    @overload
    async def bail(self, event: EventKey[T], payload: T) -> Any: ...

    @overload
    async def bail(self, event: str, *args: Any) -> Any: ...

    async def bail(self, event: EventKey | str, *args: Any) -> Any:
        return await self._bus.bail(event, *args, scope=self._scope)

    async def chain(self, event: EventKey | str, value: Any, *args: Any) -> Any:
        return await self._bus.chain(event, value, *args, scope=self._scope)

    async def waterfall(self, event: EventKey | str, *args: Any, next: Any = _UNSET) -> Any:
        if next is _UNSET:
            raise TypeError("waterfall() requires the keyword argument next=")
        return await self._bus.waterfall(event, *args, next=next, scope=self._scope)

    # -- filters and scoping ------------------------------------------------

    def filter(
        self, predicate: Callable[[Any], bool], *, prepend: bool = False
    ) -> Disposer:
        """Register a filter affecting listeners registered from now on.

        Listeners snapshot this context's filter chain at registration time;
        a filter only applies to the session (first dispatch argument) when
        one is present (design §3.3).
        """
        self._assert_open()
        if not callable(predicate):
            raise TypeError("filter() requires a callable predicate")
        if prepend:
            self._filters.insert(0, predicate)
        else:
            self._filters.append(predicate)

        def disposer() -> bool:
            try:
                self._filters.remove(predicate)
            except ValueError:
                return False
            return True

        return disposer

    def select(self, field: str, value: Any) -> "Context":
        """Return a child context whose listeners only see matching sessions.

        XCore extension (no ``ctx.select`` in Cordis; koishi builds these via
        session-selector filters, design §14.3).
        """
        child = self.extend()
        child._filters.append(
            lambda session: session is not None
            and _get_session_field(session, field) == value
        )
        return child

    def extend(self, *, fiber: RootFiber | Fiber | None = None) -> "Context":
        """Return a child context inheriting this one's scope (prototypal)."""
        self._assert_open()
        child = object.__new__(Context)
        child._name = f"{self._name}/child"
        child._config = self._config
        child._parent = self
        child._data_dir = self._data_dir
        child._children = []
        child._destroyed = False
        child._closing = False
        child._scope = self._scope
        child._is_active = False
        child._ready_complete = False
        child._root = self._root
        child._services = self._services
        child._bus = self._bus
        child._registry = self._registry
        child._lifecycle_lock = self._lifecycle_lock
        child._default_labels = self._default_labels
        child._middleware = self._middleware
        child._middleware_seq = self._middleware_seq
        child._state_service = None
        child._filters = list(self._filters)
        child._isolate = dict(self._isolate)
        child._fiber = fiber if fiber is not None else self._fiber
        self._children.append(child)
        return child

    def isolate(self, name: ServiceKey | str, label: object | None = None) -> "Context":
        """Return a child context with an independent scope for ``name``.

        The default label is a fresh object per call; pass the same ``label``
        to two ``isolate`` calls to join their scopes (Cordis fresh-Symbol
        semantics, design §5.3).
        """
        name = service_name(name)
        child = self.extend()
        child._isolate[name] = label if label is not None else object()
        return child

    def _assert_open(self) -> None:
        if self._destroyed or self._closing or self._scope._closing:
            raise InactiveEffectError("cannot register on a closing or closed context")
        self.fiber.assert_active()

    def scope(self, name: str, *, provides: tuple[ServiceKey | str, ...] = ()) -> "Context":
        """Create an independently owned business scope under this context."""
        self._assert_open()
        if not isinstance(name, str) or not name:
            raise ValueError("scope name must be a non-empty string")
        names = tuple(service_name(key) for key in provides)

        def owner(ctx: Context, config: Any) -> None:
            pass

        owner.name = name
        handle = self.plugin(owner)
        child = handle._fiber.ctx
        child._name = name
        child._scope = child
        child._scope_provides = frozenset(names)
        for service in names:
            child._isolate[service] = object()
        return child

    def pre_stop(self, callback: Callable[[], Any]) -> Disposer:
        """Stop entrances and drain work before any scope services are released."""
        self._assert_open()
        if not callable(callback):
            raise TypeError("pre_stop() requires a callable")
        return self.fiber.pre_stop(callback)

    async def close(self) -> None:
        """Wait until this owner and all its resources have been released."""
        await self.destroy()

    # -- middleware ---------------------------------------------------------

    def middleware(
        self, callback: Callable[..., Any], *, prepend: bool = False
    ) -> Disposer:
        """Register a middleware ``(session, next)``; returns a disposer."""
        self._assert_open()
        if not callable(callback):
            raise TypeError("middleware() requires a callable")
        filters = tuple(self._filters)
        root = self._root
        root._middleware_seq += 1
        record = _MiddlewareRecord(
            callback=callback,
            seq=root._middleware_seq if not prepend else -root._middleware_seq,
            filters=filters,
        )
        return self.fiber.effect(
            lambda: _register_middleware(root, record),
            label="ctx.middleware()",
        )

    async def run_middleware(self, session: Any) -> Any:
        """Run the middleware chain for a session (short-circuit aware)."""
        root = self._root
        records = [
            record
            for record in root._middleware
            if _middleware_passes(record, session)
        ]
        records.sort(key=lambda record: record.seq)
        iterator = iter(records)

        async def next_fn() -> Any:
            record = next(iterator, None)
            if record is None:
                return None
            result = record.callback(session, next_fn)
            if inspect.isawaitable(result):
                return await result
            return result

        return await next_fn()

    # -- plugins ------------------------------------------------------------

    def plugin(self, plugin: Any, config: Any = None) -> PluginHandle:
        """Mount a plugin; returns an awaitable/disposable handle."""
        self._assert_open()
        return self._registry.plugin(plugin, config, parent_ctx=self)

    def inject(self, deps: Any, callback: Callable[..., Any]) -> PluginHandle:
        """Mount a dependency-gated callback (Cordis ``ctx.inject``)."""
        self._assert_open()
        return self._registry.inject(deps, callback, parent_ctx=self)

    # -- effects and cleanup ------------------------------------------------

    def effect(
        self, execute: Callable[[], Any], *, label: str = "anonymous"
    ) -> Disposer:
        """Register an effect on the current fiber (design §3.4)."""
        self._assert_open()
        return self.fiber.effect(execute, label=label)

    def dispose(self, callback: Callable[[], Any]) -> Disposer:
        """Register a cleanup callback for this context's fiber teardown.

        ``dispose()`` without a callback raises ``TypeError``: permanent
        teardown is ``destroy()`` (design §3.4, review D1).
        """
        if callback is None:
            raise TypeError(
                "dispose() requires a callback; use destroy() for teardown"
            )
        if not callable(callback):
            raise TypeError("dispose() requires a callable")
        return self.effect(lambda: callback, label="ctx.dispose()")

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        """Start the app: activate, load plugins (fixpoint), emit ``ready``."""
        if self._parent is not None:
            self._assert_open()
            if self._scope is self:
                if not self.root.is_active:
                    raise RuntimeError("start the runtime root before activating a scope")
                await self.fiber.await_fiber()
                await self._load_fixpoint()
                if not self._ready_complete:
                    await self._run_ready()
                return
            return await self._root.start()
        async with self._lifecycle_lock:
            if self._destroyed:
                raise RuntimeError("cannot start a destroyed root context")
            if self._is_active:
                logger.warning("start() called on an already-active root; no-op")
                return
            logger.info(
                "application.start plugins=%d services=%d",
                len(self._registry),
                len(self._services),
            )
            self._is_active = True
            await self._load_fixpoint()
            await self._run_ready()
            running = sum(
                fiber.state is FiberState.RUNNING
                for fiber in self._registry._all_fibers()
            )
            logger.info("application.ready plugins_running=%d", running)

    async def _run_ready(self) -> None:
        boundary = _ReadyDispatch(self)
        token = _ready_dispatch.set(boundary)
        seen = set()
        try:
            while True:
                hooks = [hook for hook in self._bus._match("ready", (), scope=self, local_only=True) if hook.seq not in seen]
                if not hooks:
                    break
                for hook in hooks:
                    seen.add(hook.seq)
                    if hook.owner.fiber.state is not FiberState.RUNNING:
                        continue
                    try:
                        await self._bus._invoke(hook, ())
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # Bare root callbacks have no plugin activation to fail.
                        logger.exception("ready listener failed")
                await self._load_fixpoint()
            self._ready_complete = True
        finally:
            boundary.active = False
            _ready_dispatch.reset(token)

    async def _load_fixpoint(self) -> None:
        """Settle pending fibers and changed bindings before startup returns."""
        while True:
            progressed = False
            for fiber in list(self._registry._all_fibers()):
                ancestor = fiber.ctx
                while ancestor is not None and ancestor is not self:
                    ancestor = ancestor.parent
                if ancestor is None:
                    continue
                if (
                    fiber.state is FiberState.LOADING
                    and fiber._settle_task is not asyncio.current_task()
                ):
                    # A dependency notification can start a fiber before this pass reaches it.
                    async with fiber._settle_lock:
                        pass
                    progressed = True
                    continue
                if fiber.state not in (FiberState.PENDING, FiberState.RUNNING):
                    continue
                if fiber._next_action(_TARGET_CONVERGE) is None:
                    continue
                await fiber.settle_to(_TARGET_CONVERGE)
                if fiber.state is FiberState.RUNNING:
                    progressed = True
            if not progressed:
                return

    async def stop(self) -> None:
        """Stop the app: unload fibers in reverse load order, emit ``dispose``.

        Pre-stop failures leave resources owned and propagate for retry.
        Effect disposer failures are logged. The ``dispose`` event fires *before* fibers unload so listeners are
        still registered (Cordis semantics).
        """
        if self._parent is not None:
            return await self._root.stop()
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        """stop() body; assumes the lifecycle lock is held."""
        if not self._is_active:
            logger.warning("stop() called on an inactive root; no-op")
            return
        logger.info("application.stop plugins=%d", len(self._registry))
        await self._prepare_close()
        self._is_active = False
        try:
            await self._bus.emit("dispose")
        except BaseException:  # noqa: BLE001
            logger.exception("dispose listeners failed; cleanup continues")
        fibers = [
            fiber
            for fiber in self._registry._all_fibers()
            if fiber._load_seq is not None
        ]
        fibers.sort(key=lambda fiber: fiber._load_seq, reverse=True)
        for fiber in fibers:
            await fiber.settle_to(_TARGET_PENDING)
        self._reset_closing()
        logger.info("application.stopped")

    async def destroy(self) -> None:
        """Permanently tear down this context subtree (irreversible)."""
        if self._parent is not None:
            await self._destroy_child()
            return
        async with self._lifecycle_lock:
            if self._destroyed:
                return
            logger.info("application.destroy")
            await self._stop_locked()
            await self._prepare_close()
            for fiber in list(self._registry._all_fibers()):
                await fiber.settle_to(_TARGET_DISPOSED)
            errors = await self._fiber._run_disposers(list(self._fiber._disposers))
            self._fiber._disposers.clear()
            for child in list(self._children):
                await child._destroy_child()
            self._destroyed = True
            if errors:
                logger.error(
                    "root dispose errors count=%d error_types=%s",
                    len(errors),
                    sorted(type(error).__name__ for error in errors),
                )
            logger.info("application.destroyed")

    def _mark_closing(self) -> None:
        self._closing = True
        for child in self._children:
            child._mark_closing()

    def _reset_closing(self) -> None:
        self._closing = False
        self._ready_complete = False
        for child in self._children:
            child._reset_closing()

    async def _prepare_close(self) -> None:
        self._mark_closing()
        for child in list(self._children):
            await child._prepare_close()
        if self.fiber.ctx is self:
            await self.fiber._run_pre_stop()

    def _detach(self) -> None:
        for child in list(self._children):
            child._detach()
        self._children.clear()
        if self._parent is not None and self in self._parent._children:
            self._parent._children.remove(self)
        self._destroyed = True

    async def _destroy_child(self) -> None:
        if self._destroyed:
            return
        if self.fiber.ctx is self:
            await self.fiber.settle_to(_TARGET_DISPOSED)
        else:
            await self._prepare_close()
            for fiber in list(self._registry._all_fibers()):
                if fiber.parent is self:
                    await fiber.settle_to(_TARGET_DISPOSED)
        self._detach()

    # -- state --------------------------------------------------------------

    @property
    def state(self) -> StateService:
        """Resolve scoped state, or the shared root default when not isolated."""
        provided = self.get("state", strict=True)
        if provided is not None:
            return provided
        if self._isolate_label("state") is not self.root._isolate_label("state"):
            raise ServiceNotFoundError("state")
        if self._parent is not None:
            return self._root.state
        if self._state_service is None:
            self._state_service = StateService(
                path=self._data_dir / "state.json"
            )
            self.set("state", self._state_service)
        return self._state_service

    def __repr__(self) -> str:
        return f"<Context {self._name!r} active={self.is_active}>"


def _register_middleware(root: Context, record: _MiddlewareRecord) -> Disposer:
    root._middleware.append(record)

    def disposer() -> bool:
        try:
            root._middleware.remove(record)
        except ValueError:
            return False
        return True

    return disposer


def _middleware_passes(record: _MiddlewareRecord, session: Any) -> bool:
    if session is None:
        return True
    return all(predicate(session) for predicate in record.filters)


__all__ = ["Context", "InactiveEffectError"]
