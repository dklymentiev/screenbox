"""MCP access control (independent review before the 0.17 release).

The MCP endpoint took calls without a key: the caller's identity fell back to the server's
own user name, which passed the strict-mode check, so anyone who could reach the server (a
desktop, since 0.17 the server sits on every desktop's network) could run shell commands on
every unassigned desktop, register itself an API key, and share or restore any desktop.
Docker is not used; screenbox.globals is replaced by a stand-in.
"""
import json
import sys
from unittest.mock import MagicMock

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from screenbox import request_context
from screenbox.access import AccessGuard

# -- The endpoint itself ---------------------------------------------------------------------

class _Registry:
    def _get_conn(self):
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = None  # no registered agent matches
        return conn


def _app(monkeypatch, strict=True):
    import screenbox.auth_middleware as am
    monkeypatch.setattr(request_context, "_API_TOKEN", "master-token", raising=False)
    monkeypatch.setattr(am, "REQUIRE_KEY", strict, raising=False)

    async def ok(request):
        return PlainTextResponse(str(request_context.get_current_agent()))
    routes = [Route("/mcp", ok, methods=["GET", "POST"]), Route("/sse", ok),
              Route("/api/desktop/list", ok)]
    return TestClient(Starlette(routes=routes,
                                middleware=[Middleware(am.AgentAuthMiddleware, registry=_Registry())]))


def test_mcp_without_a_key_is_refused(monkeypatch):
    c = _app(monkeypatch)
    assert c.post("/mcp", json={}).status_code == 401
    assert c.get("/sse").status_code == 401


def test_mcp_with_a_wrong_key_is_refused(monkeypatch):
    c = _app(monkeypatch)
    assert c.post("/mcp", json={}, headers={"X-API-Key": "nope"}).status_code == 401


def test_mcp_with_the_key_works(monkeypatch):
    c = _app(monkeypatch)
    r = c.post("/mcp", json={}, headers={"Authorization": "Bearer master-token"})
    assert r.status_code == 200 and r.text == "admin"


def test_http_api_keeps_its_own_check(monkeypatch):
    # /api/* routes check the token themselves; the middleware only resolves identity there.
    c = _app(monkeypatch)
    assert c.get("/api/desktop/list").status_code == 200


# -- desktop_manage ----------------------------------------------------------------------------

class _Reg:
    def __init__(self):
        self.assigned = {"theirs": "bob", "mine": "alice"}
        self.register_agent = MagicMock(return_value="new-key")
        self.create_share = MagicMock(return_value={"token": "t"})
        self.revoke_desktop_shares = MagicMock(return_value=1)
        self.is_locked = MagicMock(return_value=False)
        self.login = MagicMock(return_value="session-1")
        self.assign_desktop = MagicMock()

    def get_assignment(self, desktop_id):
        return self.assigned.get(desktop_id)

    def get_agent_desktops(self, agent_id):
        return [d for d, a in self.assigned.items() if a == agent_id]


@pytest.fixture
def manage(monkeypatch):
    from mcp.server.fastmcp import FastMCP
    reg = _Reg()
    fake = MagicMock()
    fake.registry = reg
    fake.guard = AccessGuard(reg)
    fake.AGENT_ID = "unknown"
    fake.format_recent_actions.return_value = ""
    monkeypatch.setitem(sys.modules, "screenbox.globals", fake)
    monkeypatch.setenv("SCREENBOX_TRANSPORT", "http")
    mcp = FastMCP("test")
    mgr = MagicMock()
    from screenbox.tools import register_all
    register_all(mcp, lambda d: MagicMock(), lambda: mgr, lambda *a, **k: "")
    fn = {t.name: t.fn for t in mcp._tool_manager._tools.values()}["desktop_manage"]

    def call(as_agent, role="agent", **kw):
        request_context.set_identity(as_agent, role)
        try:
            return json.loads(fn(**kw))
        finally:
            request_context.clear_identity()
    return call, reg, mgr, fake.guard


def test_register_is_admin_only(manage):
    call, reg, _, _ = manage
    out = call("alice", action="register", agent_id="mallory")
    assert "error" in out and not reg.register_agent.called
    out = call("admin", role="admin", action="register", agent_id="carol")
    assert out.get("api_key") == "new-key"


def test_share_needs_access_to_the_desktop(manage):
    call, reg, _, _ = manage
    out = call("alice", action="share", desktop_id="theirs")
    assert "error" in out and not reg.create_share.called
    out = call("alice", action="share", desktop_id="mine")
    assert "error" not in out


