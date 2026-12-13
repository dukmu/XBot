"""The sample distributed to plugin authors must install with its own host."""

import tomllib
from importlib.resources import files

from packaging.requirements import Requirement

from XBotv2 import __version__


def test_bundled_plugin_accepts_host_release():
    sample = files("XBotv2").joinpath(
        ".agents", "skills", "xbot-plugin-development", "assets", "release-note",
    )
    project = tomllib.loads(sample.joinpath("pyproject.toml").read_text("utf-8"))["project"]
    requirements = {req.name: req for req in map(Requirement, project["dependencies"])}
    assert __version__ in requirements["xbotv2"].specifier
