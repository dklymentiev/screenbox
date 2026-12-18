"""Screenbox global state and MCP server instance.

This module provides the shared state (manager, config, loggers) and the
FastMCP server instance with tool instructions. Tool handlers are registered
from the tools/ package at import time.
"""

import atexit
import json
import logging
import os
import re
import time
from mcp.server.fastmcp import FastMCP

from .auth import TokenAuth
from .config import Config
from .desktop import Desktop
from .events import event_bus
from .logger import ActionLogger, _gen_session_id
from .manager import DesktopManager, DesktopState
from .access import AccessGuard
from .registry import Registry
from .request_context import get_current_agent, get_current_role, is_admin, set_identity, ADMIN_KEY

log = logging.getLogger("screenbox")

# -- Shared state --

config = Config()


def _on_state_change(event: str, desktop_id: str, data: dict):
    """Forward manager state changes to the event bus."""
    event_bus.emit(event, desktop_id, data)


manager = DesktopManager(config, on_state_change=_on_state_change)
manager.start_idle_checker(interval_seconds=60)

# -- Auth --
# Auth is optional: enabled only when SCREENBOX_MASTER_SECRET is set
# or when ~/.screenbox/master-secret file exists.
# When disabled, all agents have full access (single-user mode).
_auth_enabled = bool(os.environ.get("SCREENBOX_MASTER_SECRET"))
token_auth: TokenAuth | None = TokenAuth(base_dir=config.base_dir) if _auth_enabled else None

# -- Agent Registry (SQLite) --
registry = Registry(config.base_dir / "screenbox.db")
# Locked desktops cannot be destroyed or have their data deleted, whatever the entry point.
manager.protection_check = registry.is_locked

# -- Unified Access Guard --
# Single auth controller for both MCP tools and HTTP API.
# SCREENBOX_REQUIRE_AUTH=true enables strict mode (all operations require auth).
guard = AccessGuard(registry)

AGENT_ID: str = os.environ.get("SCREENBOX_AGENT_ID", os.environ.get("USER", "unknown"))

# For stdio transport: if admin key is set, auto-authenticate as admin
# (stdio = single agent process, identity is fixed for lifetime)
_transport = os.environ.get("SCREENBOX_TRANSPORT", "stdio")
if _transport == "stdio" and ADMIN_KEY:
    set_identity("admin", "admin")
    log.info("stdio transport: auto-authenticated as admin (SCREENBOX_ADMIN_KEY set)")
elif _transport == "stdio" and AGENT_ID != "unknown":
    # Desktops it creates are assigned to it, and an assignment refers to an agent row: without
    # one every create failed on the foreign key. stdio has no login, so the key is never used.
    if AGENT_ID not in {a["id"] for a in registry.list_agents()}:
        registry.register_agent(AGENT_ID, "local stdio client")
    set_identity(AGENT_ID, "agent")
    log.info("stdio transport: identity set to %s", AGENT_ID)
SESSION_ID: str = _gen_session_id()

# -- Session loggers (one per desktop) --

_loggers: dict[str, ActionLogger] = {}


def _close_loggers() -> None:
    """Close all active session loggers on shutdown."""
    for logger in _loggers.values():
        try:
            logger.close()
        except Exception:
            pass


atexit.register(_close_loggers)


def get_logger(desktop_id: str) -> ActionLogger:
    """Get or create an ActionLogger for a desktop session."""
    if desktop_id not in _loggers:
        _loggers[desktop_id] = ActionLogger(
            config.logs_dir, desktop_id,
            log_keystrokes=config.get("log_keystrokes", False),
            session_id=SESSION_ID,
            agent_id=AGENT_ID,
        )
    return _loggers[desktop_id]


def check_intent(tool: str, intent: str) -> str:
    """Check if intent is provided when require_intent is enabled.

    Returns warning string to append to tool response, or empty string.
    """
    if intent:
        return ""
    if not config.get("require_intent", False):
        return ""
    # Skip for tools that don't need intent (info, help, system)
    skip_tools = {"screenbox_info", "screenbox_logs", "desktop_help",
                  "desktop_knowledge_search", "desktop_screenshot"}
    if tool in skip_tools:
        return ""
    return ("\n\n[WARNING] intent parameter is empty. "
            "Explain WHY you are performing this action -- "
            "it improves knowledge compilation quality.")


