"""MCP session garbage collection.

The MCP Python SDK (StreamableHTTPSessionManager) stores sessions in an
in-memory dict but never cleans them up.  Clients rarely send DELETE to
terminate sessions, so they accumulate until the process runs out of
memory and restarts -- which drops all active sessions at once.

This module adds:
  - Activity tracking per session (via Starlette middleware)
  - Periodic GC that terminates idle / expired sessions
  - Hard cap on concurrent sessions (evicts oldest idle when exceeded)

Usage (in server.py _run_dual):
    tracker = SessionTracker.from_config(config)
    # add SessionActivityMiddleware to Starlette middleware list
    # spawn tracker.run_gc(session_manager) in the lifespan task group
"""

import logging
import os
import time
from typing import TYPE_CHECKING

import anyio
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

if TYPE_CHECKING:
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from .config import Config

log = logging.getLogger("screenbox.session_gc")

MCP_SESSION_ID_HEADER = "mcp-session-id"


class SessionTracker:
    """Tracks MCP session activity and runs periodic garbage collection.

    Thread-safety: touch() is called from ASGI request handlers (async).
    The GC loop runs in the same anyio task group.  All dict mutations are
    done in a single async task or are simple dict assignments (atomic in
    CPython), so no explicit lock is needed.
    """

    def __init__(
        self,
        session_ttl: int = 3600,
        idle_timeout: int = 600,
        max_sessions: int = 200,
        gc_interval: int = 60,
    ):
        self.session_ttl = session_ttl
        self.idle_timeout = idle_timeout
        self.max_sessions = max_sessions
        self.gc_interval = gc_interval

        # session_id -> timestamp
        self._activity: dict[str, float] = {}
        self._created: dict[str, float] = {}

    @classmethod
    def from_config(cls, config: "Config") -> "SessionTracker":
        """Create from Screenbox config, with env-var overrides."""
        return cls(
            session_ttl=int(os.environ.get(
                "SCREENBOX_SESSION_TTL",
                config.get("session_ttl", 3600),
            )),
            idle_timeout=int(os.environ.get(
                "SCREENBOX_SESSION_IDLE_TIMEOUT",
                config.get("session_idle_timeout", 600),
            )),
            max_sessions=int(os.environ.get(
                "SCREENBOX_SESSION_MAX",
                config.get("session_max", 200),
            )),
            gc_interval=int(os.environ.get(
                "SCREENBOX_SESSION_GC_INTERVAL",
                config.get("session_gc_interval", 60),
            )),
        )

    # -- Activity tracking --

    def touch(self, session_id: str) -> None:
        """Record activity for a session (called on every /mcp request)."""
        self._activity[session_id] = time.monotonic()
        # Auto-register if we see a session for the first time
        if session_id not in self._created:
            self._created[session_id] = time.monotonic()

    # -- GC loop --

    async def run_gc(self, sm: "StreamableHTTPSessionManager") -> None:
        """Run the GC loop forever.  Intended to be spawned in a task group."""
        log.info(
            "Session GC started (ttl=%ds, idle=%ds, max=%d, interval=%ds)",
            self.session_ttl, self.idle_timeout,
            self.max_sessions, self.gc_interval,
        )
        while True:
            await anyio.sleep(self.gc_interval)
            try:
                swept = await self.sweep(sm)
                active = len(sm._server_instances)
                if swept:
                    log.info("Session GC: swept %d sessions (%d active)", swept, active)
                else:
                    log.debug("Session GC: 0 swept (%d active)", active)
            except Exception:
                log.exception("Session GC sweep failed")

    async def sweep(self, sm: "StreamableHTTPSessionManager") -> int:
        """One GC pass.  Returns number of sessions terminated."""
        now = time.monotonic()
        swept = 0

        # Discover sessions the tracker doesn't know about yet
        for sid in list(sm._server_instances):
            if sid not in self._created:
                self._created[sid] = now
                self._activity[sid] = now

        # Check each tracked session
        for sid in list(self._created):
            transport = sm._server_instances.get(sid)
            if transport is None:
                # Already removed (e.g. crashed).  Clean up our tracking.
                self._created.pop(sid, None)
                self._activity.pop(sid, None)
                continue

            # Skip if terminated already
            if transport.is_terminated:
                self._created.pop(sid, None)
                self._activity.pop(sid, None)
                sm._server_instances.pop(sid, None)
                swept += 1
                continue

            age = now - self._created.get(sid, now)
            idle = now - self._activity.get(sid, now)

            # Decide if eviction is warranted
            evict = False
            reason = ""

            if self.session_ttl > 0 and age > self.session_ttl:
                evict = True
                reason = f"max_age ({age:.0f}s > {self.session_ttl}s)"
            elif self.idle_timeout > 0 and idle > self.idle_timeout:
                evict = True
                reason = f"idle ({idle:.0f}s > {self.idle_timeout}s)"

            if not evict:
                continue

            # Safety: skip sessions with in-flight requests
            if transport._request_streams:
                log.debug(
                    "Session %s eligible for GC (%s) but has %d active streams, skipping",
                    sid[:12], reason, len(transport._request_streams),
                )
                continue

            log.info("Terminating session %s: %s", sid[:12], reason)
            try:
                await transport.terminate()
            except Exception:
                log.exception("Failed to terminate session %s", sid[:12])
            sm._server_instances.pop(sid, None)
            self._created.pop(sid, None)
            self._activity.pop(sid, None)
            swept += 1

        # Enforce max_sessions: evict oldest idle sessions
        if self.max_sessions > 0:
            while len(sm._server_instances) > self.max_sessions:
                evicted = await self._evict_oldest_idle(sm)
                if evicted:
                    swept += 1
                else:
                    break  # all remaining sessions are busy

        return swept

    async def _evict_oldest_idle(self, sm: "StreamableHTTPSessionManager") -> bool:
        """Evict the single oldest idle session.  Returns True if one was evicted."""
        oldest_sid = None
        oldest_activity = float("inf")

        for sid, ts in self._activity.items():
            transport = sm._server_instances.get(sid)
            if transport and not transport._request_streams and not transport.is_terminated:
                if ts < oldest_activity:
                    oldest_activity = ts
                    oldest_sid = sid

        if oldest_sid is None:
            return False

        transport = sm._server_instances.get(oldest_sid)
        if transport:
            log.info("Evicting oldest idle session %s (max_sessions=%d)",
                     oldest_sid[:12], self.max_sessions)
            try:
                await transport.terminate()
            except Exception:
                log.exception("Failed to terminate session %s", oldest_sid[:12])
            sm._server_instances.pop(oldest_sid, None)

        self._created.pop(oldest_sid, None)
        self._activity.pop(oldest_sid, None)
        return True


class SessionActivityMiddleware(BaseHTTPMiddleware):
    """Starlette middleware that records activity for MCP sessions.

    Reads the Mcp-Session-Id header on /mcp requests and calls
    tracker.touch() to update the last-activity timestamp.
    """

    def __init__(self, app, tracker: SessionTracker):
        super().__init__(app)
        self._tracker = tracker

    async def dispatch(self, request: Request, call_next) -> Response:
        session_id = request.headers.get(MCP_SESSION_ID_HEADER)
        if session_id and request.url.path == "/mcp":
            self._tracker.touch(session_id)
        response = await call_next(request)
        return response
