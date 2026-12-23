"""Exercise a previous release and the installed candidate against one real data directory."""

import argparse
import asyncio
from contextlib import aclosing, closing
from importlib import import_module
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys

import yaml

from XBotv2 import __version__
from XBotv2.agentloop.api.rollout import RolloutBatch
from XBotv2.agentloop.impl.artifacts import ArtifactStore
from XBotv2.agentloop.impl.rollout_replay import replay_requests
from XBotv2.agentloop.impl.storage import bind_agentloop
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.persistence.api.contracts import ThreadScope
from XBotv2.persistence.impl.store import Store
from XBotv2.session.impl.storage import SessionRepository, ThreadRepository
from scripts.accept_runtime import ATTACHMENT, SESSION_ID, THREAD_ID, _server, _turn
from scripts.stress.provider import NetworkMockLLM
from scripts.stress.server import _write_config


_FIRST_RELEASE_SOURCE = "e827e802d43575017d1c1f240189fa3d2fb35aa8"
_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)\Z")
_CHILD = "migration-reviewer"
_PARENT = {"session_id": SESSION_ID, "thread_id": THREAD_ID}
_CHILD_NOTE = "Keep this note for the next review."
_CHILD_COMPLETED = f"Subagent {_CHILD} completed"
_PARENT_ACKNOWLEDGEMENT = "The parent received the review."


class _UpgradeModel(NetworkMockLLM):
    async def stream(self, payload, request_id, fault, summary):
        last = payload["messages"][-1]
        if last["role"] == "user" and _CHILD_COMPLETED in str(last.get("content", "")):
            yield self.encode(payload, request_id, [{
                "index": 0,
                "delta": {"role": "assistant", "content": _PARENT_ACKNOWLEDGEMENT},
                "finish_reason": "stop",
            }])
            yield b"data: [DONE]\n\n"
            return
        async for chunk in super().stream(payload, request_id, fault, summary):
            yield chunk


def _previous_ref() -> str:
    target = tuple(map(int, __version__.split(".")))
    tags = subprocess.check_output(["git", "tag", "--merged", "HEAD", "--list", "v*"], text=True)
    candidates = []
    for tag in tags.splitlines():
        if match := _TAG.fullmatch(tag):
            version = tuple(map(int, match.groups()))
            if version < target:
                candidates.append((version, tag))
    if candidates:
        return max(candidates)[1]
    if target == (0, 0, 1):
        return _FIRST_RELEASE_SOURCE
    release = import_module(f"XBotv2.migrations.v{'_'.join(map(str, target))}")
    if fallback := getattr(release, "PREVIOUS_SOURCE", None):
        return fallback
    raise RuntimeError(f"No previous stable tag is reachable for XBot {__version__}")


def _previous_executable(root: Path, ref: str) -> Path:
    source = root / "previous"
    source.mkdir()
    archive = subprocess.check_output([
        "git", "archive", ref, "XBotv2", "XCore", "pyproject.toml", "uv.lock",
    ])
    subprocess.run(["tar", "-xf", "-", "-C", str(source)], input=archive, check=True)
    subprocess.run(
        ["uv", "sync", "--locked", "--no-dev", "--python", sys.executable],
        cwd=source, check=True,
    )
    return source / ".venv" / "bin" / "xbot"


async def _operation(client, name: str, /, **request):
    response = await client._http.post("/operations", json={"operation": name, "request": request})
    response.raise_for_status()
    result = response.json()
    assert "code" not in result, (name, result)
    return result


async def _child_reply(client):
    result = await _operation(
        client, "subagent.interact", sender=_PARENT, action="wait",
        thread_ids=[_CHILD], timeout_seconds=10,
    )
    assert result["reason"] == "ready" and result["threads"][0]["task_status"] == "completed", result
    reply = await _operation(client, "subagent.interact", sender=_PARENT, action="read", thread_id=_CHILD)
    assert reply["status"] == "completed" and reply["content"] == "stress response", reply
    history = (await client.list_messages(SESSION_ID, _CHILD)).items
    tool = next(item for item in reversed(history) if item.kind == "tool")
    assert tool.call.name == "shell" and tool.outcome.kind == "denied", tool
    return history


async def _parent_reply(client, cursor, parent_history):
    async with asyncio.timeout(15), aclosing(
        client.stream_events(SESSION_ID, THREAD_ID, after=cursor)
    ) as events:
        async for event in events:
            if event.kind == "turn_ended":
                assert event.payload["outcome"]["kind"] == "finished", event.payload
                break
        else:
            raise AssertionError("The child's completion did not wake the parent")
    final = (await client.list_messages(SESSION_ID, THREAD_ID)).items
    assert final[:len(parent_history)] == parent_history
    notice, reply = final[len(parent_history):]
    assert notice.kind == "runtime_notice" and (notice.source, notice.event) == (
        _CHILD, "subagent/completed",
    )
    assert reply.kind == "assistant" and reply.content == _PARENT_ACKNOWLEDGEMENT
    return final


