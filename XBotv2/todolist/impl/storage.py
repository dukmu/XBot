"""The TaskBoard's durable tasks, dependency graph, and reminder state."""

from __future__ import annotations

from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import (
    Field,
    Index,
    Model,
    OwnerSchema,
    PageRequest,
    Query,
    Reference,
    ScopedStore,
    ValueType,
)
from XBotv2.persistence.api.copy import select_records
from XBotv2.session.api.storage import ThreadRepository
from XBotv2.todolist.api.models import DependencyEdge, Task, TaskList, TaskValidationError


_ID = Field("id", ValueType.TEXT)
_ORDINAL = Field("ordinal", ValueType.INT)
_STATUS = Field("status", ValueType.TEXT)
_TASK_FIELDS = (
    _ID,
    _STATUS,
    *(Field(name, ValueType.TEXT) for name in ("subject", "description", "active_form", "owner")),
)
_TASK = Model(
    "tasks",
    "thread",
    (*_TASK_FIELDS, _ORDINAL, Field("active", ValueType.BOOL)),
    ("id",),
    indexes=(Index(("active", "ordinal")), Index(("ordinal",), unique=True)),
)
_EDGE_FIELDS = (Field("prerequisite", ValueType.TEXT), Field("dependent", ValueType.TEXT))
_EDGE = Model(
    "dependencies",
    "thread",
    _EDGE_FIELDS,
    ("prerequisite", "dependent"),
    indexes=(Index(("dependent", "prerequisite")),),
    references=tuple(
        Reference((field.name,), _TASK.name, on_delete="cascade") for field in _EDGE_FIELDS
    ),
)
_DEFAULTS = {"version": 0, "next_id": 1, "active_count": 0, "completed_count": 0, "stale_turns": 0}
_COUNTER = Model(
    "counters",
    "thread",
    (_ID, *(Field(name, ValueType.INT) for name in _DEFAULTS)),
    ("id",),
)
_COUNTER_KEY = ("board",)
_TASK_COLUMNS = ", ".join(field.name for field in _TASK_FIELDS)
_ACTIVE = Query(
    "active_tasks",
    "thread",
    f"SELECT {_TASK_COLUMNS}, ordinal FROM tasks WHERE active=1",
    (*_TASK_FIELDS, _ORDINAL),
    order=("ordinal",),
)
_COMPLETED = Query(
    "completed_tasks",
    "thread",
    f"SELECT {_TASK_COLUMNS}, ordinal FROM tasks WHERE active=0 AND ordinal>:after",
    (*_TASK_FIELDS, _ORDINAL),
    order=("ordinal",),
)
_ACTIVE_EDGES = Query(
    "active_dependencies",
    "thread",
    "SELECT e.prerequisite, e.dependent, p.status FROM tasks d "
    "JOIN dependencies e ON e.dependent=d.id JOIN tasks p ON p.id=e.prerequisite "
    "WHERE d.active=1",
    (*_EDGE_FIELDS, _STATUS),
    order=("prerequisite", "dependent"),
)
_INCIDENT = Query(
    "incident_dependencies",
    "thread",
    "SELECT prerequisite, dependent FROM dependencies WHERE prerequisite=:id OR dependent=:id",
    _EDGE_FIELDS,
    order=("prerequisite", "dependent"),
)
_REACH = Query(
    "dependency_reachable",
    "thread",
    "WITH RECURSIVE reach(id) AS (SELECT dependent FROM dependencies WHERE prerequisite=:start "
    "UNION SELECT e.dependent FROM dependencies e JOIN reach r ON e.prerequisite=r.id) "
    "SELECT id FROM reach WHERE id=:end LIMIT 1",
    (_ID,),
)
_BLOCKER = Query(
    "open_prerequisite",
    "thread",
    "SELECT p.id FROM dependencies e JOIN tasks p ON p.id=e.prerequisite "
    "WHERE e.dependent=:id AND p.active=1 LIMIT 1",
    (_ID,),
)
_ACTIVE_DEPENDENT = Query(
    "running_dependent",
    "thread",
    "SELECT t.id FROM dependencies e JOIN tasks t ON t.id=e.dependent "
    "WHERE e.prerequisite=:id AND t.status='in_progress' LIMIT 1",
    (_ID,),
)
FORK_RECORDS = tuple((model, select_records(model)) for model in (_TASK, _EDGE, _COUNTER))
SCHEMA = OwnerSchema(
    "todolist",
    1,
    (_TASK, _EDGE, _COUNTER),
    (
        _ACTIVE,
        _COMPLETED,
        _ACTIVE_EDGES,
        _INCIDENT,
        _REACH,
        _BLOCKER,
        _ACTIVE_DEPENDENT,
        *(query for _, query in FORK_RECORDS),
    ),
)
_PAGE_BYTES = 4 * 1024 * 1024


