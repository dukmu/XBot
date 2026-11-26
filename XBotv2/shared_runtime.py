"""Attach the native conversation lifecycle to a leased shared journal."""

import asyncio
import json
from pathlib import Path

from xcore.api.context import Context

from XBotv2.agentloop.api.contracts import (
    Claimed,
    Discarded,
    Edited,
    HumanInput,
    Inserted,
    Removed,
    Retargeted,
)
from XBotv2.agentloop.api.events import Events, InputAccepted, ObserveInbox
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.api.protocol import (
    RECOVERY_DRAFTS,
    ReadRecoveryDraft,
    RecoveryDraft,
    RecoveryDraftList,
    RecoveryDraftSource,
    RecoveryDraftSummary,
)
from XBotv2.agentloop.api.storage import (
    FILE_CHANGE_SCOPE,
    SHARED_INPUT_RECEIPTS,
    TOOL_DISPATCH_JOURNAL,
    TOOL_RECOVERY,
    ArchivedWorkset,
    ConversationArchive,
    ExecutionRecord,
    ToolOutcomeRecorder,
    ToolRecoveryReply,
    ToolRecoverySource,
)
from XBotv2.commands.api.contracts import (
    COMMANDS,
    Command,
    CommandResult,
    command_error,
    command_usage,
)
from XBotv2.core.api.artifacts import ArtifactKind, ArtifactRef, ArtifactStorePort
from pydantic import TypeAdapter
from XBotv2.core.api.domain import HistoryRevision
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.goal_checkpoint import GoalCheckpoint
from XBotv2.core.api.metadata import THREAD_METADATA_CHANGED, ThreadMetadata, ThreadMetadataChanged
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.timing import SessionStats, message_stats
from XBotv2.core.api.tools import (
    FileChangeOutput,
    ShellExitOutput,
    ToolFailed,
    ToolOutcome,
    ToolSucceeded,
)
from XBotv2.goal.api.models import GoalState, NoGoal, SHARED_GOAL_STATE, SharedGoalState
from XBotv2.interactions.api.contracts import (
    INTERACTION_JOURNAL,
    InteractionJournal,
    InteractionRequest,
    InteractionResolution,
)
from XBotv2.jobs.api.contracts import JOB_HISTORY, Job, JobHistoryJournal, JobHistoryReply
from XBotv2.permissions.api.models import Allowed, Denied, NamedPermission, PermissionRequest
from XBotv2.persistence.api.files import run_file_io
from XBotv2.persistence.api.shared_task_board import SHARED_TASK_BOARD, TaskBoardJournal
from XBotv2.persistence.api.shared_workset import decode_workset_message
from XBotv2.team.api.journal import SHARED_TEAMS
from XBotv2.persistence.api.shared_store import (
    SharedFileChange,
    SharedInputReceipt,
    SharedJob,
    SharedModelSelection,
    SharedOutput,
    SharedSession,
    ToolCheckpoint,
    publish_artifact,
    publish_tool_text,
    read_tool_output,
)
from XBotv2.protocol.api.models import OperationThreadScope
from XBotv2.session.api.contracts import HISTORY_CHANGED, THREAD_INFO, THREAD_OPENED, HistoryChanged
from XBotv2.session.api.storage import THREAD_REPOSITORY

_TOOL_RECOVERY_USAGE = "/recover-tools [execution-id [offset]]"
_TOOL_HISTORY_USAGE = "/tool-history [execution-id [offset]]"
_CHANGES_USAGE = "/changes [execution-id [offset]]"
_INTERACTION_HISTORY_COMMAND = "recover-interactions"
_GOAL_STATE = TypeAdapter(GoalState)
_GOAL_PHASE_TIMES = {"paused": "paused_at", "blocked": "blocked_at", "complete": "finished_at"}

_INTERACTION_LABELS = {
    "pending": "awaiting response",
    "allowed_once": "approved once",
    "allowed_session": "session approval recorded",
    "denied": "denied",
    "answered": "answered",
    "cancelled": "cancelled",
    "timeout": "timed out",
    "unavailable": "response unavailable",
    "interrupted": "interrupted before a response was recorded",
}


