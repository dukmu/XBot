"""Offline checks for what reaches the upstream SWE-bench grader."""

import json
import shutil
import tarfile
from pathlib import Path

import pytest

from evaluation.swe_sample import export_prediction, provider_overlay, submit_sources


def test_export_uses_clean_snapshot_and_excludes_tests(tmp_path: Path):
    row = {"repo": "sympy/sympy", "instance_id": "sympy__sympy-24066", "base_commit": "abc"}
    repo = tmp_path / "original"
    source = repo / "sympy"
    (source / "tests").mkdir(parents=True)
    (source / "tests/test_units.py").write_text("assert False\n")
    (source / "units.py").write_text("before\n")
    (source / "removed.py").write_text("remove\n")
    with tarfile.open(tmp_path / "24066.tar.gz", "w:gz") as archive:
        archive.add(repo, arcname="sympy-abc")
    target = tmp_path / "solve"
    submitted = target / "repo/sympy"
    shutil.copytree(source, submitted)
    (submitted / "tests/test_units.py").write_text("assert True\n")
    (submitted / "units.py").write_text("after\n")
    (submitted / "removed.py").unlink()
    (submitted / "added.py").write_text("new\n")
    thread = target / "data/sessions/task/threads/main"
    thread.mkdir(parents=True)
    header = {
        "kind": "request_header_changed",
        "selection": {"route": {"provider": "local", "model": "org/model"}},
    }
    (thread / "rollout.jsonl").write_text(json.dumps({"events": [header]}))
    export_prediction(tmp_path, "24066", target, row)
    prediction = json.loads((target / "prediction.jsonl").read_text())
    assert prediction["model_name_or_path"] == "xbot-local-org-model"
    patch = prediction["model_patch"]
    assert "+after" in patch and "-before" in patch
    assert "+new" in patch and "-remove" in patch
    assert "test_units.py" not in patch
    assert json.loads((target / "instance.json").read_text()) == [row]


def test_submitted_symlink_is_rejected_before_copy(tmp_path: Path):
    submitted = tmp_path / "solve/repo/src"
    submitted.mkdir(parents=True)
    (submitted / "alias").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="symlinks"):
        submit_sources(tmp_path / "solve", tmp_path / "clean", "src")


def test_provider_overlay_keeps_keys_out_of_workspace(tmp_path):
    config = tmp_path / "plugins.yaml"
    config.write_text(
        "- id: llm\n  config:\n    providers:\n      local: {api_key: sensitive}\n      other: {api_key: unused}\n"
    )
    env = {}
    entry = provider_overlay(config, "local", env)
    assert entry["config"]["providers"] == {"local": {"api_key_env": "XBOT_EVAL_KEY"}}
    assert env == {"XBOT_EVAL_KEY": "sensitive"}


@pytest.mark.parametrize(
    ("case", "source"),
    [
        ("11143", "src"),
        ("16597", "sympy"),
        ("16263", "django"),
        ("7590", "sphinx"),
        ("6992", "xarray"),
    ],
)
def test_production_root(case, source):
    from evaluation.swe_sample import source_dir

    assert source_dir(case) == source


def test_docker_shell_pins_image_and_keeps_script_inside_container(tmp_path, monkeypatch):
    import os
    import subprocess

    from evaluation.swe_sample import docker_shell

    (tmp_path / "data").mkdir()
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/sh
if [ "$1" = image ]; then
    echo "$@" > "$0.inspect"
    echo sha256:fixed
else
    printf '%s\\n' "$@"
fi
""")
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(shutil, "which", lambda _: "/bin/false")
    env = docker_shell(tmp_path, "6992")
    assert (
        (tmp_path / "docker.inspect")
        .read_text()
        .endswith("swebench/sweb.eval.x86_64.pydata_1776_xarray-6992:latest\n")
    )
    script = "echo hello && touch should-not-exist"
    args = [
        str(tmp_path / "bwrap"),
        "--unshare-net",
        "--chdir",
        str(tmp_path / "repo"),
        "--",
        env["SHELL"],
        "-lc",
        script,
    ]
    result = subprocess.check_output(args, env=env, cwd=tmp_path, text=True).splitlines()
    assert result[-3:] == ["sha256:fixed", "-c", script]
    assert "--network=none" in result and "--pull=never" in result
    assert not (tmp_path / "should-not-exist").exists()
    assert subprocess.run(args[:1] + args[2:], check=False, env=env).returncode != 0
