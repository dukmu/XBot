"""Session-scoped membership, board messages, and operation receipts."""

from __future__ import annotations

import json
from hashlib import sha256
from time import time_ns
from uuid import uuid4

from pydantic import BaseModel, TypeAdapter

from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import (
    Field,
    Index,
    Model,
    Mutation,
    OwnerSchema,
    PageRequest,
    Query,
    Reference,
    ScopedStore,
    ValueType,
)
from XBotv2.persistence.api.copy import select_records
from XBotv2.team.api.models import (
    After,
    ByIds,
    Count,
    Dissolved,
    Error,
    Latest,
    Listing,
    Message,
    Page,
    Team,
)

_ID = Field("id", ValueType.TEXT)
_TEAM_ID = Field("team_id", ValueType.TEXT)
_ORDINAL = Field("ordinal", ValueType.INT)
_TEAM = Model(
    "teams",
    "session",
    (
        _ID,
        Field("name", ValueType.TEXT),
        Field("manager", ValueType.TEXT),
        Field("revision", ValueType.INT),
        Field("message_count", ValueType.INT),
    ),
    ("id",),
    indexes=(Index(("name",), unique=True),),
)
_THREAD = Field("thread_id", ValueType.TEXT)
_MEMBER = Model(
    "members",
    "session",
    (_TEAM_ID, _THREAD, _ORDINAL),
    ("team_id", "thread_id"),
    indexes=(Index(("team_id", "ordinal"), unique=True), Index(("thread_id", "team_id"))),
    references=(Reference(("team_id",), _TEAM.name, on_delete="cascade"),),
)
_MESSAGE_FIELDS = (
    _ID,
    _ORDINAL,
    Field("author", ValueType.TEXT),
    Field("text", ValueType.TEXT),
    Field("published_at_ms", ValueType.INT),
    Field("mentions", ValueType.TEXT),
)
_MESSAGE = Model(
    "messages",
    "session",
    (_TEAM_ID, *_MESSAGE_FIELDS),
    ("team_id", "id"),
    indexes=(Index(("team_id", "ordinal"), unique=True),),
    references=(Reference(("team_id",), _TEAM.name, on_delete="cascade"),),
)
_RECEIPT = Model(
    "receipts",
    "session",
    (
        _ID,
        Field("action", ValueType.TEXT),
        Field("digest", ValueType.TEXT),
        Field("result", ValueType.BYTES),
    ),
    ("id",),
)
_NAMED = Query(
    "team_by_name", "session", "SELECT id FROM teams WHERE name=:name AND id<>:id LIMIT 1", (_ID,)
)
_MEMBERS = Query(
    "members_in_order",
    "session",
    "SELECT thread_id, ordinal FROM members WHERE team_id=:team_id",
    (_THREAD, _ORDINAL),
    order=("ordinal",),
)
_TEAMS_FOR_ACTOR = Query(
    "teams_for_actor",
    "session",
    "SELECT t.id, t.name, t.manager, t.revision, t.message_count FROM members m "
    "JOIN teams t ON t.id=m.team_id WHERE m.thread_id=:actor",
    _TEAM.fields,
    order=("id",),
)
_AFTER = Query(
    "messages_after",
    "session",
    "SELECT id, ordinal, author, text, published_at_ms, mentions FROM messages "
    "WHERE team_id=:team_id AND ordinal>:after",
    _MESSAGE_FIELDS,
    order=("ordinal",),
)
_LATEST = Query(
    "latest_messages",
    "session",
    "SELECT id, ordinal, author, text, published_at_ms, mentions FROM messages WHERE team_id=:team_id",
    _MESSAGE_FIELDS,
    order=("ordinal",),
    descending=True,
)
_CLEAR_MEMBERS = Mutation("replace_members", _MEMBER.name, ("team_id",))
FORK_RECORDS = tuple((model, select_records(model)) for model in (_TEAM, _MEMBER, _MESSAGE))
SCHEMA = OwnerSchema(
    "teams",
    1,
    (_TEAM, _MEMBER, _MESSAGE, _RECEIPT),
    (_NAMED, _MEMBERS, _TEAMS_FOR_ACTOR, _AFTER, _LATEST, *(query for _, query in FORK_RECORDS)),
    (_CLEAR_MEMBERS,),
)
_MANAGEMENT = TypeAdapter(Team | Dissolved)
_PAGE_BYTES = 16 * 1024 * 1024
_DEFAULT_PAGE = 100
_MAX_PAGE = 400


