"""Build the current Git commit, including Web assets, with reproducible timestamps."""

import argparse
import gzip
import hashlib
import os
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
WEB = Path("XBotv2/web")
INPUTS = ("XBotv2", "XCore", "pyproject.toml", "MANIFEST.in", "README.md")


def normalize_source(source: Path, target: Path, epoch: int) -> None:
    # setuptools uses the filesystem owner and wall time for generated members.
    with (
        tarfile.open(source) as original,
        target.open("xb") as output,
        gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=epoch) as compressed,
        tarfile.open(fileobj=compressed, mode="w|") as archive,
    ):
        for member in sorted(original, key=lambda item: item.name):
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Unexpected archive entry: {member.name}")
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            member.mtime = epoch
            member.pax_headers.clear()
            member.mode = 0o755 if member.isdir() or member.mode & 0o111 else 0o644
            archive.addfile(member, original.extractfile(member) if member.isfile() else None)


def build(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise ValueError(f"Choose an empty release directory: {destination}")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    timestamp = subprocess.check_output(
        ["git", "log", "-1", "--format=%ct", revision, "--", *INPUTS], cwd=ROOT, text=True,
    ).strip()
    print(f"Building {revision}", flush=True)
    env = dict(os.environ, SOURCE_DATE_EPOCH=timestamp, PYTHONHASHSEED="0")
    with TemporaryDirectory(dir=destination) as work:
        root = Path(work)
        with (root / "checkout.tar").open("wb") as archive:
            subprocess.run(
                ["git", "archive", revision, *INPUTS],
                cwd=ROOT, stdout=archive, check=True,
            )
        subprocess.run(["tar", "-xf", "checkout.tar"], cwd=root, check=True)
        (root / WEB / "node_modules").symlink_to(ROOT / WEB / "node_modules", target_is_directory=True)
        subprocess.run(["npm", "run", "build"], cwd=root / WEB, env=env, check=True)
        constraint = root / "build-constraints.txt"
        constraint.write_text("setuptools==84.2.1\n", encoding="utf-8")
        builder = ["uv", "build", "--no-sources", "--build-constraint", str(constraint)]
        subprocess.run([*builder, "--sdist"], cwd=root, env=env, check=True)
        source, = (root / "dist").glob("*.tar.gz")
        package = destination / source.name
        normalize_source(source, package, int(timestamp))
        subprocess.run([*builder, "--wheel", str(package), "--out-dir", str(destination)],
                       cwd=root, env=env, check=True)
        wheel, = destination.glob("*.whl")
        with ZipFile(wheel) as archive:
            for asset in ("XBotv2/web_dist/index.html", "XBotv2/xcore.yaml", "xcore/__init__.py"):
                archive.getinfo(asset)
            for item in (root / "XBotv2/migrations").glob("*.schema.json"):
                archive.getinfo(item.relative_to(root).as_posix())
        for artifact in (package, wheel):
            with artifact.open("rb") as stream:
                print(hashlib.file_digest(stream, "sha256").hexdigest(), artifact.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    build(parser.parse_args().destination.resolve())
