"""Permissions component: the permission system as an XCore service.

Decides tool-call allow/ask/deny against runtime permission rules and, for a
child Agent, an optional parent session permission system (intersection).
The system registers itself as a monotonic execution guard on ``ctx.tools``
(see :meth:`ToolsService.guard`), so the tool pipeline gates calls through
it without importing or depending on this plugin.
"""

from __future__ import annotations
from XBotv2.session.api.contracts import SESSIONS
from XBotv2.agents.api.contracts import AGENT_CATALOG
from XBotv2.commands.api.contracts import COMMANDS
from XBotv2.config.api.contracts import SETTINGS, SettingsPort

from XBotv2.agentloop.api.contracts import TOOLS, ToolsPort
from collections.abc import Awaitable, Callable, Sequence
import asyncio
import re
from pydantic import JsonValue
from xcore.api.context import Context
from xcore.api.services import ServiceKey
from XBotv2.persistence.api.contracts import PERSISTENCE, ThreadScope
from XBotv2.persistence.api.orm import Models
from XBotv2.session.api.storage import COPY_SESSION, SESSION_LEASE, THREAD_REPOSITORY
from XBotv2.agents.api.events import AGENT_CONFIGURED, COLLECT_AGENT_PLUGIN_SETTINGS, AgentConfigured
from XBotv2.agents.api.contracts import AgentCatalogPort, AgentDefinition
from XBotv2.agentloop.api.events import RUNTIME_EVENT, THREAD_INITIALIZED, RuntimeEvent, ThreadInitialized
from XBotv2.config.api.events import PLUGIN_CONFIG_CHANGED, PluginConfigChanged
from XBotv2.core.api.domain import merge_json_objects
from XBotv2.core.api.tools import GuardDecision, ToolCall
from XBotv2.core.api.variables import RuntimeVariables
from XBotv2.coretools.api.execution import (
    SELECT_FILESYSTEM_EXECUTOR, SELECT_SHELL_EXECUTOR, SelectFilesystemExecutor, SelectShellExecutor,
)
from XBotv2.coretools.api.filesystem import resolve_operation
from XBotv2.interactions.api.contracts import (
    CLIENT_EVENTS,
    INTERACTIONS,
    InteractionReceipt,
    InteractionRegistration,
)
from XBotv2.permissions.api.models import (
    AgentPermissionConfig,
    PermissionDecision,
    PermissionConfig,
    PermissionPolicy,
    PermissionRule,
    PermissionsPort,
    PermissionRequest,
    ToolPermission,
)
from XBotv2.permissions.api.models import (
    Allowed,
    Approval,
    Denied,
)
from XBotv2.permissions.api.events import PERMISSION_DECIDED, PermissionDecisionRecorded
from XBotv2.permissions.api.models import APPROVAL, PERMISSIONS
from XBotv2.permissions.api.paths import PATH_PERMISSIONS
from XBotv2.permissions.impl.paths import FilesystemPermissions
from XBotv2.permissions.impl.tools import RequestAccessTool, build_apply_path_access
from XBotv2.permissions.impl.guard import PermissionGuard
from XBotv2.permissions.impl.commands import build_permissions_commands
from XBotv2.permissions.impl.rules import permission_rule_for_tool_call
from XBotv2.permissions.impl.system import PermissionSystem
from XBotv2.permissions.impl.storage import OWNER, GrantRecord, PermissionGrants
from XBotv2.permissions.impl.approval import ApprovalService
from XBotv2.permissions.impl.review import PermissionReviewer
from XBotv2.permissions.api.protocol import PermissionResponseRecorded
from XBotv2.permissions.impl.http import build_router
from XBotv2.server.api.contracts import contribute_router
from XBotv2.agentloop.api.events import Events
from XBotv2.loader.api.facets import facet


_GRANTS_DATA = ServiceKey[Models]("permissions.grants")
_REVIEWER = ServiceKey[PermissionReviewer]("permissions.reviewer")


def _permission_response_recorded(
    receipt: InteractionReceipt,
) -> PermissionResponseRecorded:
    approval = receipt.resolution
    if not isinstance(approval, (Allowed, Denied)):
        raise TypeError(f"Invalid permission resolution: {type(approval).__name__}")
    return PermissionResponseRecorded(
        interaction_id=receipt.interaction_id,
        approval=approval,
        pending_ids=receipt.pending_ids,
    )


