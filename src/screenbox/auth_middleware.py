"""Starlette middleware that extracts agent identity from request.

Supports X-API-Key header, Authorization: Bearer, and ?token= query param.
Sits in front of both MCP transport and HTTP API routes.
Sets per-request identity via contextvars so tool handlers can read it.
"""

import logging
import re
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .access import STRICT
from .request_context import resolve_api_key, set_identity, clear_identity

log = logging.getLogger("screenbox.auth")

# The MCP endpoints need a valid key when auth is required. They used to take anonymous calls,
# and anyone who reached the server (a desktop does) could drive every unassigned desktop.
REQUIRE_KEY = STRICT


# MCP session id -> the identity that opened it. Bounded: the oldest entries go first.
_SESSIONS: "dict[str, str]" = {}
_MAX_SESSIONS = 10000

# The SDK logs every new session id at INFO; a session id plus any key used to be enough.
logging.getLogger("mcp.server.streamable_http_manager").setLevel(logging.WARNING)


class RedactTokens(logging.Filter):
    """Access logs keep the path, never a key passed as ?token= (the README's MCP URL form)."""
    _RE = re.compile(r"((?:token|api_key|key)=)[^&\s\"]+", re.I)

    def filter(self, record):
        if record.args:
            record.args = tuple(self._RE.sub(r"\1<redacted>", a) if isinstance(a, str) else a
                                for a in record.args)
        if isinstance(record.msg, str):
            record.msg = self._RE.sub(r"\1<redacted>", record.msg)
        return True


def _needs_key(path: str) -> bool:
    # /api/* routes check the token themselves (the dashboard uses them).
    return not path.startswith("/api/")


class AgentAuthMiddleware(BaseHTTPMiddleware):
    """Extract X-API-Key from request, resolve to agent identity."""

    def __init__(self, app, registry):
        super().__init__(app)
        self._registry = registry

    async def dispatch(self, request: Request, call_next) -> Response:
        # Auth resolution order: X-API-Key header > Bearer token > ?token= query param
        api_key = request.headers.get("X-API-Key", "")
        if not api_key:
            auth = request.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                api_key = auth[7:]
        if not api_key:
            api_key = request.query_params.get("token", "")
        client_ip = request.client.host if request.client else "unknown"
        agent_id = None
        if api_key:
            agent_id, role = resolve_api_key(api_key, self._registry)
            if agent_id:
                set_identity(agent_id, role, ip=client_ip)
                log.info("Auth: agent=%s role=%s ip=%s path=%s",
                         agent_id, role, client_ip, request.url.path)
        if not agent_id:
            set_identity(None, "anonymous", ip=client_ip)
            if REQUIRE_KEY and _needs_key(request.url.path):
                log.warning("Refused %s %s from %s: %s", request.method, request.url.path, client_ip,
                            "wrong key" if api_key else "no key")
                clear_identity()
                return JSONResponse(
                    {"error": "API key required: send X-API-Key or Authorization: Bearer <key>. "
                              "An admin registers agents with desktop_manage(action='register')."},
                    status_code=401)
        sid = request.headers.get("mcp-session-id", "")
        who = agent_id or ""
        if sid and _SESSIONS.get(sid, who) != who:
            log.warning("Refused %s: MCP session opened by another identity (ip=%s)", request.url.path, client_ip)
            clear_identity()
            return JSONResponse({"error": "This MCP session belongs to another key."}, status_code=403)
        try:
            response = await call_next(request)
            new_sid = response.headers.get("mcp-session-id", "")
            if new_sid and new_sid not in _SESSIONS:
                if len(_SESSIONS) >= _MAX_SESSIONS:
                    for k in list(_SESSIONS)[:_MAX_SESSIONS // 2]:
                        del _SESSIONS[k]
                _SESSIONS[new_sid] = who
            elif sid and sid not in _SESSIONS:
                _SESSIONS[sid] = who  # a session opened before a restart of this process
            return response
        finally:
            clear_identity()
