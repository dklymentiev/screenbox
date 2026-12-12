#!/usr/bin/env python3
"""Screenbox Dashboard -- lightweight web UI for managing desktops.

Single-port architecture: HTTP + WebSocket on :16000.
No hardcoded ports in frontend -- works behind any reverse proxy.
"""

import asyncio
import hmac
import time

from aiohttp import web, WSMsgType

from config import (
    _VALID_ID, PORT, HOST, API_TOKEN, DASHBOARD_AUTH, _MIME_MAP, _APP_DIR,
)
from state import get_desktops, subscribe, unsubscribe
from mcp_client import get_container_ip_sync as _get_container_ip
import mcp_events
import routes


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def _check_auth(request: web.Request) -> bool:
    """Verify auth via Bearer header or session cookie."""
    if not API_TOKEN:
        return True
    # 1. Bearer header (API clients)
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].encode(), API_TOKEN.encode()):
        return True
    # 2. Session cookie (browser): a session id, never the API token itself
    import web_auth
    return web_auth.valid(request.cookies.get("sb_session", ""))


def _set_session(resp):
    import web_auth
    resp.set_cookie("sb_session", web_auth.new_session(), httponly=True, samesite="Strict",
                    max_age=web_auth.SESSION_DAYS * 86400)
    resp.del_cookie("sb_token")  # the old cookie held the API token
    return resp


@web.middleware
async def desktop_guard_middleware(request: web.Request, handler):
    """A desktop must not use the dashboard: refuse what arrives on a desktop network."""
    import desktop_guard
    import web_auth
    if not desktop_guard.allowed(request):
        return web.Response(status=403, text="Not available here")
    # DNS rebinding: a page whose name resolves to this host keeps its own name in Host.
    if not web_auth.host_ok(request.headers.get("Host", "")):
        return web.Response(status=403, text="Unknown host. Add it to SCREENBOX_DASHBOARD_HOSTS.")
    return await handler(request)


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if not API_TOKEN or DASHBOARD_AUTH == "none":
        return await handler(request)

    # Login: ?token= in URL sets cookie. For page requests: redirect to clean URL.
    # For API requests: set cookie and continue (so fetch with ?token= works).
    qt = request.query.get("token", "")
    if qt and hmac.compare_digest(qt.encode(), API_TOKEN.encode()):
        if request.path.startswith(("/api/", "/ws/")):
            return _set_session(await handler(request))
        else:
            return _set_session(web.HTTPFound(request.path))

    # Public share pages and share VNC proxy -- skip auth
    if request.path.startswith("/s/") or request.path.startswith("/share-vnc/"):
        return await handler(request)

    # Public share validation endpoint -- skip auth
    if request.path == "/api/desktop/share/validate":
        return await handler(request)

    # "auto" mode: browser page requests get a session cookie automatically.
    # The token still protects API/WS endpoints from unauthenticated scripts.
    if DASHBOARD_AUTH == "auto" and not _check_auth(request):
        if not request.path.startswith(("/api/", "/ws/", "/vnc/", "/rdp/")):
            # Browser visit -- start a session and let through
            return _set_session(await handler(request))

    # Auth check for API, WebSocket, and VNC/RDP proxy endpoints
    if request.path.startswith(("/api/", "/ws/", "/vnc/", "/rdp/")):
        if not _check_auth(request):
            return web.json_response({"error": "Unauthorized"}, status=401)

    return await handler(request)


# ---------------------------------------------------------------------------
# Error page
# ---------------------------------------------------------------------------


def _error_page(code: int, title: str, detail: str = "") -> web.Response:
    """Return a branded Screenbox error page."""
    from html import escape
    title, detail = escape(title), escape(detail)
    body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Screenbox</title>
<style>
* {{ margin: 0; padding: 0; }}
body {{ background: #0a0e14; color: #d0d4dc; font-family: -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif;
  display: flex; flex-direction: column; align-items: center; justify-content: center; height: 100vh; gap: 16px; }}
