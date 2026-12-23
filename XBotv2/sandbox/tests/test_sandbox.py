"""Tests for SandboxExecutor with BubblewrapBackend."""

import json
import os
import shlex
import sys
from pathlib import Path
from uuid import uuid4
import pytest
from XBotv2.jobs.impl.shell import run_shell_command
from XBotv2.tests.runtime import sandbox_executor
from XBotv2.permissions.api.paths import FilesystemPolicy, PathResource
from XBotv2.sandbox.impl.bwrap import _build_args
from XBotv2.core.api.variables import RuntimeVariables
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.runtime import open_runtime

class TestSandboxExecutorBasics:
    def test_default_enabled(self, temp_workspace):
        policy = sandbox_executor(workspace_root=str(temp_workspace))
        assert policy.enabled is True

    @pytest.mark.parametrize("enabled", [False, True])
    def test_describe_reports_enabled_state(self, temp_workspace, enabled):
        policy = sandbox_executor(enabled=enabled, workspace_root=str(temp_workspace))
        assert ("enabled" if enabled else "disabled") in policy.describe().lower()

    def test_enabled_description_distinguishes_visibility_from_write_access(
        self, temp_workspace,
    ):
        policy = sandbox_executor(workspace_root=str(temp_workspace))

        description = policy.describe()

        assert "Workspace access: read=allow, write=allow" in description
        assert "External access: read=readonly, write=deny" in description