def shared_open_selection(session: SharedSession, provider: str | None, agent: str | None):
    """Return the native projection inputs for the current shared choices."""
    selected = session.selection
    workset = session.workset
    old_provider = selected.model.provider if selected.model else (workset or {}).get("provider")
    rebuild = session.selection_enabled and (
        (provider is not None and provider != old_provider)
        or (agent is not None and agent != selected.agent)
    )
    effort = None
    if selected.model and (provider is None or provider == selected.model.provider):
        if workset is None:
            workset = {
                "format": "xbot.session-workset",
                "version": 1,
                "source_session": session.identity,
                "source_thread": "main",
                "title": "",
                "messages": [],
            }
        workset = {**workset, "provider": selected.model.provider, "model": selected.model.model}
        effort = selected.model.effort
    return workset, agent or selected.agent, effort, rebuild


def bind_thread_selection(thread: Context, session: SharedSession, *, seed: bool = False) -> None:
    if not session.selection_enabled:
        return

    def selection(metadata: ThreadMetadata) -> tuple[str, SharedModelSelection]:
        active = metadata.runtime_selection
        route = active.model.route
        return active.agent_name, SharedModelSelection(
            provider=route.provider,
            model=route.model,
            effort=metadata.effort_override,
        )

    def changed(change: ThreadMetadataChanged) -> None:
        previous, current = selection(change.previous), selection(change.current)
        if previous != current:
            agent, model = current
            session.save_selection(
                model=model, agent=agent or None, workspace=change.current.workspace_root
            )

    if seed:
        metadata = thread.require(LOOP_STATE).metadata.value
        agent, model = selection(metadata)
        session.save_selection(model=model, agent=agent or None, workspace=metadata.workspace_root)
    thread.on(THREAD_METADATA_CHANGED, changed)


def _review_selection(args: str | tuple[str, ...]) -> tuple[str, int]:
    parts = args.split() if isinstance(args, str) else args
    if len(parts) > 2:
        raise ValueError
    if len(parts) == 2:
        value = parts[1]
        if not value.isascii() or not value.isdigit() or len(value) > 19 or int(value) >= 2**63:
            raise ValueError
        return parts[0], int(value)
    return (parts[0] if parts else ""), 0


async def _review_page(
    session: SharedSession,
    output: SharedOutput,
    offset: int,
    title: str,
    command: str,
    header: tuple[str, ...] = (),
) -> CommandResult:
    objects = session.objects
    if objects is None:
        return command_error("This session has no available content objects.")
    try:
        page, end = await run_file_io(read_tool_output, objects, output, offset)
    except (OSError, ValueError) as exc:
        return command_error(
            f"Could not read {title.lower()}: {exc.strerror if isinstance(exc, OSError) else exc}"
        )
    lines = [f"{title} · bytes {offset}–{end} of {output.size}", *header]
    if end < output.size:
        lines.append(f"Next: {command} {end}" if command else f"Next byte offset: {end}")
    lines.extend(("", page or "(no output)"))
    return CommandResult("\n".join(lines))


def _tool_summary(tool: ToolCheckpoint) -> str:
    name = "".join(char for char in tool.name if char.isprintable())
    outcome = tool.outcome or "outcome unavailable; check effects before retrying"
    exit_code = f" (exit {tool.exit_code})" if tool.exit_code is not None else ""
    scope = f" · thread {tool.thread_id}" if tool.thread_id != "main" else ""
    return f"{name} · {outcome}{exit_code}{scope}"


async def _review_stopped_tools(
    session: SharedSession,
    execution_id: str,
    offset: int,
    *,
    command: str = "",
    thread_id: str | None = None,
) -> ToolRecoveryReply:
    checkpoints = session.tool_recovery(thread_id)
    if execution_id:
        tool = next((item for item in checkpoints if item.execution_id == execution_id), None)
        if tool is None:
            return ToolRecoveryReply("Unknown tool execution in this recovery list.", False)
        summary = _tool_summary(tool)
        if tool.output is None:
            if offset:
                return ToolRecoveryReply("This execution has no available output.", False)
            return ToolRecoveryReply(f"{summary}\nNo saved text output for this execution.")
        page = await _review_page(
            session,
            tool.output,
            offset,
            "Tool output",
            f"{command} {execution_id}" if command else "",
            (summary,),
        )
        return ToolRecoveryReply(page.message, page.status == "ok")
    if not checkpoints:
        return ToolRecoveryReply("No tool checkpoints from stopped turns in this thread.")
    lines = ["Recent tool checkpoints from stopped turns"]
    last_input = None
    for tool in checkpoints:
        key = tool.thread_id, tool.input_id
        if key != last_input:
            identity = "".join(char for char in tool.input_id if char.isprintable())
            lines.append(f"Input {identity}")
            last_input = key
        lines.append(f"  {_tool_summary(tool)} · ID {tool.execution_id}")
        if tool.output is not None:
            output = f"    Output ({tool.output.size} bytes)"
            lines.append(f"{output}: {command} {tool.execution_id}" if command else output)
    return ToolRecoveryReply("\n".join(lines))


