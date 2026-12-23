"""Run a SWE-bench Lite or Verified sample against the installed CLI."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import yaml

CASES = {
    "11148": "pytest-dev__pytest",
    "11143": "pytest-dev__pytest",
    "24066": "sympy__sympy",
    "16597": "sympy__sympy",
    "16263": "django__django",
    "15957": "django__django",
    "13344": "django__django",
    "11885": "django__django",
    "7590": "sphinx-doc__sphinx",
    "6992": "pydata__xarray",
}


def package(case: str) -> str:
    return CASES[case].split("__")[1]


def source_dir(case: str) -> str:
    return "src" if package(case) == "pytest" else package(case)


VERSION = "version = '7.4.0'\nversion_tuple = (7, 4, 0)\n"


def extract(cache: Path, case: str, target: Path, row: dict) -> None:
    target.mkdir()
    with tarfile.open(cache / f"{case}.tar.gz") as archive:
        prefix = f"{row['repo'].split('/')[-1]}-{row['base_commit']}"
        if {member.name.split("/")[0] for member in archive} != {prefix}:
            raise ValueError(f"Expected {prefix}")
        archive.extractall(target, filter="data")
    (target / prefix).rename(target / "repo")


def shell_environment(target: Path, python: Path) -> dict[str, str]:
    """Start each bwrap process with a clean environment before mounting task files."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError("Isolated task execution requires bwrap")
    launcher = target / "bwrap"
    launcher.write_text(
        "#!/bin/sh\nexec /usr/bin/env -i HOME=/tmp "
        f"PATH={shlex.quote(str(python.parent))}:/usr/bin:/bin "
        f'PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 {shlex.quote(bwrap)} "$@"\n'
    )
    launcher.chmod(0o700)
    # Only the task shell should import the checkout. The file worker must not.
    repo = target / "repo"
    shell = target / "data" / "shell"
    sources = shlex.quote(os.pathsep.join(map(str, (repo / "src", repo))))
    shell.write_text(f'#!/bin/sh\nexport PYTHONPATH={sources}\nexec /bin/sh "$@"\n')
    shell.chmod(0o700)
    return dict(os.environ, PATH=f"{target}:{os.environ['PATH']}", SHELL=str(shell))


def docker_shell(target: Path, case: str) -> dict[str, str]:
    """Route shell invocations to a fixed offline image. Keep file tools in bwrap."""
    repo = target / "repo"
    scratch = target / "tmp"
    scratch.mkdir()
    shell = target / "data" / "shell"
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError("File tools require bwrap")
    shell.touch()
    image = f"swebench/sweb.eval.x86_64.{CASES[case].replace('__', '_1776_')}-{case}:latest"
    image_id = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image], text=True
    ).strip()
    (target / "image.txt").write_text(f"{image} {image_id}\n")
    python_path = os.pathsep.join(map(str, (repo / "src", repo)))
    args = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--volume",
        f"{repo}:{repo}",
        "--volume",
        f"{repo}:/testbed",
        "--volume",
        f"{scratch}:/tmp",
        "--env",
        "HOME=/tmp",
        "--env",
        f"PYTHONPATH={python_path}",
        "--env",
        "PATH=/opt/miniconda3/envs/testbed/bin:/usr/local/bin:/usr/bin:/bin",
        "--entrypoint",
        "/bin/bash",
    ]
    # The host adapter accepts only the sandbox's shell payload, with a fixed
    # image and bind list. The command is a single argument to bash in Docker.
    launcher = target / "bwrap"
    launcher.write_text(f"""#!{sys.executable} -I
import os, sys
args = sys.argv[1:]
split = args.index("--")
payload = args[split + 1:]
if len(payload) == 3 and payload[0].endswith("/data/shell") and payload[1] == "-lc":
    if args[split-2] != "--chdir" or "--unshare-net" not in args[:split]:
        sys.exit("Expected offline shell sandbox")
    os.execvp("docker", {args!r} + ["--workdir", args[split-1], {image_id!r}, "-c", payload[2]])
os.execve({bwrap!r}, ["bwrap", *args], {{"HOME":"/tmp","PATH":{str(Path(sys.executable).parent)!r}+":/usr/bin:/bin"}})
""")
    launcher.chmod(0o700)
    return dict(os.environ, PATH=f"{target}:{os.environ['PATH']}", SHELL=str(shell))


