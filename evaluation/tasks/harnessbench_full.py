from __future__ import annotations

import os
from pathlib import Path

from inspect_ai import Task, task
from xbot_eval.adapters import get_adapter
from xbot_eval.harnessbench import load_cases, workspace_oracle

REPO_ROOT = Path(__file__).resolve().parents[2]
CASES = REPO_ROOT / "evaluation" / "cases" / "harnessbench"
TASK_IDS = {path.name for path in CASES.iterdir() if path.is_dir() and path.name[:3].isdigit()}


@task
def harnessbench_full() -> Task:
    """Run all locally bundled HarnessBench tasks through one Agent framework."""
    adapter_name = os.environ.get("XBOT_EVAL_ADAPTER", "xbot")
    adapter = get_adapter(adapter_name)
    dataset = load_cases(CASES, TASK_IDS)
    if os.getenv("HARNESSBENCH_SKIP_PROCESS_GRADE", "").lower() not in {"1", "true", "yes"}:
        for sample in dataset:
            sample.metadata["process_grading"] = True
    return Task(
        dataset=dataset,
        solver=adapter.solver(),
        scorer=workspace_oracle(),
        sandbox="local",
        continue_on_fail=True,
        tags=[adapter_name, "harnessbench", "full"],
        metadata={
            "adapter": "inspect-agent-bridge",
            "agent_adapter": adapter_name,
        },
    )
