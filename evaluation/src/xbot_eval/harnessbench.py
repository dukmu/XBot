from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from functools import cache
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

from harnessbench.grading.process_grade import compute_scoring
from harnessbench.models import TaskSpec
from harnessbench.tasks import load_hooks, load_tasks
from inspect_ai.dataset import Sample
from inspect_ai.event import SampleLimitEvent
from inspect_ai.log import transcript
from inspect_ai.scorer import Score, Scorer, Target, mean, scorer, stderr
from inspect_ai.solver import TaskState
from inspect_ai.util import sandbox


def load_cases(
    root: Path,
    task_ids: set[str] | None = None,
) -> list[Sample]:
    """Load HarnessBench task assets into Inspect samples."""
    return [
        _sample(task)
        for task_id, task in _tasks(root.resolve()).items()
        if task_ids is None or task_id in task_ids
    ]


@cache
def _tasks(root: Path) -> dict[str, TaskSpec]:
    return load_tasks(root)


def _sample(task: TaskSpec) -> Sample:
    if task.task_dir is None:
        raise ValueError(f"HarnessBench task has no directory: {task.task_id}")
    prompt_names = task.prompt_files or [task.prompt_file]
    prompts = [
        (task.task_dir / name).read_text(encoding="utf-8")
        for name in prompt_names
    ]
    fixtures = task.task_dir / task.fixtures_dir
    files = {"workspace": str(fixtures.resolve())} if fixtures.is_dir() else {}
    return Sample(
        id=task.task_id,
        input=prompts[0],
        files=files,
        setup="mkdir -p workspace/in workspace/out workspace/out/tmp",
        metadata={
            "case_dir": str(task.task_dir),
            "followups": prompts[1:],
            "prompt_names": prompt_names,
            "task_tags": task.tags,
            "task_title": task.title,
            "timeout_sec": task.timeout_sec,
            "workspace_dir": "workspace",
        },
    )


@scorer(metrics=[mean(), stderr()])
def workspace_oracle() -> Scorer:
    """Grade the workspace and, for recorded samples, the official process trace."""

    async def score(state: TaskState, _target: Target) -> Score:
        if any(
            isinstance(event, SampleLimitEvent) and event.type == "time"
            for event in transcript().events
        ):
            raise RuntimeError("HarnessBench sample exceeded its time limit")
        result = await sandbox().exec(["pwd"])
        if not result.success:
            return Score(value=0, explanation=result.stderr)
        case_dir = Path(state.metadata["case_dir"])
        workspace = Path(result.stdout.strip()) / state.metadata.get(
            "workspace_dir", ""
        )
        outcome = await asyncio.to_thread(
            _oracle(case_dir).score_workspace,
            workspace,
        )
        value = float(outcome.get("outcome_score", outcome.get("score", 0)))
        metadata = {"oracle": outcome}
        if state.metadata.get("process_grading"):
            task = _tasks(case_dir.parent.resolve())[case_dir.name]
            grading = await asyncio.to_thread(compute_scoring, task, workspace.parent, outcome)
            trace = Path(os.environ["XBOT_EVAL_RESULTS"]) / state.metadata["trace_dir"]
            metadata["scoring"] = grading
            (trace / "score.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2))
            if grading["process_score"] is None:
                rubric = grading["rubric"]
                reason = grading["proxy_trace_error"] or rubric.get("reason") or rubric.get("parse_error")
                raise RuntimeError(f"HarnessBench process grading failed ({reason or 'missing scores'}). See {trace}/score.json")
            if ("quality_rubric_meta" in outcome and grading["oracle_quality"] is None
                and not outcome["quality_rubric_meta"].get("skipped")):
                raise RuntimeError(f"HarnessBench quality grading failed. See {trace}/score.json")
            value = grading["combined_score"]
        elif case_dir.name == "xbot-background-shell":
            process = _background_process_checks(state)
            value = value * 0.8 + process["score"] * 0.2
            outcome["process_checks"] = process["checks"]
        return Score(
            value=value,
            explanation=str(outcome.get("grade") or outcome.get("level") or ""),
            metadata=metadata,
        )

    return score


def _oracle(case_dir: Path) -> ModuleType:
    path = case_dir / "oracle_grade.py"
    spec = importlib.util.spec_from_file_location(
        f"xbot_eval_oracle_{case_dir.name.replace('-', '_')}",
        path,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load oracle: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HarnessBenchRuntime:
    """Run one task's official lifecycle hooks around its ACP turns."""

    def __init__(
        self,
        case_dir: Path,
        sandbox_root: Path,
        workspace: Path,
    ) -> None:
        self.case_dir = case_dir
        self.sandbox_root = sandbox_root
        self.workspace = workspace
        self.task = _tasks(case_dir.parent.resolve())[case_dir.name]
        self.prompt_names = self.task.prompt_files or [self.task.prompt_file]
        self.hooks = load_hooks(self.task)
        self.state: dict[str, Any] = {}

    def prepare(self) -> dict[str, str]:
        self.workspace.joinpath("in").mkdir(parents=True, exist_ok=True)
        self.workspace.joinpath("out").mkdir(parents=True, exist_ok=True)
        callback = getattr(self.hooks, "prepare_runtime", None)
        if callable(callback):
            prepared = callback(self._context())
            if isinstance(prepared, dict):
                self.state.update(prepared)
        return self.variables

    def after_round(
        self,
        round_index: int,
        session_id: str,
        output: str,
    ) -> None:
        callback = getattr(self.hooks, "after_round", None)
        if not callable(callback):
            return
        context = self._context()
        context.update({
            "session_id": session_id,
            "round_index": round_index,
            "prompt_name": self.prompt_names[round_index],
        })
        updated = callback(
            context,
            self.state,
            SimpleNamespace(ok=True, stdout=output, stderr="", metadata={}),
        )
        if isinstance(updated, dict):
            self.state.update(updated)

    def cleanup(self) -> None:
        callback = getattr(self.hooks, "cleanup_runtime", None)
        if callable(callback):
            callback(self._context(), self.state)

    @property
    def variables(self) -> dict[str, str]:
        return {
            key: value
            for key, value in self.state.items()
            if isinstance(value, str)
        }

    def render(self, prompt: str) -> str:
        rendered = prompt.replace("$WORKSPACE", str(self.workspace))
        for key, value in self.variables.items():
            rendered = rendered.replace(f"${key}", value)
        return rendered

    def _context(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "sandbox": self.sandbox_root,
            "workspace": self.workspace,
        }


def _module(path: Path, name: str) -> ModuleType | None:
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _background_process_checks(state: TaskState) -> dict[str, Any]:
    events = state.metadata.get("xbot", {}).get("events", [])
    started = any(
        event.get("title") == "shell"
        and event.get("raw_input", {}).get("background") is True
        for event in events
    )
    completed = any(
        str(event.get("tool_call_id", "")).startswith("task-")
        and event.get("status") == "completed"
        for event in events
    )
    inspected = any(
        event.get("title") == "list_tasks"
        and event.get("raw_input", {}).get("task_id")
        for event in events
    )
    checks = [
        {"id": "background_started", "pass": started},
        {"id": "completion_observed", "pass": completed},
        {"id": "terminal_state_inspected", "pass": inspected},
    ]
    return {
        "score": sum(bool(check["pass"]) for check in checks) / len(checks),
        "checks": checks,
    }
