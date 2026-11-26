"""Replay the portable task board edits in the shared session journal."""

from bisect import bisect, insort
from collections.abc import Callable
from dataclasses import dataclass

from XBotv2.core.api.task_board import DependencyEdge, Task, TaskBoardChange
from xcore.api.services import ServiceKey


class TaskBoardError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class SharedTaskBoard:
    def __init__(self) -> None:
        self.revision = 0
        self.next_id = 1
        self._rows: dict[str, tuple[int, Task]] = {}
        self._active: dict[str, tuple[int, Task]] = {}
        self._completed: list[tuple[int, str]] = []
        self._edges: set[DependencyEdge] = set()

    @property
    def active_count(self) -> int:
        return len(self._active)

    @property
    def completed_count(self) -> int:
        return len(self._rows) - len(self._active)

    def active(self) -> tuple[tuple[Task, ...], tuple[DependencyEdge, ...]]:
        tasks = tuple(task for _, task in sorted(self._active.values(), key=lambda row: row[0]))
        return tasks, self._sorted_edges(self._edges)

    @staticmethod
    def _sorted_edges(edges) -> tuple[DependencyEdge, ...]:
        return tuple(sorted(edges, key=lambda edge: (edge.prerequisite, edge.dependent)))

    def get(self, identity: str) -> tuple[Task, tuple[DependencyEdge, ...]] | None:
        row = self._rows.get(identity)
        if row is None:
            return None
        return row[1], self._sorted_edges(
            edge for edge in self._edges if identity in (edge.prerequisite, edge.dependent)
        )

    def completed_page(self, after: int, limit: int) -> tuple[tuple[Task, ...], int | None]:
        first = bisect(self._completed, after, key=lambda row: row[0])
        page = self._completed[first : first + limit]
        return tuple(self._rows[key][1] for _, key in page), page[-1][0] if len(
            page
        ) == limit else None

    def validate(self, change: TaskBoardChange) -> set[DependencyEdge]:
        if change.expected_revision != self.revision:
            raise TaskBoardError("task_conflict", "Task board revision changed")
        task = change.task
        if task is None:
            identity = change.remove
            if not identity or change.create or change.additions or change.removals:
                raise TaskBoardError("invalid_task", "Invalid task removal")
            if identity not in self._rows:
                raise TaskBoardError("task_not_found", f"Unknown task: #{identity}")
            return {
                edge for edge in self._edges if identity not in (edge.prerequisite, edge.dependent)
            }
        if change.remove is not None:
            raise TaskBoardError("invalid_task", "An edit must update or remove one task")
        identity = task.id
        if change.create and identity in self._rows:
            raise TaskBoardError("duplicate_task", f"Task #{identity} already exists")
        if not change.create and identity not in self._rows:
            raise TaskBoardError("task_not_found", f"Unknown task: #{identity}")
        if change.create and task.status != "pending":
            raise TaskBoardError("invalid_task", "A new task must be pending")

        additions, removals = set(change.additions), set(change.removals)
        if additions & removals or any(
            identity not in (edge.prerequisite, edge.dependent) for edge in additions | removals
        ):
            raise TaskBoardError("invalid_task_dependency", "Invalid task dependency edit")
        active = {key: row[1].status for key, row in self._active.items()}
        if task.status != "completed":
            active[identity] = task.status
        for edge in additions:
            if edge.prerequisite == edge.dependent:
                raise TaskBoardError("invalid_task_dependency", "A task cannot depend on itself")
            if edge.prerequisite not in active or edge.dependent not in active:
                raise TaskBoardError("invalid_task_dependency", "Both tasks must be active")
        edges = (self._edges - removals) | additions
        if task.status == "completed":
            if waiting := next(
                (edge.prerequisite for edge in edges if edge.dependent == identity), None
            ):
                raise TaskBoardError("blocked", f"Task #{identity} is blocked by #{waiting}")
            edges = {edge for edge in edges if edge.prerequisite != identity}
        if not edges:
            return edges

        outgoing: dict[str, list[str]] = {}
        received = dict.fromkeys(active, 0)
        for edge in edges:
            if active[edge.dependent] == "in_progress":
                raise TaskBoardError(
                    "blocked", f"Task #{edge.dependent} is blocked by #{edge.prerequisite}"
                )
            outgoing.setdefault(edge.prerequisite, []).append(edge.dependent)
            received[edge.dependent] += 1
        ready = [identity for identity, count in received.items() if count == 0]
        visited = 0
        while ready:
            visited += 1
            for dependent in outgoing.get(ready.pop(), ()):
                received[dependent] -= 1
                if received[dependent] == 0:
                    ready.append(dependent)
        if visited != len(active):
            raise TaskBoardError("invalid_task_dependency", "Task dependencies must be acyclic")
        return edges

    def apply(self, change: TaskBoardChange) -> None:
        self._edges = self.validate(change)
        if task := change.task:
            previous = self._rows.get(task.id)
            ordinal = self.next_id if change.create else self._rows[task.id][0]
            self._rows[task.id] = (ordinal, task)
            if task.status == "completed":
                self._active.pop(task.id, None)
                if previous is None or previous[1].status != "completed":
                    insort(self._completed, (ordinal, task.id))
            else:
                if previous is not None and previous[1].status == "completed":
                    self._completed.remove((ordinal, task.id))
                self._active[task.id] = (ordinal, task)
            if change.create:
                self.next_id += 1
        else:
            self._active.pop(change.remove, None)
            ordinal, task = self._rows.pop(change.remove)
            if task.status == "completed":
                self._completed.remove((ordinal, task.id))
        self.revision += 1


@dataclass(frozen=True, slots=True)
class TaskBoardJournal:
    scope: tuple[str, str]
    board: SharedTaskBoard
    record: Callable[[TaskBoardChange], None]


SHARED_TASK_BOARD = ServiceKey[TaskBoardJournal]("todolist.shared_board")
