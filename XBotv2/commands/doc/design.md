# Commands

## Plugin contract

### Loading and configuration

Tree `commands` mounts process and thread registries in Agent, server and client profiles. It has no static fields. Local registration determines the catalog.

### Public surfaces and ownership

`COMMANDS` in `api/contracts.py` registers fiber-owned `Command` values. Human execution uses `EXECUTE_COMMAND` and returns `CommandResult`. Duplicate names fail.

### Events and failure behavior

Owner operation listeners answer `LIST_COMMANDS` and `EXECUTE_COMMAND`. Server command failures surface as command results or documented operation errors. Registration closes with the scope.

### Model context and cache

A server or client command has no automatic model input. A `prompt` command has no handler and enters the next ordinary input path. The slash catalog is not a model Tool schema list.

### State and lifecycle

Commands hold a live registry and serialize exclusive handlers in their scope. The command owner is responsible for data written by a handler. Close drains its command work.

### Verification

Use command catalog and execution tests in `tests/integration/test_http_transport.py`. Verify prompt expansion and client routing through `tui/tests/test_app.py`.

Commands owns the thread's human-facing slash-command registry and the list and execute operations. Plugins register `Command` values through `ctx.commands`; registrations are tied to the registering fiber unless an explicit owner or caller cleanup is supplied. Duplicate names fail. The registry is runtime state and is removed with its owner.

The plugin provides `commands` without required services. It binds `LIST_COMMANDS` and `EXECUTE_COMMAND` and mounts its HTTP router when server and sessions are available. GET and POST `/sessions/{session_id}/threads/{thread_id}/commands` discover and run server commands. It has no configuration defaults, tools, or prompt text; registrations take effect as plugins are mounted. Command effects describe the resources a handler may change; successful results report actual effects.

```python
from XBotv2.commands.api.contracts import COMMANDS, Command, CommandResult

async def greet(raw_args: str) -> CommandResult:
    return CommandResult(f"Hello, {raw_args}!")

ctx.require(COMMANDS).register(Command(name="greet", description="Greet someone", handler=greet))
```

Server commands use this execution path; prompt expansions go through message submission and client commands run locally. Agent tools remain separate.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

The runtime publishes commands through the command catalog. List available
commands with `/help`. Command implementations and permissions are supplied
by the plugins that own them.

```yaml
plugins:
- id: commands
  disabled: false
```
