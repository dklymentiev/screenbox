"""Dashboard browser sessions and the Host check.

The session cookie used to be the API token itself: whoever got the cookie (a DNS-rebinding
page in auto mode, for one) had the master key to the MCP server. Now the cookie is a random
session id; only its hash is kept, on the data volume, so sessions survive a restart.

The Host check stops DNS rebinding: a page whose own name resolves to 127.0.0.1 keeps its own
name in Host. Allowed: loopback, the share host, and SCREENBOX_DASHBOARD_HOSTS.
"""
import hashlib
import json
import os
import secrets
import threading
import time

SESSION_DAYS = 30

_lock = threading.Lock()
_sessions = None  # sha256(session id) -> expiry (epoch seconds)


def _path() -> str:
    return os.environ.get("SCREENBOX_DASHBOARD_SESSIONS", "/data/screenbox/dashboard-sessions.json")


def _hash(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def _load() -> dict:
    global _sessions
    if _sessions is None:
        try:
            with open(_path(), encoding="utf-8") as f:
                _sessions = {k: float(v) for k, v in json.load(f).items()}
        except (OSError, ValueError):
            _sessions = {}
    return _sessions


def _save():
    tmp = _path() + ".tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(_sessions, f)
        os.replace(tmp, _path())
    except OSError:
        pass  # sessions then last until the next restart


def new_session() -> str:
    sid = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        s = _load()
        for k in [k for k, exp in s.items() if exp < now]:
            del s[k]
        s[_hash(sid)] = now + SESSION_DAYS * 86400
        _save()
    return sid


def valid(sid: str) -> bool:
    if not sid:
        return False
    with _lock:
        exp = _load().get(_hash(sid))
    return bool(exp and exp > time.time())


def allowed_hosts() -> set:
    hosts = {"localhost", "127.0.0.1", "::1"}
    for var in ("SCREENBOX_DASHBOARD_HOSTS", "SCREENBOX_SHARE_HOST", "SCREENBOX_NOVNC_HOST"):
        hosts.update(h.strip().lower() for h in os.environ.get(var, "").split(",") if h.strip())
    return hosts


def host_ok(host_header: str) -> bool:
    if not host_header:
        return True  # HTTP/1.0 tools; a browser always sends Host
    name = host_header.strip().lower()
    if name.startswith("["):
        name = name[1:name.find("]")]
    elif name.count(":") == 1:
        name = name.rsplit(":", 1)[0]
    return name in allowed_hosts()
