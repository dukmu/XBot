"""HTTP scope operations contributed by the session owner."""

from __future__ import annotations

from typing import Literal

from starlette.responses import JSONResponse
from xcore.api.context import Context

from XBotv2.core.api.errors import OperationError
from XBotv2.llm.api.contracts import model_selection_failure
from XBotv2.loader.api.tree import OverlayYamlError
from XBotv2.protocol.api.models import OperationThreadScope, WireModel
from XBotv2.server.api.contracts import contribute_operations, operation
from XBotv2.session.api.contracts import (
    THREAD_EVENTS,
    THREAD_INFO,
    OpenSession,
    OpenThread,
    SessionExists,
    SessionMode,
    SessionNotFound,
    SessionsPort,
    ThreadNotActive,
)
from XBotv2.session.api.storage import THREAD_REPOSITORY
from XBotv2.session.impl.config import SessionConfig


class ScopeOpen(WireModel):
    session_id: str = ""
    thread_id: str = "agent"
    workspace_root: str | None = None
    mode: Literal["new", "reuse", "resume"] = "new"
    parent_thread_id: str = ""


class ScopeInfo(WireModel):
    key: OperationThreadScope
    title: str
    status: Literal["active", "inactive"]
    kind: Literal["main", "subagent"]
    parent_thread_id: str
    workspace_root: str
    activated: bool
    title_source: Literal["default"] | None = None


class ScopeFound(WireModel):
    scope: ScopeInfo


class StreamCursor(WireModel):
    scope: OperationThreadScope
    first_cursor: int
    last_event_id: int


class ScopeError(WireModel):
    status: int
    code: str
    message: str
    retryable: bool = False

    def response(self) -> JSONResponse:
        return JSONResponse(self.model_dump(), status_code=self.status)