def _task(row) -> Task:
    return Task.model_validate({field.name: row[field.name] for field in _TASK_FIELDS})


def _edge(row) -> DependencyEdge:
    return DependencyEdge(prerequisite=row["prerequisite"], dependent=row["dependent"])


def _rows(tx, query, params):
    cursor = None
    while True:
        page = tx.page(query, params, PageRequest(200, _PAGE_BYTES, cursor))
        yield from page.rows
        if page.next is None:
            return
        cursor = page.next


def _missing(identity: str) -> TaskValidationError:
    return TaskValidationError("task_not_found", f"Unknown task: #{identity}")


def _blocked(identity: str, prerequisite: str) -> TaskValidationError:
    return TaskValidationError("blocked", f"Task #{identity} is blocked by #{prerequisite}")


def _change_dependencies(tx, additions, removals):
    for edge in removals:
        tx.delete(_EDGE, (edge.prerequisite, edge.dependent))
    for edge in additions:
        before, after = edge.prerequisite, edge.dependent
        if before == after:
            raise TaskValidationError("invalid_task_dependency", "A task cannot depend on itself")
        if tx.get(_EDGE, (before, after)) is not None:
            continue
        prerequisite = tx.get(_TASK, (before,))
        dependent = tx.get(_TASK, (after,))
        if prerequisite is None or dependent is None:
            raise _missing(before if prerequisite is None else after)
        if tx.one(_REACH, {"start": after, "end": before}) is not None:
            raise TaskValidationError(
                "invalid_task_dependency", "Task dependencies must be acyclic"
            )
        if dependent["status"] == "in_progress" and prerequisite["active"]:
            raise _blocked(after, before)
        tx.insert(_EDGE, {"prerequisite": before, "dependent": after})