.icon {{ width: 48px; height: 48px; border: 2px solid #1a3a7a; border-radius: 50%;
  display: flex; align-items: center; justify-content: center; }}
.icon svg {{ width: 20px; height: 20px; }}
h2 {{ font-size: 16px; font-weight: 400; letter-spacing: 1px; }}
p {{ color: #606878; font-size: 12px; font-weight: 300; letter-spacing: 0.5px; }}
.code {{ color: #1a3a7a; font-size: 11px; font-family: monospace; }}
a {{ margin-top: 8px; background: none; border: 1px solid #1a3a7a; color: #d0d4dc;
  padding: 8px 24px; border-radius: 4px; font-size: 12px; letter-spacing: 1px;
  cursor: pointer; font-weight: 300; text-decoration: none;
  transition: background 0.15s, border-color 0.15s; }}
a:hover {{ background: rgba(26,58,122,0.3); border-color: #2a5aaa; }}
</style></head><body>
<div class="icon"><svg viewBox="0 0 24 24" fill="none" stroke="#1a3a7a" stroke-width="2" stroke-linecap="round">
<circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/>
</svg></div>
<h2>{title}</h2>
<p>{detail}</p>
<span class="code">{code}</span>
<a href="/">Back to dashboard</a>
</body></html>"""
    return web.Response(text=body, status=code, content_type="text/html")


# ---------------------------------------------------------------------------
# WebSocket proxy: browser <-> container VNC/RDP
# ---------------------------------------------------------------------------


class _ViewerPointer:
    """Follows the viewer-to-desk half of an RFB 3.8 session far enough to know which mouse buttons the
    viewer holds and where its pointer is.

    Why: Xvnc keeps one button state for all VNC clients and does not release it when a client goes away.
    A viewer that drops mid-click (tab closed, network gone) leaves the button pressed on the desk, and from
    then on the X server silently drops every click from other sources (xdotool, the MCP tools) until Xvnc
    restarts. The proxy sees the viewer's last pointer event, so it can let go of the buttons itself.
    """
    _FIXED = {0: 20, 3: 10, 4: 8, 5: 6, 150: 10, 250: 4}  # message type -> length, from the RFB spec

    def __init__(self):
        self.buf = b""
        self.stage = 0          # 0 version, 1 security choice, 2 ClientInit, 3 normal messages, -1 lost
        self.mask = 0
        self.x = self.y = 0

    def _next_len(self):
        b = self.buf
        if self.stage == 0:
            return 12
        if self.stage in (1, 2):
            return 1
        if not b:
            return None
        t = b[0]
        if t in self._FIXED:
            return self._FIXED[t]
        if t == 2:      # SetEncodings
            return 4 + 4 * int.from_bytes(b[2:4], "big") if len(b) >= 4 else None
        if t == 6:      # ClientCutText; a negative length is the extended form, same size on the wire
            return 8 + abs(int.from_bytes(b[4:8], "big", signed=True)) if len(b) >= 8 else None
        if t == 248:    # Fence
            return 9 + b[8] if len(b) >= 9 else None
        if t == 251:    # SetDesktopSize
            return 8 + 16 * b[6] if len(b) >= 8 else None
        if t == 255 and len(b) >= 2 and b[1] == 0:  # QEMU extended key event
            return 12
        self.stage = -1  # a message this tracker does not know: stop following, never guess
        return None

    def feed(self, data):
        if self.stage < 0:
            return
        self.buf += data
        while True:
            n = self._next_len()
            if n is None or len(self.buf) < n:
                return
            msg, self.buf = self.buf[:n], self.buf[n:]
            if self.stage < 3:
                self.stage += 1
            elif msg[0] == 5:
                self.mask = msg[1]
                self.x, self.y = int.from_bytes(msg[2:4], "big"), int.from_bytes(msg[4:6], "big")


async def _release_buttons(ip, x, y):
    """Open a short shared VNC session and send a pointer event with no buttons at the viewer's last position
    (so the pointer does not move). Security type None only, which is what the desks run."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, 5900), timeout=5)
    try:
        await asyncio.wait_for(reader.readexactly(12), 5)
        writer.write(b"RFB 003.008\n")
        n = (await asyncio.wait_for(reader.readexactly(1), 5))[0]
        if 1 not in await asyncio.wait_for(reader.readexactly(n), 5):
            raise RuntimeError("desk VNC needs a password")
        writer.write(b"\x01")
        await asyncio.wait_for(reader.readexactly(4), 5)
        writer.write(b"\x01")   # ClientInit shared=1: other viewers stay connected
        head = await asyncio.wait_for(reader.readexactly(24), 5)
        await asyncio.wait_for(reader.readexactly(int.from_bytes(head[20:24], "big")), 5)
        writer.write(bytes([5, 0]) + x.to_bytes(2, "big") + y.to_bytes(2, "big"))
        await writer.drain()
    finally:
        writer.close()


async def handle_ws_proxy(request: web.Request) -> web.WebSocketResponse:
    """WebSocket-to-TCP proxy for VNC and RDP.

    Routes:
      /vnc/{desktop_id} -> container:5900 (VNC)
      /rdp/{desktop_id} -> container:3389 (RDP)
    """
    # Determine protocol from URL path prefix
    proto = "rdp" if request.path.startswith("/rdp/") else "vnc"
    desktop_id = request.match_info["desktop_id"]
    target_port = 3389 if proto == "rdp" else 5900

    if not _VALID_ID.match(desktop_id):
        return _error_page(400, "Invalid desktop ID")

    container_ip = _get_container_ip(desktop_id)
    if not container_ip:
        print(f"[{proto}-proxy] {desktop_id} container IP not found", flush=True)
        return _error_page(404, "Desktop not found")

    print(f"[{proto}-proxy] {desktop_id} -> {container_ip}:{target_port}", flush=True)

    ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024, heartbeat=30.0)
    await ws.prepare(request)

    t0 = time.time()
    stats = {"ws2tcp": 0, "tcp2ws": 0, "bytes_in": 0, "bytes_out": 0}
    tcp_writer = None
    pointer = _ViewerPointer() if proto == "vnc" else None

    try:
        tcp_reader, tcp_writer = await asyncio.wait_for(
            asyncio.open_connection(container_ip, target_port), timeout=5)
        print(f"[{proto}-proxy] {desktop_id} TCP CONNECTED", flush=True)

        stop = asyncio.Event()

        async def ws_to_tcp():
            try:
                async for msg in ws:
                    if stop.is_set():
                        break
                    if msg.type == WSMsgType.BINARY:
                        stats["ws2tcp"] += 1
                        stats["bytes_in"] += len(msg.data)
                        tcp_writer.write(msg.data)
                        await tcp_writer.drain()
                        if pointer:
                            pointer.feed(msg.data)
                    elif msg.type == WSMsgType.TEXT:
                        data = msg.data.encode()
                        stats["ws2tcp"] += 1
                        stats["bytes_in"] += len(data)
                        tcp_writer.write(data)
                        await tcp_writer.drain()
                    elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                        break
            except Exception as e:
                print(f"[{proto}-proxy] {desktop_id} WS ERROR: {e}", flush=True)
            finally:
                stop.set()

        async def tcp_to_ws():
            try:
                while not stop.is_set():
                    data = await tcp_reader.read(65536)
                    if not data:
                        print(f"[{proto}-proxy] {desktop_id} TCP EOF", flush=True)
                        break
                    stats["tcp2ws"] += 1
                    stats["bytes_out"] += len(data)
                    await ws.send_bytes(data)
            except Exception as e:
                print(f"[{proto}-proxy] {desktop_id} TCP ERROR: {e}", flush=True)
            finally:
                stop.set()

        # When one side ends, end the other: tcp_to_ws would otherwise sit in read() until the desk happens to
        # send something, which on a still screen can be days, and the session (and its cleanup) never ends.
        tasks = [asyncio.ensure_future(ws_to_tcp()), asyncio.ensure_future(tcp_to_ws())]
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    except ConnectionRefusedError:
        print(f"[{proto}-proxy] {desktop_id} REFUSED on port {target_port}", flush=True)
        await ws.close(code=4502, message=f"{proto.upper()} connection refused".encode())
    except asyncio.TimeoutError:
        print(f"[{proto}-proxy] {desktop_id} TIMEOUT connecting", flush=True)
        await ws.close(code=4504, message=f"{proto.upper()} connection timeout".encode())
    except Exception as e:
        print(f"[{proto}-proxy] {desktop_id} ERROR: {type(e).__name__}: {e}", flush=True)
    finally:
        if tcp_writer:
            tcp_writer.close()
        if pointer and pointer.mask:
            try:
                await _release_buttons(container_ip, pointer.x, pointer.y)
                print(f"[vnc-proxy] {desktop_id} viewer left with buttons held "
                      f"(mask={pointer.mask}), released", flush=True)
            except Exception as e:
                print(f"[vnc-proxy] {desktop_id} RELEASE FAILED: {type(e).__name__}: {e}", flush=True)
        elif pointer and pointer.stage < 0:
            print(f"[vnc-proxy] {desktop_id} pointer tracking lost (unknown viewer message)", flush=True)
        elapsed = time.time() - t0
        print(f"[{proto}-proxy] {desktop_id} SESSION END: {elapsed:.1f}s "
              f"ws2tcp={stats['ws2tcp']} tcp2ws={stats['tcp2ws']} "
              f"in={stats['bytes_in']} out={stats['bytes_out']}", flush=True)

    return ws


# ---------------------------------------------------------------------------
# WebSocket event stream: real-time desktop state changes
# ---------------------------------------------------------------------------


async def handle_ws_events(request: web.Request) -> web.WebSocketResponse:
    """Push desktop events (create, destroy, pause, resume) to browser.

    Clients connect here for real-time updates. Falls back to polling
    if WebSocket disconnects.
    """
    ws = web.WebSocketResponse(heartbeat=30.0)
    await ws.prepare(request)

    q = subscribe()
    print("[ws-events] client connected", flush=True)

    try:
        # Send initial state immediately
        desktops = get_desktops()
        await ws.send_json({"event": "init", "desktops": desktops, "ts": time.time()})

        async def _queue_reader():
            """Forward events from queue to WebSocket."""
            while not ws.closed:
                try:
                    msg = await q.get()
                    if ws.closed:
                        break
                    await ws.send_json(msg)
                except (ConnectionResetError, ConnectionError):
                    break

        async def _ws_reader():
            """Read WS messages (handles pong/close internally by aiohttp)."""
            async for msg in ws:
                if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
                # Ignore other messages (TEXT/BINARY) from client

        # Run both concurrently -- when either finishes, cancel the other
        done, pending = await asyncio.wait(
            [asyncio.create_task(_queue_reader()),
             asyncio.create_task(_ws_reader())],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()

    except Exception as e:
        print(f"[ws-events] error: {e}", flush=True)
    finally:
        unsubscribe(q)
        print("[ws-events] client disconnected", flush=True)

    return ws


# ---------------------------------------------------------------------------
# Static file handlers
# ---------------------------------------------------------------------------


_BOOT_TS = str(int(time.time()))  # unique per server start

async def handle_index(request: web.Request) -> web.Response:
    html = (_APP_DIR / "index.html").read_text()
    # Cache-bust all static scripts/styles: append ?_t=<boot_timestamp>
    import re as _re
    html = _re.sub(
        r'(src|href)="(/static/[^"]+?)(?:\?[^"]*)?(")',
        rf'\1="\2?_t={_BOOT_TS}\3',
        html,
    )
    return web.Response(
        text=html, content_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


async def handle_view(request: web.Request) -> web.Response:
    body = (_APP_DIR / "view.html").read_bytes()
    return web.Response(
        body=body, content_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


async def handle_share(request: web.Request) -> web.Response:
    """Serve share viewer page. Token validated client-side via /api/desktop/share/validate."""
    share_page = _APP_DIR / "share.html"
    if not share_page.is_file():
        return _error_page(500, "Share page not found")
    body = share_page.read_bytes()
    return web.Response(
        body=body, content_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


async def handle_share_vnc_proxy(request: web.Request) -> web.WebSocketResponse:
    """WebSocket VNC proxy for share viewers -- validates share token, view-only.

    Security: RFB protocol filtering enforced server-side. Input events
    (keyboard, mouse, clipboard) are dropped even if client sends them.
    Token is re-validated every 30s -- revocation takes effect promptly.
    """
    token = request.match_info["token"]

    # Validate share token via MCP API
    from mcp_client import validate_share_token
    share = validate_share_token(token)
    if not share:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.close(code=4403, message=b"Invalid or expired share link")
        return ws

    desktop_id = share["desktop_id"]
    container_ip = _get_container_ip(desktop_id)
    if not container_ip:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.close(code=4404, message=b"Desktop not found")
        return ws

    print(f"[share-vnc] {desktop_id} (token={token[:8]}...) -> {container_ip}:5900", flush=True)

    ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024, heartbeat=30.0)
    await ws.prepare(request)

    t0 = time.time()
    tcp_writer = None
    # View-only: the viewer's RFB stream is parsed message by message; input is dropped and
    # anything unknown closes the session (rfb_filter).
    from rfb_filter import ViewOnlyFilter, ViolationError
    view_only = ViewOnlyFilter()

    try:
        tcp_reader, tcp_writer = await asyncio.wait_for(
            asyncio.open_connection(container_ip, 5900), timeout=5)

        stop = asyncio.Event()

        async def ws_to_tcp():
            try:
                async for msg in ws:
                    if stop.is_set():
                        break
                    if msg.type in (WSMsgType.BINARY, WSMsgType.TEXT):
                        raw = msg.data if msg.type == WSMsgType.BINARY else msg.data.encode()
                        try:
                            data = view_only.feed(raw)
                        except ViolationError as e:
                            print(f"[share-vnc] {desktop_id}: closed, viewer sent {e}", flush=True)
                            await ws.close(code=4400, message=b"View-only link")
                            break
                        if data:
                            tcp_writer.write(data)
                            await tcp_writer.drain()
                    elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                        break
            except Exception:
                pass
            finally:
                stop.set()

        async def tcp_to_ws():
            try:
                while not stop.is_set():
                    data = await tcp_reader.read(65536)
                    if not data:
                        break
                    await ws.send_bytes(data)
            except Exception:
                pass
            finally:
                stop.set()

        async def expiry_watchdog():
            """Re-validate share token every 30s. Close if expired/revoked."""
            try:
                while not stop.is_set():
                    try:
                        await asyncio.wait_for(stop.wait(), 30)
                        break  # the session ended
                    except asyncio.TimeoutError:
                        pass
                    valid = validate_share_token(token)
                    if not valid:
                        print(f"[share-vnc] {desktop_id} token expired/revoked, closing", flush=True)
                        stop.set()
                        try:
                            await ws.close(code=4410, message=b"Share link expired")
                        except Exception:
                            pass
                        break
            except asyncio.CancelledError:
                pass

        # When one side ends (the viewer left, broke the view-only rule, or the link expired),
        # end the rest: gather() waited on a VNC read with nothing to read.
        tasks = [asyncio.ensure_future(c) for c in (ws_to_tcp(), tcp_to_ws(), expiry_watchdog())]
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if not ws.closed:
            await ws.close()

    except (ConnectionRefusedError, asyncio.TimeoutError) as e:
        await ws.close(code=4502, message=str(e).encode()[:120])
    except Exception as e:
        print(f"[share-vnc] error: {e}", flush=True)
    finally:
        if tcp_writer:
            tcp_writer.close()
        elapsed = time.time() - t0
        print(f"[share-vnc] {desktop_id} session end: {elapsed:.1f}s", flush=True)

    return ws


async def handle_novnc(request: web.Request) -> web.Response:
    """Serve noVNC static files with path traversal protection."""
    rel_path = request.match_info["path"]
    file_path = (_APP_DIR / "novnc" / rel_path).resolve()
    if not file_path.is_relative_to(_APP_DIR / "novnc"):
        return web.Response(status=403, text="Forbidden")
    if not file_path.is_file():
        return web.Response(status=404, text="Not found")
    ext = file_path.suffix.lower()
    content_type = _MIME_MAP.get(ext, "application/octet-stream")
    body = file_path.read_bytes()
    return web.Response(
        body=body, content_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def handle_static(request: web.Request) -> web.Response:
    """Serve static files from static/ directory with path traversal protection."""
    rel_path = request.match_info["path"]
    file_path = (_APP_DIR / "static" / rel_path).resolve()
    if not file_path.is_relative_to(_APP_DIR / "static"):
        return web.Response(status=403, text="Forbidden")
    if not file_path.is_file():
        return web.Response(status=404, text="Not found")
    ext = file_path.suffix.lower()
    content_type = _MIME_MAP.get(ext, "application/octet-stream")
    body = file_path.read_bytes()
    return web.Response(
        body=body, content_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    # Cache will be populated by MCP events consumer on startup

    if not API_TOKEN:
        if DASHBOARD_AUTH != "none":
            print("[screenbox-dashboard] WARNING: SCREENBOX_API_TOKEN not set. "
                  "Dashboard auth is disabled. Set SCREENBOX_API_TOKEN or "                  "SCREENBOX_DASHBOARD_AUTH=none to suppress this warning.", flush=True)

    # Build aiohttp app
    app = web.Application(middlewares=[desktop_guard_middleware, auth_middleware])

    # API routes (from route modules)
    routes.setup(app)

    # WebSocket: real-time events for dashboard
    app.router.add_get("/ws/events", handle_ws_events)

    # WebSocket proxy (VNC + RDP) -- proto determined by path prefix in handler
    app.router.add_get("/vnc/{desktop_id}", handle_ws_proxy)
    app.router.add_get("/rdp/{desktop_id}", handle_ws_proxy)

    # Static pages
    app.router.add_get("/", handle_index)
    app.router.add_get("/index.html", handle_index)
    app.router.add_get("/view", handle_view)

    # Share: public view-only access
    app.router.add_get("/s/{token}", handle_share)
    app.router.add_get("/share-vnc/{token}", handle_share_vnc_proxy)

    # noVNC static files
    app.router.add_get("/novnc/{path:.*}", handle_novnc)

    # Static files (CSS, JS, images)
    app.router.add_get("/static/{path:.*}", handle_static)

    async def start_background_tasks(app_):
        app_["mcp_events"] = asyncio.create_task(mcp_events.mcp_events_consumer())
        app_["screenshot_loop"] = asyncio.create_task(mcp_events._screenshot_loop())
        app_["resource_collector"] = asyncio.create_task(mcp_events.resource_collector())
        import desktop_guard
        import mcp_client as _mcp_client
        app_["desktop_guard"] = asyncio.create_task(desktop_guard.guard_loop(_mcp_client))

    async def stop_background_tasks(app_):
        for key in ("mcp_events", "screenshot_loop", "resource_collector", "desktop_guard"):
            task = app_.get(key)
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    app.on_startup.append(start_background_tasks)
    app.on_cleanup.append(stop_background_tasks)

    print(f"[screenbox-dashboard] http://{HOST}:{PORT}", flush=True)
    web.run_app(app, host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