@pytest.mark.parametrize("action", ["unshare", "snapshot_restore", "snapshot_save", "release", "pause"])
def test_other_agents_desktop_is_refused(manage, action):
    call, reg, mgr, _ = manage
    out = call("alice", action=action, desktop_id="theirs")
    assert "error" in out
    assert not reg.revoke_desktop_shares.called
    assert not mgr.restore.called and not mgr.snapshot.called and not mgr.release.called and not mgr.pause.called


def test_acquire_only_for_yourself(manage):
    call, _, mgr, _ = manage
    out = call("alice", action="acquire", desktop_id="mine", agent_id="bob")
    assert "error" in out and not mgr.acquire.called


def test_login_over_the_network_sets_no_global_identity(manage):
    # One MCP login used to become every client's identity (one guard for the process).
    call, _, _, guard = manage
    out = call(None, role="anonymous", action="login", agent_id="alice", text="alice-key")
    assert guard.current_agent is None
    assert "error" not in out


def test_no_identity_is_refused(manage):
    call, _, mgr, _ = manage
    out = call(None, role="anonymous", action="snapshot_restore", desktop_id="mine")
    assert "error" in out and not mgr.restore.called


@pytest.mark.parametrize("action", ["record_list", "status", "snapshot_list", "share"])
def test_a_path_is_not_a_desktop_id(manage, action):
    call, reg, _, _ = manage
    out = call("admin", role="admin", action=action, desktop_id="../../x")
    assert "error" in out and not reg.create_share.called


def test_profile_name_is_not_a_path(manage):
    call, _, mgr, _ = manage
    out = call("admin", role="admin", action="create", desktop_id="w1", profile="../../etc/passwd")
    assert "error" in out and not mgr.create.called


# -- Every tool that takes a desktop_id checks access (second independent review) --------------

@pytest.fixture
def tools(monkeypatch, tmp_path):
    from mcp.server.fastmcp import FastMCP

    from screenbox import access
    reg = _Reg()
    guard = AccessGuard(reg)
    fake = MagicMock()
    fake.registry = reg
    fake.guard = guard
    fake.AGENT_ID = "unknown"
    fake.format_recent_actions.return_value = ""
    fake.authorize_desktop = lambda d: access.authorize_desktop(guard, None, d)
    monkeypatch.setitem(sys.modules, "screenbox.globals", fake)
    monkeypatch.setenv("SCREENBOX_TRANSPORT", "http")
    mcp = FastMCP("test")
    mgr = MagicMock()
    mgr.config.logs_dir = tmp_path
    from screenbox.tools import register_all
    register_all(mcp, lambda d: MagicMock(), lambda: mgr, lambda *a, **k: "")
    fns = {t.name: t.fn for t in mcp._tool_manager._tools.values()}

    def call(as_agent, name, **kw):
        request_context.set_identity(as_agent, "agent")
        try:
            return fns[name](**kw)
        finally:
            request_context.clear_identity()
    return call, mgr


@pytest.mark.parametrize("name,kw", [
    ("desktop_file", {"action": "download", "path": "/home/screenbox/.config/chromium/Default/Cookies"}),
    ("desktop_file", {"action": "upload", "path": "/home/screenbox/x", "content_base64": "eA=="}),
    ("desktop_file", {"action": "upload_tar", "content_base64": "eA==", "dest_dir": "/etc"}),
    ("screenbox_logs", {}),
    ("desktop_compile_knowledge", {}),
    ("desktop_add_knowledge", {"app": "Calc", "fact": "x"}),
])
def test_tools_refuse_another_agents_desktop(tools, name, kw):
    call, mgr = tools
    out = call("alice", name, desktop_id="theirs", **kw)
    assert "error" in str(out).lower() and "assigned" in str(out)
    assert not mgr.file_download.called and not mgr.file_upload.called and not mgr.file_upload_tar.called


def test_tools_refuse_a_path_as_desktop_id(tools):
    call, _ = tools
    out = call("alice", "screenbox_logs", desktop_id="../../etc/x")
    assert "invalid desktop_id" in str(out).lower()


def test_tools_still_work_on_your_own_desktop(tools):
    call, mgr = tools
    mgr.file_download.return_value = b"hi"
    out = json.loads(call("alice", "desktop_file", desktop_id="mine", action="download", path="/home/screenbox/a"))
    assert out.get("size") == 2


# -- An MCP session belongs to the key that opened it (second independent review) --------------

