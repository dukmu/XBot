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
