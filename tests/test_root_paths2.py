"""Root-run steps in a desktop never act on what the desktop user controls (third review)."""
import json
import os
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")


def _read(*p):
    return open(os.path.join(ROOT, *p), encoding="utf-8").read()


def test_scripts_run_as_root_are_root_owned():
    # entrypoint.sh runs as root on every restart; a user-owned copy made any shell root.
    df = _read("docker", "Dockerfile")
    assert not re.search(r"chown -R screenbox:screenbox /opt/screenbox/bin", df)


def test_keyrings_folder_is_made_by_the_user():
    ep = _read("docker", "entrypoint.sh")
    block = ep[ep.index("gnome-keyring-daemon >/dev/null"):ep.index("gnome-keyring-daemon --unlock")]
    assert "gosu screenbox mkdir -p /home/screenbox/.local/share/keyrings" in block
    assert "chown -R" not in block


def test_restore_extracts_as_the_desktop_user(tmp_path):
    from screenbox.config import Config
    from screenbox.manager import DesktopInfo, DesktopManager, DesktopState
    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")), \
         patch.object(DesktopManager, "_start_sync_loop"):
        m = DesktopManager(Config(base_dir=str(tmp_path)))
    m._desktops["w1"] = DesktopInfo(desktop_id="w1", state=DesktopState.RUNNING)
    d = m.config.snapshot_dir("w1")
    d.mkdir(parents=True, exist_ok=True)
    (d / "snapshot-1-auto.tar.gz").write_bytes(b"tgz")
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    with patch("subprocess.run", run), \
         patch("screenbox.manager.upload_by_exec", lambda c, p, d, run=None: calls.append(["upload", p]) or True):
        assert m.restore("w1", "snapshot-1-auto.tar.gz")
    # No exec with stdin: the socket proxy refuses it.
    assert not any(c[:3] == ["docker", "exec", "-i"] for c in calls), calls
    flat = [" ".join(map(str, c)) for c in calls]
    assert not any("-u root" in f for f in flat), flat
    assert any("-u screenbox" in f and "--strip-components=2" in f for f in flat), flat


@pytest.mark.parametrize("app", ["a$(id).deb", "/tmp/x.deb", "-oDPkg::Pre-Invoke::=x", "vim; id"])
def test_install_refuses_names_that_are_not_packages(app, monkeypatch):
    import sys

    from mcp.server.fastmcp import FastMCP
    fake = MagicMock()
    # setitem, not patch.dict: patch.dict unloads every module imported inside it (cv2 cannot
    # be loaded twice in one process).
    monkeypatch.setitem(sys.modules, "screenbox.globals", fake)
    if True:
        mcp = FastMCP("t")
        mgr = MagicMock()
        from screenbox.tools import register_all
        register_all(mcp, lambda d: MagicMock(), lambda: mgr, lambda *a, **k: "")
        fn = {t.name: t.fn for t in mcp._tool_manager._tools.values()}["desktop_manage"]
        from screenbox import request_context
        request_context.set_identity("admin", "admin")
        try:
            out = json.loads(fn(action="install", desktop_id="w1", app=app))
        finally:
            request_context.clear_identity()
    assert "error" in out and not mgr.exec.called