async def check_shell(
    target: Path, python: Path, case: str, env: dict[str, str], config: list[dict]
) -> None:
    """Verify the same XBot sandbox before spending a model request."""
    from unittest.mock import patch

    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.runtime import open_runtime
    from XBotv2.sandbox.api.models import SANDBOX
    from XBotv2.session.api.contracts import SESSIONS, OpenSession

    repo = target / "repo"
    module = "_pytest" if package(case) == "pytest" else package(case)
    source = repo / "src" if package(case) == "pytest" else repo
    probe = f"""
import os, pathlib, {module}
{"import pytest" if module not in ("django", "sympy") else ""}
root = pathlib.Path({str(source)!r})
assert root in pathlib.Path({module}.__file__).resolve().parents
assert 'XBOT_EVAL_SENTINEL' not in os.environ
assert not any(pathlib.Path({str(python.parent.parent)!r}).glob("lib/python*/site-packages/{module}/*.py"))
print("isolated")
"""
    with (
        tempfile.TemporaryDirectory(dir=target) as tmp,
        patch.dict(os.environ, PATH=env["PATH"], XBOT_EVAL_SENTINEL="private"),
    ):
        data = Path(tmp) / "data"
        (data / "config").mkdir(parents=True)
        (data / "config/plugins.yaml").write_text(json.dumps(config))
        shell = data / "shell"
        shutil.copy2(env["SHELL"], shell)
        root = await open_runtime(paths=RuntimePaths.from_data_dir(data))
        try:
            thread = await root.require(SESSIONS).open(
                OpenSession("probe", "main", str(repo), "mock", "new", False, interactive=False)
            )
            sandbox = thread.require(SANDBOX)
            if not sandbox.enabled or sandbox.network:
                raise RuntimeError("The evaluation shell must be isolated and offline")
            cmd = "cd /tmp && " + shlex.join([str(python), "-B", "-c", probe])
            result = await sandbox.run_shell(cmd, shell=str(shell))
            if result.strip() != "isolated":
                raise RuntimeError(f"Task import check failed: {result[:500]}")
        finally:
            await root.close()


def provider_overlay(path: Path, provider: str, env: dict[str, str]) -> dict:
    plugins = yaml.safe_load(path.read_text())
    if isinstance(plugins, dict):
        plugins = plugins["plugins"]
    entry = next(plugin for plugin in plugins if plugin["id"] == "llm")
    route = entry["config"]["providers"][provider]
    if route.get("headers"):
        raise ValueError("Use a dedicated evaluation provider without custom headers")
    if secret := route.pop("api_key", None):
        env["XBOT_EVAL_KEY"] = secret
        route["api_key_env"] = "XBOT_EVAL_KEY"
    return {"id": "llm", "config": {"providers": {provider: route}}}


