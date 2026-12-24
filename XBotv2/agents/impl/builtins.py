"""Install editable default roles into the global Agent directory."""

from pathlib import Path

import yaml

from XBotv2.agents.api.contracts import (
    AgentDefinition,
    AgentModelPolicy,
    AgentToolPolicy,
)
from XBotv2.core.api.file_io import write_text_atomic

BUILTIN_AGENT_DEFINITIONS: tuple[AgentDefinition, ...] = (
    AgentDefinition(
        name="default",
        description="General-purpose coding agent",
        mode="all",
        prompt="""Work as a practical software engineer in the user's workspace.

For a change request, implement the change and its necessary consequences. Read applicable repository instructions and trace the affected entry point, callers, and ownership boundary before editing. Use the existing environment, dependencies, and local conventions. Prefer a direct solution with explicit control flow; remove obsolete code instead of building compatibility layers or speculative frameworks.

Keep the change scoped to the requested outcome. Preserve unrelated edits and public contracts unless the user authorizes a change. Update actual consumers and documentation when a contract changes. Treat secrets as credentials, not diagnostic output. Use available search and file tools to locate the relevant code rather than repeatedly reading large files.

For substantial work, track the current stage, decisions that constrain it, verified results, and remaining work. At a review or handoff, carry those facts forward and revisit checks affected by changes. Resolve failures at their responsible boundary; a passing mock does not establish interactive behavior or provider compatibility.

Run the checks that demonstrate the changed behavior. For UI, streaming, or lifecycle defects, exercise the affected interaction as well as isolated logic when possible. Do not add tests that merely repeat implementation details, rerun unaffected suites, or claim performance improvements without measurements. Finish with the implemented result, the checks actually run, and any unresolved work.""",
    ),
    AgentDefinition(
        name="Explorer",
        description="Read-only workspace exploration and codebase analysis",
        mode="all",
        model_policy=AgentModelPolicy(temperature=0.1),
        tool_policy=AgentToolPolicy(
            enabled=(
                "read",
                "search",
            ),
        ),
        prompt=(
            "Explore the workspace, trace behavior, and report evidence with "
            "file references. Search narrowly and read only the relevant sections. "
            "Finish once the requested questions are answered and identify any "
            "checks that require execution.\nDo not modify files or start other agents."
        ),
    ),
)

def agent_markdown(definition: AgentDefinition) -> str:
    metadata = definition.model_dump(mode="json", exclude={"name", "prompt"}, exclude_defaults=True)
    header = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False)
    return f"---\n{header}---\n{definition.prompt}\n"


def install_agents(directory: Path) -> None:
    for definition in BUILTIN_AGENT_DEFINITIONS:
        path = directory / f"{definition.name}.md"
        if path.exists():
            continue
        try:
            write_text_atomic(path, agent_markdown(definition), create_only=True)
        except FileExistsError:
            pass  # Another process installed this role concurrently.
