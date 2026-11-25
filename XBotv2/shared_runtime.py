"""Attach the native conversation lifecycle to a leased shared journal."""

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
from XBotv2.agentloop.api.protocol import (
    RECOVERY_DRAFTS,
    ReadRecoveryDraft,
    RecoveryDraft,
    RecoveryDraftList,
    RecoveryDraftSource,
    RecoveryDraftSummary,
)
from XBotv2.agentloop.api.storage import SHARED_INPUT_RECEIPTS, ConversationArchive, ExecutionRecord
from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.shared_store import SharedInputReceipt, SharedSession
from XBotv2.protocol.api.models import OperationThreadScope
from XBotv2.session.api.contracts import HISTORY_CHANGED, HistoryChanged


class SharedConversation:
    def __init__(self, session: SharedSession, archive: ConversationArchive,
                 workspace: Path, projection: Path) -> None:
        self.session = session
        self.archive = archive
        self.workspace = workspace
        self.projection = projection
        self._projection_valid = True

    def bind(self, host: Context) -> None:
        host.provide(SHARED_INPUT_RECEIPTS, self._receipt)
        host.provide(RECOVERY_DRAFTS, RecoveryDraftSource(self._list_drafts, self._read_draft))
        host.on(Events.INBOX_CHANGED, self._inbox_changed, prepend=True, descendants=True)
        host.on(Events.INPUT_ACCEPTED, self._require_acceptance, prepend=True, descendants=True)
        host.on(Events.EXECUTION_STORED, self._execution_stored, descendants=True)
        host.on(Events.BEFORE_HISTORY_EDIT, self._before_history_edit, descendants=True)
        host.on(HISTORY_CHANGED, self._history_changed, prepend=True, descendants=True)
        self.session.invalidate_projection(self.projection)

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
            self.session.update_input(
                change.id,
                text=change.content,
                plain_text=False if change.artifacts else None,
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
        if event.operation not in {"undo", "clear"}:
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
        self.session.replace_history(event.operation, workset, self.workspace)
        self._projection_valid = True

    def close(self) -> None:
        pending = self.session.pending_inputs()
        for identity in pending:
            self.session.finish(identity, "interrupted")
        if self._projection_valid and not pending and self.session.workset is not None:
            self.session.remember_projection(self.projection)