def log_action(desktop_id: str, tool: str, args: dict,
               result: object = None, start_time: float = 0,
               intent: str = "", step: str = "") -> str:
    """Log a tool invocation to the desktop's action log.

    Returns intent warning string (empty if intent provided or not required).
    """
    duration = int((time.time() - start_time) * 1000) if start_time else None
    from .request_context import get_current_ip
    effective_agent = get_current_agent() or AGENT_ID
    source_ip = get_current_ip()
    get_logger(desktop_id).log(
        tool, args, result=result, duration_ms=duration,
        agent_id=effective_agent, intent=intent or None, step=step or None,
        source_ip=source_ip or None,
    )
    # Update last_tool_call to prevent idle auto-pause
    manager.touch(desktop_id)
    return check_intent(tool, intent)


def format_recent_actions(desktop_id: str, limit: int = 8) -> str:
    """Format last N actions as a compact [RECENT ACTIONS] block for injection."""
    # Read more than limit to compensate for filtered internal entries
    entries = get_logger(desktop_id).read_recent(limit * 3)
    if not entries:
        return ""
    # Skip internal Desktop-level logs (duplicates of tool-level logs)
    # and intermediate smart_screenshot wrapper
    _SKIP = {"screenshot", "shell", "click", "double_click", "type_text",
             "key", "scroll", "drag", "desktop_smart_screenshot"}
    lines = []
    for e in entries:
        tool = e.get("tool", "?")
        if tool in _SKIP:
            continue
        ts = e.get("timestamp", "")[-13:-1]  # HH:MM:SS.mmm
        args = e.get("args", {})
        compact = " ".join(f"{k}={json.dumps(v)[:40]}" for k, v in args.items()
                           if v and k != "desktop_id")
        dur = f" {e['duration_ms']}ms" if e.get("duration_ms") else ""
        err = " ERROR" if e.get("level") == "error" else ""
        lines.append(f"  {ts} {tool}({compact}){dur}{err}")
    lines = lines[-limit:]
    if not lines:
        return ""
    return "[RECENT ACTIONS]\n" + "\n".join(lines)


# -- Desktop access with validation --

_VALID_ID = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$')


def get_desktop(desktop_id: str) -> Desktop:
    """Get Desktop interaction object, validating ID and state.

    Raises ValueError if desktop_id is invalid, not found, paused,
    human-controlled, or locked by another agent.
    """
    if not desktop_id or not _VALID_ID.match(desktop_id):
        raise ValueError(
            f"Invalid desktop_id '{desktop_id}'. "
            "Must be 1-64 chars, alphanumeric/dash/underscore, start with alphanumeric."
        )
    info = manager.get(desktop_id)
    if not info:
        # Try to discover externally-created desktops (dashboard, docker CLI)
        manager._recover_existing()
        info = manager.get(desktop_id)
    if not info:
        raise ValueError(f"Desktop '{desktop_id}' not found. Use desktop_create first.")
    if info.state == DesktopState.HUMAN_CONTROLLED:
        raise ValueError(json.dumps({
            "error": "DESKTOP_HUMAN_CONTROLLED",
            "desktop_id": desktop_id,
            "message": "Human has taken control. Poll desktop_status to check when released.",
        }))
    if info.state == DesktopState.PAUSED:
        raise ValueError(f"Desktop '{desktop_id}' is paused. Use desktop_resume first.")
    if info.state != DesktopState.RUNNING:
        raise ValueError(f"Desktop '{desktop_id}' is not running (state={info.state.value}).")
    # Auto-release expired leases
    if info.acquired_by and info.acquired_at and time.time() - info.acquired_at > manager.lease_ttl:
        info.acquired_by = None
        info.acquired_at = None
        info.session_token = None
    # Resolve identity: per-request contextvar > MCP session > env var
    # Over the network the key is the identity; the server's own user name is not (it let
    # anonymous calls through the strict check). stdio has one client, so the old fallback stays.
    if _transport == "stdio":
        effective_agent = get_current_agent() or guard.current_agent or AGENT_ID
    else:
        effective_agent = get_current_agent()
    effective_role = get_current_role()
    # Admin bypasses all access checks
    if effective_role != "admin":
        if info.acquired_by and info.acquired_by != effective_agent:
            raise ValueError(
                f"Desktop '{desktop_id}' is locked by agent '{info.acquired_by}'. "
                f"Use desktop_release or wait for lock expiry."
            )
        # Check ownership/assignment
        guard.check_desktop_access(effective_agent, desktop_id)
    # Implicit heartbeat: every tool call refreshes the lease
    if info.acquired_by and info.acquired_by == effective_agent:
        info.acquired_at = time.time()
    return Desktop(manager, desktop_id,
                   action_logger=get_logger(desktop_id), agent_id=effective_agent)


