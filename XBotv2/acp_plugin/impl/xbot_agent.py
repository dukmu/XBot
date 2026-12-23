"""ACP Agent implementation backed by the XBot session runtime."""

from __future__ import annotations
from XBotv2.session.api.records import conversation_replay
from XBotv2.agentloop.api.contracts import AGENT_LOOP

import asyncio
import re
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4
from xml.sax.saxutils import escape, quoteattr
from xcore.api.context import Context
from acp import PROTOCOL_VERSION, RequestError, update_agent_message_text, run_agent
from acp.schema import (
    AgentCapabilities,
    AllowedOutcome,
    AvailableCommand,
    AvailableCommandsUpdate,
    ClientCapabilities,
    CloseSessionResponse,
    ConfigOptionUpdate,
    DeniedOutcome,
    ElicitationFormSessionMode,
    ElicitationSchema,
    ElicitationStringPropertySchema,
    ForkSessionResponse,
    HttpMcpServer,
    Implementation,
    InitializeResponse,
    ListSessionsResponse,
    LoadSessionResponse,
    McpCapabilities,
    McpServerStdio,
    NewSessionResponse,
    PermissionOption,
    PromptCapabilities,
    PromptResponse,
    RequestPermissionResponse,
    ResumeSessionResponse,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionInfo,
    SessionListCapabilities,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    SessionForkCapabilities,
    SessionResumeCapabilities,
    SetSessionConfigOptionResponse,
    SseMcpServer,
    ToolCallProgress,
    Usage,
)
from XBotv2.main import __version__
from XBotv2.agentloop.api.outputs import LoopError, LoopTurnEnded
from XBotv2.acp_plugin.impl.events import ACPEventMapper, replay_history
from XBotv2.agents.api.contracts import LIST_AGENTS, SELECT_AGENT, SelectAgent
from XBotv2.commands.api.contracts import (
    EXECUTE_COMMAND,
    LIST_COMMANDS,
    CommandCatalog,
    ExecuteCommand,
)
from pydantic import JsonValue
from XBotv2.core.api.operations import EmptyRequest
from XBotv2.core.api.domain import TokenCounters, TurnScope
from XBotv2.interactions.api.contracts import (
    CLIENT_EVENTS, InteractionNotPending, InteractionRequest, InteractionResolution,
)
from XBotv2.interactions.api.models import (
    Answered,
    InputCancelled,
    UserInputRecorded,
    UserInputRequest,
)
from XBotv2.permissions.api.models import (
    Allowed,
    Denied,
    NamedPermission,
    PermissionRequest,
    ToolPermission,
)
from XBotv2.permissions.api.protocol import PermissionResponseRecorded
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG, RuntimeLog
from XBotv2.llm.api.contracts import LIST_PROVIDERS, SELECT_PROVIDER, SelectProvider
from XBotv2.mcp_plugin.api.models import MCP_PLUGIN_ID
from XBotv2.agentloop.api.models import MediaInput, SendMessage
from XBotv2.session.api.contracts import (
    THREAD_EVENTS,
    THREAD_INFO,
    OpenSession,
    SessionEventSubscription,
    SessionNotFound,
    ThreadSummary,
    ThreadNotActive,
    SessionsPort,
)
from XBotv2.session.api.events import AgentConfiguredEvent

_MCP_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(slots=True)
class ActivePrompt:
    mapper: ACPEventMapper
    completed: asyncio.Event
    failure: Exception | None = None


