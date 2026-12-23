"""Live thread ownership and persisted session resource summaries."""

from __future__ import annotations
import asyncio
import time
import heapq
import base64
import json
import shutil
from collections import Counter, OrderedDict, deque
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from itertools import groupby, islice
from pathlib import Path
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.file_io import run_file_io
from XBotv2.core.api.runtime_logging import (
    DEFAULT_RUNTIME_LOG,
    RuntimeLog,
    push_log_context,
    reset_log_context,
)
from XBotv2.core.api.errors import OperationError
from XBotv2.agentloop.api.events import Events, StateChanged
from pydantic import JsonValue
from XBotv2.session.impl.storage import SessionRepository
from XBotv2.session.api.events import (COLLECT_USAGE, COLLECT_PENDING_INTERACTIONS, COLLECT_STATUS_SLOTS, DEFER_IDLE_UNLOAD, CollectUsage, CollectPendingInteractions, StatusSlots)
from XBotv2.core.api.domain import ReasoningGenerationMode
from XBotv2.core.api.providers import Provider
from xcore.api.context import Context
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.agents.api.contracts import AgentCreateOptions
from XBotv2.persistence.api.contracts import PERSISTENCE, SessionScope
from XBotv2.session.api.storage import (
    COPY_SESSION, SESSION_DISCARDING, THREAD_REPOSITORY, CopySession, StagedThread,
    ThreadFacts, ThreadRepository,
)
from XBotv2.loader.api.service import LOADER
from XBotv2.loader.api.contracts import LoadError
from XBotv2.config.api.tree import load_plugin_tree
from XBotv2.llm.api.contracts import ModelSelectionOverride
from XBotv2.session.api.contracts import (
    SESSION_INFO,
    THREAD_INFO,
    HISTORY_CHANGED,
    SessionInfo,
    ThreadInfo,
    THREAD_EVENTS,
)


def _check_workspace(key: tuple[str, str], requested: Path | None, actual: Path) -> None:
    if requested is not None and requested != actual:
        session_id, thread_id = key
        raise OperationError(
            "workspace_conflict",
            f"Thread {session_id}/{thread_id} belongs to another workspace",
        )


def require_idle(runtime, action):
    if runtime.require(AGENT_LOOP).busy:
        raise OperationError(
            "thread_busy", f"Cannot {action} while a turn is active.", retryable=True
        )


from XBotv2.session.api.contracts import (
    PREPARE_FORK,
    PrepareFork,
    SESSION_RESOURCE_CHANGED,
    SESSION_RESOURCE_REMOVED,
    THREAD_OPENED,
    SessionResourceChanged,
    SessionResourceRemoved,
    SessionsPort,
    OpenSession,
    OpenThread,
    SessionExists,
    SessionNotFound,
    SessionSummary,
    SessionPage,
    ThreadPage,
    ThreadNotActive,
    ThreadSummary,
    new_session_id,
)
from XBotv2.core.api.metadata import THREAD_METADATA_CHANGED, ThreadMetadataChanged

_RECENT_SESSION_LIMIT = 256