def authorize_desktop(desktop_id: str) -> None:
    """The access check every desktop tool runs first (see tools.register_all)."""
    from .access import authorize_desktop as _authorize
    fallback = (guard.current_agent or AGENT_ID) if _transport == "stdio" else None
    _authorize(guard, manager, desktop_id, fallback_agent=fallback)


# -- MCP server instance --

MCP_INSTRUCTIONS = """\
Screenbox: Linux desktops for AI agents. screenbox_info() lists desktops and config.

Auth: X-API-Key or Authorization: Bearer, on every request. An admin registers an agent with \
desktop_manage(action="register", agent_id=...); the agent keeps the api_key it returns.

## Web pages: desktop_chrome first
- page_map: the page's controls, numbered, with a dialog shown alone when one is open.
- real_click(element=N | text=... | selector=...): a real mouse click. It says what covers \
the target instead of clicking under a dialog, and what changed on the page after the click \
(no need to read the page again). By text it scrolls a list that loads more until the item \
is there: do not scroll by hand first.
- type(selector, text, clear?): click the field, then real typing.
- attach(path, selector | text): put a desktop file into a page's file field.
- page_read / view_read / content(selector): text.  wait_for("selector:..." | "url:..."): \
returns as soon as it holds.
- Replies carry modalNote when a window is open over the page and dialogs when a browser \
alert/confirm was answered: read them before the next step.
There is no eval and no CDP: page_map + real_click + type do the work.

## Other windows: screenshot -> look -> click
desktop_screenshot shows a scaled image; get click points only from desktop_look(cell=N), \
then desktop_click(x, y). Prefer desktop_key shortcuts and desktop_window actions \
(activate, maximize, close) over clicking.

## Text
Browser fields: desktop_type. Long text in other apps: put it on the clipboard with \
desktop_shell("printf '...' | DISPLAY=:99 xclip -selection clipboard"), then ctrl+v. \
Files: write them with desktop_shell, faster than pasting into an editor.

## After launching an app
Take a screenshot first: dismiss restore/update dialogs and check focus before typing.

Pass intent= on every call: why you are doing it (it is logged for later agents).
"""

# Determine host for DNS rebinding protection.
# When deployed on a network (0.0.0.0), disable DNS rebinding checks
# so external clients can connect using the server's real hostname/IP.
_mcp_host = os.environ.get("SCREENBOX_HOST", "127.0.0.1")
_mcp_kwargs: dict = {"instructions": MCP_INSTRUCTIONS}
if _mcp_host != "127.0.0.1":
    _mcp_kwargs["host"] = _mcp_host

mcp = FastMCP("screenbox", **_mcp_kwargs)


# -- Register all tools from tools/ package --

from .tools import register_all  # noqa: E402
register_all(mcp, get_desktop, lambda: manager, log_action)

# -- Register HTTP API for dashboard integration --
from .http_api import register as register_http_api  # noqa: E402
register_http_api(mcp)
