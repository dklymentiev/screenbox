"""Dashboard sessions and Host check (independent review before the 0.17 release).

The browser cookie was the API token itself, handed out in "auto" mode to any visit; with no
Host check, a DNS-rebinding page could collect it and use the MCP server's master key.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dashboard"))
import web_auth  # noqa: E402


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENBOX_DASHBOARD_SESSIONS", str(tmp_path / "sessions.json"))
    monkeypatch.delenv("SCREENBOX_DASHBOARD_HOSTS", raising=False)
    monkeypatch.delenv("SCREENBOX_SHARE_HOST", raising=False)
    monkeypatch.delenv("SCREENBOX_NOVNC_HOST", raising=False)
    web_auth._sessions = None
    yield
    web_auth._sessions = None


def test_session_is_not_the_api_token(monkeypatch):
    sid = web_auth.new_session()
    assert web_auth.valid(sid)
    assert not web_auth.valid("master-api-token")
    assert not web_auth.valid("")


def test_only_hashes_are_stored(tmp_path):
    sid = web_auth.new_session()
    raw = (tmp_path / "sessions.json").read_text()
    assert sid not in raw and len(json.loads(raw)) == 1


def test_sessions_survive_a_restart():
    sid = web_auth.new_session()
    web_auth._sessions = None  # a restart
    assert web_auth.valid(sid)


def test_expired_session_is_refused(monkeypatch):
    sid = web_auth.new_session()
    monkeypatch.setattr(web_auth.time, "time", lambda: 10 ** 11)
    assert not web_auth.valid(sid)


@pytest.mark.parametrize("host,ok", [
    ("localhost:16000", True), ("127.0.0.1:16000", True), ("[::1]:16000", True), ("", True),
    ("evil.example", False), ("evil.example:16000", False), ("127.0.0.1.evil.example", False),
])
def test_host_check(host, ok):
    assert web_auth.host_ok(host) is ok


def test_configured_hosts(monkeypatch):
    monkeypatch.setenv("SCREENBOX_DASHBOARD_HOSTS", "screenbox.example.org, desk.lan")
    assert web_auth.host_ok("screenbox.example.org")
    assert web_auth.host_ok("DESK.LAN:443")
    assert not web_auth.host_ok("other.example.org")


def test_default_mode_is_token(monkeypatch):
    monkeypatch.delenv("SCREENBOX_DASHBOARD_AUTH", raising=False)
    import importlib

    import config
    importlib.reload(config)
    assert config.DASHBOARD_AUTH == "token"
