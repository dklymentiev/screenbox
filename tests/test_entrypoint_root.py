"""The desktop entrypoint runs as root; nothing the desktop user writes may steer it.

(Independent review before the 0.17 release.) Reads docker/entrypoint.sh; runs no container.
"""
import os
import re
import subprocess

import pytest

EP = os.path.join(os.path.dirname(__file__), "..", "docker", "entrypoint.sh")


def _src():
    return open(EP, encoding="utf-8").read()


def _name_rule():
    m = re.search(r"grep -Eq '(\^\[a-z0-9\][^']+)'", _src())
    assert m, "package names from the user's file are not checked"
    return m.group(1)


@pytest.mark.parametrize("name,ok", [
    ("libreoffice-calc", True), ("g++", True), ("python3.12", True),
    ("-oDPkg::Pre-Invoke::=/home/screenbox/x.sh", False), ("vim; rm -rf /", False),
    ("$(id)", False), ("Vim", False), ("", False),
])
def test_package_names(name, ok):
    rule = _name_rule()
    r = subprocess.run(["bash", "-c", 'printf "%s" "$1" | grep -Eq "$2"', "_", name, rule])
    assert (r.returncode == 0) is ok


def test_apt_options_end_before_the_names():
    assert re.search(r"apt-get install [^\n]*-- \$MISSING", _src())


def test_profile_restore_runs_as_the_desktop_user():
    assert re.search(r"gosu screenbox python3 - \"\$profile_dir\" <<'PYRESTORE'", _src())
