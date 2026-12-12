"""Logs never hold keys, and the server logs are not open to agents (third independent review).

desktop_manage logged its full result to system.jsonl: register's api_key, login's and
acquire's session_token, share tokens. Any agent could read it with
screenbox_logs(desktop_id="system"), because no one owns "system".
"""
import json

import pytest

from screenbox import access, request_context
from screenbox.logger import ActionLogger


def test_secrets_are_scrubbed_from_log_entries(tmp_path):
    lg = ActionLogger(tmp_path, "system")
    lg.log("desktop_manage", {"action": "login", "text": "the-api-key"},
           result={"registered": True, "api_key": "k-123", "nested": {"session_token": "s-456"},
                   "share": [{"token": "t-789abcdef", "url": "http://x/s/t-789abcdef"}]})
    raw = (tmp_path / "system.jsonl").read_text()
    for secret in ("k-123", "s-456", "t-789abcdef", "the-api-key"):
        assert secret not in raw, secret
    assert json.loads(raw.splitlines()[-1])["result"]["registered"] is True


def test_logger_refuses_a_path_as_desktop_id(tmp_path):
    with pytest.raises(ValueError):
        ActionLogger(tmp_path, "../../etc/x")


@pytest.mark.parametrize("name", ["system", "events"])
def test_server_logs_are_admin_only(name):
    class G:
        def check_desktop_access(self, agent, did):
            return None  # nobody owns them
    request_context.set_identity("alice", "agent")
    try:
        with pytest.raises(ValueError):
            access.authorize_desktop(G(), None, name)
    finally:
        request_context.clear_identity()
    request_context.set_identity("admin", "admin")
    try:
        access.authorize_desktop(G(), None, name)
    finally:
        request_context.clear_identity()


@pytest.mark.parametrize("tool", ["type_text", "desktop_type", "ext_type", "chrome_type", "clipboard_set"])
def test_typed_text_never_reaches_the_log(tmp_path, tool):
    lg = ActionLogger(tmp_path, "w1")
    lg.log(tool, {"text": "hunter2-Passw0rd!", "length": 17})
    raw = (tmp_path / "w1.jsonl").read_text()
    assert "hunter2" not in raw and '"length": 17' in raw