class XBotACPAgent:
    """Expose XBot as a stable ACP v1 Agent."""

    def __init__(
        self,
        *,
        sessions: SessionsPort,
        archive,
        provider_name: str | None,
        no_plugins: bool = False,
        selected_agent: str | None = None,
        runtime_log: RuntimeLog = DEFAULT_RUNTIME_LOG,
    ) -> None:
        self.sessions = sessions
        self._archive = archive
        self.provider_name = provider_name
        self.no_plugins = no_plugins
        self.selected_agent = selected_agent
        self._log = runtime_log.bind("acp")
        self.connection: Any | None = None
        self.client_capabilities: ClientCapabilities | None = None
        self._commands_announced: set[str] = set()
        self._event_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_prompts: dict[str, ActivePrompt] = {}

    async def serve(self) -> None:
        await run_agent(self, use_unstable_protocol=True)

    def on_connect(self, connection: Any) -> None:
        self.connection = connection

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: ClientCapabilities | None = None,
        client_info: Implementation | None = None,
        **_: Any,
    ) -> InitializeResponse:
        del client_info
        del protocol_version
        self.client_capabilities = client_capabilities
        self._log.info(
            "acp.initialized",
            protocol_version=PROTOCOL_VERSION,
            client_capabilities=client_capabilities is not None,
        )
        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_capabilities=AgentCapabilities(
                load_session=True,
                prompt_capabilities=PromptCapabilities(
                    image=True,
                    audio=False,
                    embedded_context=True,
                ),
                mcp_capabilities=McpCapabilities(
                    http=not self.no_plugins,
                    sse=False,
                ),
                session_capabilities=SessionCapabilities(
                    list=SessionListCapabilities(),
                    fork=SessionForkCapabilities(),
                    resume=SessionResumeCapabilities(),
                    close=SessionCloseCapabilities(),
                ),
            ),
            agent_info=Implementation(
                name="xbot",
                title="XBot",
                version=__version__,
            ),
            auth_methods=[],
        )

    async def new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **_: Any,
    ) -> NewSessionResponse:
        self._reject_additional_directories(additional_directories)
        workspace = _workspace(cwd)
        scope = await self._open_session(None, workspace, mcp_servers)
        session_id = scope.require(THREAD_INFO).session_id
        await self._prepare_session(session_id, scope)
        self._log.info(
            "acp.session.created",
            session_id=session_id,
            workspace_root=workspace,
        )
        return NewSessionResponse(
            session_id=session_id,
            config_options=await self._config_options(session_id),
        )

    async def resume_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **_: Any,
    ) -> ResumeSessionResponse:
        self._reject_additional_directories(additional_directories)
        await self._open_existing(session_id, cwd, mcp_servers)
        self._log.info("acp.session.resumed", session_id=session_id)
        return ResumeSessionResponse(
            config_options=await self._config_options(session_id)
        )

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[Any] | None = None,
        additional_directories: list[str] | None = None,
        **_: Any,
    ) -> LoadSessionResponse:
        self._reject_additional_directories(additional_directories)
        await self._open_existing(session_id, cwd, mcp_servers)
        await self._replay_history(session_id)
        self._log.info("acp.session.loaded", session_id=session_id)
        return LoadSessionResponse(
            config_options=await self._config_options(session_id)
        )

    async def list_sessions(
        self,
        cwd: str | None = None,
        cursor: str | None = None,
        **_: Any,
    ) -> ListSessionsResponse:
        page = await self.sessions.list_sessions(
            cursor=cursor, workspace_root=str(Path(cwd).resolve()) if cwd else None
        )
        sessions: list[SessionInfo] = []
        for snapshot in page.items:
            workspace = snapshot.workspace_root
            if not workspace:
                continue
            sessions.append(
                SessionInfo(
                    session_id=snapshot.session_id,
                    cwd=workspace,
                    title=snapshot.title,
                    updated_at=snapshot.last_interaction_at,
                )
            )
        self._log.debug("acp.sessions.listed", sessions=len(sessions))
        return ListSessionsResponse(sessions=sessions, next_cursor=page.next_cursor)

    async def close_session(self, session_id: str, **_: Any) -> CloseSessionResponse:
        await self.sessions.close_session(session_id)
        task_entry = self._event_tasks.pop(session_id, None)
        if task_entry is not None:
            await asyncio.gather(task_entry, return_exceptions=True)
        self._commands_announced.discard(session_id)
        self._log.info("acp.session.closed", session_id=session_id)
        return CloseSessionResponse()

    async def fork_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **_: Any,
    ) -> ForkSessionResponse:
        self._reject_additional_directories(additional_directories)
        workspace = _workspace(cwd)
        snapshot = await self.sessions.session_summary(session_id)
        self._validate_workspace(session_id, cwd, workspace, snapshot.workspace_root)

        try:
            forked_id = await self.sessions.fork_session(session_id)
        except OperationError as exc:
            raise RequestError.invalid_params(
                {
                    "sessionId": session_id,
                    "reason": str(exc),
                }
            ) from exc

        await self._open_existing(forked_id, workspace, mcp_servers)
        self._log.info(
            "acp.session.forked",
            session_id=session_id,
            forked_session_id=forked_id,
        )
        return ForkSessionResponse(
            session_id=forked_id,
            config_options=await self._config_options(forked_id),
        )

    async def prompt(
        self,
        session_id: str,
        prompt: list[Any],
        **_: Any,
    ) -> PromptResponse:
        started = time.perf_counter()
        summary = await self._thread(session_id)
        content, media = _prompt_content(prompt)
        command = await self._slash_command(session_id, content)
        if command is not None:
            self._log.info(
                "acp.command.started",
                session_id=session_id,
                command=command[0],
                argument_chars=len(command[1]),
            )
            await self._run_command(session_id, *command)
            self._log.info(
                "acp.command.finished",
                session_id=session_id,
                command=command[0],
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
            )
            return PromptResponse(stop_reason="end_turn")

        if session_id not in self._commands_announced:
            await self._announce_commands(session_id)
            self._commands_announced.add(session_id)

        if session_id in self._active_prompts:
            raise RequestError.invalid_request(
                {
                    "sessionId": session_id,
                    "reason": "a prompt is already running",
                }
            )
        request_id = f"acp:{session_id}:{uuid4().hex}"
        prompt = ActivePrompt(
            ACPEventMapper(context_size=summary.context_window),
            asyncio.Event(),
        )
        self._active_prompts[session_id] = prompt
        try:
            scope = await self.sessions.locate(session_id, "main")
            event_task = self._event_tasks.get(session_id)
            if event_task is None or event_task.done():
                raise RequestError.internal_error(
                    {"sessionId": session_id, "reason": "ACP session event stream is unavailable"}
                )
            await scope.require(AGENT_LOOP).submit_message(
                SendMessage(
                    session_id=session_id,
                    thread_id="main",
                    content=content,
                    request_id=request_id,
                    media=tuple(media),
                )
            )
            await prompt.completed.wait()
        finally:
            self._active_prompts.pop(session_id, None)
        if prompt.failure is not None:
            raise prompt.failure
        if prompt.mapper.error is not None:
            self._log.error(
                "acp.prompt.failed",
                session_id=session_id,
                error_type="mapped_runtime_error",
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
            )
            raise RequestError.internal_error(
                prompt.mapper.error.model_dump(mode="json")
            )
        self._log.info(
            "acp.prompt.finished",
            session_id=session_id,
            content_chars=len(content),
            media=len(media),
            stop_reason=prompt.mapper.stop_reason,
            usage=prompt.mapper.usage,
            duration_ms=round((time.perf_counter() - started) * 1000, 3),
        )
        return PromptResponse(
            stop_reason=prompt.mapper.stop_reason,
            usage=_usage(prompt.mapper.usage),
        )

    async def cancel(self, session_id: str, **_: Any) -> None:
        scope = await self.sessions.locate(session_id, "main")
        cancelled = await scope.require(AGENT_LOOP).interrupt()
        self._log.info(
            "acp.session.cancelled",
            session_id=session_id,
            cancelled=cancelled,
        )

    async def set_session_mode(self, session_id: str, mode_id: str, **_: Any) -> None:
        del session_id, mode_id
        raise RequestError.method_not_found("session/set_mode")

    async def set_config_option(
        self,
        config_id: str,
        session_id: str,
        value: str | bool,
        **_: Any,
    ) -> SetSessionConfigOptionResponse:
        if not isinstance(value, str):
            raise RequestError.invalid_params(
                {
                    "configId": config_id,
                    "value": value,
                }
            )
        if config_id not in {"agent", "provider"}:
            raise RequestError.invalid_params({"configId": config_id})
        try:
            loop = (await self.sessions.locate(session_id, "main")).require(AGENT_LOOP)
            if config_id == "agent":
                await loop.invoke(SELECT_AGENT, SelectAgent(value))
            else:
                await loop.invoke(SELECT_PROVIDER, SelectProvider(value))
        except OperationError as exc:
            raise RequestError.invalid_params(
                {
                    "configId": config_id,
                    "value": value,
                    "reason": str(exc),
                }
            ) from exc
        options = await self._config_options(session_id)
        await self._update(
            session_id,
            ConfigOptionUpdate(
                session_update="config_option_update",
                config_options=options,
            ),
        )
        self._log.info(
            "acp.config.updated",
            session_id=session_id,
            config_id=config_id,
            value=value,
        )
        return SetSessionConfigOptionResponse(config_options=options)

    async def authenticate(self, method_id: str, **_: Any) -> None:
        raise RequestError.method_not_found(f"authenticate:{method_id}")

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        del method, params

    async def close(self) -> None:
        for prompt in self._active_prompts.values():
            prompt.failure = RuntimeError("ACP event delivery stopped")
            prompt.completed.set()
        for task in self._event_tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(
            *self._event_tasks.values(),
            return_exceptions=True,
        )
        self._event_tasks.clear()

    async def _open_existing(
        self,
        session_id: str,
        cwd: str,
        mcp_servers: list[Any] | None = None,
    ) -> None:
        try:
            snapshot = await self.sessions.session_summary(session_id)
            workspace = _workspace(cwd)
            self._validate_workspace(session_id, cwd, workspace, snapshot.workspace_root)
            scope = await self._open_session(session_id, workspace, mcp_servers)
        except SessionNotFound as exc:
            raise RequestError.resource_not_found(session_id) from exc
        await self._prepare_session(session_id, scope)

    async def _open_session(
        self, session_id: str | None, workspace: str, mcp_servers: list[Any] | None,
    ) -> Context:
        return await self.sessions.open(OpenSession(
            session_id=session_id,
            thread_id="main",
            provider_name=self.provider_name,
            workspace_root=workspace,
            selected_agent=self.selected_agent if session_id is None else None,
            mode="new" if session_id is None else "resume",
            no_plugins=self.no_plugins,
            plugin_configs=self._mcp_plugin_config(workspace, mcp_servers),
        ))

    @staticmethod
    def _validate_workspace(
        session_id: str, cwd: str, workspace: str, stored_workspace: str,
    ) -> None:
        if stored_workspace and Path(stored_workspace).resolve() != Path(workspace):
            raise RequestError.invalid_params({
                "sessionId": session_id, "cwd": cwd, "expectedCwd": stored_workspace,
            })

    async def _prepare_session(self, session_id: str, scope: Context) -> None:
        existing = self._event_tasks.get(session_id)
        if existing is not None:
            if not existing.done():
                existing.cancel()
            await asyncio.gather(existing, return_exceptions=True)
        events = scope.require(THREAD_EVENTS).subscribe()
        task = asyncio.create_task(
            self._forward_session_events(session_id, events),
            name=f"xbot-acp-events-{session_id}",
        )
        self._event_tasks[session_id] = task

    async def _thread(self, session_id: str) -> ThreadSummary:
        try:
            return await self.sessions.thread_summary(session_id, "main")
        except (SessionNotFound, ThreadNotActive) as exc:
            raise RequestError.resource_not_found(session_id) from exc

    async def _forward_session_events(
        self,
        session_id: str,
        events: SessionEventSubscription,
    ) -> None:
        try:
            summary = await self._thread(session_id)
            mapper = ACPEventMapper(context_size=summary.context_window)
            fallback_window = summary.context_window
            pending: dict[str, asyncio.Task[None]] = {}
            async with asyncio.TaskGroup() as interactions:
                try:
                    async for frame in events:
                        event = frame.event
                        if isinstance(event, (PermissionRequest, UserInputRequest)):
                            pending[event.interaction_id] = interactions.create_task(
                                self._resolve_interaction(session_id, event)
                            )
                        elif isinstance(event, (PermissionResponseRecorded, UserInputRecorded)):
                            if task := pending.pop(event.interaction_id, None):
                                task.cancel()
                        if isinstance(event, AgentConfiguredEvent):
                            fallback_window = event.runtime_selection.model.context_window
                        active = self._active_prompts.get(session_id) if isinstance(frame.scope, TurnScope) else None
                        for update in (active.mapper if active else mapper).updates(
                            event, fallback_context_size=fallback_window,
                        ):
                            await self._update(session_id, update)
                        if isinstance(event, (LoopTurnEnded, LoopError)):
                            for task in pending.values():
                                task.cancel()
                            pending.clear()
                            if active is not None:
                                active.completed.set()
                finally:
                    for task in pending.values():
                        task.cancel()
        except Exception as exc:
            active = self._active_prompts.get(session_id)
            if active is not None:
                active.failure = exc
                active.completed.set()
            self._log.error(
                "acp.events.failed",
                session_id=session_id,
                error_type=type(exc).__name__,
            )
            raise
        finally:
            await events.aclose()
            active = self._active_prompts.get(session_id)
            if active is not None and not active.completed.is_set():
                active.failure = RuntimeError("session event stream ended before the turn completed")
                active.completed.set()

    async def _update(self, session_id: str, update: Any) -> None:
        if self.connection is None:
            raise RequestError.internal_error({"reason": "ACP client disconnected"})
        await self.connection.session_update(session_id=session_id, update=update)

    async def _command_catalog(self, session_id: str) -> CommandCatalog:
        return (
            await (await self.sessions.locate(session_id, "main"))
            .require(AGENT_LOOP)
            .invoke(LIST_COMMANDS, EmptyRequest())
        )

    async def _slash_command(
        self,
        session_id: str,
        content: str,
    ) -> tuple[str, str] | None:
        if not content.startswith("/") or "\n" in content:
            return None
        raw = content[1:]
        name, _, args = raw.partition(" ")
        catalog = await self._command_catalog(session_id)
        command = next(
            (item for item in catalog.commands if item.name == name),
            None,
        )
        if command is None or command.kind != "server":
            return None
        return name, args

    async def _announce_commands(self, session_id: str) -> None:
        commands = (await self._command_catalog(session_id)).commands
        if not commands:
            return
        await self._update(
            session_id,
            AvailableCommandsUpdate(
                session_update="available_commands_update",
                available_commands=[
                    AvailableCommand(
                        name=item.name,
                        description=item.description,
                    )
                    for item in commands
                ],
            ),
        )

    async def _config_options(
        self,
        session_id: str,
    ) -> list[SessionConfigOptionSelect]:
        options: list[SessionConfigOptionSelect] = []
        scope = await self.sessions.locate(session_id, "main")
        loop = scope.require(AGENT_LOOP)
        catalog = await loop.invoke(LIST_AGENTS, EmptyRequest())
        agents = [
            definition for definition in catalog.agents if definition.mode != "subagent"
        ]
        if agents:
            options.append(
                SessionConfigOptionSelect(
                    id="agent",
                    name="Agent",
                    category="_agent",
                    type="select",
                    current_value=catalog.active or agents[0].name,
                    options=[
                        SessionConfigSelectOption(
                            value=definition.name,
                            name=definition.name,
                            description=definition.description or None,
                        )
                        for definition in agents
                    ],
                )
            )

        providers = await loop.invoke(LIST_PROVIDERS, EmptyRequest())
        if providers.providers:
            summary = await self._thread(session_id)
            options.append(
                SessionConfigOptionSelect(
                    id="provider",
                    name="Provider / model",
                    category="model",
                    type="select",
                    current_value=summary.provider,
                    options=[
                        SessionConfigSelectOption(value=item.name, name=item.name)
                        for item in providers.providers
                    ],
                )
            )
        return options

    async def _run_command(self, session_id: str, name: str, raw_args: str) -> None:
        result = (
            await (await self.sessions.locate(session_id, "main"))
            .require(AGENT_LOOP)
            .invoke(EXECUTE_COMMAND, ExecuteCommand(name, "server", raw_args))
        )
        await self._update(
            session_id,
            update_agent_message_text(result.message),
        )

    async def _replay_history(self, session_id: str) -> None:
        cursor = None
        while True:
            page = await self._archive.message_page(
                session_id,
                "main",
                cursor=cursor,
                limit=200,
                oldest=cursor is None,
            )
            for update in replay_history(conversation_replay(page.items)):
                await self._update(session_id, update)
            cursor = page.newer_cursor
            if cursor is None:
                return

    async def _request_interaction(
        self, session_id: str, event: InteractionRequest,
    ) -> InteractionResolution:
        if self.connection is None:
            if isinstance(event, PermissionRequest):
                return Denied(reason="ACP client disconnected")
            return InputCancelled(reason="ACP client disconnected")
        if isinstance(event, PermissionRequest):
            if isinstance(event.subject, ToolPermission):
                call = event.subject.tool_call
                call_id = str(call.id)
                call_name = call.name
                call_args = call.args
            elif isinstance(event.subject, NamedPermission):
                call_id = event.interaction_id
                call_name = event.subject.tool
                call_args = event.subject.params
            else:  # pragma: no cover - PermissionSubject is closed
                raise TypeError(f"Unsupported permission subject: {event.subject!r}")
            response: RequestPermissionResponse = (
                await self.connection.request_permission(
                    session_id=session_id,
                    tool_call=ToolCallProgress(
                        session_update="tool_call_update",
                        tool_call_id=call_id,
                        title=call_name,
                        raw_input=call_args,
                    ),
                    options=[
                        PermissionOption(
                            option_id="allow_once",
                            name="Allow once",
                            kind="allow_once",
                        ),
                        PermissionOption(
                            option_id="allow_session",
                            name=event.session_scope_label or "Allow for session",
                            kind="allow_always",
                        ),
                        PermissionOption(
                            option_id="deny",
                            name="Deny",
                            kind="reject_once",
                        ),
                    ],
                )
            )
            outcome = response.outcome
            if isinstance(outcome, AllowedOutcome):
                allowed = outcome.option_id in {
                    "allow_once",
                    "allow_session",
                }
                if allowed:
                    return Allowed(
                        scope=(
                            "session"
                            if outcome.option_id == "allow_session"
                            else "once"
                        )
                    )
                return Denied(reason="permission denied")
            return Denied(
                reason=(
                    "permission request cancelled"
                    if isinstance(outcome, DeniedOutcome)
                    else "permission denied"
                )
            )

        if not isinstance(event, UserInputRequest):
            raise TypeError(f"Unsupported interaction request: {event!r}")
        options = event.options
        elicitation = getattr(self.client_capabilities, "elicitation", None)
        if getattr(elicitation, "form", None) is None:
            return InputCancelled(reason="ACP client does not support form elicitation")
        labels = [option.label for option in options]
        mode = ElicitationFormSessionMode(
            session_id=session_id,
            tool_call_id=event.tool_call_id or None,
            requested_schema=ElicitationSchema(
                properties={
                    "answer": ElicitationStringPropertySchema(
                        type="string",
                        title="Answer",
                        enum=labels or None,
                    )
                },
                required=["answer"],
            ),
        )
        response = await self.connection.create_elicitation(
            message=event.question,
            mode=mode,
        )
        content = getattr(response, "content", None)
        if not isinstance(content, dict) or "answer" not in content:
            return InputCancelled(reason="user declined")
        return Answered(answer=content["answer"])

    async def _resolve_interaction(
        self,
        session_id: str,
        event: InteractionRequest,
    ) -> None:
        scope = await self.sessions.locate(session_id, "main")
        events = scope.require(CLIENT_EVENTS)
        result = await self._request_interaction(session_id, event)
        # The runtime may have expired or cancelled the request while the editor replied.
        with suppress(InteractionNotPending):
            if isinstance(result, (Denied, InputCancelled)):
                events.cancel(event.interaction_id, result.reason, expected_kind=event.kind)
            else:
                events.resolve(event.interaction_id, result)

    @staticmethod
    def _reject_additional_directories(
        additional_directories: list[str] | None,
    ) -> None:
        if additional_directories:
            raise RequestError.invalid_params(
                {"additionalDirectories": "not supported"}
            )

    def _mcp_plugin_config(
        self,
        workspace: str,
        mcp_servers: list[Any] | None,
    ) -> dict[str, dict[str, JsonValue]] | None:
        if not mcp_servers:
            return None
        if self.no_plugins:
            raise RequestError.invalid_params({"mcpServers": "plugins are disabled"})
        # Plugin enablement is decided by the plugin tree (xcore.yaml /
        # plugins.yaml); requested servers are injected directly.
        servers: dict[str, JsonValue] = {}
        for server in mcp_servers:
            name = str(getattr(server, "name", ""))
            if not _MCP_NAME.fullmatch(name):
                raise RequestError.invalid_params(
                    {"mcpServers": f"invalid server name: {name!r}"}
                )
            if isinstance(server, McpServerStdio):
                servers[name] = {
                    "type": "local",
                    "command": [server.command, *server.args],
                    "cwd": workspace,
                    "env": {item.name: item.value for item in server.env},
                    "required": True,
                }
            elif isinstance(server, HttpMcpServer):
                servers[name] = {
                    "type": "remote",
                    "url": server.url,
                    "headers": {item.name: item.value for item in server.headers},
                    "required": True,
                }
            elif isinstance(server, SseMcpServer):
                raise RequestError.invalid_params(
                    {"mcpServers": "SSE transport is not supported"}
                )
            else:
                raise RequestError.invalid_params(
                    {"mcpServers": f"unsupported server type: {type(server).__name__}"}
                )
        return {MCP_PLUGIN_ID: {"servers": servers}}


