"""Typed asynchronous client for the public XBot HTTP API."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping
import os
from pathlib import Path
from tempfile import mkstemp
from typing import Any, AsyncIterator, Literal, TypeVar
from urllib.parse import quote
from uuid import uuid4
import httpx
from pydantic import JsonValue, TypeAdapter
from XBotv2.agents.api.protocol import AgentListResponse, AgentSelectionRequest, AgentSelectionResponse
from XBotv2.agentloop.api.protocol import (
    ImportedConversation,
    ReadRecoveryDraft,
    RecoveryDraft,
    RecoveryDraftList,
    ToolListResponse,
)
from XBotv2.config.api.protocol import DocumentChange, DocumentKey, DocumentReply, PluginConfigPatchRequest
from XBotv2.config.api.contracts import PatchPluginConfig, PluginConfigCatalog, PluginConfigScope
from XBotv2.config.api.resources import ConfigurationCatalog, ConfigurationDocument
from XBotv2.interactions.api.protocol import (
    InteractionResponse, PendingSessionInteractions, UserInputResponseRequest,
)
from XBotv2.jobs.api.protocol import JobListResponse, JobStopResponse
from XBotv2.llm.api.protocol import EffortSelectionRequest, EffortSelectionResponse, ProviderSelectionRequest, ProviderSelectionResponse
from XBotv2.llm.api.contracts import ProviderCatalog
from XBotv2.permissions.api.protocol import PermissionResponseRequest, PermissionReviewTakeoverRequest
from XBotv2.protocol.api.models import ErrorResponse, HealthResponse, HelloRequest, HelloResponse, ServerEvent, WireModel
from XBotv2.protocol.api.models import OperationRequest, OperationThreadScope
from XBotv2.agentloop.api.models import AttachmentInput, HistoryMutation, MediaInput
from XBotv2.session.api.contracts import SessionMode, SessionSummary, ThreadSummary
from XBotv2.session.api.protocol import ScopeFound, ScopeInfo, SessionWorkspaceRequest
from XBotv2.session.api.protocol import CloseResponse, DeleteSessionResponse, ForkResponse, InterruptResponse, MessageRequest, OpenSessionRequest, OpenSessionResponse, OpenThreadRequest, PendingInputListResponse, PendingInputUpdateRequest, RegenerateRequest, SessionListResponse, ThreadListResponse, UndoRequest
from XBotv2.commands.api.protocol import CommandListResponse, CommandRequest, CommandResponse
from XBotv2.workspaces.api.protocol import ArchivedSessionsResponse, WorkspaceListResponse, WorkspaceSessionPageResponse
from XBotv2.protocol.api.sse import SSE_KEEPALIVE_SECONDS, SseDecoder, decode_server_event
from XBotv2.protocol.api.version import PROTOCOL_VERSION
from XBotv2.core.api.domain import Cursor, InputDelivery
from XBotv2.core.api.history import HistoryPage, TrajectoryRead
from XBotv2.core.api.file_io import publish_new_file, run_file_io
from XBotv2.session.api.records import ConversationRecord, DisplayBodyPage, DisplayHistoryPage

ResponseModel = TypeVar("ResponseModel")

# Hosts that name this machine. A request to one of them cannot need a proxy, and
# consulting the proxy settings for it is not merely useless: ``httpx`` parses
# every ``NO_PROXY`` entry as a URL at client construction, so an entry such as
# ``[::1]`` (its port parses as ``":1]"``) makes the client impossible to build.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def uses_proxy_environment(base_url: str, *, uds_path: str | None = None) -> bool:
    """Whether the process proxy settings may apply to this target.

    Local targets -- loopback and Unix sockets -- opt out; anything else keeps
    httpx's default, so a client behind a corporate proxy still works.
    """
    if uds_path is not None:
        return False
    try:
        host = httpx.URL(base_url).host
    except (httpx.InvalidURL, ValueError):
        return True
    return str(host).lower() not in _LOOPBACK_HOSTS


class XBotClientError(RuntimeError):
    """Structured non-success response returned by the XBot server."""

    def __init__(self, status_code: int, error: ErrorResponse) -> None:
        super().__init__(f"{error.code}: {error.message}")
        self.status_code = status_code
        self.code = error.code
        self.message = error.message
        self.details = error.details
        self.retryable = error.retryable


class XBotClient:
    """Async client whose methods mirror the public OpenAPI resources."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:4096",
        *,
        timeout: float = 30.0,
        uds_path: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        headers: Mapping[str, str] | None = None,
        trust_env: bool | None = None,
    ) -> None:
        if uds_path is not None and transport is not None:
            raise ValueError("uds_path and transport are mutually exclusive")
        if uds_path is not None:
            transport = httpx.AsyncHTTPTransport(uds=uds_path)
        self._timeout = timeout
        request_headers = {"Accept": "application/json", **dict(headers or {})}
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=request_headers,
            timeout=timeout,
            transport=transport,
            trust_env=(
                uses_proxy_environment(base_url, uds_path=uds_path)
                if trust_env is None
                else trust_env
            ),
        )

    async def __aenter__(self) -> "XBotClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def close(self) -> None:
        await self._http.aclose()

    async def health(self) -> HealthResponse:
        return await self._request("GET", "/health", HealthResponse)

    async def export_conversation(
        self, session_id: str, thread_id: str, destination: Path,
    ) -> None:
        descriptor, name = mkstemp(dir=destination.parent, prefix=f".{destination.name}.")
        spool = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as output:
                async with self._http.stream(
                    "GET", f"{thread_path(session_id, thread_id)}/archive",
                    timeout=httpx.Timeout(self._timeout, read=None),
                ) as response:
                    await _raise_for_status(response)
                    async for chunk in response.aiter_bytes(128 * 1024):
                        await run_file_io(output.write, chunk)
                await run_file_io(output.flush)
                await run_file_io(os.fsync, output.fileno())
            await run_file_io(publish_new_file, spool, destination)
        finally:
            await run_file_io(spool.unlink, True)

    async def import_conversation(
        self, source: Path, *, workspace_root: str | None,
    ) -> ImportedConversation:
        async def chunks():
            with source.open("rb") as stream:
                while chunk := await run_file_io(stream.read, 128 * 1024):
                    yield chunk

        response = await self._http.post(
            "/sessions/import",
            content=chunks(),
            params={"workspace_root": workspace_root} if workspace_root else None,
            headers={"Content-Type": "application/zip"},
            timeout=httpx.Timeout(self._timeout, read=None),
        )
        await _raise_for_status(response)
        return ImportedConversation.model_validate(response.json())

    async def hello(
        self,
        *,
        client_name: str = "xbotv2-python",
        session_id: str | None = None,
        thread_id: str = "main",
    ) -> HelloResponse:
        return await self._request(
            "POST",
            "/hello",
            HelloResponse,
            HelloRequest(
                client_name=client_name,
                protocol_version=PROTOCOL_VERSION,
                session_id=session_id,
                thread_id=thread_id,
            ),
        )

    async def list_providers(self) -> ProviderCatalog:
        return await self._request("GET", "/providers", ProviderCatalog)

    async def list_sessions(
        self, *, limit: int = 100, cursor: str | None = None,
        workspace_root: str | None = None,
    ) -> SessionListResponse:
        return await self._request(
            "GET", "/sessions", SessionListResponse,
            params={"limit": limit, "cursor": cursor, "workspace_root": workspace_root},
        )

    async def change_workspace(
        self, session_id: str, directory: str, *, expected_workspace: str,
    ) -> SessionSummary:
        return await self._request(
            "PATCH", f"/sessions/{_segment(session_id)}/workspace", SessionSummary,
            SessionWorkspaceRequest(directory=directory, expected_workspace=expected_workspace),
        )

    async def list_workspaces(
        self, *, limit: int = 100, cursor: str | None = None,
    ) -> WorkspaceListResponse:
        return await self._request(
            "GET", "/workspaces", WorkspaceListResponse,
            params={"limit": limit, "cursor": cursor},
        )

    async def list_workspace_sessions(
        self, workspace_id: str, *, limit: int = 100, cursor: str | None = None,
    ) -> WorkspaceSessionPageResponse:
        return await self._request(
            "GET", f"/workspaces/{_segment(workspace_id)}/sessions", WorkspaceSessionPageResponse,
            params={"limit": limit, "cursor": cursor},
        )

    async def list_archived_sessions(
        self, *, limit: int = 100, cursor: str | None = None,
    ) -> WorkspaceSessionPageResponse:
        return await self._request(
            "GET", "/workspaces/archived-sessions", WorkspaceSessionPageResponse,
            params={"limit": limit, "cursor": cursor},
        )

    async def set_session_archived(
        self, session_id: str, archived: bool,
    ) -> ArchivedSessionsResponse:
        return await self._request(
            "PUT" if archived else "DELETE", f"/sessions/{_segment(session_id)}/archive",
            ArchivedSessionsResponse,
        )

    async def open_session(
        self,
        *,
        session_id: str | None = None,
        thread_id: str = "main",
        workspace_root: str | None = None,
        mode: SessionMode = "new",
        agent: str | None = None,
        history_limit: int | None = None,
        include_history: bool = True,
    ) -> OpenSessionResponse:
        return await self._request(
            "POST",
            "/sessions",
            OpenSessionResponse,
            OpenSessionRequest(
                session_id=session_id,
                thread_id=thread_id,
                workspace_root=workspace_root,
                mode=mode,
                agent=agent,
                history_limit=history_limit,
                include_history=include_history,
            ),
        )

    async def get_session(self, session_id: str) -> SessionSummary:
        return await self._request(
            "GET", f"/sessions/{_segment(session_id)}", SessionSummary
        )

    async def inspect_scope(self, session_id: str, thread_id: str) -> ScopeInfo:
        scope = OperationThreadScope(session_id=session_id, thread_id=thread_id)
        result = await self._request(
            "POST", "/operations", ScopeFound,
            OperationRequest(operation="session.scope.inspect", request=scope.model_dump()),
        )
        return result.scope

    async def list_configuration(
        self,
        session_id: str,
        thread_id: str,
        *,
        overlay_only: bool = False,
    ) -> ConfigurationCatalog:
        if overlay_only or not session_id:
            thread = _overlay_thread(session_id, thread_id)
            return await self._request(
                "POST",
                "/operations",
                ConfigurationCatalog,
                OperationRequest(operation="configuration.list", request=thread.model_dump()),
            )
        return await self._request(
            "GET", f"{thread_path(session_id, thread_id)}/configuration", ConfigurationCatalog,
        )

    async def list_recovery_drafts(self, session_id: str, thread_id: str) -> RecoveryDraftList:
        scope = OperationThreadScope(session_id=session_id, thread_id=thread_id)
        return await self._request(
            "POST",
            "/operations",
            RecoveryDraftList,
            OperationRequest(operation="agent.input.recovery.list", request=scope.model_dump()),
        )

    async def read_recovery_draft(
        self, session_id: str, thread_id: str, message_id: str
    ) -> RecoveryDraft:
        scope = OperationThreadScope(session_id=session_id, thread_id=thread_id)
        request = ReadRecoveryDraft(scope=scope, message_id=message_id)
        return await self._request(
            "POST",
            "/operations",
            RecoveryDraft,
            OperationRequest(operation="agent.input.recovery.read", request=request.model_dump()),
        )

    async def get_configuration(
        self,
        session_id: str,
        thread_id: str,
        resource_id: str,
        *,
        scope: PluginConfigScope,
        overlay_only: bool = False,
    ) -> ConfigurationDocument:
        if overlay_only or not session_id:
            thread = _overlay_thread(session_id, thread_id)
            return await self._configuration_operation(
                "configuration.read",
                DocumentKey(id=resource_id, scope=scope, thread=thread),
            )
        return await self._request(
            "GET", f"{thread_path(session_id, thread_id)}/configuration/{_segment(resource_id)}",
            ConfigurationDocument, params={"scope": scope},
        )

    async def save_configuration(
        self,
        session_id: str,
        thread_id: str,
        document: ConfigurationDocument,
        *,
        overlay_only: bool = False,
    ) -> ConfigurationDocument:
        if overlay_only or not session_id:
            if not isinstance(document.content, str):
                raise ValueError("This configuration resource expects text")
            thread = _overlay_thread(session_id, thread_id)
            return await self._configuration_operation(
                "configuration.apply",
                DocumentChange(
                    key=DocumentKey(id=document.id, scope=document.scope, thread=thread),
                    revision=document.revision,
                    content=document.content,
                ),
            )
        return await self._request(
            "PUT", f"{thread_path(session_id, thread_id)}/configuration/{_segment(document.id)}",
            ConfigurationDocument, document, params={"scope": document.scope},
        )

    async def _configuration_operation(
        self,
        name: str,
        request: DocumentKey | DocumentChange,
    ) -> ConfigurationDocument:
        result = await self._request(
            "POST",
            "/operations",
            DocumentReply,
            OperationRequest(operation=name, request=request.model_dump(mode="json")),
        )
        if result.document is not None:
            document = result.document
            return ConfigurationDocument(
                id=document.id,
                scope=document.scope,
                revision=document.revision,
                content=document.content,
                source=document.source,
            )
        if result.error is not None:
            error = result.error
            status = 409 if error.code in {"revision_conflict", "document_busy"} else 400
            raise XBotClientError(status, ErrorResponse(code=error.code, message=error.message))
        raise ValueError("Configuration operation returned no document")

    async def list_plugin_config(
        self,
        session_id: str,
        thread_id: str,
        *,
        scope: PluginConfigScope = "workspace",
    ) -> PluginConfigCatalog:
        return await self._request(
            "GET",
            f"{thread_path(session_id, thread_id)}/plugin-config",
            PluginConfigCatalog,
            params={"scope": scope},
        )

    async def update_plugin_config(
        self,
        session_id: str,
        thread_id: str,
        plugin_id: str,
        patch: PatchPluginConfig,
    ) -> PluginConfigCatalog:
        return await self._request(
            "PATCH",
            f"{thread_path(session_id, thread_id)}/plugin-config/{_segment(plugin_id)}",
            PluginConfigCatalog,
            PluginConfigPatchRequest(revision=patch.revision, config=patch.config),
            params={"scope": patch.scope},
        )

    async def fork_session(self, session_id: str) -> ForkResponse:
        return await self._request(
            "POST", f"/sessions/{_segment(session_id)}/fork", ForkResponse
        )

    async def delete_session(self, session_id: str) -> DeleteSessionResponse:
        return await self._request(
            "DELETE", f"/sessions/{_segment(session_id)}", DeleteSessionResponse
        )

    async def close_session(self, session_id: str) -> CloseResponse:
        return await self._request(
            "POST", f"/sessions/{_segment(session_id)}/close", CloseResponse
        )

    async def list_threads(
        self, session_id: str, *, limit: int = 100, cursor: str | None = None,
        parent_thread_id: str | None = None, kind: Literal["main", "subagent"] | None = None,
    ) -> ThreadListResponse:
        return await self._request(
            "GET", f"/sessions/{_segment(session_id)}/threads", ThreadListResponse,
            params={
                "limit": limit, "cursor": cursor,
                "parent_thread_id": parent_thread_id, "kind": kind,
            },
        )

    async def open_thread(
        self,
        session_id: str,
        *,
        thread_id: str,
        parent_thread_id: str = "main",
        workspace_root: str | None = None,
        mode: SessionMode = "new",
        agent: str | None = None,
        history_limit: int | None = None,
        include_history: bool = True,
    ) -> OpenSessionResponse:
        return await self._request(
            "POST",
            f"/sessions/{_segment(session_id)}/threads",
            OpenSessionResponse,
            OpenThreadRequest(
                thread_id=thread_id,
                parent_thread_id=parent_thread_id,
                workspace_root=workspace_root,
                mode=mode,
                agent=agent,
                history_limit=history_limit,
                include_history=include_history,
            ),
        )

    async def get_thread(
        self, session_id: str, thread_id: str
    ) -> ThreadSummary:
        return await self._request(
            "GET", thread_path(session_id, thread_id), ThreadSummary
        )

    async def list_pending_interactions(self, session_id: str) -> PendingSessionInteractions:
        return await self._request(
            "GET", f"/sessions/{_segment(session_id)}/interactions/pending", PendingSessionInteractions
        )

    async def close_thread(
        self, session_id: str, thread_id: str
    ) -> CloseResponse:
        return await self._request(
            "POST", f"{thread_path(session_id, thread_id)}/close", CloseResponse
        )

    async def list_commands(
        self, session_id: str, thread_id: str
    ) -> CommandListResponse:
        """What this thread can run, and what each command touches."""
        return await self._request(
            "GET",
            f"{thread_path(session_id, thread_id)}/commands",
            CommandListResponse,
        )

    async def run_command(
        self,
        session_id: str,
        thread_id: str,
        *,
        raw: str,
    ) -> CommandResponse:
        """Run one server command, given the line exactly as the user typed it."""
        path = f"{thread_path(session_id, thread_id)}/commands"
        receipt = uuid4().hex
        timeout = httpx.Timeout(self._timeout, read=None)
        try:
            return await self._request(
                "POST", path, CommandResponse, CommandRequest(raw=raw),
                timeout=timeout, headers={"X-Command-Receipt": receipt},
            )
        except (httpx.RemoteProtocolError, httpx.ReadError):
            # A disconnect does not establish whether a mutating command ran.
            return await self._request(
                "GET", f"{path}/results/{receipt}", CommandResponse, timeout=timeout,
            )

    async def list_agents(
        self, session_id: str, thread_id: str
    ) -> AgentListResponse:
        return await self._request(
            "GET", f"{thread_path(session_id, thread_id)}/agents", AgentListResponse
        )

    async def select_agent(
        self, session_id: str, thread_id: str, name: str
    ) -> AgentSelectionResponse:
        return await self._request(
            "PUT",
            f"{thread_path(session_id, thread_id)}/agent",
            AgentSelectionResponse,
            AgentSelectionRequest(name=name),
        )

    async def select_effort(
        self, session_id: str, thread_id: str, effort: str
    ) -> EffortSelectionResponse:
        return await self._request(
            "PUT",
            f"{thread_path(session_id, thread_id)}/effort",
            EffortSelectionResponse,
            EffortSelectionRequest(effort=effort),
        )

    async def select_provider(
        self,
        session_id: str,
        thread_id: str,
        name: str,
        model: str | None = None,
    ) -> ProviderSelectionResponse:
        return await self._request(
            "PUT",
            f"{thread_path(session_id, thread_id)}/provider",
            ProviderSelectionResponse,
            ProviderSelectionRequest(name=name, model=model),
        )

    async def list_tools(
        self, session_id: str, thread_id: str
    ) -> ToolListResponse:
        return await self._request(
            "GET", f"{thread_path(session_id, thread_id)}/tools", ToolListResponse
        )

    async def list_messages(
        self,
        session_id: str,
        thread_id: str,
        *,
        cursor: Cursor | None = None,
        limit: int | None = None,
        before_id: str | None = None,
        after_id: str | None = None,
    ) -> HistoryPage[ConversationRecord]:
        return await self._request(
            "GET",
            f"{thread_path(session_id, thread_id)}/messages",
            HistoryPage[ConversationRecord],
            params={"cursor": cursor, "limit": limit, "before_id": before_id, "after_id": after_id},
        )

    async def list_display_messages(self, session_id: str, thread_id: str, *, cursor: Cursor | None = None, limit: int = 50, before_id: str | None = None, after_id: str | None = None) -> DisplayHistoryPage:
        return await self._request(
            "GET", f"{thread_path(session_id, thread_id)}/display-messages", DisplayHistoryPage,
            params={"cursor": cursor, "limit": limit, "before_id": before_id, "after_id": after_id},
        )

    async def read_display_body(self, session_id: str, thread_id: str, message_id: str, *, field: str, offset: int = 0, limit: int = 4096) -> DisplayBodyPage:
        return await self._request("GET", f"{thread_path(session_id, thread_id)}/display-messages/{_segment(message_id)}/body", DisplayBodyPage, params={"field": field, "offset": offset, "limit": limit})

    async def list_trajectory(
        self,
        session_id: str,
        thread_id: str,
        *,
        cursor: Cursor | None = None,
        before: int | None = None,
        limit: int = 160,
    ) -> TrajectoryRead:
        return await self._request(
            "GET",
            f"{thread_path(session_id, thread_id)}/trajectory",
            TrajectoryRead,
            params={"cursor": cursor, "before": before, "limit": limit},
        )

    async def read_artifact(
        self,
        session_id: str,
        thread_id: str,
        artifact_id: str,
    ) -> bytes:
        response = await self._http.get(
            f"{thread_path(session_id, thread_id)}/artifacts/"
            f"{quote(artifact_id, safe='/')}"
        )
        await _raise_for_status(response)
        return response.content

    async def clear_history(
        self, session_id: str, thread_id: str
    ) -> HistoryMutation:
        return await self._request(
            "POST",
            f"{thread_path(session_id, thread_id)}/history/clear",
            HistoryMutation,
        )

    async def undo_history(
        self, session_id: str, thread_id: str, count: int = 1
    ) -> HistoryMutation:
        return await self._request(
            "POST",
            f"{thread_path(session_id, thread_id)}/history/undo",
            HistoryMutation,
            UndoRequest(count=count),
        )

    async def list_jobs(
        self, session_id: str, thread_id: str
    ) -> JobListResponse:
        return await self._request(
            "GET", f"{thread_path(session_id, thread_id)}/jobs", JobListResponse
        )

    async def stop_job(
        self, session_id: str, thread_id: str, job_id: str
    ) -> JobStopResponse:
        return await self._request(
            "POST",
            f"{thread_path(session_id, thread_id)}/jobs/{_segment(job_id)}/stop",
            JobStopResponse,
        )

    async def stop_all_jobs(
        self, session_id: str, thread_id: str
    ) -> JobStopResponse:
        return await self._request(
            "POST",
            f"{thread_path(session_id, thread_id)}/jobs/stop",
            JobStopResponse,
        )

    async def interrupt(
        self, session_id: str, thread_id: str
    ) -> InterruptResponse:
        return await self._request(
            "POST", f"{thread_path(session_id, thread_id)}/interrupt", InterruptResponse
        )

    async def respond_permission(
        self,
        session_id: str,
        thread_id: str,
        *,
        request_id: str,
        decision: Literal["allow", "deny"],
        scope: Literal["once", "session"] = "once",
    ) -> InteractionResponse:
        return await self._request(
            "POST",
            f"{thread_path(session_id, thread_id)}/interactions/permission-response",
            InteractionResponse,
            PermissionResponseRequest(
                request_id=request_id,
                decision=decision,
                scope=scope,
            ),
        )

    async def take_over_permission_review(
        self, session_id: str, thread_id: str, *, request_id: str | None = None,
    ) -> bool:
        return await self._request(
            "POST",
            f"{thread_path(session_id, thread_id)}/interactions/permission-review/takeover",
            bool,
            PermissionReviewTakeoverRequest(request_id=request_id),
        )

    async def respond_user_input(
        self,
        session_id: str,
        thread_id: str,
        *,
        request_id: str,
        answer: JsonValue = None,
        skip: bool = False,
    ) -> InteractionResponse:
        return await self._request(
            "POST",
            f"{thread_path(session_id, thread_id)}/interactions/user-input",
            InteractionResponse,
            UserInputResponseRequest(request_id=request_id, answer=answer, skip=skip),
        )

    async def list_pending_inputs(
        self,
        session_id: str,
        thread_id: str,
    ) -> PendingInputListResponse:
        return await self._request(
            "GET",
            f"{thread_path(session_id, thread_id)}/queue",
            PendingInputListResponse,
        )

    async def update_pending_input(
        self,
        session_id: str,
        thread_id: str,
        message_id: str,
        *,
        action: Literal["edit", "remove", "steer", "next-step"],
        content: str = "",
    ) -> PendingInputListResponse:
        return await self._request(
            "PATCH",
            f"{thread_path(session_id, thread_id)}/queue/{_segment(message_id)}",
            PendingInputListResponse,
            PendingInputUpdateRequest(action=action, content=content),
        )

    async def send_message(
        self,
        session_id: str,
        thread_id: str,
        content: str,
        *,
        request_id: str = "",
        delivery: InputDelivery | None = None,
        media: list[MediaInput] | None = None,
        attachments: list[AttachmentInput] | None = None,
    ) -> None:
        await self._request(
            "POST",
            f"{thread_path(session_id, thread_id)}/messages",
            None,
            MessageRequest(
                content=content,
                request_id=request_id,
                delivery=delivery,
                media=media or [],
                attachments=attachments or [],
            ),
        )

    async def regenerate_message(
        self,
        session_id: str,
        thread_id: str,
        *,
        request_id: str = "",
    ) -> None:
        await self._request(
            "POST",
            f"{thread_path(session_id, thread_id)}/history/regenerate",
            None,
            RegenerateRequest(request_id=request_id),
        )

    def stream_events(
        self,
        session_id: str,
        thread_id: str,
        *,
        after: int | None = None,
    ) -> AsyncGenerator[ServerEvent, None]:
        params: dict[str, JsonValue] = {"turn_usage": True}
        if after is not None:
            params["after"] = after
        return self._stream(
            f"{thread_path(session_id, thread_id)}/events",
            params=params,
        )

    def stream_workspace_events(
        self,
        *,
        after: int | None = None,
    ) -> AsyncIterator[ServerEvent]:
        """Stream the process session/workspace catalog used by Web clients."""
        return self._stream(
            "/workspaces/events",
            params={"after": after} if after is not None else None,
        )

    async def _request(
        self,
        method: str,
        path: str,
        response_model: Any,
        payload: WireModel | None = None,
        *,
        params: Mapping[str, JsonValue] | None = None,
        timeout: httpx.Timeout | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> ResponseModel:
        if params is not None:
            params = {key: value for key, value in params.items() if value is not None}
        response = await self._http.request(
            method,
            path,
            json=payload.model_dump(mode="json") if payload is not None else None,
            params=params,
            timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
            headers=headers,
        )
        await _raise_for_status(response)
        if response_model is not None:
            return TypeAdapter(response_model).validate_python(response.json())
        return None

    async def _stream(
        self,
        path: str,
        *,
        params: Mapping[str, JsonValue] | None = None,
    ) -> AsyncGenerator[ServerEvent, None]:
        async with self._http.stream(
            "GET",
            path,
            params=params,
            headers={"Accept": "text/event-stream"},
            timeout=httpx.Timeout(self._timeout, read=2 * SSE_KEEPALIVE_SECONDS),
        ) as response:
            await _raise_for_status(response)
            decoder = SseDecoder()
            async for line in response.aiter_lines():
                message = decoder.feed(line)
                if message is None:
                    continue
                event = decode_server_event(message)
                yield event
                if event.kind == "end":
                    return
            message = decoder.finish()
            if message is not None:
                yield decode_server_event(message)


def thread_path(session_id: str, thread_id: str) -> str:
    return f"/sessions/{_segment(session_id)}/threads/{_segment(thread_id)}"


def _overlay_thread(session_id: str, thread_id: str) -> OperationThreadScope:
    if not session_id:
        return OperationThreadScope()
    return OperationThreadScope(session_id=session_id, thread_id=thread_id)


def _segment(value: str) -> str:
    return quote(value, safe="")


async def _raise_for_status(response: httpx.Response) -> None:
    """Raise the typed client error for one non-success response.

    A streaming response has not read its body yet, so the error payload must
    be read first; otherwise httpx raises ``ResponseNotRead`` and the real
    status and error code are lost.
    """
    if response.is_success:
        return
    if not response.is_stream_consumed:
        await response.aread()
    try:
        error = ErrorResponse.model_validate(response.json())
    except (ValueError, TypeError):
        error = ErrorResponse(
            code=str(response.status_code),
            message=response.text or response.reason_phrase,
        )
    raise XBotClientError(response.status_code, error)


__all__ = ["XBotClient", "XBotClientError"]