class PermissionsService(PermissionsPort):
    """Stable plugin capability whose concrete policy remains plugin-owned."""

    def __init__(
        self,
        policies: Sequence[PermissionPolicy],
        variables: RuntimeVariables,
        store: PermissionGrants,
        parent: PermissionsPort | None = None,
        tools: ToolsPort | None = None,
    ) -> None:
        self._base_policies = tuple(policies)
        self._agent_policy: PermissionPolicy | None = None
        self._grants: list[PermissionRule] = []
        self._store = store
        self._lock = asyncio.Lock()
        self._tools = tools
        self._system = PermissionSystem(variables=variables, parent=parent)
        self._rebuild()

    def _rebuild(self) -> None:
        policies = list(self._base_policies)
        if self._agent_policy is not None:
            policies.append(self._agent_policy)
        self._system.replace_policies(policies)
        self._system.replace_session_grants(self._grants)

    def configure_agent(
        self,
        policy: PermissionPolicy,
    ) -> None:
        self._agent_policy = policy
        self._rebuild()

    def replace_policies(self, policies: Sequence[PermissionPolicy]) -> None:
        self._base_policies = tuple(policies)
        self._rebuild()

    def check(
        self,
        tool_name: str,
        args: dict[str, JsonValue] | None = None,
        *,
        inherited: bool = False,
    ) -> PermissionDecision:
        return self._system.check(tool_name, args, inherited=inherited)

    def explicit_allow(
        self,
        tool_name: str,
        args: dict[str, JsonValue] | None = None,
        *,
        constrain_param: str | None = None,
        inherited: bool = False,
    ) -> bool:
        return self._system.explicit_allow(
            tool_name,
            args,
            constrain_param=constrain_param,
            inherited=inherited,
        )

    def grant_once(
        self, tool_name: str, param_patterns: dict[str, str],
    ) -> None:
        self._system.grant_once(tool_name, param_patterns)

    def consume_once(self, tool_name: str, args: dict[str, JsonValue]) -> None:
        self._system.consume_once(tool_name, args)

    def rule_for_call(
        self,
        call: ToolCall,
        *,
        decision: PermissionDecision,
    ) -> PermissionRule:
        return permission_rule_for_tool_call(
            call,
            workspace=self._system.variables.get("workspace"),
            # The tool owner declares which arguments define the grant scope;
            # permissions never keeps its own copy of that vocabulary.
            selectors=self._grant_selectors(call.name),
            decision=decision,
        )

    def _grant_selectors(self, tool_name: str) -> tuple[str, ...] | None:
        if self._tools is None or not tool_name:
            return None
        tool = self._tools.resolve(tool_name)
        if tool is None:
            return None
        return tuple(tool.grant_selectors) or None

    def _replace_grants(self, rules: list[PermissionRule]) -> None:
        self._grants = rules
        self._rebuild()

    def session_grants(self) -> tuple[PermissionRule, ...]:
        return tuple(self._grants)

    async def restore(self) -> None:
        self._replace_grants(await self._store.read())

    async def grant_session(
        self,
        rule: PermissionRule,
    ) -> None:
        if rule.decision != "allow":
            raise ValueError("A session grant must be an allow rule")
        async with self._lock:
            if rule in self._grants:
                return
            updated = [*self._grants, rule]
            await self._store.replace(updated)
            self._replace_grants(updated)

    async def revoke_session(self, index: int) -> None:
        async with self._lock:
            if index < 1 or index > len(self._grants):
                raise ValueError(f"Grant index must be between 1 and {len(self._grants)}")
            updated = [*self._grants]
            updated.pop(index - 1)
            await self._store.replace(updated)
            self._replace_grants(updated)

    async def clear_session_grants(self) -> int:
        async with self._lock:
            count = len(self._grants)
            if count:
                await self._store.replace([])
                self._replace_grants([])
            return count