async def test_delegated_shell_inherits_parent_masks_and_write_ceiling(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    hidden = workspace / "private.txt"
    hidden.write_text("fixture", encoding="utf-8")
    parent = sandbox_executor(
        network=False, path_config=FilesystemPolicy(workspace_write="readonly", resources=[
            PathResource(path=str(hidden), access="deny"),
        ]),
        workspace_root=workspace, data_root=tmp_path / "data",
    )
    child = sandbox_executor(
        enabled=False,
        workspace_root=workspace, data_root=tmp_path / "data", parent=parent,
    )
    assert child.enabled and not child.network
    assert "Workspace access: read=allow, write=readonly" in child.describe()
    assert not await child.paths.grant_resource(str(hidden), "readonly", once=True)
    assert not await child.paths.grant_resource(str(workspace / "other.txt"), "readwrite", once=False)

    if not child.backend_available:
        pytest.skip("bubblewrap is required to verify the actual shell")
    output = await child.run_shell(
        "if test -s private.txt; then echo exposed; fi; "
        "if (printf changed > other.txt) 2>/dev/null; then echo writable; fi; "
        "echo bounded",
        shell="/bin/sh", cwd=str(workspace),
    )
    assert output == "bounded\n"
    assert not (workspace / "other.txt").exists()


async def test_explicit_deny_revokes_grant_and_masks_narrower_allows(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    target = private / "file.txt"
    target.write_text("fixture", encoding="utf-8")
    policy = sandbox_executor(workspace_root=tmp_path, data_root=tmp_path / "data")
    assert await policy.paths.grant_resource(str(target), "readwrite", once=False)
    policy.paths.config = FilesystemPolicy(resources=[
        PathResource(path=str(private), access="deny"),
        PathResource(path=str(target), access="readwrite"),
    ])
    assert not policy.paths.can_grant_resource(target, "readonly")
    assert policy.check_filesystem_access("read", {"path": str(target)})
    if not policy.backend_available:
        pytest.skip("bubblewrap is required to verify mount masking")
    command = "if test -s private/file.txt; then echo exposed; else echo blocked; fi"
    assert await policy.run_shell(command, shell="/bin/sh", cwd=str(tmp_path)) == "blocked\n"


class TestResourcePathResolution:
    def test_resolve_resource_path(self, temp_workspace):
        policy = sandbox_executor(
            workspace_root=str(temp_workspace),
            data_root=str(temp_workspace / "data"),
        )
        resolved = policy.paths.resolve_resource_path("skills/test.md")
        assert Path(resolved) == temp_workspace / "data" / "skills" / "test.md"

    def test_resource_path_uses_already_expanded_config(self, tmp_path):
        plugin_states = tmp_path / "session" / "plugin_states"
        variables = RuntimeVariables({
            "workspace": tmp_path / "workspace",
            "data_dir": tmp_path / "data",
            "plugin_states": plugin_states,
        })
        config = FilesystemPolicy(
            resources=[
                PathResource(path=str(plugin_states), access="readonly"),
            ],
        )
        policy = sandbox_executor(
            path_config=config,
            workspace_root=tmp_path / "workspace",
            data_root=tmp_path / "data",
            variables=variables,
        )

        assert policy.paths.resolved_resources() == (PathResource(path=str(plugin_states.resolve())),)

    def test_session_read_path_is_limited_to_current_session(self, tmp_path):
        workspace = tmp_path / "workspace"
        session_root = tmp_path / "data" / "sessions" / "s" / "state"
        workspace.mkdir()
        policy = sandbox_executor(
            workspace_root=workspace,
            data_root=tmp_path / "data",
            session_root=session_root,
        )

        assert policy.paths.resolve_read_path("session/artifacts/tool_results/cached.txt") == (
            workspace / "session" / "artifacts" / "tool_results" / "cached.txt"
        ).resolve()
        assert policy.paths.resolve_read_path("session/../outside.txt") == (
            workspace / "session" / "../outside.txt"
        ).resolve()

    def test_session_write_cannot_be_enabled_by_a_resource_rule(self, tmp_path):
        workspace = tmp_path / "workspace"
        session_root = tmp_path / "data" / "sessions" / "s" / "state"
        workspace.mkdir()
        session_root.mkdir(parents=True)
        policy = sandbox_executor(
            path_config=FilesystemPolicy(
                resources=[
                    PathResource(path=str(session_root), access="readwrite"),
                ],
            ),
            workspace_root=workspace,
            session_root=session_root,
        )

        assert policy.check_filesystem_access(
            "write", {"path": str(session_root / "state.txt")}
        )[0]["decision"] == "deny"

    def test_session_symlink_cannot_redirect_a_write(self, tmp_path):
        workspace = tmp_path / "workspace"
        session_root = tmp_path / "data" / "sessions" / "s" / "state"
        external = tmp_path / "external.txt"
        workspace.mkdir()
        session_root.mkdir(parents=True)
        external.write_text("external", encoding="utf-8")
        (session_root / "link.txt").symlink_to(external)
        policy = sandbox_executor(
            path_config=FilesystemPolicy(
                resources=[
                    PathResource(path="session", access="readwrite"),
                ]
            ),
            workspace_root=workspace,
            session_root=session_root,
        )

        assert policy.check_filesystem_access(
            "write", {"path": str(session_root / "link.txt")}
        )[0]["decision"] == "deny"


class TestBubblewrapBuildArgs:
    def test_network_true_uses_share_net(self, temp_workspace):
        args = _build_args([], network=True, cwd=str(temp_workspace))
        assert "--share-net" in args
        assert "--unshare-net" not in args

    def test_network_false_uses_unshare_net(self, temp_workspace):
        args = _build_args([], network=False, cwd=str(temp_workspace))
        assert "--unshare-net" in args
        assert "--share-net" not in args

    def test_root_is_readonly_and_tmp_is_writable(self, temp_workspace):
        args = _build_args([], network=True, cwd=str(temp_workspace))
        root_bind = args.index("--ro-bind")
        assert args[root_bind : root_bind + 3] == ["--ro-bind", "/", "/"]
        tmp_bind = args.index("--tmpfs")
        assert args[tmp_bind : tmp_bind + 2] == ["--tmpfs", "/tmp"]


class TestBubblewrapCapabilities:
    async def test_private_tmp_is_shared_until_runtime_shutdown(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        marker = f"/tmp/xbot-test-{uuid4().hex}"
        paths = RuntimePaths.from_data_dir(tmp_path / "data")
        config = FilesystemPolicy(external_read="deny")
        runtime = await open_runtime(paths=paths)
        try:
            scratch = runtime.require("sandbox_scratch")
            first = sandbox_executor(path_config=config, workspace_root=workspace, data_root=paths.data_dir, scratch=scratch)
            second = sandbox_executor(path_config=config, workspace_root=workspace, data_root=paths.data_dir, scratch=scratch)
            if not first.backend_available:
                pytest.skip("bubblewrap is not installed")
            shell = os.environ["SHELL"]
            output = tmp_path / "capture"
            assert await first.run_shell_to_file(
                f'test "$TMPDIR" = /tmp && printf stable >{marker}', output, shell=shell,
            ) == 0
            result = json.loads(await second.filesystem("read", {"path": marker}))
            assert result["content"] == "stable"
            assert await second.run_shell(f"cat {marker}", shell=shell) == "stable"
            backing_path = scratch.path
            assert not Path(marker).exists()
        finally:
            await runtime.close()

        assert not backing_path.exists()
        restarted = await open_runtime(paths=paths)
        try:
            scratch = restarted.require("sandbox_scratch")
            policy = sandbox_executor(path_config=config, workspace_root=workspace, data_root=paths.data_dir, scratch=scratch)
            assert await policy.run_shell(f"test ! -e {marker} && echo fresh", shell=shell) == "fresh\n"
            assert backing_path != scratch.path
        finally:
            await restarted.close()

    @pytest.mark.asyncio
    async def test_real_session_mount_and_shell(self, tmp_path, monkeypatch, artifact_store):
        monkeypatch.setenv("XBOT_SANDBOX_TEST_ENV", "from-host")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        source = workspace / "search.txt"
        source.write_text("first\nsearch target\n", encoding="utf-8")
        session_root = tmp_path / ".data" / "sessions" / "s" / "state"
        cached_path = session_root / "artifacts" / "tool_results" / "cached.txt"
        cached_path.parent.mkdir(parents=True)
        cached_path.write_text("cached", encoding="utf-8")
        policy = sandbox_executor(
            enabled=True,
            workspace_root=workspace,
            data_root=tmp_path / ".data",
            session_root=session_root,
        )
        if not policy.backend_available:
            pytest.skip("bubblewrap is not installed")

        cached = json.loads(await policy.filesystem(
            "read",
            {"path": str(cached_path)},
        ))
        searched = json.loads(await policy.filesystem(
            "search",
            {"path": str(source), "pattern": "target"},
        ))
        searched_directory = json.loads(await policy.filesystem(
            "search",
            {"path": str(workspace), "pattern": "target"},
        ))

        assert cached["content"] == "cached"
        assert searched["matches"][0]["line"] == 2
        assert searched_directory["matches"][0]["path"] == "search.txt"
        shell = os.environ["SHELL"]
        assert await policy.run_shell(
            "printf sandbox-ok", shell=shell
        ) == "sandbox-ok"
        assert (
            await policy.run_shell(
                'printf %s "$XBOT_SANDBOX_TEST_ENV"', shell=shell
            )
            == "from-host"
        )
        artifacts = artifact_store
        capture = await run_shell_command('printf %s "$0"', artifacts=artifacts)
        host_shell = (await artifacts.read(capture.output_ref)).decode("utf-8")
        sandbox_shell = await policy.run_shell('printf %s "$0"', shell=shell)
        assert Path(host_shell).resolve() == Path(shell).resolve()
        assert Path(sandbox_shell).resolve() == Path(shell).resolve()
        assert (
            await policy.run_shell(
                f"{shlex.quote(sys.executable)} "
                "-c 'import sys; print(sys.prefix)'",
                shell=shell,
            )
        ).strip() == str(Path(sys.prefix).resolve())


class TestSandboxExecutorSerialisation:
    def test_external_read_default_values(self, temp_workspace):
        policy = sandbox_executor(workspace_root=str(temp_workspace))
        assert policy.paths.config.external_read == "readonly"
        assert policy.paths.config.external_write == "deny"
        assert policy.paths.config.workspace_read == "allow"
        assert policy.paths.config.workspace_write == "allow"


@pytest.mark.skipif(sys.platform == "android", reason="The Android shell lives in the runtime prefix")
async def test_hidden_root_keeps_interpreter_cache_private_to_worker(tmp_path, monkeypatch):
    prefix = tmp_path / "interpreter"
    prefix.mkdir()
    marker = prefix / "cache"
    marker.write_text("private")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "source").write_text("visible")
    policy = sandbox_executor(
        workspace_root=workspace,
        data_root=tmp_path / "data",
        path_config=FilesystemPolicy(external_read="deny"),
    )
    monkeypatch.setattr(sys, "base_prefix", str(prefix))
    assert prefix not in {spec.target for spec in policy._mount_specs()}
    if policy.backend_available:
        command = f"test ! -e {shlex.quote(str(marker))} && printf hidden"
        assert await policy.run_shell(command, shell="/bin/sh") == "hidden"
        result = json.loads(await policy.filesystem("read", {"path": "source"}))
        assert result["content"] == "visible"