class TaskStorage:
    def __init__(self, data: ScopedStore, thread: ThreadRepository) -> None:
        self._data = data
        self._thread = thread

    async def version(self) -> int:
        row = await run_file_io(self._data.read, lambda tx: tx.get(_COUNTER, _COUNTER_KEY))
        return row["version"] if row else 0

    async def load(self) -> TaskList:
        def read(tx):
            counters = tx.get(_COUNTER, _COUNTER_KEY)
            if counters is None:
                return TaskList()
            tasks = tuple(_task(row) for row in _rows(tx, _ACTIVE, {}))
            edges = tuple(_rows(tx, _ACTIVE_EDGES, {}))
            return TaskList(
                version=counters["version"],
                next_id=counters["next_id"],
                tasks=tasks,
                edges=tuple(_edge(row) for row in edges),
                completed_prerequisites=tuple(
                    sorted({row["prerequisite"] for row in edges if row["status"] == "completed"})
                ),
                completed_count=counters["completed_count"],
            )

        return await run_file_io(self._data.read, read)

    async def creation_target(self, preferred: str | None) -> tuple[str, int]:
        def read(tx):
            counters = tx.get(_COUNTER, _COUNTER_KEY) or _DEFAULTS
            if preferred is not None:
                return preferred, counters["version"]
            candidate = counters["next_id"]
            while tx.get(_TASK, (str(candidate),)) is not None:
                candidate += 1
            return str(candidate), counters["version"]

        return await run_file_io(self._data.read, read)

    async def get(self, identity):
        def read(tx):
            row = tx.get(_TASK, (identity,))
            if row is None:
                return None
            edges = tuple(_edge(edge) for edge in _rows(tx, _INCIDENT, {"id": identity}))
            return _task(row), edges, tx.get(_COUNTER, _COUNTER_KEY)["version"]

        return await run_file_io(self._data.read, read)

    async def completed_page(self, after=0, limit=100):
        if after < 0 or not 1 <= limit <= 400:
            raise ValueError("after must be nonnegative and limit must be between 1 and 400")

        def read(tx):
            page = tx.page(_COMPLETED, {"after": after}, PageRequest(limit, _PAGE_BYTES))
            return tuple(_task(row) for row in page.rows), page.rows[-1][
                "ordinal"
            ] if page.next else None

        return await run_file_io(self._data.read, read)

    async def change(
        self,
        *,
        expected_version,
        task=None,
        delete=None,
        additions=(),
        removals=(),
        max_tasks,
        create=False,
    ):
        identity = delete if delete is not None else task.id

        def write(tx):
            counter = tx.get(_COUNTER, _COUNTER_KEY)
            values = {key: counter[key] for key in _DEFAULTS} if counter else dict(_DEFAULTS)
            if values["version"] != expected_version:
                raise TaskValidationError(
                    "task_version_conflict", "Task board changed during this operation"
                )
            existing = tx.get(_TASK, (identity,))
            if create and existing is not None:
                raise TaskValidationError("duplicate_task", f"Task #{identity} already exists")
            if not create and existing is None:
                raise _missing(identity)

            was_active = bool(existing and existing["active"])
            active = task is not None and task.status != "completed"
            values["active_count"] += int(active) - int(was_active)
            values["completed_count"] += int(task is not None and not active) - int(
                existing is not None and not was_active
            )
            if values["active_count"] > max_tasks and active and not was_active:
                raise TaskValidationError(
                    "task_limit", f"A task list must not exceed {max_tasks} active tasks"
                )

            if delete is not None:
                tx.delete(_TASK, (identity,))
            else:
                fields = task.model_dump()
                fields.pop("id")
                fields["active"] = active
                if create:
                    tx.insert(_TASK, {"id": identity, "ordinal": values["next_id"], **fields})
                    values["next_id"] += 1
                else:
                    tx.update(_TASK, (identity,), fields)
                _change_dependencies(tx, additions, removals)
                if task.status == "in_progress" or (not active and (was_active or create)):
                    blocker = tx.one(_BLOCKER, {"id": identity})
                    if blocker is not None:
                        raise _blocked(identity, blocker["id"])
                if existing is not None and not was_active and active:
                    running = tx.one(_ACTIVE_DEPENDENT, {"id": identity})
                    if running is not None:
                        raise _blocked(running["id"], identity)
            values.update(version=expected_version + 1, stale_turns=0)
            if counter is None:
                tx.insert(_COUNTER, {"id": _COUNTER_KEY[0], **values})
            else:
                tx.update(_COUNTER, _COUNTER_KEY, values)

        await self._thread.ensure()
        await run_file_io(self._data.write, write)

    async def tick_reminder(self, threshold: int) -> bool:
        def write(tx):
            row = tx.get(_COUNTER, _COUNTER_KEY)
            if row is None or row["active_count"] == 0:
                return False
            turns = row["stale_turns"] + 1
            due = turns >= threshold
            tx.update(_COUNTER, _COUNTER_KEY, {"stale_turns": 0 if due else turns})
            return due

        if not await run_file_io(self._data.read, lambda tx: tx.get(_COUNTER, _COUNTER_KEY)):
            return False
        return await run_file_io(self._data.write, write)