@facet(
    inject=(
        THREAD_REPOSITORY,
        'thread_info',
        'thread_paths',
        'data_root',
        'interactive',
        SESSIONS,
        TOOLS,
        'variables',
        SETTINGS,
        _GRANTS_DATA,
        SESSION_LEASE,
        'artifacts',
        AGENT_CATALOG,
    ),
    optional=(CLIENT_EVENTS, INTERACTIONS, COMMANDS),
    provide=(APPROVAL, PERMISSIONS, PATH_PERMISSIONS, _REVIEWER),
    config=PermissionConfig,
    supports_subagents=True,
    required_in_subagents=True,
)
async def mount_thread(ctx: Context, config: PermissionConfig) -> None:
    info = ctx.thread_info
    parent = parent_paths = None
    if info.parent_thread_id:
        parent_scope = await ctx.require(SESSIONS).locate(
            info.session_id, info.parent_thread_id
        )
        parent = parent_scope.require(PERMISSIONS)
        parent_paths = parent_scope.require(PATH_PERMISSIONS)
        reviewer = parent_scope.require(_REVIEWER)
    else:
        reviewer = PermissionReviewer(ctx, config.review)
        ctx.on(Events.MODEL_REQUEST_READY, reviewer.observe_request)
    ctx.set(_REVIEWER, reviewer)
    client = ctx.get(CLIENT_EVENTS, strict=False)
    interactions = ctx.get(INTERACTIONS, strict=False)
    approval = ApprovalService(
        client if interactions is not None else None, reviewer=reviewer, origin=ctx,
    )
    ctx.set(APPROVAL, approval)
    if client is not None and interactions is not None:
        waiter = interactions.create_waiter(
            timed_out=lambda reason: Denied(reason=reason),
            cancelled=lambda reason: Denied(reason=reason),
        )
        ctx.dispose(client.register_interaction(
            InteractionRegistration(
                kind="permission_request",
                request_type=PermissionRequest,
                resolution_types=(Allowed, Denied),
                waiter=waiter,
                timeout_seconds=lambda _request: None,
                recorded_event=_permission_response_recorded,
            )
        ))
        ctx.on(Events.SESSION_CLOSE, lambda _event: waiter.cancel_all("session_closed"))

        async def announce_handoff(event: RuntimeEvent) -> None:
            request = event.event
            if isinstance(request, PermissionRequest) and request.review_reason:
                await reviewer.publish(ctx, request, "needs_human", request.review_reason)

        ctx.on(RUNTIME_EVENT, announce_handoff)
    settings = ctx.require(SETTINGS)
    grants = PermissionGrants(
        ctx.require(_GRANTS_DATA).at(
            ThreadScope(info.session_id, info.thread_id), ctx.require(SESSION_LEASE)
        ),
        ctx.require(THREAD_REPOSITORY),
    )
    permissions = PermissionsService(
        (config,),
        ctx.variables,
        grants,
        parent=parent,
        tools=ctx.require(TOOLS),
    )
    ctx.set(PERMISSIONS, permissions)
    paths = FilesystemPermissions(
        config.paths,
        data_root=ctx.data_root,
        workspace_root=info.workspace_root,
        session_root=ctx.thread_paths.root,
        artifacts_root=ctx.thread_paths.artifacts_dir,
        artifacts=ctx.artifacts,
        parent=parent_paths,
        store=grants,
    )
    ctx.set(PATH_PERMISSIONS, paths)
    ctx.on(SELECT_FILESYSTEM_EXECUTOR, lambda _event: paths)
    tools = ctx.require(TOOLS)
    request_available = ctx.interactive and client is not None and interactions is not None
    if request_available:
        tool = RequestAccessTool(
            approval,
            policy=paths,
            apply_decision=build_apply_path_access(paths),
            session_scope_label="Allow for this thread" if info.is_subagent else "",
        )
        tools.register(tool.as_tool())

    async def check_paths(call: ToolCall, _entry) -> GuardDecision | None:
        operation = resolve_operation(call.name, call.args)
        if operation is not None:
            executor = await ctx.serial(SELECT_FILESYSTEM_EXECUTOR, SelectFilesystemExecutor())
            if issues := executor.check_filesystem_access(operation, call.args):
                return GuardDecision(
                    "deny", paths.denial_message(issues, request_available=request_available), source="permissions",
                )
        return None

    tools.guard(check_paths)
    if ctx.has(COMMANDS):
        commands = ctx.require(COMMANDS)
        for command in build_permissions_commands(settings, permissions, paths):
            commands.register(command)
    handlers = PermissionHandlers(
        permissions, paths, ctx.emit, ctx.require(AGENT_CATALOG), settings, config,
        reviewer=reviewer if not info.is_subagent else None,
    )

    async def sandbox_enabled() -> bool:
        executor = await ctx.serial(SELECT_SHELL_EXECUTOR, SelectShellExecutor())
        return executor is not None and executor.enabled

    guard = PermissionGuard(
        permissions,
        approval,
        ctx.emit,
        handlers.apply_decision,
        workspace=info.workspace_root,
        artifacts=ctx.artifacts,
        sandbox_enabled=sandbox_enabled,
    )
    tools.guard(guard.check, approval=True)
    ctx.on(THREAD_INITIALIZED, handlers.configure_initial, prepend=True)
    ctx.on(COLLECT_AGENT_PLUGIN_SETTINGS,
           lambda support: support.validators.update(permissions=AgentPermissionConfig.model_validate))
    ctx.on(AGENT_CONFIGURED, handlers.configure_agent, prepend=True)
    ctx.on(PLUGIN_CONFIG_CHANGED, handlers.update_policy)

