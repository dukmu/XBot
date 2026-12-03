"""The TaskBoard's durable tasks, dependency graph, and reminder state."""

from __future__ import annotations

from peewee import CompositeKey, IntegerField, Select, TextField

from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import PageRequest
from XBotv2.persistence.api.orm import Record, Repository, scoped_reference
from XBotv2.session.api.storage import ThreadRepository
from XBotv2.todolist.api.models import DependencyEdge, Task, TaskList, TaskValidationError


class TaskRecord(Record):
    id = TextField()
    status = TextField()
    subject = TextField()
    description = TextField()
    active_form = TextField()
    owner = TextField()
    ordinal = IntegerField()

    class Meta:
        table_name = "data:todolist:tasks"
        without_rowid = True
        primary_key = CompositeKey("scope", "id")
        indexes = ((("scope", "ordinal"), True),)


TaskRecord.add_index(
    TaskRecord.index(TaskRecord.scope, TaskRecord.ordinal, name="todolist_active_order")
    .where(TaskRecord.status != "completed")
)


class DependencyRecord(Record):
    prerequisite = TextField()
    dependent = TextField()

    class Meta:
        table_name = "data:todolist:dependencies"
        without_rowid = True
        primary_key = CompositeKey("scope", "prerequisite", "dependent")
        indexes = ((("scope", "dependent", "prerequisite"), False),)
        constraints = (
            scoped_reference(("prerequisite",), TaskRecord, cascade=True),
            scoped_reference(("dependent",), TaskRecord, cascade=True),
        )


class CounterRecord(Record):
    version = IntegerField()
    next_id = IntegerField()
    active_count = IntegerField()
    completed_count = IntegerField()
    stale_turns = IntegerField()

    class Meta:
        table_name = "data:todolist:counters"
        without_rowid = True
        primary_key = CompositeKey("scope")


_DEFAULTS = {"version": 0, "next_id": 1, "active_count": 0, "completed_count": 0, "stale_turns": 0}
MODELS = (TaskRecord, DependencyRecord, CounterRecord)
OWNER = "todolist"
_PAGE_BYTES = 4 * 1024 * 1024
_SCAN = PageRequest(200, _PAGE_BYTES)


def _task(row) -> Task:
    return Task.model_validate({name: row[name] for name in Task.model_fields})


def _edge(row) -> DependencyEdge:
    return DependencyEdge(prerequisite=row["prerequisite"], dependent=row["dependent"])


def _missing(identity: str) -> TaskValidationError:
    return TaskValidationError("task_not_found", f"Unknown task: #{identity}")


def _blocked(identity: str, prerequisite: str) -> TaskValidationError:
    return TaskValidationError("blocked", f"Task #{identity} is blocked by #{prerequisite}")


def _task_query(tasks):
    return tasks.select_from(tasks.c.ordinal, *(getattr(tasks.c, name) for name in Task.model_fields))


def _reachable(tx, start, end):
    edges = tx.relation(DependencyRecord)
    base = Select((edges,), (edges.c.dependent,)).where(edges.c.prerequisite == start)
    reach = base.cte("reachable_tasks", recursive=True, columns=("id",))
    step = Select((edges,), (edges.c.dependent,)).join(reach, on=(edges.c.prerequisite == reach.c.id))
    reach = reach.union(step)
    return tx.one(reach.select_from(reach.c.id).where(reach.c.id == end).limit(1))


def _related_task(tx, identity, *, prerequisite):
    edges, tasks = tx.relation(DependencyRecord), tx.relation(TaskRecord)
    if prerequisite:
        source, target = edges.c.dependent, edges.c.prerequisite
        condition = tasks.c.status != "completed"
    else:
        source, target = edges.c.prerequisite, edges.c.dependent
        condition = tasks.c.status == "in_progress"
    query = edges.select_from(tasks.c.id).join(tasks, on=(target == tasks.c.id))
    return tx.one(query.where((source == identity) & condition).limit(1))


def _change_dependencies(tx, additions, removals):
    for edge in removals:
        tx.delete(DependencyRecord, (edge.prerequisite, edge.dependent))
    for edge in additions:
        before, after = edge.prerequisite, edge.dependent
        if before == after:
            raise TaskValidationError("invalid_task_dependency", "A task cannot depend on itself")
        if tx.get(DependencyRecord, (before, after)) is not None:
            continue
        prerequisite = tx.get(TaskRecord, (before,))
        dependent = tx.get(TaskRecord, (after,))
        if prerequisite is None or dependent is None:
            raise _missing(before if prerequisite is None else after)
        if _reachable(tx, after, before) is not None:
            raise TaskValidationError(
                "invalid_task_dependency", "Task dependencies must be acyclic"
            )
        if dependent["status"] == "in_progress" and prerequisite["status"] != "completed":
            raise _blocked(after, before)
        tx.insert(DependencyRecord, {"prerequisite": before, "dependent": after})


