"""Offline checks for what reaches the upstream SWE-bench grader."""

import json
import shutil
import tarfile
from pathlib import Path

import pytest

from evaluation.swe_sample import export_prediction, submit_sources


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
    export_prediction(tmp_path, "24066", target, row)
    patch = json.loads((target / "prediction.jsonl").read_text())["model_patch"]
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