def bind_tool_recovery(host: Context, session: SharedSession) -> None:
    if not session.tool_checkpoints:
        return

    async def review(thread_id: str, execution_id: str, offset: int) -> ToolRecoveryReply:
        return await _review_stopped_tools(
            session, execution_id, offset, thread_id=None if thread_id == "main" else thread_id
        )

    host.provide(
        TOOL_RECOVERY,
        ToolRecoverySource(
            lambda session_id, thread_id: (
                session_id == session.identity
                and (thread_id == "main" or session.child_tool_enabled)
            ),
            review,
        ),
    )


def bind_goal_state(host: Context, session: SharedSession) -> None:
    if not session.goal_checkpoint_enabled:
        return

    def read() -> GoalState | None:
        goal = session.goal_checkpoint
        if goal is None:
            return NoGoal() if session.has_goal_checkpoint else None
        data = goal.model_dump(exclude={"phase", "phase_at"}, exclude_none=True)
        if phase_time := _GOAL_PHASE_TIMES.get(goal.phase):
            data[phase_time] = goal.phase_at
        return _GOAL_STATE.validate_python({"kind": goal.phase, **data})

    def write(state: GoalState) -> None:
        if isinstance(state, NoGoal):
            session.save_goal_checkpoint(None)
            return
        phase_time = _GOAL_PHASE_TIMES.get(state.kind, "")
        data = state.model_dump(
            exclude={
                "kind",
                phase_time,
                "pending_input_id",
                "dispatched_revision",
                "seed_pending",
            }
        )
        goal = GoalCheckpoint.model_validate(
            {
                "phase": state.kind,
                "phase_at": getattr(state, phase_time, None),
                **data,
            }
        )
        session.save_goal_checkpoint(goal)

    host.provide(SHARED_GOAL_STATE, SharedGoalState((session.identity, "main"), read, write))


def bind_task_board(host: Context, session: SharedSession) -> None:
    if session.task_board is not None:
        host.provide(
            SHARED_TASK_BOARD,
            TaskBoardJournal(
                (session.identity, "main"), session.task_board, session.record_task_change
            ),
        )


def bind_teams(host: Context, session: SharedSession) -> None:
    if session.teams is not None:
        host.provide(SHARED_TEAMS, session.teams)


def bind_interaction_history(host: Context, session: SharedSession) -> None:
    if not session.interaction_history_enabled:
        return

    def start(request: InteractionRequest) -> None:
        if isinstance(request, PermissionRequest):
            subject = request.subject
            tool = subject.tool if isinstance(subject, NamedPermission) else subject.tool_call.name
            session.start_interaction(request.interaction_id, "permission", tool)
        elif request.kind == "user_input_required":
            session.start_interaction(request.interaction_id, "question", "ask_user")

    def finish(identity: str, resolution: InteractionResolution | None, fallback: str) -> None:
        state = fallback if resolution is None else resolution.kind
        if isinstance(resolution, Allowed):
            state = f"allowed_{resolution.scope}"
        elif isinstance(resolution, Denied):
            if resolution.reason in {"cancelled", "session_closed"}:
                state = "cancelled"
            elif resolution.reason in {"unavailable", "notification failed"}:
                state = "unavailable"
        session.finish_interaction(identity, state)

    host.provide(INTERACTION_JOURNAL, InteractionJournal((session.identity, "main"), start, finish))