def _workspace(cwd: str) -> str:
    path = Path(cwd).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise RequestError.invalid_params({"cwd": cwd})
    return str(path.resolve())


def _prompt_content(blocks: list[Any]) -> tuple[str, list[MediaInput]]:
    parts: list[str] = []
    media: list[MediaInput] = []
    for block in blocks:
        block_type = getattr(block, "type", "")
        if block_type == "text":
            parts.append(str(block.text))
        elif block_type == "image":
            media.append(
                MediaInput(
                    data=str(block.data),
                    media_type=str(block.mime_type),
                )
            )
        elif block_type == "resource":
            resource = block.resource
            text = getattr(resource, "text", None)
            if text is None:
                raise RequestError.invalid_params(
                    {"prompt": "binary embedded resources are not supported"}
                )
            parts.append(
                f"<embedded_context uri={quoteattr(str(resource.uri))}>\n"
                f"{escape(str(text))}\n"
                "</embedded_context>"
            )
        elif block_type == "resource_link":
            parts.append(
                f"<resource_link uri={quoteattr(str(block.uri))} "
                f"name={quoteattr(str(block.name))} />"
            )
        else:
            raise RequestError.invalid_params(
                {"prompt": f"unsupported content type: {block_type}"}
            )
    content = "\n\n".join(parts).strip()
    if not content and not media:
        raise RequestError.invalid_params({"prompt": "prompt is empty"})
    return content, media


def _usage(data: TokenCounters | None) -> Usage | None:
    if data is None:
        return None
    return Usage(
        input_tokens=data.input,
        output_tokens=data.output,
        total_tokens=data.input + data.output,
        cached_read_tokens=data.cache_read,
        cached_write_tokens=(data.cache_create + data.prompt_cache_write),
    )


__all__ = ["XBotACPAgent"]