async def verify(root: Path, previous_executable: Path | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError(f"Upgrade fixture directory must be empty: {root}")
    ref = _previous_ref()
    previous = previous_executable or _previous_executable(root, ref)
    candidate = Path(sys.executable).with_name("xbot")
    workspace = root / "workspace"
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    original_source = "original workspace file\n"
    (workspace / "source.txt").write_text(original_source, encoding="utf-8")
    subprocess.run(["git", "-C", str(workspace), "add", "source.txt"], check=True)
    subprocess.run([
        "git", "-C", str(workspace), "-c", "user.name=XBot CI", "-c", "user.email=ci@example.invalid",
        "commit", "-qm", "Set up the migration fixture",
    ], check=True)
    project_config = workspace / ".xbot" / "plugins.yaml"
    project_config.parent.mkdir()
    sandbox = {"enabled": True}
    agent_settings = ""
    if ref == _FIRST_RELEASE_SOURCE:
        sandbox["workspace_write"] = "allow"
        agent_settings = "plugin_config:\n  sandbox:\n    workspace_read: allow\n"
    project_config.write_text(
        yaml.safe_dump([
            {"id": "sandbox", "config": sandbox},
            {"id": "teams"},
            {"id": "permissions", "config": {"agent_policies": {
                _CHILD: {"default_decision": "allow", "rules": [
                    {"tool_pattern": "shell", "decision": "deny"},
                ]},
            }}},
        ]), encoding="utf-8",
    )
    role = workspace / ".agents" / f"{_CHILD}.md"
    role.parent.mkdir()
    role.write_text(
        f"---\ndescription: Review the migration fixture\nmode: subagent\n{agent_settings}---\nReview.\n",
        encoding="utf-8",
    )
    data = root / "data"
    paths = RuntimePaths.from_data_dir(data)
    thread = paths.session(SESSION_ID).thread(THREAD_ID)
    rollout = thread.rollout_file
    child_rollout = paths.session(SESSION_ID).thread(_CHILD).rollout_file
    global_config = data / "config" / "plugins.yaml"
    team_request = {
        "actor": _PARENT, "action": "create", "name": "Upgrade review",
        "members": [THREAD_ID, _CHILD], "operation_id": "create-upgrade-review",
    }
    denied_file = workspace / "denied.txt"
    denied_command = "printf unexpected > denied.txt"

    async with _UpgradeModel(
        mock_tools=True, chunk_delay_ms=5,
        shell_command="cat source.txt > generated.txt && cat generated.txt",
    ) as provider:
        _write_config(data, provider.base_url)
        async with _server(root, previous, "previous") as (client, _):
            opened = (await client.open_session(
                session_id=SESSION_ID, thread_id=THREAD_ID,
                workspace_root=str(workspace),
            )).data
            history, _ = await _turn(client, cursor=opened.event_cursor, number=1)
            assert (workspace / "generated.txt").read_text() == original_source
            human = next(item for item in history if item.kind == "human_input")
            attachment = human.artifacts[0].id
            assert await client.read_artifact(SESSION_ID, THREAD_ID, attachment) == ATTACHMENT
            provider.shell_command = denied_command
            parent = (await client.open_session(**_PARENT, mode="resume", include_history=False)).data
            started = await _operation(
                client, "subagent.spawn", session_id=SESSION_ID, parent_thread_id=THREAD_ID,
                thread_id=_CHILD, agent=_CHILD, prompt="Review the original fixture.",
                provider="default", model="stress-model",
            )
            assert started["thread_id"] == _CHILD
            child_history = await _child_reply(client)
            history = await _parent_reply(client, parent.event_cursor, history)
            assert not denied_file.exists()
            await _operation(
                client, "subagent.interact", sender=_PARENT, action="send",
                thread_id=_CHILD, message=_CHILD_NOTE, wake=False,
            )
            queue = await client.list_pending_inputs(SESSION_ID, _CHILD)
            assert len(queue.items) == 1 and _CHILD_NOTE in queue.items[0].content
            team = await _operation(client, "teams.manage", **team_request)
            assert team["members"] == [THREAD_ID, _CHILD]

        originals = {
            path: path.read_bytes()
            for path in (global_config, project_config, role, rollout, child_rollout)
        }
        with closing(sqlite3.connect(data / "storage" / "state.sqlite3")) as connection:
            marker = connection.execute("PRAGMA user_version").fetchone()
        # Recover an independent copy before admitting any post-upgrade
        # turns. Immutable objects remain in the stopped installation.
        async with _server(root, candidate, "migrate") as (client, _):
            sessions = (await client.list_sessions()).sessions
            assert next(item for item in sessions if item.session_id == SESSION_ID).last_interaction_at
        [backup] = (data / "migration-backups").iterdir()
        recovered = root / "recovery"
        shutil.copytree(data, recovered / "data", ignore=shutil.ignore_patterns(
            "migration-backups", "state.sqlite3*", "locks",
        ))
        shutil.copytree(workspace, recovered / "workspace")
        shutil.copy2(backup / "state.sqlite3", recovered / "data/storage/state.sqlite3")
        for path, expected in originals.items():
            saved = backup / "files" / path.relative_to(path.anchor)
            destination = recovered / path.relative_to(root)
            if saved.exists():
                shutil.copy2(saved, destination)
            assert destination.read_bytes() == expected
        before_restore = provider.request_count
        async with _server(recovered, previous, "restored") as (client, _):
            restored = await client.open_session(session_id=SESSION_ID, thread_id=THREAD_ID, mode="resume")
            assert restored.data.history.items == history
            assert await client.read_artifact(SESSION_ID, THREAD_ID, attachment) == ATTACHMENT
            assert (await client.list_messages(SESSION_ID, _CHILD)).items == child_history
            await client.open_thread(SESSION_ID, thread_id=_CHILD, parent_thread_id=THREAD_ID, mode="resume")
            assert (await client.list_pending_inputs(SESSION_ID, _CHILD)).items == queue.items
        assert provider.request_count == before_restore

        provider.shell_command = "cat source.txt >> generated.txt && cat generated.txt"
        async with _server(root, candidate, "upgrade") as (client, _):
            opened = (await client.open_session(
                session_id=SESSION_ID, thread_id=THREAD_ID, mode="resume",
            )).data
            assert opened.history.items == history
            assert await client.read_artifact(SESSION_ID, THREAD_ID, attachment) == ATTACHMENT
            child = await client.get_thread(SESSION_ID, _CHILD)
            assert (child.parent_thread_id, child.kind, child.agent, child.status) == (
                THREAD_ID, "subagent", _CHILD, "inactive",
            )
            assert (child.provider, child.model) == ("default", "stress-model")
            assert (await client.list_messages(SESSION_ID, _CHILD)).items == child_history
            assert (await _operation(client, "teams.manage", **team_request)) == team
            with closing(sqlite3.connect(backup / "state.sqlite3")) as snapshot:
                assert snapshot.execute("PRAGMA user_version").fetchone() == marker
                assert snapshot.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            with rollout.open("rb") as stream, Store.open(data, "read_only") as store:
                repository = bind_agentloop(store).at(ThreadScope(SESSION_ID, THREAD_ID))
                thread_store = ThreadRepository(SessionRepository(store), SESSION_ID, THREAD_ID)
                artifacts = ArtifactStore(thread, repository, thread_store)
                events = (event for line in stream for event in RolloutBatch.model_validate_json(line).events)
                requests = list(replay_requests(events, artifacts=artifacts))
            assert len(requests) == 3
            assert all(request.messages and request.tools for _, request in requests)
            assert any("acceptance input 1" in message.model_dump_json() for message in requests[0][1].messages)
            parent_history, _ = await _turn(client, cursor=opened.event_cursor, number=2)
            assert parent_history[:len(history)] == history
            assert (workspace / "generated.txt").read_text() == original_source * 2
            assert (workspace / "source.txt").read_text() == original_source
            parent = (await client.open_session(**_PARENT, mode="resume", include_history=False)).data
            provider.shell_command = denied_command
            await _operation(
                client, "subagent.interact", sender=_PARENT, action="send",
                thread_id=_CHILD, message="Review the upgraded fixture.", reopen=True,
            )
            child_final = await _child_reply(client)
            assert child_final[:len(child_history)] == child_history
            assert sum(
                item.kind == "runtime_notice" and _CHILD_NOTE in item.content
                for item in child_final[len(child_history):]
            ) == 1
            assert not (await client.list_pending_inputs(SESSION_ID, _CHILD)).items

            final = await _parent_reply(client, parent.event_cursor, parent_history)
            assert not denied_file.exists()

        requests_before_reopen = provider.request_count
        async with _server(root, candidate, "reopened") as (client, _):
            reopened = (await client.open_session(
                session_id=SESSION_ID, thread_id=THREAD_ID, mode="resume",
            )).data
            assert reopened.history.items == final
            assert not (await client.list_pending_inputs(SESSION_ID, THREAD_ID)).items
            assert list((data / "migration-backups").iterdir()) == [backup]
            assert await client.read_artifact(SESSION_ID, THREAD_ID, attachment) == ATTACHMENT
            assert (await client.list_messages(SESSION_ID, _CHILD)).items == child_final
        assert provider.request_count == requests_before_reopen
    print("Upgrade preserved the workspace, history, attachment, child permissions and queue, team, and verified restoration with the previous executable.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--previous-executable", type=Path)
    options = parser.parse_args()
    previous = options.previous_executable.resolve() if options.previous_executable else None
    asyncio.run(verify(options.root.resolve(), previous))