class SessionManager(SessionsPort):
    """Own active thread runtimes grouped by persistent session id."""

    def __init__(
        self,
        paths: RuntimePaths,
        events: Context,
        *,
        idle_timeout: float | None = 3600.0,
        reap_interval: float = 60.0,
        runtime_log: RuntimeLog = DEFAULT_RUNTIME_LOG,
    ) -> None:
        self.paths = paths
        self._repository = SessionRepository(events.require(PERSISTENCE))
        self._events = events
        self._published_summaries: OrderedDict[str, SessionSummary] = OrderedDict()
        self._unpublished_sessions: set[str] = set()
        self.idle_timeout = idle_timeout
        self.reap_interval = reap_interval
        self._root = events.root
        self._owners: dict[str, Context] = {}
        self._session_opening: dict[str, asyncio.Task[Context]] = {}
        self._closing = False
        self._thread_numbers: dict[str, int] = {}
        self._closed_thread_numbers: OrderedDict[str, int] = OrderedDict()
        self._closing_threads: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._closing_sessions: set[str] = set()
        self._session_operations: dict[str, asyncio.Task] = {}
        self._log = runtime_log.bind("session")
        self._sessions: dict[tuple[str, str], Context] = {}
        self._opening: dict[tuple[str, str], asyncio.Task[Context]] = {}
        self._opening_children: dict[tuple[str, str], str] = {}
        self._child_limits: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self._reaper: asyncio.Task[None] | None = None
        self._discard_cursor = ""

    def _thread_repository(self, session_paths, *, thread_id):
        return self._repository.thread(session_paths.session_id, thread_id)

    def thread_repository(self, session_id, thread_id):
        return self._repository.thread(session_id, thread_id)

    def bind_thread_repository(self, session_id, thread_id):
        return self._repository.bind_thread(session_id, thread_id)

    @asynccontextmanager
    async def storage_lease(self, session_id: str):
        async with self._session_operation(session_id):
            self._require_session(session_id)
            lease = self._repository.lease(session_id)
            if lease is not None:
                yield lease
                return
            lease = self._repository.claim(session_id)
            try:
                yield lease
            finally:
                self._repository.release(session_id, lease)

    async def _session_owner(self, session_id, workspace, tree):
        row = await self._repository.row(session_id)
        if (row is not None and not row["published"]) or (
            row is None and await self._repository.needs_discard(session_id)
        ):
            raise OperationError("session_unavailable", "Session is being prepared or discarded.")
        if row is not None and Path(row["workspace"]) != workspace:
            raise OperationError(
                "workspace_conflict",
                f"Session {session_id} belongs to another workspace",
            )
        owner = self._owners.get(session_id)
        if owner is not None:
            if owner.require(SESSION_INFO).workspace_root != workspace:
                raise OperationError(
                    "workspace_conflict",
                    f"Session {session_id} belongs to another workspace",
                )
            return owner
        task = self._session_opening.get(session_id)
        if task is None:

            async def build():
                ctx = None
                try:
                    loader = self._root.require(LOADER)
                    ctx = loader.scope(
                        self._root,
                        f"session:{session_id}",
                        kind="session",
                        tree=tree,
                        provides=(SESSION_INFO,),
                    )
                    ctx.provide(SESSION_INFO, SessionInfo(session_id, workspace))
                    if row is None:
                        self._unpublished_sessions.add(session_id)
                        ctx.dispose(lambda: self._unpublished_sessions.discard(session_id))
                    try:
                        await loader.mount(ctx, tree, kind="session")
                    except LoadError as error:
                        if isinstance(error.__cause__, OperationError):
                            raise error.__cause__
                        raise
                    self._owners[session_id] = ctx
                    return ctx
                except BaseException:
                    if ctx is not None:
                        try:
                            await ctx.close()
                        except BaseException:
                            self._owners[session_id] = ctx
                            self._closing_sessions.add(session_id)
                            raise
                    self._child_limits.pop(session_id, None)
                    raise
                finally:
                    self._session_opening.pop(session_id, None)

            task = asyncio.create_task(build(), name=f"open-session:{session_id}")
            self._session_opening[session_id] = task
        owner = await asyncio.shield(task)
        if owner.require(SESSION_INFO).workspace_root != workspace:
            raise OperationError(
                "workspace_conflict",
                f"Session {session_id} belongs to another workspace",
            )
        return owner

    async def new_thread_id(self, session_id: str, agent_ref: str) -> str:
        self._require_session(session_id)
        while True:
            if session_id in self._closing_sessions:
                raise OperationError("session_closing", f"Session {session_id} is closing")
            previous = self._thread_numbers.get(session_id)
            if previous is None:
                previous = self._closed_thread_numbers.pop(session_id, 0)
            number = previous + 1
            self._thread_numbers[session_id] = number
            thread_id = f"{agent_ref}-{number}"
            self.paths.session(session_id).thread(thread_id)
            if (
                (session_id, thread_id) not in self._sessions
                and (session_id, thread_id) not in self._opening
                and not await self._repository.has_thread(session_id, thread_id)
            ):
                return thread_id

    def set_child_limit(self, session_id: str, limit: int | None) -> None:
        if limit is not None and limit < 0:
            raise ValueError("child thread limit must be nonnegative")
        if session_id not in self._owners and session_id not in self._session_opening:
            raise SessionNotFound(session_id)
        if limit is None:
            self._child_limits.pop(session_id, None)
        else:
            self._child_limits[session_id] = limit

    def _admit_child(self, key: tuple[str, str]) -> None:
        session_id, _ = key
        limit = self._child_limits.get(session_id)
        if limit is None:
            return
        live_children = {
            child_key for child_key, scope in self._sessions.items()
            if child_key[0] == session_id and scope.require(THREAD_INFO).parent_thread_id
        }
        for child_key in self._opening_children:
            if child_key == key:
                break
            if child_key[0] == session_id:
                live_children.add(child_key)
        if len(live_children) >= limit:
            raise OperationError(
                "child_limit_reached", "Session live child thread limit reached"
            )

    async def _known_thread(self, session_id: str, thread_id: str) -> Context | None:
        scope = self._sessions.get((session_id, thread_id))
        if scope is None and not await self._repository.has_thread(session_id, thread_id):
            raise SessionNotFound(f"{session_id}/{thread_id}")
        return scope

    async def require_thread(self, session_id: str, thread_id: str) -> None:
        await self._known_thread(session_id, thread_id)

    async def locate(self, session_id: str, thread_id: str) -> Context:
        scope = await self._known_thread(session_id, thread_id)
        if scope is None:
            raise ThreadNotActive(f"{session_id}/{thread_id}")
        return scope

    async def scopes(self, session_id: str) -> tuple[Context, ...]:
        return tuple(
            scope for (sid, _), scope in self._sessions.items() if sid == session_id
        )

    def start_reaper(self) -> None:
        """Start the idle-reaper loop; idempotent."""
        if self._reaper is not None and not self._reaper.done():
            return
        self._reaper = asyncio.create_task(
            self._reap_idle_loop(), name="xbotv2-session-reaper"
        )

    async def _reap_idle_loop(self) -> None:
        while True:
            await asyncio.sleep(self.reap_interval)
            try:
                await self._reap_idle()
                await self._reap_unpublished()
            except Exception as exc:
                self._log.exception(
                    "session.reaper.failed",
                    error_type=type(exc).__name__,
                )

    async def _reap_idle(self) -> None:
        now = time.monotonic()
        threads = tuple(self._sessions.items())
        parents = {
            (session_id, parent_id)
            for (session_id, _), scope in threads
            if (parent_id := scope.require(THREAD_INFO).parent_thread_id)
        }
        parents.update((session_id, parent) for (session_id, _), parent in self._opening_children.items())
        for key, scope in threads:
            if key not in parents and key[0] not in self._session_operations and self._idle_since(scope, now):
                await self.close_thread(*key, expected=scope, reason="idle_timeout")

    def _idle_since(self, scope: Context, now: float) -> bool:
        if self.idle_timeout is None or self.idle_timeout <= 0 or not scope.is_active:
            return False
        loop = scope.require(AGENT_LOOP)
        return (
            now - loop.last_activity >= self.idle_timeout
            and not loop.busy
            and not loop.wakeup_pending
            and scope.require(THREAD_EVENTS).subscriber_count == 0
        )

    async def _reap_unpublished(self) -> None:
        identities = await self._repository.unpublished(self._discard_cursor)
        self._discard_cursor = identities[-1] if len(identities) == 32 else ""
        for session_id in identities:
            try:
                lease = self._repository.claim(session_id)
            except OperationError as error:
                if error.code == "scope_conflict":
                    await self._repository.finish_discard(session_id)
                elif error.code != "busy":
                    raise
                continue
            try:
                if await self._repository.needs_discard(session_id):
                    await self._discard_session(session_id, lease)
            except Exception:
                self._log.exception("session.discard.failed", session_id=session_id)
            finally:
                self._repository.release(session_id, lease)

    def _subscribe_metadata_changes(self, runtime: Context) -> None:
        """Translate a runtime's metadata changes into catalog changes.

        The runtime publishes the general fact on its own application bus;
        this process-level owner listens there and decides that a changed
        title is what clients need to see, so a caption (or any other writer)
        refreshes every open session list without knowing anything about
        events. The listener is registered on the application context and is
        released with its fiber when the runtime closes.
        """

        async def _on_changed(change: ThreadMetadataChanged) -> None:
            if change.previous.title == change.current.title:
                return
            await self._publish_session_change(runtime.require(THREAD_INFO).session_id)

        runtime.on(THREAD_METADATA_CHANGED, _on_changed)

    def _subscribe_state_changes(self, runtime: Context) -> None:
        """Follow the first durable input and subsequent history rewrites."""

        info = runtime.require(THREAD_INFO)
        session_id = info.session_id

        async def _on_changed(_: StateChanged) -> None:
            if not runtime.is_active:
                return
            summary = self._published_summaries.get(session_id)
            if summary is None or summary.blank:
                await self._publish_session_change(session_id)

        async def refresh_catalog(_event) -> None:
            if runtime.is_active:
                await self._publish_session_change(session_id)

        runtime.on(Events.STATE_CHANGED, _on_changed)
        runtime.on(HISTORY_CHANGED, refresh_catalog)

        if info.thread_id == "main":
            async def record_interaction(_event):
                await self._repository.record_interaction(session_id)

            runtime.on(Events.TURN_START, record_interaction)
            runtime.on(Events.TURN_END, record_interaction)
            runtime.on(Events.TURN_END, refresh_catalog)

    async def _publish_session_change(self, session_id: str) -> None:
        if self._closing or not self._root.is_active:
            return
        if not await run_file_io(self._repository.exists, session_id):
            return
        try:
            summary = await self.session_summary(session_id)
        except Exception:  # noqa: BLE001 — a vanished session needs no catalog event
            return
        previous = self._published_summaries.get(session_id)
        if previous == summary and session_id not in self._unpublished_sessions:
            self._published_summaries.move_to_end(session_id)
            return
        self._remember_summary(session_id, summary)
        added = session_id in self._unpublished_sessions
        self._unpublished_sessions.discard(session_id)
        await self._events.emit(
            SESSION_RESOURCE_CHANGED,
            SessionResourceChanged(summary, added=added),
        )

    async def _cancel_session_opening(self, session_id):
        task = self._session_opening.get(session_id)
        if task is not None:
            task.cancel()
            (result,) = await asyncio.gather(task, return_exceptions=True)
            if isinstance(result, Exception):
                raise result

    async def _close_unused_owner(self, session_id):
        if any(sid == session_id for sid, _ in self._sessions) or any(
            sid == session_id for sid, _ in self._opening
        ):
            return
        already_closing = session_id in self._closing_sessions
        self._closing_sessions.add(session_id)
        await self._cancel_session_opening(session_id)
        await self._close_owner(session_id)
        if not already_closing:
            self._closing_sessions.discard(session_id)

    async def _close_owner(self, session_id: str) -> None:
        owner = self._owners.get(session_id)
        if owner is not None:
            await owner.close()
            self._owners.pop(session_id, None)
            self._child_limits.pop(session_id, None)
        if (number := self._thread_numbers.pop(session_id, None)) is not None:
            self._closed_thread_numbers[session_id] = number
            if len(self._closed_thread_numbers) > _RECENT_SESSION_LIMIT:
                self._closed_thread_numbers.popitem(last=False)

    @property
    def size(self) -> int:
        return len({session_id for session_id, _ in self._sessions})

    @property
    def thread_count(self) -> int:
        return len(self._sessions)

    async def open_session(
        self,
        *,
        session_id: str | None,
        thread_id: str,
        provider_name: str | None,
        workspace_root: str | None,
        selected_agent: str | None = None,
        mode: str = "new",
        no_plugins: bool,
        plugin_configs: dict[str, dict[str, JsonValue]] | None = None,
        llm_override: Provider | None = None,
        parent_thread_id: str = "",
        interactive: bool = True,
        selection_override: ModelSelectionOverride | None = None,
    ) -> Context:
        if thread_id.startswith("__"):
            raise OperationError("invalid_request", "Thread IDs beginning with '__' are reserved")
        mode = (mode or "new").lower().strip()
        if mode not in {"new", "resume"}:
            raise ValueError("session mode must be new or resume")
        if mode == "resume" and not session_id:
            raise ValueError("resume mode requires session_id")
        session_id = session_id or new_session_id()
        key = (session_id, thread_id)
        requested_workspace = (
            Path(workspace_root).expanduser().resolve()
            if workspace_root is not None
            else None
        )
        async with self._lock:
            if self._closing:
                raise OperationError("session_closing", "Runtime is closing")
            if session_id in self._session_operations:
                raise OperationError(
                    "session_busy",
                    "A session snapshot or deletion is in progress",
                    retryable=True,
                )
            if session_id in self._closing_sessions or key in self._closing_threads:
                raise OperationError("session_closing", f"Session {session_id} is closing")
            self._log.info(
                "session.open.request",
                session_id=session_id,
                thread_id=thread_id,
                mode=mode,
                provider=provider_name,
                workspace_root=workspace_root,
                no_plugins=no_plugins,
            )
            opening = self._opening.get(key)
            existing = self._sessions.get(key) if opening is None else None
            if existing is not None:
                if requested_workspace is not None:
                    _check_workspace(
                        key, requested_workspace, existing.require(THREAD_INFO).workspace_root
                    )
                if not existing.is_active:
                    raise OperationError(
                        "session_closing", f"Thread {session_id}/{thread_id} is closing"
                    )
                if mode == "new":
                    raise SessionExists(f"{session_id}/{thread_id}")
                existing.require(AGENT_LOOP).touch()
                self._log.info(
                    "session.open.reused", session_id=session_id, thread_id=thread_id,
                )
                return existing
            if opening is not None:
                if mode == "new":
                    raise SessionExists(f"{session_id}/{thread_id}")
                task = opening
            else:
                workspace = requested_workspace or self._root.require("workspace_root")
                if mode == "resume":
                    session_paths = self.paths.session(session_id)
                    if not await self._repository.has_thread(session_id, thread_id):
                        raise SessionNotFound(f"{session_id}/{thread_id}")
                    persistence = self._thread_repository(
                        session_paths,
                        thread_id=thread_id,
                    )
                    metadata = await persistence.load()
                    if metadata is None:
                        raise OperationError(
                            "thread_metadata_missing",
                            f"Thread {session_id}/{thread_id} has no runtime metadata",
                        )
                    if (
                        parent_thread_id
                        and parent_thread_id != metadata.parent_thread_id
                    ):
                        raise OperationError(
                            "parent_thread_conflict",
                            f"Thread {session_id}/{thread_id} belongs to another parent",
                        )
                    parent_thread_id = metadata.parent_thread_id
                    workspace = Path(metadata.workspace_root).expanduser().resolve()
                    _check_workspace(key, requested_workspace, workspace)
                if not workspace.is_dir():
                    raise OperationError(
                        "workspace_not_found",
                        f"Workspace path is not an existing directory: {workspace}",
                    )
                if parent_thread_id and (session_id, parent_thread_id) in self._closing_threads:
                    raise OperationError("session_closing", f"Parent thread {session_id}/{parent_thread_id} is closing")
                if parent_thread_id:
                    self._admit_child(key)
                    self._opening_children[key] = parent_thread_id
                task = asyncio.create_task(
                    self._build_and_register(
                        key=key,
                        provider_name=provider_name,
                        workspace_root=workspace,
                        selected_agent=selected_agent,
                        mode=mode,
                        no_plugins=no_plugins,
                        plugin_configs=plugin_configs,
                        llm_override=llm_override,
                        parent_thread_id=parent_thread_id,
                        interactive=interactive,
                        selection_override=selection_override,
                    ),
                    name=f"xbotv2-open-{session_id}-{thread_id}",
                )
                self._opening[key] = task
        scope = await asyncio.shield(task)
        if requested_workspace is not None:
            _check_workspace(key, requested_workspace, scope.require(THREAD_INFO).workspace_root)
        return scope

    async def _build_and_register(
        self,
        *,
        key: tuple[str, str],
        provider_name: str | None,
        workspace_root: Path,
        selected_agent: str | None,
        mode: str,
        no_plugins: bool,
        plugin_configs: dict[str, dict[str, JsonValue]] | None,
        llm_override: Provider | None,
        parent_thread_id: str,
        interactive: bool,
        selection_override: ModelSelectionOverride | None,
    ) -> Context:
        session_id, thread_id = key
        started = time.perf_counter()
        log_token = push_log_context(
            session_id=session_id,
            thread_id=thread_id,
        )
        try:
            extra_plugins = [
                {"id": name, "config": config}
                for name, config in (plugin_configs or {}).items()
            ]
            loader = self._root.require(LOADER)
            plugin_dirs = self._root.get("plugin_dirs", strict=False) or ()
            tree = load_plugin_tree(
                self.paths,
                workspace_root=workspace_root,
                thread_id=thread_id,
                no_plugins=no_plugins,
                plugin_dirs=plugin_dirs,
                extra_plugins=extra_plugins,
                session_id=session_id,
                runtime_overrides=loader.runtime_overrides,
            )
            owner = await self._session_owner(session_id, workspace_root, tree)
            scope = None
            try:
                persisted = await self._repository.has_thread(session_id, thread_id)
                if mode == "resume" and not persisted:
                    raise SessionNotFound(f"{session_id}/{thread_id}")
                if mode == "new" and persisted:
                    raise SessionExists(f"{session_id}/{thread_id}")
                parent_thread = None
                if parent_thread_id:
                    parent_thread = await self.locate(session_id, parent_thread_id)
                    async with self._lock:
                        self._admit_child(key)
                scope = loader.scope(
                    owner,
                    f"thread:{thread_id}",
                    kind="thread",
                    tree=tree,
                    provides=(
                        THREAD_INFO,
                        "agent_options",
                        "plugin_overrides",
                        "plugin_dirs",
                        "no_plugins",
                        "interactive",
                    ),
                )
                scope.provide(
                    THREAD_INFO,
                    ThreadInfo(session_id, thread_id, workspace_root, parent_thread_id),
                )
                scope.set(
                    "agent_options",
                    AgentCreateOptions(
                        provider_name=provider_name,
                        model_override=llm_override,
                        selected_agent=selected_agent,
                        parent_model=parent_thread.require(LOOP_STATE).metadata.value.runtime_selection.model
                        if parent_thread is not None and mode == "new" else None,
                        selection_override=selection_override,
                    ),
                )
                scope.set("plugin_overrides", extra_plugins)
                scope.set("plugin_dirs", plugin_dirs)
                scope.set("no_plugins", no_plugins)
                scope.set("interactive", interactive)
                await loader.mount(
                    scope, tree, kind="thread", required=(AGENT_LOOP,),
                    parent_thread=parent_thread,
                )
                await scope.emit(THREAD_OPENED, scope)
                async with self._lock:
                    self._sessions[key] = scope
                self._subscribe_metadata_changes(scope)
                self._subscribe_state_changes(scope)
                pending_resumed = (
                    await scope.require(AGENT_LOOP).resume_pending_inputs()
                    if mode == "resume"
                    else False
                )
                await self._publish_session_change(session_id)
            except BaseException:
                if scope is not None:
                    try:
                        await scope.close()
                    except BaseException:
                        self._sessions[key] = scope
                        self._closing_sessions.add(session_id)
                        raise
                async with self._lock:
                    if self._sessions.get(key) is scope:
                        self._sessions.pop(key, None)
                    self._opening.pop(key, None)
                    self._opening_children.pop(key, None)
                await self._close_unused_owner(session_id)
                raise
            self._log.info(
                "session.opened",
                mode=mode,
                provider=scope.require(
                    LOOP_STATE
                ).metadata.value.runtime_selection.model.route.provider,
                resumed=mode == "resume",
                pending_resumed=pending_resumed,
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
            )
            return scope
        except BaseException as exc:
            self._log.error(
                "session.open.failed",
                mode=mode,
                error_type=type(exc).__name__,
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
            )
            raise
        finally:
            async with self._lock:
                current = asyncio.current_task()
                if self._opening.get(key) is current:
                    self._opening.pop(key, None)
                    self._opening_children.pop(key, None)
            reset_log_context(log_token)

    async def close_thread(
        self,
        session_id: str,
        thread_id: str,
        *,
        expected: Context | None = None,
        reason: str = "session_closed",
        _cascade: bool = True,
    ) -> None:
        key = (session_id, thread_id)
        async with self._lock:
            operation = self._session_operations.get(session_id)
            if operation is not None and operation is not asyncio.current_task():
                raise OperationError(
                    "session_busy", "A session operation is in progress", retryable=True
                )
            task = self._closing_threads.get(key)
            if task is None:
                task = asyncio.create_task(
                    self._drain_thread(key, reason, expected=expected, cascade=_cascade),
                    name=f"close-thread:{session_id}/{thread_id}",
                )
                self._closing_threads[key] = task
        await asyncio.shield(task)

    async def _drain_thread(
        self, key: tuple[str, str], reason: str, *, expected: Context | None, cascade: bool,
    ) -> None:
        session_id, thread_id = key
        try:
            if expected is not None and self._sessions.get(key) is not expected:
                return
            opening = self._opening.get(key)
            if opening is not None:
                opening.cancel()
                await asyncio.gather(opening, return_exceptions=True)
                if self._opening.get(key) is opening:
                    self._opening.pop(key, None)
                    self._opening_children.pop(key, None)
            scope = self._sessions.get(key)
            if scope is None:
                if cascade:
                    await self._close_unused_owner(session_id)
                return
            if expected is not None and scope is not expected:
                return
            if cascade:
                children = {
                    tid for (sid, tid), child in self._sessions.items()
                    if sid == session_id
                    and child.require(THREAD_INFO).parent_thread_id == thread_id
                } | {
                    tid for (sid, tid), parent in self._opening_children.items()
                    if sid == session_id and parent == thread_id
                }
                if reason == "idle_timeout":
                    if children or not self._idle_since(scope, time.monotonic()):
                        return
                    if await scope.bail(DEFER_IDLE_UNLOAD, scope.require(LOOP_STATE).session.key):
                        return
                    if not self._idle_since(scope, time.monotonic()):
                        return
                for child_id in children:
                    await self.close_thread(session_id, child_id, reason=reason)
            await scope.close()
            if self._sessions.get(key) is scope:
                self._sessions.pop(key)
            self._log.info(
                "session.thread.closed", session_id=session_id, thread_id=thread_id, reason=reason,
            )
            if cascade:
                await self._close_unused_owner(session_id)
                await self._emit_session_changed(session_id, reason)
        finally:
            if self._closing_threads.get(key) is asyncio.current_task():
                self._closing_threads.pop(key, None)

    async def close_session(
        self, session_id: str, *, reason: str = "session_closed"
    ) -> None:
        async with self._lock:
            operation = self._session_operations.get(session_id)
            if operation is not None and operation is not asyncio.current_task():
                raise OperationError(
                    "session_busy", "A session operation is in progress", retryable=True
                )
            self._closing_sessions.add(session_id)
            opening = {
                key: task for key, task in self._opening.items() if key[0] == session_id
            }
        for task in opening.values():
            task.cancel()
        if opening:
            await asyncio.gather(*opening.values(), return_exceptions=True)
            for key, task in opening.items():
                if self._opening.get(key) is task:
                    self._opening.pop(key, None)
                    self._opening_children.pop(key, None)
        await self._cancel_session_opening(session_id)
        errors = []
        parents = {
            tid: scope.require(THREAD_INFO).parent_thread_id
            for (sid, tid), scope in self._sessions.items()
            if sid == session_id
        }
        children = Counter(parent for parent in parents.values() if parent in parents)
        leaves = deque(tid for tid in parents if not children[tid])
        closed = 0
        while leaves:
            tid = leaves.popleft()
            try:
                await self.close_thread(session_id, tid, reason=reason, _cascade=False)
            except Exception as error:
                errors.append(error)
                continue
            closed += 1
            parent = parents[tid]
            if parent in children:
                children[parent] -= 1
                if children[parent] == 0:
                    leaves.append(parent)
        if not errors and closed != len(parents):
            errors.append(RuntimeError("Cycle in live thread ownership"))
        if not errors:
            try:
                await self._close_owner(session_id)
            except Exception as error:
                errors.append(error)
        if not errors:
            self._closing_sessions.discard(session_id)
        await self._emit_session_changed(session_id, reason)
        if errors:
            raise ExceptionGroup(
                f"Failed to close session {session_id!r}; resources remain owned",
                errors,
            )
        self._log.info(
            "session.closed", session_id=session_id, threads=closed, reason=reason
        )

    async def _emit_session_changed(self, session_id: str, reason: str) -> None:
        if reason != "session_deleted":
            await self._publish_session_change(session_id)

    async def close_all(self) -> None:
        self._closing = True
        operations = {
            task
            for task in self._session_operations.values()
            if task is not asyncio.current_task()
        }
        for task in operations:
            task.cancel()
        if operations:
            await asyncio.gather(*operations, return_exceptions=True)
        reaper, self._reaper = self._reaper, None
        if reaper is not None:
            reaper.cancel()
            await asyncio.gather(reaper, return_exceptions=True)
        session_ids = (
            set(self._owners)
            | set(self._session_opening)
            | {sid for sid, _ in self._opening}
            | {sid for sid, _ in self._sessions}
        )
        errors = []
        for session_id in session_ids:
            try:
                await self.close_session(session_id)
            except Exception as error:
                errors.append(error)
        if errors:
            raise ExceptionGroup(
                "Failed to close runtime scopes; resources remain owned", errors
            )

    async def active_threads(self) -> dict[tuple[str, str], Context]:
        async with self._lock:
            return dict(self._sessions)

    async def _active_by_session(
        self, session_ids: tuple[str, ...],
    ) -> dict[str, dict[str, Context]]:
        grouped: dict[str, dict[str, Context]] = {session_id: {} for session_id in session_ids}
        if grouped:
            async with self._lock:
                for (session_id, thread_id), scope in self._sessions.items():
                    if (threads := grouped.get(session_id)) is not None:
                        threads[thread_id] = scope
        return grouped

    async def _runtime(
        self,
        session_id: str,
        thread_id: str,
    ) -> Context | None:
        """One live runtime, without copying the whole active catalog."""
        async with self._lock:
            scope = self._sessions.get((session_id, thread_id))
            return scope

    async def _persisted_thread(
        self,
        session_id: str,
        thread_id: str,
    ) -> ThreadRepository:
        """The on-disk reader for one thread, or a clear not-found error."""
        session = self.paths.session(session_id)
        if not await self._repository.has_thread(session_id, thread_id):
            raise SessionNotFound(f"{session_id}/{thread_id}")
        return self._thread_repository(session, thread_id=thread_id)

    def session_exists(self, session_id: str) -> bool:
        return self._repository.exists(session_id) or any(
            active_session_id == session_id
            for active_session_id, _thread_id in self._sessions
        )

    def _require_session(self, session_id: str) -> None:
        """Validate a session id without reading any of its trajectories."""
        if not self.session_exists(session_id):
            raise SessionNotFound(session_id)

    async def open(self, request: OpenSession) -> Context:
        runtime = await self.open_session(
            session_id=request.session_id,
            thread_id=request.thread_id,
            provider_name=request.provider_name,
            workspace_root=request.workspace_root,
            selected_agent=request.selected_agent,
            mode=request.mode,
            no_plugins=request.no_plugins,
            llm_override=request.model_override,
            plugin_configs=request.plugin_configs,
            interactive=request.interactive,
        )
        return runtime

    def _remember_summary(self, session_id: str, summary: SessionSummary) -> None:
        self._published_summaries[session_id] = summary
        self._published_summaries.move_to_end(session_id)
        if len(self._published_summaries) > _RECENT_SESSION_LIMIT:
            self._published_summaries.popitem(last=False)

    async def list_sessions(
        self, *, limit: int = 100, cursor: str | None = None,
        workspace_root: str | None = None,
    ) -> SessionPage:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        boundary, direction = _decode_catalog_cursor(cursor)
        backwards = direction.startswith("previous")
        rows = await self._repository.catalog(
            boundary, limit + 1, backwards, direction.endswith("_inclusive"), workspace_root
        )
        more = len(rows) > limit
        rows = rows[:limit]
        archive = self._root.require(ARCHIVE)
        session_ids = tuple(row["id"] for row in rows)
        active = await self._active_by_session(session_ids)
        has_messages = await archive.sessions_with_messages(session_ids)
        summaries = []
        for row in rows:
            session_id = row["id"]
            try:
                summaries.append(await _build_session_summary(
                    self, session_id, active[session_id], row=row,
                    blank=False if session_id in has_messages else None,
                ))
            except Exception as exc:
                self._log.warning("session.catalog.unreadable", session_id=session_id, error_type=type(exc).__name__, error=str(exc) or type(exc).__name__)
                summaries.append(await _unreadable_summary(self, session_id))
        if backwards:
            summaries.reverse()

        previous, next_cursor = _catalog_cursors(
            [f"{row['last_interaction_at']}\0{row['id']}" for row in (reversed(rows) if backwards else rows)],
            cursor, boundary, backwards, more,
        )
        return SessionPage(
            items=tuple(summaries), next_cursor=next_cursor, previous_cursor=previous,
        )

    async def catalog_summary(self, session_id: str) -> SessionSummary:
        try:
            return await self.session_summary(session_id)
        except SessionNotFound:
            raise
        except Exception as exc:
            self._log.warning(
                "session.catalog.unreadable", session_id=session_id,
                error_type=type(exc).__name__, error=str(exc) or type(exc).__name__,
            )
            return await _unreadable_summary(self, session_id)

    async def catalog_changes(self, after: int, *, limit: int = 100):
        if after < 0 or not 1 <= limit <= 100:
            raise ValueError("Invalid session catalog cursor or page size")
        return await self._repository.catalog_changes(after, limit)

    async def session_summary(self, session_id: str) -> SessionSummary:
        active = await self._active_by_session((session_id,))
        return await _build_session_summary(self, session_id, active[session_id])

    async def change_workspace(
        self, session_id: str, directory: str, *, expected_workspace: str,
    ) -> SessionSummary:
        async with self._session_operation(session_id):
            repository = self._repository
            live = await self.scopes(session_id)
            row = await repository.row(session_id)
            if row is not None and row["published"]:
                previous = row["workspace"]
            elif live:
                previous = str(live[0].require(THREAD_INFO).workspace_root)
            else:
                raise SessionNotFound(session_id)
            if previous != expected_workspace:
                raise OperationError("workspace_conflict", "The session workspace changed. Reopen the session.")
            try:
                target = (Path(previous) / Path(directory).expanduser()).resolve()
                exists = target.is_dir()
            except (OSError, RuntimeError, ValueError) as error:
                raise OperationError("invalid_workspace", str(error)) from error
            if not exists:
                raise OperationError("workspace_not_found", f"Workspace does not exist: {target}")
            if target == Path(previous):
                return await self.session_summary(session_id)

            async with AsyncExitStack() as locks:
                for scope in live:
                    loop = scope.require(AGENT_LOOP)
                    await locks.enter_async_context(loop.idle("change the session workspace"))
                    if loop.pending_inputs() or await scope.bail(
                        DEFER_IDLE_UNLOAD, scope.require(LOOP_STATE).session.key,
                    ):
                        raise OperationError(
                            "session_busy", "Finish queued input and background work before changing the workspace.",
                            retryable=True,
                        )
                if row is None or not row["published"]:
                    main = next(scope for scope in live if not scope.require(THREAD_INFO).is_subagent)
                    await main.require(THREAD_REPOSITORY).ensure()
                for scope in live:
                    scope.require(AGENT_LOOP).stop_accepting_input()

            # Draining acquires the input lock, so release the idle guards first.
            await self.close_session(session_id, reason="workspace_changed")

            lease = repository.claim(session_id)
            try:
                await repository.change_workspace(session_id, previous, target)
            finally:
                repository.release(session_id, lease)
        await self._publish_session_change(session_id)
        return await self.session_summary(session_id)

    async def rename_session(
        self,
        session_id: str,
        title: str,
    ) -> SessionSummary:
        value = title.strip()
        if not value:
            raise ValueError("Session title must be non-empty")
        if len(value) > 200:
            raise ValueError("Session title must not exceed 200 characters")
        active = (await self._active_by_session((session_id,)))[session_id]
        if not active:
            row = await self._repository.row(session_id)
            if row is None or not row["published"]:
                raise SessionNotFound(session_id)
        await self._repository.rename(session_id, value)
        for scope in active.values():
            metadata = scope.require(LOOP_STATE).metadata
            await metadata.replace(metadata.value.model_copy(update={"title": value}))
        self._log.info("session.renamed", session_id=session_id)
        renamed = await self.session_summary(session_id)
        await self._events.emit(
            SESSION_RESOURCE_CHANGED,
            SessionResourceChanged(renamed),
        )
        return renamed

    @asynccontextmanager
    async def _session_operation(self, session_id: str):
        task = asyncio.current_task()
        async with self._lock:
            if (
                self._closing
                or session_id in self._session_operations
                or session_id in self._closing_sessions
                or session_id in self._session_opening
                or any(sid == session_id for sid, _ in self._opening)
                or any(sid == session_id for sid, _ in self._closing_threads)
            ):
                raise OperationError(
                    "session_busy", "Session ownership is changing", retryable=True
                )
            self._session_operations[session_id] = task
        try:
            yield
        finally:
            self._session_operations.pop(session_id, None)

    @asynccontextmanager
    async def hold_session_writer(self, session_id: str, thread_id: str):
        """Keep Session ownership while a core owner changes a session file."""
        async with self._session_operation(session_id):
            repository = self._repository
            temporary = repository.lease(session_id) is None
            lease = repository.claim(session_id) if temporary else None
            try:
                scope = self._sessions.get((session_id, thread_id))
                if scope is not None:
                    yield scope.require(THREAD_REPOSITORY)
                else:
                    yield await self._persisted_thread(session_id, thread_id)
            finally:
                if lease is not None:
                    repository.release(session_id, lease)

    async def fork_session(self, session_id: str) -> str:
        async with self._session_operation(session_id):
            return await self._fork_session(session_id)

    async def _fork_session(self, session_id: str) -> str:
        self._require_session(session_id)
        backend = self._root.require(PERSISTENCE)
        repository = self._repository
        target_id = new_session_id()
        async with AsyncExitStack() as locks:
            runtimes = await self.scopes(session_id)
            for scope in runtimes:
                await locks.enter_async_context(scope.require(AGENT_LOOP).idle("fork the session"))
            for scope in runtimes:
                await scope.emit(PREPARE_FORK, PrepareFork(session_id, scope.require(THREAD_INFO).thread_id))
            source_lease = repository.lease(session_id)
            if source_lease is None:
                source_lease = repository.claim(session_id)
                locks.callback(repository.release, session_id, source_lease)
            async with self._staged_session(target_id) as target_lease:
                await repository.stage_fork(session_id, target_id)
                thread_ids = []
                after = ""
                while rows := await repository.thread_page(session_id, after):
                    thread_ids.extend(thread_id for (thread_id,) in rows)
                    after = rows[-1][0]
                owners = await run_file_io(backend.owners, SessionScope(session_id))
                request = CopySession(
                    session_id, target_id, tuple(thread_ids), target_lease, source_lease,
                    owners - {"session"},
                )
                await self._events.emit(COPY_SESSION, request)
                if missing := request.owners - request.completed:
                    raise OperationError(
                        "fork_owner_unavailable",
                        f"Cannot fork without these data owners: {', '.join(sorted(missing))}.",
                    )
        return target_id

    @asynccontextmanager
    async def _staged_session(self, session_id: str):
        repository = self._repository
        lease = repository.claim(session_id)
        try:
            yield lease
            await repository.publish(session_id)
        except BaseException:
            if not await run_file_io(repository.exists, session_id):
                try:
                    await self._discard_session(session_id, lease)
                except Exception:
                    self._log.exception("session.discard.failed", session_id=session_id)
            raise
        finally:
            repository.release(session_id, lease)
        self._unpublished_sessions.add(session_id)
        await self._publish_session_change(session_id)

    async def _discard_session(self, session_id, lease) -> None:
        await self._events.emit(SESSION_DISCARDING, session_id)
        path = self.paths.session(session_id).root
        try:
            await run_file_io(shutil.rmtree, path)
        except FileNotFoundError:
            if path.exists():
                raise
        backend = self._root.require(PERSISTENCE)
        await run_file_io(backend.remove_scope, SessionScope(session_id), lease)
        await self._repository.finish_discard(session_id)

    @asynccontextmanager
    async def stage_import(self, facts: ThreadFacts):
        workspace = Path(facts.workspace_root).expanduser().resolve()
        if not workspace.is_dir():
            raise OperationError("workspace_not_found", f"Workspace does not exist: {workspace}")
        session_id = new_session_id()
        facts = facts.model_copy(update={"workspace_root": str(workspace), "parent_thread_id": ""})
        async with self._staged_session(session_id) as lease:
            await self._repository.stage_import(session_id, "main", facts)
            yield StagedThread(session_id, "main", lease)

    async def delete_session(self, session_id: str) -> None:
        async with self._session_operation(session_id):
            await self._delete_session(session_id)

    async def _delete_session(self, session_id: str) -> None:
        self._require_session(session_id)
        active = (await self._active_by_session((session_id,)))[session_id]
        if any(runtime.require(AGENT_LOOP).busy for runtime in active.values()):
            raise OperationError(
                "thread_busy",
                "Cannot delete while a session thread has an active turn.",
                retryable=True,
            )
        await self.close_session(session_id, reason="session_deleted")
        ownership = self._repository.claim(session_id)
        try:
            await self._repository.unpublish(session_id)
            await self._discard_session(session_id, ownership)
        finally:
            self._repository.release(session_id, ownership)
        self._published_summaries.pop(session_id, None)
        self._closed_thread_numbers.pop(session_id, None)
        self._log.info("session.deleted", session_id=session_id)
        await self._events.emit(
            SESSION_RESOURCE_REMOVED,
            SessionResourceRemoved(session_id),
        )

    async def list_threads(
        self, session_id: str, *, limit: int = 100, cursor: str | None = None,
        parent_thread_id: str | None = None, kind: str | None = None,
    ) -> ThreadPage:
        self._require_session(session_id)
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if kind not in (None, "main", "subagent"):
            raise ValueError("Invalid thread kind")
        boundary, direction = _decode_catalog_cursor(cursor)
        backwards = direction.startswith("previous")
        inclusive = direction.endswith("_inclusive")
        persisted = await self._repository.thread_page(
            session_id, boundary, limit=limit + 1, backwards=backwards,
            inclusive=inclusive, parent_thread_id=parent_thread_id, kind=kind,
        )
        active = (await self._active_by_session((session_id,)))[session_id]
        live = []
        for identity, scope in active.items():
            parent = scope.require(THREAD_INFO).parent_thread_id
            if parent_thread_id is not None and parent != parent_thread_id:
                continue
            if (kind == "main" and parent) or (kind == "subagent" and not parent):
                continue
            if identity == boundary and not inclusive:
                continue
            if (backwards and identity > boundary) or (not backwards and identity < boundary):
                continue
            live.append(identity)
        live.sort(reverse=backwards)
        merged = heapq.merge((row[0] for row in persisted), live, reverse=backwards)
        ids = list(islice((identity for identity, _ in groupby(merged)), limit + 1))
        more = len(ids) > limit
        ids = ids[:limit]
        if backwards:
            ids.reverse()

        previous, next_cursor = _catalog_cursors(ids, cursor, boundary, backwards, more)
        summaries = tuple([
            await _thread_summary(self, session_id, identity, active.get(identity))
            for identity in ids
        ])
        return ThreadPage(
            items=summaries, previous_cursor=previous, next_cursor=next_cursor,
        )

    async def open_thread(self, request: OpenThread) -> Context:
        self._require_session(request.session_id)
        parent_thread_id = request.parent_thread_id
        if request.mode == "resume":
            session = self.paths.session(request.session_id)
            if not await self._repository.has_thread(request.session_id, request.thread_id):
                raise SessionNotFound(f"{request.session_id}/{request.thread_id}")
            persistence = self._thread_repository(
                session,
                thread_id=request.thread_id,
            )
            metadata = await persistence.load()
            if metadata is None:
                raise OperationError(
                    "thread_metadata_missing",
                    f"Thread {request.session_id}/{request.thread_id} has no runtime metadata",
                )
            parent_thread_id = metadata.parent_thread_id
        if not parent_thread_id or parent_thread_id == request.thread_id:
            raise OperationError(
                "invalid_request",
                "A subagent thread requires a different parent_thread_id",
            )
        try:
            parent = await self.locate(request.session_id, parent_thread_id)
        except (SessionNotFound, ThreadNotActive) as exc:
            raise OperationError(
                "parent_thread_not_active",
                str(exc),
                retryable=True,
            ) from exc
        workspace_root = str(
            Path(
                request.workspace_root
                or str(parent.require(THREAD_INFO).workspace_root)
            ).resolve()
        )
        runtime = await self.open_session(
            session_id=request.session_id,
            thread_id=request.thread_id,
            provider_name=request.provider_name,
            workspace_root=workspace_root,
            mode=request.mode,
            selected_agent=request.selected_agent,
            no_plugins=request.no_plugins,
            llm_override=request.model_override,
            parent_thread_id=parent_thread_id,
            interactive=parent.require("interactive"),
            selection_override=request.selection_override,
        )
        return runtime

    async def thread_summary(
        self,
        session_id: str,
        thread_id: str,
    ) -> ThreadSummary:
        return await _thread_summary(
            self,
            session_id,
            thread_id,
            await self._runtime(session_id, thread_id),
        )