def bind_job_history(host: Context, session: SharedSession) -> None:
    if not session.job_history_enabled:
        return

    async def record(job: Job, artifacts: ArtifactStorePort) -> None:
        output, exit_code = None, None
        if job.kind == "shell" and job.result is not None:
            result = job.result
            code = getattr(result, "exit_code", None)
            if type(code) is int and -(2**31) <= code < 2**31:
                exit_code = code
            ref = getattr(result, "output_ref", None)
            if isinstance(ref, ArtifactRef) and session.objects is not None:
                try:
                    output = await publish_artifact(session.objects, ref, artifacts)
                except (OSError, OperationError, ValueError) as exc:
                    host.runtime_log.warning(
                        "job.history.output_unavailable",
                        job_id=job.id,
                        error_type=type(exc).__name__,
                    )
        session.record_job(SharedJob(job.id, job.kind, job.status, exit_code, output))

    def summary(job: SharedJob) -> str:
        kind = "".join(char for char in job.kind if char.isprintable())
        status = job.state
        if status == "interrupted_queued":
            status = "interrupted while queued"
        elif status == "interrupted_running":
            status = "interrupted while running · outcome unavailable"
        exit_code = f" (exit {job.exit_code})" if job.exit_code is not None else ""
        return f"{kind} {job.id} · {status}{exit_code}"

    async def review(identity: str, offset: int) -> JobHistoryReply:
        jobs = session.job_history()
        if not identity:
            if not jobs:
                return JobHistoryReply("No saved background jobs in this thread.")
            lines = ["Saved background jobs"]
            for job in jobs:
                lines.append(f"  {summary(job)} · /jobs history {job.id}")
            return JobHistoryReply("\n".join(lines))
        job = next((item for item in jobs if item.id == identity), None)
        if job is None:
            return JobHistoryReply("Unknown job in this thread's history.", False)
        if job.output is None:
            advice = (
                " Check the workspace before retrying."
                if job.state == "interrupted_running"
                else ""
            )
            return JobHistoryReply(summary(job) + "\nNo saved output." + advice)
        page = await _review_page(
            session, job.output, offset, "Job output", f"/jobs history {job.id}", (summary(job),)
        )
        return JobHistoryReply(page.message, page.status == "ok")

    host.provide(JOB_HISTORY, JobHistoryJournal((session.identity, "main"), record, review))


def bind_tool_checkpoints(host: Context, session: SharedSession) -> None:
    if not session.tool_checkpoints:
        return

    def accepts(session_id: str, thread_id: str) -> bool:
        return session_id == session.identity and (
            thread_id == "main" or session.child_tool_enabled
        )

    def begin(
        session_id: str, thread_id: str, artifacts: ArtifactStorePort, name: str, call_id: str
    ) -> ToolOutcomeRecorder | None:
        if not accepts(session_id, thread_id):
            return None
        ticket = session.begin_tool(name, call_id, thread_id=thread_id)
        if ticket is None:
            return None

        async def finish(outcome: ToolOutcome) -> None:
            exit_code = None
            if isinstance(outcome, ToolFailed):
                exit_code = outcome.error.details.get("exit_code")
            elif isinstance(outcome, ToolSucceeded) and isinstance(
                outcome.output.structured, ShellExitOutput
            ):
                exit_code = outcome.output.structured.exit_code
            if type(exit_code) is not int or not -(2**31) <= exit_code < 2**31:
                exit_code = None
            output = None
            if (
                session.tool_output_references
                and session.objects is not None
                and isinstance(outcome, (ToolSucceeded, ToolFailed))
            ):
                result = outcome.output
                try:
                    if len(result.artifacts) == 1 and (
                        (ref := result.artifacts[0]).kind is ArtifactKind.TOOL_RESULT
                        and ref.media_type.startswith("text/")
                    ):
                        output = await publish_artifact(session.objects, ref, artifacts)
                    elif text := "\n".join(
                        part.text for part in result.parts if isinstance(part, TextPart)
                    ):
                        output = await run_file_io(publish_tool_text, session.objects, text)
                except (OSError, OperationError, ValueError) as exc:
                    host.runtime_log.warning(
                        "tool.recovery.output_unavailable",
                        tool=name,
                        session_id=session_id,
                        error_type=type(exc).__name__,
                    )
            change = None
            if (
                session.file_change_references
                and session.objects is not None
                and isinstance(outcome, ToolSucceeded)
                and isinstance(evidence := outcome.output.structured, FileChangeOutput)
            ):
                try:
                    diff = await run_file_io(publish_tool_text, session.objects, evidence.diff)
                    change = SharedFileChange(
                        evidence.path, evidence.before_sha256, evidence.after_sha256, diff
                    )
                except (OSError, ValueError) as exc:
                    host.runtime_log.warning(
                        "tool.file_change.output_unavailable",
                        tool=name,
                        session_id=session_id,
                        error_type=type(exc).__name__,
                    )
            session.finish_tool(ticket, outcome.kind, exit_code, output, change)

        return finish

    host.provide(TOOL_DISPATCH_JOURNAL, begin)
    if session.file_change_references:
        host.provide(FILE_CHANGE_SCOPE, accepts)