class PermissionHandlers:
    def __init__(
        self,
        permissions: PermissionsService,
        paths: FilesystemPermissions,
        emit: Callable[[str, object], Awaitable[object]],
        agents: AgentCatalogPort,
        settings: SettingsPort,
        config: PermissionConfig,
        *,
        reviewer: PermissionReviewer | None = None,
    ) -> None:
        self._permissions = permissions
        self._paths = paths
        self._emit = emit
        self._agents = agents
        self._settings = settings
        self._config = config
        self._reviewer = reviewer
        self._agent_name = ""

    async def apply_decision(
        self,
        event: PermissionRequest,
        decision: Approval,
    ) -> Approval:
        if not isinstance(event.subject, ToolPermission):
            raise TypeError("The tool permission handler requires a tool call.")
        call = event.subject.tool_call
        if isinstance(decision, Allowed) and self._permissions.check(call.name, call.args) == "deny":
            decision = Denied(reason="A deny rule overrides the approval")
        rule_decision: PermissionDecision = "allow" if isinstance(decision, Allowed) else "deny"
        rule = self._permissions.rule_for_call(call, decision=rule_decision)
        if isinstance(decision, Allowed) and decision.scope == "session":
            if event.approval_kind == "sandbox_escape":
                action = event.review_action
                cwd = action.details.get("cwd") if action is not None else None
                if not isinstance(cwd, str) or rule.param_patterns.get("cwd") != re.escape(cwd):
                    return Denied(reason="The command's working directory changed during approval.")
                rule = rule.model_copy(update={"approval_kind": "sandbox_escape"})
            await self._permissions.grant_session(rule)
        await self._emit(
            PERMISSION_DECIDED,
            PermissionDecisionRecorded(
                request=event,
                approval=decision,
                rule=rule,
            ),
        )
        return decision

    async def configure_initial(self, event: ThreadInitialized) -> None:
        await self._permissions.restore()
        await self._paths.restore()
        self._configure_agent(self._agents.get(event.metadata.runtime_selection.agent_name))

    async def configure_agent(self, event: AgentConfigured) -> None:
        self._configure_agent(self._agents.get(event.runtime_selection.agent_name))

    def _configure_agent(self, agent: AgentDefinition | None) -> None:
        self._agent_name = agent.name if agent is not None else ""
        policy = self._config.agent_policies.get(
            self._agent_name, AgentPermissionConfig(default_decision="allow")
        )
        configured = agent.plugin_config.get("permissions") if agent is not None else None
        if configured is not None:
            policy = AgentPermissionConfig.model_validate(merge_json_objects(
                policy.model_dump(mode="json", exclude_unset=True), configured,
            ))
        self._permissions.configure_agent(policy)
        if policy.paths is None:
            self._paths.config = self._config.paths
        else:
            patch = policy.paths.model_dump(exclude_unset=True)
            patch["resources"] = (*policy.paths.resources, *self._config.paths.resources)
            self._paths.config = self._config.paths.model_copy(update=patch)

    async def update_policy(self, event: PluginConfigChanged) -> None:
        if event.plugin_id == "permissions":
            effective = self._settings.plugin_config("permissions").effective
            self._config = PermissionConfig.model_validate(effective)
            if self._reviewer is not None:
                self._reviewer.configure(self._config.review)
            self._permissions.replace_policies((self._config,))
            self._configure_agent(self._agents.get(self._agent_name))


@facet(inject=(PERSISTENCE,), provide=(_GRANTS_DATA,))
def mount_process(ctx, config):
    ctx.provide(_GRANTS_DATA, ctx.require(PERSISTENCE).bind(OWNER, GrantRecord))
    # Approved scoped grants stay with the thread the user approved.
    ctx.on(COPY_SESSION, lambda event: event.completed.add(OWNER))
    ctx.inject(["server", SESSIONS], mount_http)


async def mount_http(ctx: Context) -> None:
    await contribute_router(
        ctx, owner="xbot.permissions.http", router=build_router(sessions=ctx.require(SESSIONS))
    )