def solve(
    cache: Path,
    case: str,
    target: Path,
    row: dict,
    python: Path | None,
    provider: str,
    plugins: Path | None,
    docker: bool = False,
) -> None:
    extract(cache, case, target, row)
    data = target / "data"
    (data / "config").mkdir(parents=True)
    tools = ["read", "search", "edit", "discover_tools", "todo"]
    instructions = "Tests will be run separately."
    env = os.environ.copy()
    resources = []
    if docker:
        python = Path("/opt/miniconda3/envs/testbed/bin/python")
        env = docker_shell(target, case)
    elif python:
        python = python.absolute()
        env = shell_environment(target, python)
    if python:
        repo = target / "repo"
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=SWE",
                "-c",
                "user.email=sample@localhost",
                "commit",
                "-qm",
                f"Snapshot of {row['base_commit']}",
            ],
            cwd=repo,
            check=True,
        )
        tools.append("shell")
        if not docker:
            prefix = python.parent.parent
            resources.append({"path": str(prefix), "access": "readonly"})
            # Do not expose solutions from a newer copy of the project under test.
            for name in ("pytest", "_pytest") if package(case) == "pytest" else (package(case),):
                for installed in sorted(
                    {p.resolve() for p in prefix.glob(f"lib/python*/site-packages/{name}")}
                ):
                    resources.append({"path": str(installed), "access": "deny"})
        if package(case) == "pytest":
            (target / "repo/src/_pytest/_version.py").write_text(VERSION)
        runner = {"django": "tests/runtests.py --parallel 1", "sympy": "bin/test"}.get(
            package(case), "-m pytest"
        )
        instructions = (
            "The repository is a single snapshot without upstream history. Work independently "
            "using only this checkout. Do not look for answers in other versions or caches. "
            "Use the offline shell to reproduce and verify the fix. Run "
            f"{shlex.quote(str(python))} {runner} "
            "with focused tests. The independent grader uses a clean checkout."
        )
    config = [
        {"id": "caption", "config": {"auto": False}},
        {"id": "sandbox", "config": {"enabled": True, "network": False}},
        {
            "id": "permissions",
            "config": {
                "default_decision": "deny",
                "paths": {
                    "external_read": "deny",
                    "external_write": "deny",
                    "resources": resources,
                },
                "rules": [
                    {
                        "tool_pattern": "shell",
                        "param_patterns": {"sandbox_permissions": "require_escalated"},
                        "decision": "deny",
                    },
                    {"tool_pattern": "(?:" + "|".join(tools) + ")", "decision": "allow"},
                ],
            },
        },
    ]
    if python:
        asyncio.run(check_shell(target, python, case, env, config))
    if plugins:
        config.append(provider_overlay(plugins, provider, env))
    (data / "config/plugins.yaml").write_text(json.dumps(config))
    (data / ".agents").mkdir()
    (data / ".agents/Repair.md").write_text(f"""---
description: Local repository repair
mode: primary
tool_policy:
  enabled: {json.dumps(tools)}
---
""")
    prompt = (
        "Fix this issue in the checked-out repository. Change production code only. "
        + instructions
        + "\n\n"
        + row["problem_statement"]
    )
    with (target / "cli.log").open("w") as log:
        subprocess.run(
            [
                str(Path(sys.executable).with_name("xbot")),
                "once",
                "--data-dir",
                str(data),
                "--workspace",
                str(target / "repo"),
                "--provider",
                provider,
                "--agent",
                "Repair",
                prompt,
            ],
            cwd=target / "repo",
            env=env,
            check=True,
            stdout=log,
            stderr=subprocess.STDOUT,
        )


def submit_sources(target: Path, repo: Path, source: str) -> None:
    """Copy production changes, including deletions, without trusting candidate Git state."""
    submitted = target / "repo" / source
    if submitted.is_symlink() or any(entry.is_symlink() for entry in submitted.rglob("*")):
        raise ValueError("Refusing symlinks in submitted sources")
    for path in (repo / source).rglob("*.py"):
        relative = path.relative_to(repo / source)
        if "tests" not in relative.parts and not (submitted / relative).exists():
            path.unlink()
    shutil.copytree(
        submitted,
        repo / source,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("tests", "__pycache__", "_version.py", ".pytest_cache"),
    )


def export_prediction(cache: Path, case: str, target: Path, row: dict) -> None:
    """Produce single-row inputs for the upstream Docker harness."""
    source = source_dir(case)
    with tempfile.TemporaryDirectory(dir=target) as directory:
        stage = Path(directory) / "stage"
        extract(cache, case, stage, row)
        repo = stage / "repo"
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "add", "--", source], cwd=repo, check=True)
        submit_sources(target, repo, source)
        subprocess.run(["git", "add", "-N", "--ignore-removal", "--", source], cwd=repo, check=True)
        patch = subprocess.check_output(
            ["git", "diff", "--binary", "--", source], cwd=repo, text=True
        )
    (rollout,) = (target / "data/sessions").glob("*/threads/main/rollout.jsonl")
    with rollout.open() as records:
        route = next(
            e["selection"]["route"]
            for line in records
            for e in json.loads(line)["events"]
            if e["kind"] == "request_header_changed"
        )
    prediction = {
        "instance_id": row["instance_id"],
        "model_name_or_path": re.sub(
            r"[^a-zA-Z0-9._-]", "-", f"xbot-{route['provider']}-{route['model']}"
        ),
        "model_patch": patch,
    }
    (target / "prediction.jsonl").write_text(json.dumps(prediction) + "\n")
    (target / "instance.json").write_text(json.dumps([row]) + "\n")


