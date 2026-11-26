"""Manage team mutations under the shared session writer lease."""

from time import time_ns
from uuid import uuid4

from XBotv2.persistence.api.shared_teams import BoardError
from XBotv2.team.api.journal import SharedTeams, TeamChange, TeamReceipt, fingerprint
from XBotv2.team.api.models import ByIds, Dissolved, Message, Team
from XBotv2.team.impl.storage import TeamFailure


class SharedTeamStorage:
    def __init__(self, journal: SharedTeams):
        self.journal = journal

    def _team(self, identity):
        team = self.journal.get(identity)
        if team is None:
            raise TeamFailure(404, "team_not_found", "Team does not exist in this session")
        return team

    def _receipt(self, request, action):
        if request.operation_id is None:
            return None, None
        receipt = TeamReceipt(
            operation_id=request.operation_id, action=action, fingerprint=fingerprint(request)
        )
        previous = self.journal.receipt(receipt.operation_id)
        if previous is not None and previous.receipt != receipt:
            raise TeamFailure(
                409, "operation_conflict", "Operation identity has a different team request"
            )
        return receipt, previous

    def _managed(self, request):
        team = self._team(request.team_id)
        if team.manager != request.actor.thread_id:
            raise TeamFailure(403, "not_team_manager", "Only the manager can change this team")
        if request.expected_revision is not None and request.expected_revision != team.revision:
            raise TeamFailure(409, "team_changed", "Team revision changed")
        return team

    def _member(self, request):
        team = self._team(request.team_id)
        if request.actor.thread_id not in team.members:
            raise TeamFailure(403, "not_team_member", "Only members can access this board")
        return team

    def _completed(self, action, previous):
        if action == "dissolve":
            return Dissolved(dissolved=previous.team_id)
        return self._team(previous.team_id)

    async def before_manage(self, request):
        _, previous = self._receipt(request, request.action)
        if previous is not None:
            return self._completed(request.action, previous)
        if request.action != "create":
            self._managed(request)

    async def manage(self, request):
        action = request.action
        receipt, previous = self._receipt(request, action)
        if previous is not None:
            return self._completed(action, previous)
        if action == "dissolve":
            team = self._managed(request)
            self.journal.record(
                TeamChange(
                    team_id=team.team_id,
                    expected_revision=team.revision,
                    dissolved=True,
                    receipt=receipt,
                )
            )
            return Dissolved(dissolved=team.team_id)
        if action == "create":
            if request.team_id:
                raise TeamFailure(400, "invalid_team", "Create allocates a new team_id")
            if request.expected_revision:
                raise TeamFailure(409, "team_changed", "Create expects revision zero")
            manager = request.actor.thread_id
            members = request.members or ()
            if manager not in members:
                members = (manager, *members)
            team = Team(
                team_id=uuid4().hex,
                session_id=self.journal.session_id,
                name=request.name or "",
                manager=manager,
                members=members,
                revision=1,
            )
            expected, changed = 0, True
        else:
            before = self._managed(request)
            name = before.name if request.name is None else request.name
            members = before.members if request.members is None else request.members
            changed = (name, members) != (before.name, before.members)
            expected = before.revision
            team = before.model_copy(
                update={"name": name, "members": members, "revision": expected + changed}
            )
        if not team.name.strip(" \t\r\n"):
            raise TeamFailure(400, "invalid_team", "Team name is required")
        if team.manager not in team.members:
            raise TeamFailure(400, "invalid_team", "Manager must remain a member")
        if len(team.members) != len(set(team.members)):
            raise TeamFailure(400, "invalid_team", "Duplicate member")
        if (named := self.journal.named(team.name)) and named.team_id != team.team_id:
            raise TeamFailure(409, "team_name_exists", "Team name is already used in this session")
        if changed or receipt:
            self.journal.record(
                TeamChange(
                    team_id=team.team_id,
                    expected_revision=expected,
                    team=team if changed else None,
                    receipt=receipt,
                )
            )
        return team

    async def publish(self, request):
        team = self._member(request)
        if not request.text.strip(" \t\r\n"):
            raise TeamFailure(400, "empty_message", "Message text is required")
        receipt, previous = self._receipt(request, "publish")
        if previous is not None:
            page = self.journal.read(team.team_id, ByIds(ids=(previous.message_id,)))
            if not page.messages:
                raise TeamFailure(404, "message_not_found", "The publication has been removed")
            return team, page.messages[0]
        for member in request.mentions:
            if member not in team.members:
                raise TeamFailure(
                    400, "invalid_mention", f"Mentioned thread is not a team member: {member}"
                )
        message = Message(
            message_id=uuid4().hex,
            team_id=team.team_id,
            author=request.actor.thread_id,
            text=request.text,
            published_at_ms=time_ns() // 1_000_000,
            mentions=request.mentions,
        )
        self.journal.record(
            TeamChange(
                team_id=team.team_id,
                expected_revision=team.revision,
                message=message,
                receipt=receipt,
            )
        )
        return team, message

    async def list(self, actor):
        return self.journal.list(actor)

    async def read(self, request):
        self._member(request)
        try:
            return self.journal.read(request.team_id, request.selection)
        except BoardError as error:
            raise TeamFailure(error.status, error.code, str(error)) from error