class SharedChildren:
    def __init__(self, session: SharedSession, archive: ConversationArchive, workspace: Path):
        self.session = session
        self.archive = archive
        self.workspace = workspace
        self.valid_projection = True
        self.pending_inputs: set[tuple[str, str]] = set()
        self._deferred: set[str] = set()
        self._failed: set[str] = set()
        self._restore_lock = asyncio.Lock()
        self._projection: Path | None = None
        self._revision = session.child_sequence
        self._summaries: dict[str, tuple[int, SessionStats]] = {}

    def bind(self, host: Context) -> None:
        if self.session.child_threads_enabled:
            host.on(THREAD_OPENED, self._opened, descendants=True)

    async def restore(self, main: Context, *, current: bool) -> None:
        if not self.session.children:
            return
        paths = main.runtime_paths
        self._projection = paths.data_dir
        if not current:
            await main.require(THREAD_REPOSITORY).ensure()
            await self.archive.register_child_worksets(
                self.session.identity,
                self.workspace,
                tuple(self.session.children.values()),
            )
        session_paths = paths.session(self.session.identity)
        self._deferred = {
            identity for identity, (_, _, workset) in self.session.children.items()
            if workset["messages"] and not session_paths.thread(identity).rollout_file.is_file()
        }
        if self._deferred:
            self.archive.bind_deferred_history(self)

    def workset(self, session_id: str, thread_id: str) -> ArchivedWorkset | None:
        if session_id == self.session.identity and thread_id in self._deferred:
            return ArchivedWorkset(
                HistoryRevision(f"{session_id}/{thread_id}:workset:{self._revision}"),
                self.session.children[thread_id][2]["messages"],
                self.session.objects,
            )
        return None

    async def summary(self, session_id: str, thread_id: str) -> tuple[int, SessionStats] | None:
        workset = self.workset(session_id, thread_id)
        if workset is None:
            return None
        if thread_id in self._summaries:
            return self._summaries[thread_id]
        stats = SessionStats()
        for index, raw in enumerate(workset.messages, start=1):
            if raw["kind"] != "human_input" or not raw.get("steering"):
                value = message_stats(decode_workset_message(raw))
                if value is not None:
                    stats = stats.add(value)
            if index % 256 == 0:
                await asyncio.sleep(0)
        summary = len(workset.messages), stats
        if thread_id in self._deferred:
            self._summaries[thread_id] = summary
        return summary

    async def prepare(self, session_id: str, thread_id: str) -> None:
        if session_id != self.session.identity or thread_id not in self._deferred:
            return
        async with self._restore_lock:
            if thread_id in self._failed:
                raise OperationError(
                    "history_restore_failed",
                    "Reopen the shared session to retry this history.",
                )
            if thread_id not in self._deferred:
                return
            assert self._projection is not None
            self.session.invalidate_projection(self._projection)
            try:
                await self.archive.install_child_worksets(
                    session_id,
                    self.workspace,
                    (self.session.children[thread_id],),
                    self.session.objects,
                )
            except (Exception, asyncio.CancelledError):
                self._failed.add(thread_id)
                self.valid_projection = False
                raise
            self._deferred.remove(thread_id)
            self._summaries.pop(thread_id, None)

    async def _opened(self, thread: Context) -> None:
        info = thread.require(THREAD_INFO)
        if info.session_id != self.session.identity or not info.parent_thread_id:
            return

        async def save(inputs: tuple[str, ...] = ()) -> None:
            try:
                workset = await self.archive.read_workset(
                    info.session_id,
                    info.thread_id,
                    self.session.objects,
                    allow_empty=True,
                )
                agent = thread.require(LOOP_STATE).metadata.value.runtime_selection.agent_name
                self.session.save_child(info.parent_thread_id, agent, workset, inputs)
            except Exception:
                self.valid_projection = False
                raise

        if info.thread_id not in self.session.children:
            await thread.require(THREAD_REPOSITORY).ensure()
            await save()

        def finish(ids, state):
            for identity in ids:
                if self.session.child_pending(info.thread_id, identity):
                    self.session.record_child_input(info.thread_id, identity, state)
                self.pending_inputs.discard((info.thread_id, identity))

        def observe(event: ObserveInbox) -> None:
            change = event.change
            enabled = self.session.child_input_enabled
            if isinstance(change, Inserted):
                item = change.item
                if enabled:
                    text = (
                        item.input.content
                        if not (item.input.media or item.input.artifacts)
                        else None
                    )
                    self.session.record_child_input(info.thread_id, item.id, "queued", text)
                self.pending_inputs.add((info.thread_id, item.id))
            elif isinstance(change, Edited) and enabled:
                text = change.content if not (change.artifacts or change.media) else None
                self.session.record_child_input(info.thread_id, change.id, "queued", text)
            elif isinstance(change, Claimed) and enabled:
                for identity in change.ids:
                    self.session.record_child_input(info.thread_id, identity, "started")
            elif isinstance(change, Removed):
                finish((change.id,), "cancelled")
            elif isinstance(change, Discarded):
                finish(change.ids, "discarded")

        async def finished(event: ExecutionRecord) -> None:
            if event.status == "completed":
                inputs = tuple(
                    id_
                    for id_ in event.input_ids
                    if self.session.child_pending(info.thread_id, id_)
                )
                await save(inputs)
                self.pending_inputs.difference_update(
                    (info.thread_id, id_) for id_ in event.input_ids
                )
            else:
                self.valid_projection = False
                finish(event.input_ids, event.status)

        async def edited(event: HistoryChanged) -> None:
            if event.operation in {"undo", "clear"} or (
                event.operation == "compact:manual"
                and not any(thread_id == info.thread_id for thread_id, _ in self.pending_inputs)
            ):
                await save()

        def require_acceptance(event: InputAccepted) -> None:
            if self.session.child_input_enabled and not self.session.child_pending(
                info.thread_id, event.source.id
            ):
                raise OperationError(
                    "shared_input_not_recorded",
                    "The shared journal did not accept this child input.",
                )

        thread.on(Events.INBOX_CHANGED, observe, prepend=True)
        thread.on(Events.INPUT_ACCEPTED, require_acceptance, prepend=True)
        thread.on(Events.EXECUTION_STORED, finished)
        thread.on(HISTORY_CHANGED, edited)

    def can_reuse_projection(self) -> bool:
        return self.valid_projection and not self.pending_inputs


