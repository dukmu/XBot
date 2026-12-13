"""Inspect and configure execution isolation."""

from typing import TYPE_CHECKING

from XBotv2.commands.api.contracts import Command, CommandResult, command_usage, guard_command, split_command_args
from XBotv2.config.api.contracts import SettingsPort

if TYPE_CHECKING:
    from XBotv2.sandbox.impl.executor import SandboxExecutor


_USAGE = "/sandbox [status|set <enabled|network> <true|false>|reset [enabled|network]]"
_KEYS = {"enabled", "network"}
_BOOLEAN = {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}


def build_sandbox_commands(settings: SettingsPort, policy: "SandboxExecutor") -> tuple[Command, ...]:
    async def sandbox_command(raw_args: str) -> CommandResult:
        parts = split_command_args(raw_args)
        match parts:
            case [] | ["status"]:
                return CommandResult(policy.describe())
            case ["set", key, value] if key in _KEYS and value.lower() in _BOOLEAN:
                snapshot = settings.plugin_config("sandbox")
                await settings.replace_plugin_config(
                    "sandbox", snapshot.revision, {**snapshot.overrides, key: _BOOLEAN[value.lower()]},
                )
                return CommandResult(f"Sandbox {key} set to {value.lower()}.")
            case ["reset"] | ["reset", _]:
                keys = set(parts[1:]) or _KEYS
                if not keys <= _KEYS:
                    return command_usage(_USAGE)
                snapshot = settings.plugin_config("sandbox")
                await settings.replace_plugin_config(
                    "sandbox", snapshot.revision,
                    {key: value for key, value in snapshot.overrides.items() if key not in keys},
                )
                return CommandResult("Session execution isolation settings reset.")
            case _:
                return command_usage(_USAGE)

    return (Command(
        name="sandbox",
        effects=("policy", "commands"),
        description="Inspect or update session execution isolation",
        handler=guard_command(sandbox_command),
        usage=_USAGE,
        examples=("/sandbox status", "/sandbox set network false"),
    ),)