def _session_app(monkeypatch):
    import screenbox.auth_middleware as am
    monkeypatch.setattr(request_context, "_API_TOKEN", "master-token", raising=False)
    monkeypatch.setattr(am, "REQUIRE_KEY", True, raising=False)
    monkeypatch.setattr(request_context, "resolve_api_key",
                        lambda k, r: {"master-token": ("admin", "admin"), "key-a": ("alice", "agent"),
                                      "key-b": ("bob", "agent")}.get(k, (None, "anonymous")))
    monkeypatch.setattr(am, "resolve_api_key", request_context.resolve_api_key)
    am._SESSIONS.clear()

    async def mcp(request):
        r = PlainTextResponse(str(request_context.get_current_agent()))
        if "mcp-session-id" not in request.headers:
            r.headers["mcp-session-id"] = "sess-1"
        return r
    return TestClient(Starlette(routes=[Route("/mcp", mcp, methods=["POST"])],
                                middleware=[Middleware(am.AgentAuthMiddleware, registry=_Registry())]))


def test_a_session_keeps_the_key_that_opened_it(monkeypatch):
    c = _session_app(monkeypatch)
    assert c.post("/mcp", headers={"X-API-Key": "key-a"}).headers["mcp-session-id"] == "sess-1"
    ok = c.post("/mcp", headers={"X-API-Key": "key-a", "mcp-session-id": "sess-1"})
    assert ok.status_code == 200
    # Another valid key on alice's session: refused (it used to run as alice, or as admin).
    assert c.post("/mcp", headers={"X-API-Key": "key-b", "mcp-session-id": "sess-1"}).status_code == 403
    assert c.post("/mcp", headers={"X-API-Key": "master-token", "mcp-session-id": "sess-1"}).status_code == 403


def test_access_log_never_shows_a_token():
    import logging

    from screenbox.auth_middleware import RedactTokens
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4:5", "POST", "/mcp?token=master-token&x=1", "1.1", 200), None)
    RedactTokens().filter(rec)
    line = rec.getMessage()
    assert "master-token" not in line and "token=<redacted>&x=1" in line


def test_ocr_writes_no_debug_images_by_default():
    import re
    src = open(__import__("screenbox.desktop.ocr", fromlist=["x"]).__file__).read()
    saves = re.findall(r'\n\s+(.*\.save\(f"\{debug_dir\}/)', src)
    assert saves and all(s.startswith("debug_dir and ") for s in saves)
    assert '"/tmp/ocr-debug"' not in src


def test_an_existing_unowned_desktop_is_not_handed_over(manage):
    call, reg, mgr, _ = manage
    mgr.get.return_value = MagicMock()  # exists; nobody owns "spare"
    out = call("alice", action="create", desktop_id="spare")
    assert "error" in out and "not yours" in out["error"] and not mgr.create.called


def test_agent_can_create_but_not_take_over_a_desktop(manage):
    call, reg, mgr, _ = manage
    mgr.create.return_value = MagicMock(desktop_id="new1", state=MagicMock(value="running"))
    out = call("alice", action="create", desktop_id="theirs")
    assert "error" in out and "assigned" in out["error"] and not mgr.create.called
    mgr.get.return_value = None  # a new id: no such desktop yet
    try:
        call("alice", action="create", desktop_id="new1")
    except TypeError:
        pass  # the stand-in manager's reply is not JSON; only the call matters here
    assert mgr.create.called  # a registered agent may create (it used to be refused always)


@pytest.mark.parametrize("action", ["destroy", "share", "snapshot_restore", "pause"])
def test_a_leased_desktop_is_refused_to_others(manage, action):
    call, reg, mgr, guard = manage
    import screenbox.globals as g
    from screenbox import access
    leased = MagicMock(acquired_by="bob", acquired_at=__import__("time").time())
    mgr.get.return_value = leased
    mgr.lease_ttl = 600
    g.authorize_desktop = lambda d: access.authorize_desktop(guard, mgr, d)
    out = call("alice", action=action, desktop_id="free1", confirm=True)
    assert "error" in out and "locked by agent 'bob'" in out["error"]
    assert not mgr.destroy.called and not reg.create_share.called and not mgr.restore.called


def test_image_name_is_checked(manage):
    call, _, mgr, _ = manage
    out = call("admin", role="admin", action="create", desktop_id="w1", image='screenbox:<img src=x onerror=alert(1)>')
    assert "error" in out and not mgr.create.called


def test_dashboard_escapes_desktop_fields():
    import os
    import re
    js = open(os.path.join(os.path.dirname(__file__), "..", "dashboard", "static", "app.js")).read()
    for field in ("d.image", "d.resolution", "d.assigned_name", "d.acquired_by"):
        raw = re.findall(r"(?<!esc\()" + re.escape(field) + r"(?:\.replace\([^)]*\))?\)?", js)
        unescaped = [m for m in re.findall(r"[^\n]*" + re.escape(field) + r"[^\n]*", js)
                     if "push(" in m or "+=" in m]
        assert all("esc(" in line for line in unescaped), (field, unescaped)