class ScopeOperations:
    def __init__(self, sessions: SessionsPort, options: SessionConfig) -> None:
        self.sessions = sessions
        self.options = options

    def _not_found(self, key: OperationThreadScope) -> JSONResponse:
        try:
            exists = bool(key.session_id) and self.sessions.session_exists(key.session_id)
        except ValueError:
            exists = False
        if exists:
            return ScopeError(status=404, code="thread_not_found", message=key.thread_id).response()
        return ScopeError(status=404, code="session_not_found", message=key.session_id).response()

    async def open(self, request: ScopeOpen) -> ScopeFound | JSONResponse:
        key = OperationThreadScope(session_id=request.session_id, thread_id=request.thread_id)
        if not request.thread_id:
            return ScopeError(
                status=400,
                code="invalid_scope_request",
                message="Provide a thread_id and new/reuse/resume mode",
            ).response()
        if request.parent_thread_id == request.thread_id:
            return ScopeError(
                status=400, code="invalid_parent", message="A scope cannot be its own parent"
            ).response()
        try:
            if request.mode == "reuse" and request.session_id:
                try:
                    runtime = await self._open(request, "resume")
                except SessionNotFound:
                    try:
                        runtime = await self._open(request, "new")
                    except SessionExists:
                        runtime = await self._open(request, "resume")
            else:
                mode = "resume" if request.mode == "resume" else "new"
                if mode == "resume" and not request.session_id:
                    return self._not_found(key)
                runtime = await self._open(request, mode)
            info = runtime.require(THREAD_INFO)
            return await self._scope(
                OperationThreadScope(session_id=info.session_id, thread_id=info.thread_id), runtime
            )
        except SessionExists:
            return ScopeError(status=409, code="scope_exists", message=request.thread_id).response()
        except OverlayYamlError as exc:
            return ScopeError(status=400, code="invalid_overlay_yaml", message=str(exc)).response()
        except SessionNotFound:
            if request.parent_thread_id and request.mode != "resume":
                return ScopeError(
                    status=404, code="parent_thread_not_found", message=request.parent_thread_id
                ).response()
            return self._not_found(key)
        except OperationError as exc:
            conflict = {
                "session_in_use",
                "session_busy",
                "session_closing",
                "session_pinned",
                "workspace_conflict",
                "parent_thread_conflict",
                "parent_thread_not_active",
            }
            status = 409 if exc.code in conflict else 400
            return ScopeError(
                status=status, code=exc.code, message=exc.message, retryable=exc.retryable
            ).response()
        except Exception as exc:
            if failure := model_selection_failure(exc):
                return ScopeError(status=400, code=failure.code, message=str(failure)).response()
            if isinstance(exc, ValueError):
                return ScopeError(
                    status=400, code="invalid_scope_identity", message=str(exc)
                ).response()
            raise

    async def _open(self, request: ScopeOpen, mode: SessionMode) -> Context:
        if request.parent_thread_id:
            return await self.sessions.open_thread(
                OpenThread(
                    session_id=request.session_id,
                    thread_id=request.thread_id,
                    parent_thread_id=request.parent_thread_id,
                    workspace_root=request.workspace_root,
                    provider_name=self.options.provider_name,
                    mode=mode,
                    no_plugins=self.options.no_plugins,
                )
            )
        return await self.sessions.open(
            OpenSession(
                session_id=request.session_id or None,
                thread_id=request.thread_id,
                workspace_root=request.workspace_root,
                provider_name=self.options.provider_name,
                mode=mode,
                no_plugins=self.options.no_plugins,
            )
        )

    async def _scope(self, key: OperationThreadScope, runtime: Context | None) -> ScopeFound:
        repository = (
            runtime.require(THREAD_REPOSITORY)
            if runtime is not None
            else self.sessions.thread_repository(key.session_id, key.thread_id)
        )
        facts = await repository.load()
        if facts is None:
            raise SessionNotFound(key.thread_id)
        title = facts.title or key.session_id
        return ScopeFound(
            scope=ScopeInfo(
                key=key,
                title=title,
                status="active" if runtime is not None else "inactive",
                kind="subagent" if facts.parent_thread_id else "main",
                parent_thread_id=facts.parent_thread_id,
                workspace_root=facts.workspace_root,
                activated=await repository.persisted(),
                title_source="default" if title == key.session_id else None,
            )
        )

    async def inspect(self, key: OperationThreadScope) -> ScopeFound | JSONResponse:
        try:
            runtime = await self.sessions.locate(key.session_id, key.thread_id)
        except ThreadNotActive:
            runtime = None
        except (SessionNotFound, ValueError):
            return self._not_found(key)
        try:
            return await self._scope(key, runtime)
        except SessionNotFound:
            return self._not_found(key)

    async def activate(self, key: OperationThreadScope) -> ScopeFound | JSONResponse:
        try:
            runtime = await self.sessions.locate(key.session_id, key.thread_id)
        except ThreadNotActive:
            return ScopeError(
                status=409, code="scope_inactive", message="Open the scope in resume mode"
            ).response()
        except (SessionNotFound, ValueError):
            return self._not_found(key)
        await runtime.require(THREAD_REPOSITORY).ensure()
        return await self._scope(key, runtime)

    async def inspect_stream(self, scope: OperationThreadScope) -> StreamCursor | JSONResponse:
        try:
            source = (await self.sessions.locate(scope.session_id, scope.thread_id)).require(
                THREAD_EVENTS
            )
        except ThreadNotActive:
            return ScopeError(
                status=409, code="scope_inactive", message="Open the scope in resume mode"
            ).response()
        except (SessionNotFound, ValueError):
            return self._not_found(scope)
        return StreamCursor(
            scope=scope, first_cursor=source.oldest_sequence - 1, last_event_id=source.sequence
        )


async def mount_scope_operations(ctx: Context, options: SessionConfig) -> None:
    owner = ScopeOperations(ctx.sessions, options)
    await contribute_operations(
        ctx,
        operation(
            "session.scopes", "session.scope.open", "session.scopes", 3, ScopeOpen, owner.open
        ),
        operation(
            "session.scopes",
            "session.scope.inspect",
            "session.scopes",
            3,
            OperationThreadScope,
            owner.inspect,
        ),
        operation(
            "session.scopes",
            "session.scope.activate",
            "session.scopes",
            3,
            OperationThreadScope,
            owner.activate,
        ),
        operation(
            "server",
            "server.stream.inspect",
            "server.streams",
            2,
            OperationThreadScope,
            owner.inspect_stream,
        ),
    )