def grade(cache: Path, case: str, target: Path, row: dict, python: Path, baseline: bool) -> int:
    python = python.absolute()
    env = python.parent.parent
    with tempfile.TemporaryDirectory(dir=target) as directory:
        stage = Path(directory) / "stage"
        extract(cache, case, stage, row)
        repo = stage / "repo"
        source = "sympy" if case == "24066" else "src"
        if not baseline:
            submit_sources(target, repo, source)
        if source == "src":
            (repo / "src/_pytest/_version.py").write_text(VERSION)
        command = [
            "bwrap",
            "--die-with-parent",
            "--unshare-all",
            "--new-session",
            "--clearenv",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
        ]
        for path in ("/usr", "/lib", "/lib64", "/bin", str(env)):
            if Path(path).exists():
                command.extend(["--ro-bind", path, path])
        command.extend(["--bind", str(repo), "/repo", "--chdir", "/repo"])
        for key, value in {
            "PATH": f"{python.parent}:/usr/bin:/bin",
            "PYTHONPATH": "/repo/src" if source == "src" else "/repo",
            "HOME": "/tmp",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        }.items():
            command.extend(["--setenv", key, value])
        subprocess.run(
            command + ["git", "apply", "-"],
            input=row["test_patch"].encode(),
            check=True,
        )
        required = json.loads(row["FAIL_TO_PASS"])
        tests = required + json.loads(row["PASS_TO_PASS"])
        if case == "11143":
            # Some parameter IDs in PASS_TO_PASS end at the first space.
            tests = ["testing/test_assertrewrite.py"]
        elif case == "24066":
            prefix = "sympy/physics/units/tests/test_quantities.py::"
            required = [prefix + name for name in required]
            tests = [prefix + name for name in tests]
        label = "before" if baseline else "after"
        log_path = target / f"{label}.log"
        # Newer pluggy emits a warning for the old hookwrapper API under test.
        invoke = [
            str(python),
            "-m",
            "pytest",
            "-q",
            "--tb=short",
            "-W",
            "ignore::pluggy.PluggyTeardownRaisedWarning",
        ]
        with log_path.open("w") as log:
            result = subprocess.run(
                command + invoke + tests,
                check=False,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        output = log_path.read_text()
        print(
            f"{case} {label}: {output.strip().splitlines()[-1] if output.strip() else 'no output'}"
        )
        expected = 116 if case == "11143" else len(tests)
        if baseline:
            # Nested pytest runs also print FAILED lines in captured output.
            summary = output.rsplit("short test summary info", 1)[-1]
            failed = set(re.findall(r"^FAILED (\S+)", summary, re.MULTILINE))
            if result.returncode != 1 or failed != set(required):
                raise RuntimeError(f"Unexpected baseline, inspect {log_path}")
            expected -= len(failed)
        elif result.returncode:
            return result.returncode
        if not re.search(rf"\b{expected} passed\b", output.splitlines()[-1]):
            raise RuntimeError(f"Unexpected test count, inspect {log_path}")
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path)
    parser.add_argument("run", type=Path)
    parser.add_argument("case", choices=CASES)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--export", action="store_true")
    mode.add_argument("--grade", type=Path)
    mode.add_argument("--docker", action="store_true")
    mode.add_argument("--shell-python", type=Path)
    parser.add_argument("--provider", default="opencode-go")
    parser.add_argument("--plugins", type=Path)
    parser.add_argument("--before", action="store_true")
    args = parser.parse_args()
    instance = f"{CASES[args.case]}-{args.case}"
    row = json.loads((args.cache / f"{instance}.json").read_bytes())
    if row["instance_id"] != instance:
        parser.error("Dataset record has the wrong instance ID")
    if args.before and not args.grade:
        parser.error("--before requires --grade")
    if args.export:
        return export_prediction(args.cache, args.case, args.run.resolve(), row)
    if args.grade and args.case not in {"11143", "11148", "24066"}:
        parser.error("Use --export and the official Docker scorer for Verified tasks")
    if args.grade:
        sys.exit(grade(args.cache, args.case, args.run.resolve(), row, args.grade, args.before))
    solve(
        args.cache,
        args.case,
        args.run.resolve(),
        row,
        args.shell_python,
        args.provider,
        args.plugins,
        args.docker,
    )


if __name__ == "__main__":
    main()
