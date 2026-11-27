# Human command registry

Commands exposes `COMMANDS`, `Command`, and `CommandResult`
from `XBotv2.commands.api.contracts`. Server and client commands register
an async handler receiving raw arguments. Prompt commands expand through the
submission path. A command declares its effects and exclusivity so the
client can update the relevant state.

```python
from XBotv2.commands.api.contracts import COMMANDS, Command, CommandResult

async def greet(raw: str) -> CommandResult:
    return CommandResult(f"Hello, {raw.strip()}.")

def mount_thread(ctx, config):
    ctx.require(COMMANDS).register(Command(
        name="greet", description="Greet a person", usage="/greet <name>", handler=greet,
    ))

mount_thread.inject = (COMMANDS,)
mount_thread.provide = ()
```

The client discovers active entries with `GET .../commands`. A server
command receives `{"raw": "/greet Ana"}` at `POST .../commands`.
Use the Tool registry separately for model-facing calls.
[Client runtime](../client-runtime.md#dynamic-commands-and-help)
