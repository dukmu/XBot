"""Expose discovered Agent Skills through the tool registry and user input."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from XBotv2.agentloop.api.contracts import TOOLS, HumanInput
from XBotv2.agentloop.api.events import (
    THREAD_INITIALIZED,
    AcceptInput,
    Events,
    OnTurnInput,
    RejectInput,
    ThreadInitialized,
)
from XBotv2.commands.api.contracts import COMMANDS, Command
from XBotv2.core.api.prompts import prompt_container, prompt_element
from XBotv2.core.api.tools import Tool, failed_text, succeeded_text
from XBotv2.loader.api.facets import facet

from .registry import SkillRegistry
from .skill_tool import expand_arguments


class SkillsConfig(BaseModel):
    global_dirs: list[str] = Field(default_factory=list)
    model_config = ConfigDict(extra="forbid")


@facet(inject=(TOOLS,), optional=(COMMANDS,), config=SkillsConfig, supports_subagents=True)
def mount_thread(ctx, config: SkillsConfig):
    registry = SkillRegistry()
    tools = ctx.require(TOOLS)

    async def use_skill(name: str | None = None):
        if name is None:
            return succeeded_text(json.dumps([
                {"name": skill.name, "description": skill.description, "scope": skill.scope}
                for skill in registry.list_skills() if not skill.disable_model_invocation
            ], ensure_ascii=False))
        entry = registry.find(name)
        if entry is None or entry.disable_model_invocation:
            return failed_text("skill_failed", f"Skill unavailable to the model: {name}")
        skill = registry.load_skill(name)
        if skill is None or skill.disable_model_invocation:
            return failed_text("skill_failed", f"Skill unavailable to the model: {name}")
        return succeeded_text(json.dumps(skill.to_model(), ensure_ascii=False))

    tools.register(Tool(
        name="skill",
        description="List available skills or load one by name. Resolve supporting files relative to its SKILL.md path.",
        function=use_skill,
        parameters={"type": "object", "properties": {"name": {"type": "string"}},
                    "additionalProperties": False},
        disclosure_group="skills",
    ), owner=ctx)

    async def discover(event: ThreadInitialized) -> None:
        registry.discover(Path(event.session.workspace_root or Path.cwd()), global_dirs=(
            *config.global_dirs,
            Path(__file__).resolve().parents[2] / ".agents" / "skills",
        ))
        commands = ctx.get(COMMANDS, strict=False)
        if commands is not None:
            registered = {command.name for command in commands.all()}
            for skill in registry.list_skills():
                if skill.user_invocable and skill.name not in registered:
                    commands.register(Command(
                        name=skill.name,
                        kind="prompt",
                        description=skill.description,
                        usage=f"/{skill.name} [instructions]",
                    ), owner=ctx)

    async def expand_input(event: OnTurnInput):
        human = event.input.input
        if not isinstance(human, HumanInput):
            return
        raw = human.content.strip()
        if not raw.startswith("/") or not raw[1:].strip():
            return
        name, *rest = raw[1:].split(None, 1)
        entry = registry.find(name.lower())
        if entry is None:
            return
        if not entry.user_invocable:
            return RejectInput(f"Skill '/{name}' is not user-invocable.")
        skill = registry.load_skill(entry.name)
        if skill is None or not skill.user_invocable:
            return RejectInput(f"Skill '/{name}' is unavailable.")
        arguments = rest[0] if rest else ""
        sections = [
            prompt_element("skill_instructions", expand_arguments(skill.content, arguments)),
            prompt_element("user_arguments", arguments),
        ]
        if skill.allowed_tools:
            sections.append(prompt_element("suggested_tools", " ".join(skill.allowed_tools)))
        content = prompt_container("skill_invocation", sections, attributes={
            "name": skill.name, "scope": skill.scope, "source": skill.path,
        })
        return AcceptInput(event.input.model_copy(update={
            "input": human.model_copy(update={"content": content}),
        }))

    ctx.on(THREAD_INITIALIZED, discover)
    ctx.on(Events.ON_TURN_INPUT, expand_input)