class SharedConversation:
    def __init__(
        self,
        session: SharedSession,
        archive: ConversationArchive,
        workspace: Path,
        projection: Path,
        children: SharedChildren,
    ) -> None:
        self.session = session
        self.archive = archive
        self.workspace = workspace
        self.projection = projection
        self.children = children
        self._projection_valid = True

    def bind(self, host: Context, thread: Context) -> None:
        bind_tool_checkpoints(host, self.session)
        if self.session.child_input_enabled:
            thread.require(COMMANDS).register(
                Command(
                    "recover-children",
                    "Review active and interrupted child inputs",
                    handler=self._show_child_recovery,
                    usage="/recover-children [thread-id]",
                    exclusive=False,
                ),
                owner=thread,
            )
        if self.session.interaction_history_enabled:
            thread.require(COMMANDS).register(
                Command(
                    _INTERACTION_HISTORY_COMMAND,
                    "Review saved approvals and questions",
                    handler=self._show_interaction_history,
                    usage=f"/{_INTERACTION_HISTORY_COMMAND}",
                    exclusive=False,
                ),
                owner=thread,
            )
        if self.session.tool_checkpoints:
            commands = thread.require(COMMANDS)
            commands.register(
                Command(
                    "recover-tools",
                    "Review tool outcomes from interrupted or stopped work",
                    handler=self._show_tool_recovery,
                    usage=_TOOL_RECOVERY_USAGE,
                    exclusive=False,
                ),
                owner=thread,
            )
            commands.register(
                Command(
                    "tool-history",
                    "Review recent tool results, command exit codes and full output",
                    handler=self._show_tool_history,
                    usage=_TOOL_HISTORY_USAGE,
                    exclusive=False,
                ),
                owner=thread,
            )
        if self.session.file_change_references:
            thread.require(COMMANDS).register(
                Command(
                    "changes",
                    "Review verified workspace edits from this session",
                    handler=self._show_file_changes,
                    usage=_CHANGES_USAGE,
                    exclusive=False,
                ),
                owner=thread,
            )
        host.provide(SHARED_INPUT_RECEIPTS, self._receipt)
        host.provide(RECOVERY_DRAFTS, RecoveryDraftSource(self._list_drafts, self._read_draft))
        thread.on(Events.INBOX_CHANGED, self._inbox_changed, prepend=True, descendants=True)
        thread.on(Events.INPUT_ACCEPTED, self._require_acceptance, prepend=True, descendants=True)
        thread.on(Events.EXECUTION_STORED, self._execution_stored, descendants=True)
        thread.on(Events.BEFORE_HISTORY_EDIT, self._before_history_edit, descendants=True)
        thread.on(HISTORY_CHANGED, self._history_changed, prepend=True, descendants=True)
        self.session.invalidate_projection(self.projection)

    async def _show_child_recovery(self, args: str) -> CommandResult:
        target = args.strip()
        items = (
            item
            for item in self.session.child_input_review()
            if not target or target == item.thread_id
        )
        lines = []
        for item in items:
            phase = f"interrupted ({item.phase})" if item.interrupted else item.phase
            preview = " ".join((item.text or "").split())[:160]
            lines.append(
                f"{item.thread_id} · {item.input_id} · {phase}"
                + (f" · {json.dumps(preview, ensure_ascii=False)}" if preview else "")
            )
        if not lines:
            return CommandResult("No active or interrupted child inputs.")
        lines.append(
            "Use /recover-tools and /changes to check recorded effects before resuming."
            if self.session.child_tool_enabled
            else "Check prior effects before resuming a child that entered a turn."
        )
        return CommandResult("\n".join(lines))

    async def _show_interaction_history(self, args: str) -> CommandResult:
        if args.strip():
            return command_usage(f"/{_INTERACTION_HISTORY_COMMAND}")
        history = self.session.interaction_history()
        if not history:
            return CommandResult("No saved approvals or questions in this thread.")
        lines = ["Recent approvals and questions"]
        for item in history:
            subject = "".join(char for char in item.subject if char.isprintable())[:120]
            lines.append(f"  {subject} · {_INTERACTION_LABELS[item.state]} · {item.id}")
        if any(item.state == "interrupted" for item in history):
            lines.append("Interrupted requests are closed. Submit a new request to continue.")
        return CommandResult("\n".join(lines))

    async def _show_tool_recovery(self, args: str) -> CommandResult:
        try:
            execution_id, offset = _review_selection(args)
        except ValueError:
            return command_usage(_TOOL_RECOVERY_USAGE)
        reply = await _review_stopped_tools(
            self.session, execution_id, offset, command="/recover-tools"
        )
        return CommandResult(reply.message) if reply.ok else command_error(reply.message)

    async def _show_tool_history(self, args: str) -> CommandResult:
        try:
            execution_id, offset = _review_selection(args)
        except ValueError:
            return command_usage(_TOOL_HISTORY_USAGE)
        history = self.session.tool_history()
        if execution_id:
            tool = next((item for item in history if item.execution_id == execution_id), None)
            if tool is None:
                return command_error("Unknown tool execution in recent history.")
            summary = _tool_summary(tool)
            if tool.output is None:
                if offset:
                    return command_error("This execution has no available output.")
                return CommandResult(f"{summary}\nNo saved text output for this execution.")
            return await _review_page(
                self.session,
                tool.output,
                offset,
                "Tool output",
                f"/tool-history {execution_id}",
                (summary,),
            )
        if not history:
            return CommandResult("No completed tool executions in this thread.")
        lines = ["Recent tool executions"]
        for tool in history:
            label = f"Output ({tool.output.size} bytes)" if tool.output else "Details"
            lines.append(f"  {_tool_summary(tool)}\n    {label}: /tool-history {tool.execution_id}")
        return CommandResult("\n".join(lines))

    async def _show_file_changes(self, args: str) -> CommandResult:
        try:
            execution_id, offset = _review_selection(args)
        except ValueError:
            return command_usage(_CHANGES_USAGE)
        changes = self.session.file_changes()
        if execution_id:
            tool = next((item for item in changes if item.execution_id == execution_id), None)
            if tool is None or tool.change is None:
                return command_error("Unknown file change in this session.")
            change = tool.change
            return await _review_page(
                self.session,
                change.diff,
                offset,
                "File diff",
                f"/changes {execution_id}",
                (
                    json.dumps(change.path, ensure_ascii=False),
                    f"Thread {tool.thread_id}",
                    f"Before SHA-256 {change.before_sha256 or '(absent)'}",
                    f"After SHA-256 {change.after_sha256 or '(absent)'}",
                ),
            )
        if not changes:
            return CommandResult("No recorded workspace changes in this session.")
        lines = ["Recent workspace changes"]
        for tool in changes:
            assert tool.change is not None
            change = tool.change
            kind = (
                "created"
                if change.before_sha256 is None
                else "deleted"
                if change.after_sha256 is None
                else "modified"
            )
            path = json.dumps(change.path, ensure_ascii=False)
            lines.append(
                f"  {kind} {path} · thread {tool.thread_id} · /changes {tool.execution_id}"
            )
        return CommandResult("\n".join(lines))

    def _list_drafts(self, scope: OperationThreadScope) -> RecoveryDraftList:
        if scope.session_id != self.session.identity or scope.thread_id != "main":
            return RecoveryDraftList()
        return RecoveryDraftList(
            items=tuple(
                RecoveryDraftSummary(message_id=identity, preview=preview)
                for identity, preview in self.session.recovery_drafts()
            )
        )

    def _read_draft(self, request: ReadRecoveryDraft) -> RecoveryDraft:
        scope = request.scope
        content = None
        if scope.session_id == self.session.identity and scope.thread_id == "main":
            content = self.session.read_recovery_draft(request.message_id)
        return RecoveryDraft(message_id=request.message_id, content=content)

    def _receipt(self, session_id: str, thread_id: str, input_id: str) -> SharedInputReceipt | None:
        if session_id == self.session.identity and thread_id == "main":
            return self.session.input_receipt(input_id)
        return None

    def _inbox_changed(self, event: ObserveInbox) -> None:
        change = event.change
        if isinstance(change, Inserted):
            item = change.item
            self.session.accept(
                item.input.content,
                self.projection.name,
                "python",
                input_id=item.id,
                target=item.target.value,
                plain_text=isinstance(item.input, HumanInput)
                and not (item.input.media or item.input.artifacts),
            )
        elif isinstance(change, Claimed):
            for identity in change.ids:
                self.session.start_input(identity)
        elif isinstance(change, Edited):
            plain_text = False if change.artifacts else None
            if change.media is not None:
                plain_text = not (change.artifacts or change.media)
            self.session.update_input(
                change.id,
                text=change.content,
                target=change.target.value if change.target is not None else None,
                plain_text=plain_text,
            )
        elif isinstance(change, Retargeted):
            self.session.update_input(change.id, target=change.target.value)
        elif isinstance(change, Removed) and self.session.pending(change.id):
            self.session.finish(change.id, "cancelled")
        elif isinstance(change, Discarded):
            for identity in change.ids:
                if self.session.pending(identity):
                    self.session.finish(identity, "discarded")

    def _require_acceptance(self, event: InputAccepted) -> None:
        if not self.session.pending(event.source.id):
            raise OperationError("shared_input_not_recorded", "The shared journal did not accept this input.")

    async def _execution_stored(self, execution: ExecutionRecord) -> None:
        pending = tuple(identity for identity in execution.input_ids if self.session.pending(identity))
        if not pending:
            return
        self._projection_valid = False
        if execution.status == "completed":
            workset = await self.archive.read_workset(self.session.identity, "main", self.session.objects)
            self.session.commit_turn(pending, workset, self.workspace)
            self._projection_valid = True
        else:
            for identity in pending:
                self.session.finish(identity, execution.status)

    def _before_history_edit(self, _operation: str) -> None:
        if self.session.pending_inputs():
            raise OperationError("thread_busy", "Conversation has an active or queued input.")
        if not self.session.history_edits:
            raise OperationError(
                "shared_store_upgrade_required",
                "Enable shared history edits with xbot session upgrade --data-dir PATH.",
            )

    async def _history_changed(self, event: HistoryChanged) -> None:
        operation = event.operation
        if operation == "compact:manual" and not self.session.pending_inputs():
            operation = "compact"
        if operation not in {"undo", "clear", "compact"}:
            return
        if self.session.workset is None and not event.messages:
            return
        self._projection_valid = False
        workset = await self.archive.read_workset(
            self.session.identity,
            "main",
            self.session.objects,
            allow_empty=True,
        )
        previous = self.session.workset or {}
        if not workset["provider"]:
            workset["provider"] = previous.get("provider", "")
            workset["model"] = previous.get("model", "")
        self.session.replace_history(operation, workset, self.workspace)
        self._projection_valid = True

    def close(self) -> None:
        pending = self.session.pending_inputs()
        for identity in pending:
            self.session.finish(identity, "interrupted")
        if (
            self._projection_valid
            and not pending
            and self.session.workset is not None
            and self.children.can_reuse_projection()
        ):
            self.session.remember_projection(self.projection)
