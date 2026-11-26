"""Transactional membership, board messages, and operation receipts."""

import json
from hashlib import sha256
from time import time_ns
from uuid import uuid4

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

TABLES = ("teams", "team_members", "team_messages", "team_operations")
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS teams (
        id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, manager TEXT NOT NULL, revision INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS team_members (
        team TEXT NOT NULL REFERENCES teams(id) ON DELETE CASCADE, ordinal INTEGER NOT NULL,
        thread TEXT NOT NULL, PRIMARY KEY(team,thread), UNIQUE(team,ordinal)
    )""",
    "CREATE INDEX IF NOT EXISTS team_member_lookup ON team_members(thread,team)",
    """CREATE TABLE IF NOT EXISTS team_messages (
        team TEXT NOT NULL REFERENCES teams(id) ON DELETE CASCADE, ordinal INTEGER NOT NULL,
        id TEXT NOT NULL, author TEXT NOT NULL, text TEXT NOT NULL, published INTEGER NOT NULL,
        mentions TEXT NOT NULL, PRIMARY KEY(team,id), UNIQUE(team,ordinal)
    )""",
    """CREATE TABLE IF NOT EXISTS team_operations (
        id TEXT PRIMARY KEY, action TEXT NOT NULL, request TEXT NOT NULL, team TEXT NOT NULL, message TEXT
    )""",
)
PAGE_SIZE = 256


class TeamFailure(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.error = Error(status=status, code=code, message=message)


def _member_error():
    return TeamFailure(403, "not_team_member", "Only members can access this board")


def _project_team(sql, session_id, row) -> Team:
    identity, name, manager, revision = row
    members = []
    after = -1
    while True:
        records = sql.execute(
            "SELECT ordinal,thread FROM team_members WHERE team=? AND ordinal>? ORDER BY ordinal LIMIT ?",
            (identity, after, PAGE_SIZE),
        )
        members.extend(thread for _, thread in records)
        if len(records) < PAGE_SIZE:
            break
        after = records[-1][0]
    return Team(
        team_id=identity,
        session_id=session_id,
        name=name,
        manager=manager,
        members=tuple(members),
        revision=revision,
    )


def _team(sql, session_id, identity) -> Team:
    rows = sql.execute("SELECT id,name,manager,revision FROM teams WHERE id=?", (identity,))
    if not rows:
        raise TeamFailure(404, "team_not_found", "Team does not exist in this session")
    return _project_team(sql, session_id, rows[0])


def _managed_team(sql, session_id, request) -> Team:
    team = _team(sql, session_id, request.team_id)
    if team.manager != request.actor.thread_id:
        raise TeamFailure(403, "not_team_manager", "Only the manager can change this team")
    if request.expected_revision is not None and request.expected_revision != team.revision:
        raise TeamFailure(409, "team_changed", "Team revision changed")
    return team


def _receipt(sql, request, action):
    if request.operation_id is None:
        return None
    rows = sql.execute(
        "SELECT action,request,team,message FROM team_operations WHERE id=?",
        (request.operation_id,),
    )
    if not rows:
        return None
    saved_action, saved_request, team, message = rows[0]
    if saved_action != action or saved_request != _fingerprint(request):
        raise TeamFailure(
            409, "operation_conflict", "Operation identity has a different team request"
        )
    return team, message


def _save_receipt(sql, request, action, identity, message=None):
    if request.operation_id is not None:
        sql.execute(
            "INSERT INTO team_operations VALUES(?,?,?,?,?)",
            (request.operation_id, action, _fingerprint(request), identity, message),
        )


def _fingerprint(request) -> str:
    return sha256(request.model_dump_json().encode()).hexdigest()


def _message(team, row) -> Message:
    identity, author, text, at, mentions = row
    return Message(
        message_id=identity,
        team_id=team,
        author=author,
        text=text,
        published_at_ms=at,
        mentions=json.loads(mentions),
    )


def _find_message(sql, team, identity):
    rows = sql.execute(
        "SELECT ordinal,id,author,text,published,mentions FROM team_messages WHERE team=? AND id=?",
        (team, identity),
    )
    return rows[0] if rows else None


class TeamStorage:
    def __init__(self, backend, session_id):
        self.session_id = session_id
        self.backend = backend

    @property
    def domain(self):
        return self.backend.database(self.session_id, owner="teams", tables=TABLES)

    async def mutate(self, callback, *, size=0):
        def write(sql):
            for statement in SCHEMA:
                sql.execute(statement)
            return callback(sql)

        return await self.domain.transaction(write, size=size)

    async def reset_fork_receipts(self):
        if await self.domain.exists():
            await self.domain.transaction(lambda sql: sql.execute("DELETE FROM team_operations"))

    async def list(self, actor) -> Listing:
        if not await self.domain.exists():
            return Listing()

        def query(sql):
            teams = []
            after = ""
            while True:
                rows = sql.execute(
                    "SELECT t.id,t.name,t.manager,t.revision FROM teams t "
                    "JOIN team_members m ON m.team=t.id WHERE m.thread=? AND t.id>? "
                    "ORDER BY t.id LIMIT ?",
                    (actor, after, PAGE_SIZE),
                )
                teams.extend(_project_team(sql, self.session_id, row) for row in rows)
                if len(rows) < PAGE_SIZE:
                    return Listing(teams=tuple(teams))
                after = rows[-1][0]

        return await self.domain.transaction(query, write=False)

    async def manage(self, request):
        action = request.action
        actor = request.actor.thread_id

        def write(sql):
            if receipt := _receipt(sql, request, action):
                identity, _ = receipt
                return (
                    Dissolved(dissolved=identity)
                    if action == "dissolve"
                    else _team(sql, self.session_id, identity)
                )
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
                previous = _managed_team(sql, self.session_id, request)
                identity = previous.team_id
                if action == "dissolve":
                    sql.execute("DELETE FROM team_messages WHERE team=?", (identity,))
                    sql.execute("DELETE FROM team_members WHERE team=?", (identity,))
                    sql.execute("DELETE FROM teams WHERE id=?", (identity,))
                    _save_receipt(sql, request, action, identity)
                    return Dissolved(dissolved=identity)
                members = previous.members if members is None else members
                name = previous.name if name is None else name

            if not name or not name.strip(" \t\r\n"):
                raise TeamFailure(400, "invalid_team", "Team name is required")
            if actor not in members:
                raise TeamFailure(400, "invalid_team", "Manager must remain a member")
            if len(set(members)) != len(members):
                raise TeamFailure(400, "invalid_team", "Duplicate member")
            if sql.execute("SELECT id FROM teams WHERE name=? AND id<>?", (name, identity)):
                raise TeamFailure(
                    409, "team_name_exists", "Team name is already used in this session"
                )

            changed = previous is None or (name, members) != (previous.name, previous.members)
            if previous is None:
                sql.execute("INSERT INTO teams VALUES(?,?,?,?)", (identity, name, actor, 1))
            elif changed:
                sql.execute(
                    "UPDATE teams SET name=?, revision=revision+1 WHERE id=?", (name, identity)
                )
                sql.execute("DELETE FROM team_members WHERE team=?", (identity,))
            if changed:
                for ordinal, thread in enumerate(members):
                    sql.execute(
                        "INSERT INTO team_members VALUES(?,?,?)", (identity, ordinal, thread)
                    )
            _save_receipt(sql, request, action, identity)
            return _team(sql, self.session_id, identity)

        return await self.mutate(write, size=len(request.model_dump_json().encode()))

    async def before_manage(self, request):
        if not await self.domain.exists():
            if request.action != "create":
                raise TeamFailure(404, "team_not_found", "Team does not exist in this session")
            return None

        def read(sql):
            if receipt := _receipt(sql, request, request.action):
                identity, _ = receipt
                if request.action == "dissolve":
                    return Dissolved(dissolved=identity)
                return _team(sql, self.session_id, identity)
            if request.action != "create":
                _managed_team(sql, self.session_id, request)
            return None

        return await self.domain.transaction(read, write=False)

    async def publish(self, request):
        author = request.actor.thread_id

        def write(sql):
            team = _team(sql, self.session_id, request.team_id)
            if author not in team.members:
                raise _member_error()
            if not request.text.strip(" \t\r\n"):
                raise TeamFailure(400, "empty_message", "Message text is required")
            if receipt := _receipt(sql, request, "publish"):
                _, identity = receipt
                row = _find_message(sql, team.team_id, identity)
                if row is None:
                    raise TeamFailure(404, "message_not_found", "The publication has been removed")
                return team, _message(team.team_id, row[1:])
            for target in request.mentions:
                if target not in team.members:
                    raise TeamFailure(
                        400, "invalid_mention", f"Mentioned thread is not a team member: {target}"
                    )
            identity, at = uuid4().hex, time_ns() // 1_000_000
            sql.execute(
                "INSERT INTO team_messages "
                "SELECT ?,COALESCE(MAX(ordinal),0)+1,?,?,?,?,? FROM team_messages WHERE team=?",
                (
                    team.team_id,
                    identity,
                    author,
                    request.text,
                    at,
                    json.dumps(request.mentions),
                    team.team_id,
                ),
            )
            _save_receipt(sql, request, "publish", team.team_id, identity)
            return team, Message(
                message_id=identity,
                team_id=team.team_id,
                author=author,
                text=request.text,
                published_at_ms=at,
                mentions=request.mentions,
            )

        return await self.mutate(write, size=len(request.model_dump_json().encode()))

    async def read(self, request) -> Page:
        if not await self.domain.exists():
            raise TeamFailure(404, "team_not_found", "Team does not exist in this session")

        def query(sql):
            team = _team(sql, self.session_id, request.team_id)
            if request.actor.thread_id not in team.members:
                raise _member_error()
            [(total,)] = sql.execute(
                "SELECT COUNT(*) FROM team_messages WHERE team=?", (team.team_id,)
            )
            selection = request.selection
            if isinstance(selection, Count):
                return Page(total=total)
            if isinstance(selection, ByIds):
                found, missing = [], []
                for identity in selection.ids:
                    row = _find_message(sql, team.team_id, identity)
                    if row is None:
                        missing.append(identity)
                    else:
                        found.append(_message(team.team_id, row[1:]))
                return Page(total=total, messages=tuple(found), missing_ids=tuple(missing))

            start, end, cursor = 0, total, None
            if isinstance(selection, Latest):
                if not selection.latest:
                    raise TeamFailure(400, "invalid_count", "Read count must be positive")
                start = max(0, total - selection.latest)
            elif isinstance(selection, After):
                if selection.count == 0:
                    raise TeamFailure(400, "invalid_count", "Read count must be positive")
                if selection.after:
                    row = _find_message(sql, team.team_id, selection.after)
                    if row is None:
                        raise TeamFailure(
                            404, "message_not_found", "After cursor is not a message in this board"
                        )
                    start, cursor = row[0], selection.after
                if selection.count is not None:
                    end = min(total, start + selection.count)
            messages = []
            while start < end:
                rows = sql.execute(
                    "SELECT ordinal,id,author,text,published,mentions FROM team_messages "
                    "WHERE team=? AND ordinal>? AND ordinal<=? ORDER BY ordinal LIMIT ?",
                    (team.team_id, start, end, PAGE_SIZE),
                )
                if not rows:
                    raise RuntimeError("Team board has missing items")
                messages.extend(_message(team.team_id, row[1:]) for row in rows)
                start, cursor = rows[-1][0], rows[-1][1]
            return Page(total=total, messages=tuple(messages), cursor=cursor)

        return await self.domain.transaction(query, write=False)
