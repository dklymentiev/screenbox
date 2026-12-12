"""Owner's re-review, MEDIUM items: create on an unowned existing desktop, smart_acquire
across assignments, --http/--sse without auth, session_id as a path."""
import sys
from unittest.mock import MagicMock, patch

import pytest

from screenbox.config import Config
from screenbox.manager import DesktopInfo, DesktopManager, DesktopState


def _mgr(tmp_path):
    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")), \
         patch.object(DesktopManager, "_start_sync_loop"):
        m = DesktopManager(Config(base_dir=str(tmp_path)))
    for d in ("bobs", "free"):
        m._desktops[d] = DesktopInfo(desktop_id=d, state=DesktopState.RUNNING)
    return m


def test_smart_acquire_skips_desktops_assigned_to_others(tmp_path):
    m = _mgr(tmp_path)
    owner = {"bobs": "bob"}.get
    r = m.smart_acquire("alice", allowed=lambda did: owner(did) in (None, "alice"))
    assert r["acquired"] and r["desktop_id"] == "free"
    r2 = m.smart_acquire("carol", allowed=lambda did: owner(did) in (None, "carol"))
    assert not r2.get("acquired")  # "free" is leased by alice now, "bobs" is bob's


def test_smart_acquire_named_desktop_respects_the_filter(tmp_path):
    m = _mgr(tmp_path)
    r = m.smart_acquire("alice", desktop_id="bobs", allowed=lambda did: did != "bobs")
    assert not r.get("acquired") and "error" in r


@pytest.mark.parametrize("sid", ["../../system", "/etc/passwd", "a/b", "..", "latest\\x"])
def test_session_id_is_not_a_path(tmp_path, sid):
    from screenbox import knowledge_compiler
    with pytest.raises(ValueError):
        knowledge_compiler._read_session_log("w1", sid)


@pytest.mark.parametrize("flag", ["--http", "--sse"])
def test_network_transports_always_go_through_auth(monkeypatch, flag):
    # --http and --sse ran mcp.run() directly, without the auth middleware.
    fake = MagicMock()
    monkeypatch.setitem(sys.modules, "screenbox.globals", fake)
    monkeypatch.setattr(sys, "argv", ["screenbox", flag])
    from screenbox import server
    with patch.object(server, "_run_dual") as dual:
        server.main()
    assert dual.called and not fake.mcp.run.called