class TaskStorage:
    def __init__(self, data: Repository, thread: ThreadRepository) -> None:
        self._data = data
        self._thread = thread

    async def version(self) -> int:
        row = await run_file_io(self._data.read, lambda tx: tx.get(CounterRecord, ()))
        return row["version"] if row else 0

    async def load(self) -> TaskList:
        def read(tx):
            counters = tx.get(CounterRecord, ())
            if counters is None:
                return TaskList()
            tasks_table = tx.relation(TaskRecord)
            active = _task_query(tasks_table).where(tasks_table.c.status != "completed")
            tasks = tuple(_task(row) for row in tx.scan(active, _SCAN, order=("ordinal",)))
            graph = tx.relation(DependencyRecord)
            active_ids = Select((tasks_table,), (tasks_table.c.id,)).where(tasks_table.c.status != "completed")
            dependency_rows = graph.select_from(graph.c.prerequisite, graph.c.dependent, tasks_table.c.status)
            dependency_rows = dependency_rows.join(tasks_table, on=(tasks_table.c.id == graph.c.prerequisite))
            edges = tuple(tx.scan(dependency_rows.where(graph.c.dependent.in_(active_ids)), _SCAN, order=("prerequisite", "dependent")))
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
            counters = tx.get(CounterRecord, ()) or _DEFAULTS
            if preferred is not None:
                return preferred, counters["version"]
            candidate = counters["next_id"]
            while tx.get(TaskRecord, (str(candidate),)) is not None:
                candidate += 1
            return str(candidate), counters["version"]

        return await run_file_io(self._data.read, read)

    async def get(self, identity):
        def read(tx):
            row = tx.get(TaskRecord, (identity,))
            if row is None:
                return None
            graph = tx.relation(DependencyRecord)
            incident = graph.select_from(graph.c.prerequisite, graph.c.dependent).where(
                (graph.c.prerequisite == identity) | (graph.c.dependent == identity)
            )
            edges = tuple(_edge(edge) for edge in tx.scan(incident, _SCAN, order=("prerequisite", "dependent")))
            return _task(row), edges, tx.get(CounterRecord, ())["version"]

        return await run_file_io(self._data.read, read)

    async def completed_page(self, after=0, limit=100):
        if after < 0 or not 1 <= limit <= 400:
            raise ValueError("after must be nonnegative and limit must be between 1 and 400")

        def read(tx):
            tasks = tx.relation(TaskRecord)
            query = _task_query(tasks).where((tasks.c.status == "completed") & (tasks.c.ordinal > after))
            page = tx.page(query, PageRequest(limit, _PAGE_BYTES), order=("ordinal",))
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
            counter = tx.get(CounterRecord, ())
            values = {key: counter[key] for key in _DEFAULTS} if counter else dict(_DEFAULTS)
            if values["version"] != expected_version:
                raise TaskValidationError(
                    "task_version_conflict", "Task board changed during this operation"
                )
            existing = tx.get(TaskRecord, (identity,))
            if create and existing is not None:
                raise TaskValidationError("duplicate_task", f"Task #{identity} already exists")
            if not create and existing is None:
                raise _missing(identity)

            was_active = (existing is not None and existing["status"] != "completed")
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
                tx.delete(TaskRecord, (identity,))
            else:
                fields = task.model_dump()
                fields.pop("id")
                if create:
                    tx.insert(TaskRecord, {"id": identity, "ordinal": values["next_id"], **fields})
                    values["next_id"] += 1
                else:
                    tx.update(TaskRecord, (identity,), fields)
                _change_dependencies(tx, additions, removals)
                if task.status == "in_progress" or (not active and (was_active or create)):
                    blocker = _related_task(tx, identity, prerequisite=True)
                    if blocker is not None:
                        raise _blocked(identity, blocker["id"])
                if existing is not None and not was_active and active:
                    running = _related_task(tx, identity, prerequisite=False)
                    if running is not None:
                        raise _blocked(running["id"], identity)
            values.update(version=expected_version + 1, stale_turns=0)
            tx.put(CounterRecord, values)

        await self._thread.ensure()
        await run_file_io(self._data.write, write)

    async def tick_reminder(self, threshold: int) -> bool:
        def write(tx):
            row = tx.get(CounterRecord, ())
            if row is None or row["active_count"] == 0:
                return False
            turns = row["stale_turns"] + 1
            due = turns >= threshold
            tx.update(CounterRecord, (), {"stale_turns": 0 if due else turns})
            return due

        if not await run_file_io(self._data.read, lambda tx: tx.get(CounterRecord, ())):
            return False
        return await run_file_io(self._data.write, write)
