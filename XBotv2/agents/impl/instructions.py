"""Read workspace instructions when building each model request."""

from dataclasses import dataclass
from pathlib import Path

from XBotv2.agentloop.api.context import BuiltContext, FilePromptComponent
from XBotv2.core.api.variables import RuntimeVariables


@dataclass(frozen=True, slots=True)
class WorkspaceInstructions:
    path: Path
    variables: RuntimeVariables

    def contribute(self, context: BuiltContext) -> None:
        if not self.path.is_file():
            return
        try:
            source = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except UnicodeError as exc:
            raise UnicodeError(
                f"Workspace instructions at {self.path} must be UTF-8: {exc}"
            ) from exc
        except OSError as exc:
            raise OSError(f"Unable to read workspace instructions at {self.path}: {exc}") from exc

        text = self.variables.expand_markdown(source.strip(), source="AGENTS.md")
        if text:
            context.components.append(FilePromptComponent(
                stage="system_instructions",
                source="workspace_instructions",
                logical_path="AGENTS.md",
                text=text,
            ))