def _decode_catalog_cursor(cursor: str | None) -> tuple[str, str]:
    if not cursor:
        return "", "next"
    try:
        boundary, direction = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if isinstance(boundary, str) and direction in (
            "next", "previous", "next_inclusive", "previous_inclusive",
        ):
            return boundary, direction
    except (TypeError, ValueError):
        pass
    raise ValueError("Invalid page cursor")


def _catalog_cursors(
    ids: Sequence[str], cursor: str | None, boundary: str, backwards: bool, more: bool,
) -> tuple[str | None, str | None]:
    def encode(identity, direction):
        return base64.urlsafe_b64encode(json.dumps([identity, direction]).encode()).decode()

    if ids:
        anchored = cursor is not None
        previous = encode(ids[0], "previous") if (more if backwards else anchored) else None
        following = encode(ids[-1], "next") if (anchored if backwards else more) else None
        return previous, following
    if cursor:
        if backwards:
            return None, encode(boundary, "next_inclusive")
        return encode(boundary, "previous_inclusive"), None
    return None, None


async def _thread_summary(
    manager: SessionManager,
    session_id: str,
    thread_id: str,
    active: Context | None,
) -> ThreadSummary:
    usage = CollectUsage(session_id, thread_id, live=active is not None)
    await (active if active is not None else manager._root).emit(COLLECT_USAGE, usage)
    if active is not None:
        pending = CollectPendingInteractions()
        slots = StatusSlots()
        await active.emit(COLLECT_PENDING_INTERACTIONS, pending)
        await active.emit(COLLECT_STATUS_SLOTS, slots)
        state = active.require(LOOP_STATE)
        metadata = state.metadata.value
        parent_thread_id = metadata.parent_thread_id
        model = metadata.runtime_selection.model
        mode = model.generation.mode
        count, stats = await manager._root.require(ARCHIVE).surface_stats(session_id, thread_id)
        stats = stats.model_copy(update={"turns": state.turn_count})
        loop = active.require(AGENT_LOOP)
        return ThreadSummary(
            session_id=session_id,
            thread_id=thread_id,
            status="active",
            kind="subagent" if parent_thread_id else "main",
            turn_status="running" if loop.busy else "idle",
            parent_thread_id=parent_thread_id,
            agent=metadata.runtime_selection.agent_name,
            provider=model.route.provider,
            model=model.route.model,
            model_mode=mode.effort if isinstance(mode, ReasoningGenerationMode) else "",
            context_window=model.context_window,
            message_count=count,
            usage=usage.value,
            session_stats=stats,
            latest_context=loop.latest_context,
            pending_interactions=[item["interaction_id"] for item in pending.values],
            status_slots=slots.values,
            workspace_root=str(active.require(THREAD_INFO).workspace_root),
            title=metadata.title,
        )

    persistence = await manager._persisted_thread(session_id, thread_id)
    metadata = await persistence.load()
    if metadata is None:
        raise SessionNotFound(f"{session_id}/{thread_id}")
    parent_thread_id = metadata.parent_thread_id
    count, stats = await manager._root.require(ARCHIVE).surface_stats(session_id, thread_id)
    return ThreadSummary(
        session_id=session_id,
        thread_id=thread_id,
        status="inactive",
        kind="subagent" if parent_thread_id else "main",
        parent_thread_id=parent_thread_id,
        agent=metadata.agent_ref,
        provider=metadata.provider_override or "",
        model=metadata.model_override or "",
        model_mode=metadata.effort_override or "",
        message_count=count,
        usage=usage.value,
        session_stats=stats,
        workspace_root=metadata.workspace_root,
        title=metadata.title,
    )


