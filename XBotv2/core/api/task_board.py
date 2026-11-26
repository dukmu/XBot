"""Portable task board records shared by the native runtimes."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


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


class TaskBoardChange(BaseModel):
    expected_revision: int = Field(ge=0, strict=True)
    create: bool = False
    task: Task | None = None
    remove: str | None = None
    additions: tuple[DependencyEdge, ...] = ()
    removals: tuple[DependencyEdge, ...] = ()
    model_config = ConfigDict(extra="forbid", frozen=True)
