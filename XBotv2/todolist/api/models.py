"""Canonical task-list state and operations."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Literal

TaskStatus = Literal["pending", "in_progress", "completed"]


class Task(BaseModel):
    id: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    description: str = ""
    active_form: str = Field(default="", alias="activeForm")
    owner: str = ""
    status: TaskStatus = "pending"
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    def display_label(self) -> str:
        return (
            self.active_form if self.status == "in_progress" and self.active_form else self.subject
        )


class DependencyEdge(BaseModel):
    prerequisite: str = Field(min_length=1)
    dependent: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid", frozen=True)


class TaskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_tasks: int = Field(default=50, ge=1)
    max_subject_chars: int = Field(default=500, ge=1)
    max_description_chars: int = Field(default=2_000, ge=1)
    max_active_form_chars: int = Field(default=200, ge=1)
    reminder_after_turns: int = Field(default=3, ge=1)
    verification_nudge: bool = True


class TaskValidationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class TaskBoard(BaseModel):
    tasks: tuple[Task, ...]
    edges: tuple[DependencyEdge, ...]


class TaskList(BaseModel):
    version: int = Field(default=0, ge=0)
    next_id: int = Field(default=1, ge=1)
    tasks: tuple[Task, ...] = ()
    edges: tuple[DependencyEdge, ...] = ()
    completed_prerequisites: tuple[str, ...] = ()
    completed_count: int = Field(default=0, ge=0)
    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="after")
    def _validate_graph(self) -> "TaskList":
        ids = [task.id for task in self.tasks]
        if len(ids) != len(set(ids)):
            raise ValueError("Task ids must be unique")
        known = set(ids) | set(self.completed_prerequisites)
        edge_keys = {(edge.prerequisite, edge.dependent) for edge in self.edges}
        if len(edge_keys) != len(self.edges):
            raise ValueError("Dependency edges must be unique")
        for edge in self.edges:
            if edge.prerequisite == edge.dependent:
                raise ValueError("A task cannot depend on itself")
            if edge.prerequisite not in known or edge.dependent not in known:
                raise ValueError("Dependency edges must reference existing tasks")
        if _has_cycle(self.edges):
            raise ValueError("Task dependencies must be acyclic")
        return self

    def find(self, task_id: str) -> Task | None:
        return next((task for task in self.tasks if task.id == task_id), None)

    def active_board(self) -> TaskBoard:
        return TaskBoard(
            tasks=self.tasks,
            edges=tuple(
                edge for edge in self.edges if edge.prerequisite not in self.completed_prerequisites
            ),
        )

    def prerequisites(self, task_id: str) -> tuple[str, ...]:
        return _sort_ids(edge.prerequisite for edge in self.edges if edge.dependent == task_id)

    def dependents(self, task_id: str) -> tuple[str, ...]:
        return _sort_ids(edge.dependent for edge in self.edges if edge.prerequisite == task_id)


def _has_cycle(edges: Sequence[DependencyEdge]) -> bool:
    graph: dict[str, set[str]] = {}
    for edge in edges:
        graph.setdefault(edge.prerequisite, set()).add(edge.dependent)
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        if any(visit(next_node) for next_node in graph.get(node, ())):
            return True
        visiting.remove(node)
        visited.add(node)
        return False

    return any(visit(node) for node in graph)


def _sort_ids(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(
        sorted(
            set(values),
            key=lambda value: (not value.isdigit(), int(value) if value.isdigit() else value),
        )
    )