async def _build_session_summary(
    manager: SessionManager,
    session_id: str,
    active_by_thread: Mapping[str, Context],
    *,
    row=None,
    blank: bool | None = None,
) -> SessionSummary:
    if row is None:
        row = await manager._repository.row(session_id)
    if (row is None or not row["published"]) and not active_by_thread:
        raise SessionNotFound(session_id)
    thread_count = row["thread_count"] if row is not None else 0
    if active_by_thread:
        thread_count += (
            await manager._repository.count_unstored_threads(session_id, active_by_thread)
            if row is not None and row["published"] else len(active_by_thread)
        )
    if blank is None:
        blank = not await manager._root.require(ARCHIVE).session_has_messages(
            session_id, recover=not active_by_thread,
        )
    main = active_by_thread.get("main")
    metadata = main.require(LOOP_STATE).metadata.value if main is not None else None
    return SessionSummary(
        session_id=session_id,
        last_interaction_at=(row["last_interaction_at"] or None) if row else None,
        status="active" if active_by_thread else "inactive",
        active_threads=len(active_by_thread),
        thread_count=thread_count,
        workspace_root=row["workspace"]
        if row is not None
        else metadata.workspace_root
        if metadata is not None
        else "",
        title=row["title"]
        if row is not None
        else metadata.title
        if metadata is not None
        else session_id,
        blank=blank,
    )


async def _unreadable_summary(
    manager: SessionManager,
    session_id: str,
) -> SessionSummary:
    """Keep an unreadable session visible so it can still be deleted."""
    return SessionSummary(
        session_id=session_id,
        status="inactive",
        title=session_id,
        blank=False,
        unreadable=True,
    )
