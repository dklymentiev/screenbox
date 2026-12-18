"""One release version everywhere it is written.

The release workflow publishes the PyPI package, the GHCR images and the MCP Registry entry under
one version. If pyproject, server.json, the compose image tag or the README's pip example drift
apart, setup.sh pulls images that do not exist or the registry points at a missing package.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _pyproject_version():
    m = re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.M)
    assert m, "no version in pyproject.toml"
    return m.group(1)


def test_server_json_matches_pyproject():
    v = _pyproject_version()
    server = json.loads((ROOT / "server.json").read_text())
    assert server["version"] == v
    assert [p["version"] for p in server["packages"]] == [v]
    assert server["packages"][0]["identifier"] == "screenbox-mcp"


def test_compose_images_default_to_this_release():
    v = _pyproject_version()
    tags = re.findall(r"\$\{SCREENBOX_VERSION:-([^}]+)\}", (ROOT / "docker-compose.yml").read_text())
    assert len(tags) == 3, tags  # proxy, mcp, dashboard
    assert set(tags) == {v}


def test_readme_carries_registry_name_and_current_desktop_tag():
    v = _pyproject_version()
    readme = (ROOT / "README.md").read_text()
    name = json.loads((ROOT / "server.json").read_text())["name"]
    # The MCP Registry verifies PyPI ownership by this marker in the package description.
    assert f"mcp-name: {name} -->" in readme
    assert set(re.findall(r"screenbox-desktop:([0-9][^ \n]*)", readme)) == {v}
