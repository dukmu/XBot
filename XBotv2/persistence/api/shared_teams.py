"""Rebuild the active team boards from session journal records."""

import re

from XBotv2.team.api.journal import SavedOperation, TeamChange
from XBotv2.team.api.models import (
    ByIds,
    Count,
    Latest,
    Listing,
    Message,
    Page,
    Selection,
    Team,
)


class BoardError(ValueError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


class TeamBoards:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.teams: dict[str, Team] = {}
        self.names: dict[str, str] = {}
        self.messages: dict[str, list[Message]] = {}
        self.indices: dict[str, dict[str, int]] = {}
        self.receipts: dict[str, SavedOperation] = {}

    def named(self, name: str) -> Team | None:
        return self.teams.get(self.names.get(name, ""))

    def visible(self, actor: str) -> Listing:
        return Listing(
            teams=tuple(team for _, team in sorted(self.teams.items()) if actor in team.members)
        )

    def read(self, team_id: str, selection: Selection) -> Page:
        messages, indices = self.messages[team_id], self.indices[team_id]
        total = len(messages)
        if isinstance(selection, Count):
            return Page(total=total)
        if isinstance(selection, ByIds):
            found = tuple(messages[indices[id_]] for id_ in selection.ids if id_ in indices)
            missing = tuple(id_ for id_ in selection.ids if id_ not in indices)
            return Page(total=total, messages=found, missing_ids=missing)
        cursor = None
        if isinstance(selection, Latest):
            count = selection.latest
            start = max(0, total - count)
        else:
            count = selection.count
            start = 0
            if selection.after:
                cursor = selection.after
                if cursor not in indices:
                    raise BoardError(
                        404, "message_not_found", "After cursor is not a message in this board"
                    )
                start = indices[cursor] + 1
        if count is not None and count <= 0:
            raise BoardError(400, "invalid_count", "Read count must be positive")
        page = messages[start : None if count is None else start + count]
        return Page(
            total=total, messages=tuple(page), cursor=page[-1].message_id if page else cursor
        )

    def validate(self, change: TeamChange) -> None:
        key = change.team_id
        before = self.teams.get(key)
        if not key or change.expected_revision != (before.revision if before else 0):
            raise ValueError("Invalid shared team revision")
        team, msg, remove, receipt = change.team, change.message, change.dissolved, change.receipt
        if sum(item is not None for item in (team, msg, remove)) > 1:
            raise ValueError("Shared team record has multiple changes")
        if before is None and team is None:
            raise ValueError("Shared team record refers to an unknown team")
        if team is not None:
            action = "update" if before else "create"
            if (
                team.team_id != key
                or team.session_id != self.session_id
                or team.revision != change.expected_revision + 1
                or (
                    before is not None
                    and (
                        team.manager != before.manager
                        or (team.name, team.members) == (before.name, before.members)
                    )
                )
                or not team.name.strip(" \t\r\n")
                or not team.manager
                or team.manager not in team.members
                or not all(team.members)
                or len(set(team.members)) != len(team.members)
                or self.names.get(team.name, key) != key
            ):
                raise ValueError("Invalid shared team metadata")
        elif msg is not None:
            action = "publish"
            if (
                msg.team_id != key
                or not msg.message_id
                or msg.published_at_ms <= 0
                or msg.message_id in self.indices[key]
                or not msg.text.strip(" \t\r\n")
                or msg.author not in before.members
                or any(member not in before.members for member in msg.mentions)
            ):
                raise ValueError("Invalid shared team message")
        elif remove:
            action = "dissolve"
        elif receipt:
            action = "update"
        else:
            raise ValueError("Empty shared team record")
        if receipt is not None and (
            not receipt.operation_id
            or receipt.operation_id in self.receipts
            or receipt.action != action
            or not re.fullmatch(r"[0-9a-f]{64}", receipt.fingerprint)
        ):
            raise ValueError("Invalid shared team receipt")

    def apply(self, change: TeamChange) -> None:
        key = change.team_id
        if team := change.team:
            if before := self.teams.get(key):
                del self.names[before.name]
            else:
                self.messages[key] = []
                self.indices[key] = {}
            self.teams[key] = team
            self.names[team.name] = key
        elif message := change.message:
            self.indices[key][message.message_id] = len(self.messages[key])
            self.messages[key].append(message)
        elif change.dissolved:
            del self.names[self.teams.pop(key).name]
            del self.messages[key]
            del self.indices[key]
        if receipt := change.receipt:
            message_id = change.message.message_id if change.message else None
            self.receipts[receipt.operation_id] = SavedOperation(key, message_id, receipt)