class TeamFailure(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.error = Error(status=status, code=code, message=message)


class Publication(BaseModel):
    team: Team
    message: Message


class PublicationReceipt(BaseModel):
    team: Team
    message_id: str


def _rows(tx, query, params):
    cursor = None
    while True:
        page = tx.page(query, params, PageRequest(256, _PAGE_BYTES, cursor))
        yield from page.rows
        if page.next is None:
            return
        cursor = page.next


def _member_error():
    return TeamFailure(403, "not_team_member", "Only members can access this board")


def _team_row(tx, identity):
    row = tx.get(_TEAM, (identity,))
    if row is None:
        raise TeamFailure(404, "team_not_found", "Team does not exist in this session")
    return row


def _project_team(tx, session_id, row) -> Team:
    identity = row["id"]
    return Team(
        team_id=identity,
        session_id=session_id,
        name=row["name"],
        manager=row["manager"],
        revision=row["revision"],
        members=tuple(item["thread_id"] for item in _rows(tx, _MEMBERS, {"team_id": identity})),
    )


def _managed_team(tx, session_id, request) -> Team:
    row = _team_row(tx, request.team_id)
    if row["manager"] != request.actor.thread_id:
        raise TeamFailure(403, "not_team_manager", "Only the manager can change this team")
    if request.expected_revision is not None and request.expected_revision != row["revision"]:
        raise TeamFailure(409, "team_changed", "Team revision changed")
    return _project_team(tx, session_id, row)


def _fingerprint(request) -> str:
    return sha256(request.model_dump_json().encode()).hexdigest()


def _receipt(tx, request, action):
    if request.operation_id is None:
        return None
    row = tx.get(_RECEIPT, (request.operation_id,))
    if row is None:
        return None
    if (row["action"], row["digest"]) != (action, _fingerprint(request)):
        raise TeamFailure(
            409, "operation_conflict", "Operation identity has a different team request"
        )
    return row["result"]


def _save_receipt(tx, request, action, value):
    if request.operation_id is not None:
        tx.insert(
            _RECEIPT,
            {
                "id": request.operation_id,
                "action": action,
                "digest": _fingerprint(request),
                "result": value.model_dump_json().encode(),
            },
        )


def _message(team_id, row) -> Message:
    return Message(
        message_id=row["id"],
        team_id=team_id,
        author=row["author"],
        text=row["text"],
        published_at_ms=row["published_at_ms"],
        mentions=tuple(json.loads(row["mentions"])),
    )


def _read_message(tx, team, identity):
    return tx.get(_MESSAGE, (team, identity))


class TeamStorage:
    def __init__(self, data: ScopedStore, session_id: str) -> None:
        self._data = data
        self.session_id = session_id

    async def list(self, actor: str) -> Listing:
        def read(tx):
            return Listing(
                teams=tuple(
                    _project_team(tx, self.session_id, row)
                    for row in _rows(tx, _TEAMS_FOR_ACTOR, {"actor": actor})
                )
            )

        return await run_file_io(self._data.read, read)

    async def before_manage(self, request):
        def read(tx):
            result = _receipt(tx, request, request.action)
            if result is not None:
                return _MANAGEMENT.validate_json(result)
            if request.action != "create":
                _managed_team(tx, self.session_id, request)
            return None

        return await run_file_io(self._data.read, read)

    async def manage(self, request):
        action = request.action
        actor = request.actor.thread_id

        def write(tx):
            saved = _receipt(tx, request, action)
            if saved is not None:
                return _MANAGEMENT.validate_json(saved)
            members, name = request.members, request.name
            previous = None
            if action == "create":
                if request.team_id:
                    raise TeamFailure(400, "invalid_team", "Create allocates a new team_id")
                if request.expected_revision:
                    raise TeamFailure(409, "team_changed", "Create expects revision zero")
                identity = uuid4().hex
                members = members or ()
                if actor not in members:
                    members = (actor, *members)
            else:
                previous = _managed_team(tx, self.session_id, request)
                identity = previous.team_id
                if action == "dissolve":
                    tx.delete(_TEAM, (identity,))
                    result = Dissolved(dissolved=identity)
                    _save_receipt(tx, request, action, result)
                    return result
                members = previous.members if members is None else members
                name = previous.name if name is None else name

            if not name or not name.strip():
                raise TeamFailure(400, "invalid_team", "Team name is required")
            if actor not in members:
                raise TeamFailure(400, "invalid_team", "Manager must remain a member")
            if len(set(members)) != len(members):
                raise TeamFailure(400, "invalid_team", "Duplicate member")
            if tx.one(_NAMED, {"name": name, "id": identity}):
                raise TeamFailure(
                    409, "team_name_exists", "Team name is already used in this session"
                )

            revision = 1 if previous is None else previous.revision
            changed = previous is None or (name, members) != (previous.name, previous.members)
            if previous is None:
                tx.insert(
                    _TEAM,
                    {
                        "id": identity,
                        "name": name,
                        "manager": actor,
                        "revision": revision,
                        "message_count": 0,
                    },
                )
            elif changed:
                revision += 1
                tx.update(_TEAM, (identity,), {"name": name, "revision": revision})
                if members != previous.members:
                    tx.execute(_CLEAR_MEMBERS, {"team_id": identity})
            if previous is None or members != previous.members:
                for ordinal, thread in enumerate(members):
                    tx.insert(
                        _MEMBER, {"team_id": identity, "ordinal": ordinal, "thread_id": thread}
                    )
            result = Team(
                team_id=identity,
                session_id=self.session_id,
                name=name,
                manager=actor,
                members=members,
                revision=revision,
            )
            _save_receipt(tx, request, action, result)
            return result

        return await run_file_io(self._data.write, write)

    async def publish(self, request) -> Publication:
        actor = request.actor.thread_id

        def write(tx):
            row = _team_row(tx, request.team_id)
            if tx.get(_MEMBER, (request.team_id, actor)) is None:
                raise _member_error()
            team = _project_team(tx, self.session_id, row)
            saved = _receipt(tx, request, "publish")
            if saved is not None:
                receipt = PublicationReceipt.model_validate_json(saved)
                message = _read_message(tx, team.team_id, receipt.message_id)
                if message is None:
                    raise TeamFailure(404, "message_not_found", "The publication has been removed")
                original = receipt.team.model_copy(
                    update={
                        "members": tuple(
                            member for member in receipt.team.members if member in team.members
                        ),
                    }
                )
                return Publication(team=original, message=_message(team.team_id, message))
            if not request.text.strip():
                raise TeamFailure(400, "empty_message", "Message text is required")
            for target in request.mentions:
                if target not in team.members:
                    raise TeamFailure(
                        400, "invalid_mention", f"Mentioned thread is not a team member: {target}"
                    )
            identity, at = uuid4().hex, time_ns() // 1_000_000
            position = row["message_count"] + 1
            tx.insert(
                _MESSAGE,
                {
                    "id": identity,
                    "ordinal": position,
                    "team_id": team.team_id,
                    "author": actor,
                    "text": request.text,
                    "published_at_ms": at,
                    "mentions": json.dumps(request.mentions),
                },
            )
            tx.update(_TEAM, (team.team_id,), {"message_count": position})
            result = Publication(
                team=team,
                message=Message(
                    message_id=identity,
                    team_id=team.team_id,
                    author=actor,
                    text=request.text,
                    published_at_ms=at,
                    mentions=request.mentions,
                ),
            )
            _save_receipt(
                tx, request, "publish", PublicationReceipt(team=team, message_id=identity)
            )
            return result

        return await run_file_io(self._data.write, write)

    async def read(self, request) -> Page:
        identity, actor = request.team_id, request.actor.thread_id

        def query(tx):
            row = _team_row(tx, identity)
            if tx.get(_MEMBER, (identity, actor)) is None:
                raise _member_error()
            total = row["message_count"]
            selection = request.selection
            if isinstance(selection, Count):
                return Page(total=total)
            if isinstance(selection, ByIds):
                if len(selection.ids) > _MAX_PAGE:
                    raise TeamFailure(
                        400, "invalid_count", f"At most {_MAX_PAGE} messages can be read at once"
                    )
                found, missing = [], []
                for message_id in selection.ids:
                    row = _read_message(tx, identity, message_id)
                    if row is None:
                        missing.append(message_id)
                    else:
                        found.append(_message(identity, row))
                return Page(total=total, messages=tuple(found), missing_ids=tuple(missing))

            params = {"team_id": identity}
            cursor = None
            if isinstance(selection, Latest):
                limit, statement = selection.latest, _LATEST
            else:
                limit, statement = (
                    _DEFAULT_PAGE if selection.count is None else selection.count,
                    _AFTER,
                )
                after = 0
                if isinstance(selection, After) and selection.after:
                    row = _read_message(tx, identity, selection.after)
                    if row is None:
                        raise TeamFailure(
                            404, "message_not_found", "After cursor is not a message in this board"
                        )
                    after, cursor = row["ordinal"], selection.after
                params["after"] = after
            if not 1 <= limit <= _MAX_PAGE:
                raise TeamFailure(
                    400, "invalid_count", f"Read count must be between 1 and {_MAX_PAGE}"
                )
            page = tx.page(statement, params, PageRequest(limit, _PAGE_BYTES))
            rows = page.rows[::-1] if statement is _LATEST else page.rows
            return Page(
                total=total,
                messages=tuple(_message(identity, row) for row in rows),
                cursor=rows[-1]["id"] if rows else cursor,
            )

        return await run_file_io(self._data.read, query)
