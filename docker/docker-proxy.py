#!/usr/bin/env python3
"""Minimal Docker API proxy with endpoint whitelist.

Replaces tecnativa/docker-socket-proxy (socat-based, drops binary stdout).
Forwards allowed Docker API requests from TCP to Unix socket.
Properly streams exec output without data loss.

Usage:
    python3 docker-proxy.py [--port 2375] [--socket /var/run/docker.sock]
"""

import http.server
import http.client
import socket
import os
import json
import re
import sys
import threading

LISTEN_PORT = int(os.environ.get("PROXY_PORT", "2375"))
DOCKER_SOCKET = os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock")

# Allowed endpoints (method, path regex)
ALLOWED = [
    ("GET",    r"/v[\d.]+/containers/json"),
    ("GET",    r"/v[\d.]+/containers/[^/]+/json"),
    ("POST",   r"/v[\d.]+/containers/[^/]+/exec"),
    ("POST",   r"/v[\d.]+/exec/[^/]+/start"),
    ("POST",   r"/v[\d.]+/exec/[^/]+/resize"),
    ("GET",    r"/v[\d.]+/exec/[^/]+/json"),
    ("GET",    r"/v[\d.]+/images/json"),
    ("GET",    r"/v[\d.]+/images/[^/]+/json"),
    ("GET",    r"/v[\d.]+/networks"),
    ("GET",    r"/v[\d.]+/networks/[^/]+"),
    ("POST",   r"/v[\d.]+/networks/[^/]+/connect"),
    ("POST",   r"/v[\d.]+/networks/[^/]+/disconnect"),
    # Each desktop has its own network (0.17); only those may be removed.
    ("POST",   r"/v[\d.]+/networks/create"),
    ("DELETE", r"/v[\d.]+/networks/screenbox-net-[^/]+"),
    ("POST",   r"/v[\d.]+/containers/create"),
    ("POST",   r"/v[\d.]+/containers/[^/]+/start"),
    ("POST",   r"/v[\d.]+/containers/[^/]+/stop"),
    ("POST",   r"/v[\d.]+/containers/[^/]+/kill"),
    ("POST",   r"/v[\d.]+/containers/[^/]+/pause"),
    ("POST",   r"/v[\d.]+/containers/[^/]+/unpause"),
    ("DELETE",  r"/v[\d.]+/containers/[^/]+"),
    ("POST",   r"/v[\d.]+/containers/[^/]+/wait"),
    ("GET",    r"/v[\d.]+/info"),
    ("GET",    r"/v[\d.]+/version"),
    ("GET",    r"/_ping"),
    ("HEAD",   r"/_ping"),
    ("GET",    r"/info"),
    ("GET",    r"/version"),
    # Archive (docker cp)
    ("PUT",    r"/v[\d.]+/containers/[^/]+/archive"),
    ("GET",    r"/v[\d.]+/containers/[^/]+/archive"),
    # Container stats (for dashboard cpu/mem)
    ("GET",    r"/v[\d.]+/containers/[^/]+/stats"),
    # Volumes (for named volumes)
    ("GET",    r"/v[\d.]+/volumes"),
    ("GET",    r"/v[\d.]+/volumes/[^/]+"),
    ("POST",   r"/v[\d.]+/volumes/create"),
    # delete_data removes a desktop home volume; only those names, never other volumes.
    ("DELETE", r"/v[\d.]+/volumes/screenbox-[a-zA-Z0-9][a-zA-Z0-9_-]*-home"),
]

# Every rule is anchored at both ends here; a query string is allowed after it.
COMPILED = [(m, re.compile(f"^{p}(\\?.*)?$")) for m, p in ALLOWED]


def is_allowed(method: str, path: str) -> bool:
    for m, pattern in COMPILED:
        if method == m and pattern.match(path):
            return True
    return False


# -- Policy on top of the path rules ---------------------------------------------------------

# Images a desktop may run. SCREENBOX_PROXY_IMAGES (comma-separated prefixes) adds more.
IMAGE_PREFIXES = ["screenbox:", "screenbox@"] + [
    p.strip() for p in os.environ.get("SCREENBOX_PROXY_IMAGES", "").split(",") if p.strip()]
_DESKTOP = re.compile(r"^screenbox-[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
_INFRA = re.compile(r"^screenbox-(screenbox-|dashboard$)")  # the server, the proxy, the dashboard
_CONTAINER_PATH = re.compile(r"^/v[\d.]+/containers/([^/?]+)(/[^?]*)?(\?.*)?$")


def is_desktop_name(name: str) -> bool:
    return bool(_DESKTOP.match(name)) and not _INFRA.match(name)


def _image_ok(image: str) -> bool:
    return image == "screenbox" or any(image.startswith(p) for p in IMAGE_PREFIXES)


class _DuplicateKey(ValueError):
    pass


def _pairs_unique(pairs):
    seen = set()
    for k, _ in pairs:
        low = str(k).lower()
        if low in seen:
            raise _DuplicateKey(k)
        seen.add(low)
    return dict(pairs)


def _load(body):
    """JSON with no key repeated in any case: Docker matches keys case-insensitively and keeps
    the last, so a repeat would let the policy and Docker read different values."""
    return json.loads(body or b"{}", object_pairs_hook=_pairs_unique)


def _lower(o):
    """Docker decodes JSON keys case-insensitively ("hostconfig" works): compare in lower case."""
    if isinstance(o, dict):
        return {str(k).lower(): _lower(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_lower(v) for v in o]
    return o


def _create_ok(query: str, body: bytes):
    from urllib.parse import parse_qs
    name = (parse_qs(query).get("name") or [""])[0]
    if not is_desktop_name(name):
        return False, f"create: name must be screenbox-<id>, got {name!r}"
    try:
        spec = _lower(_load(body))
    except ValueError:
        return False, "create: body is not JSON"
    if not isinstance(spec, dict):
        return False, "create: body is not an object"
    if not _image_ok(str(spec.get("image", ""))):
        return False, f"create: image {spec.get('image')!r} is not a screenbox image"
    hc = spec.get("hostconfig") or {}
    if not isinstance(hc, dict):
        return False, "create: hostconfig is not an object"
    if hc.get("privileged"):
        return False, "create: privileged"
    for key in ("capadd", "devices", "devicerequests", "devicecgrouprules", "volumesfrom", "links"):
        if hc.get(key):
            return False, f"create: {key}"
    for key in ("pidmode", "ipcmode", "utsmode", "usernsmode", "cgroupnsmode"):
        v = str(hc.get(key) or "").lower()
        if v == "host" or v.startswith("container:"):
            return False, f"create: {key}={v}"
    net = str(hc.get("networkmode") or "").lower()
    if net and net not in ("default", "bridge") and not net.startswith("screenbox-net-"):
        return False, f"create: network {net!r}"
    if any("unconfined" in str(o).lower() or "disable" in str(o).lower() for o in hc.get("securityopt") or []):
        return False, "create: security option"
    for b in hc.get("binds") or []:
        if str(b).startswith("/") or str(b).startswith(".") or "screenbox" not in str(b).split(":")[0]:
            return False, "create: only screenbox volumes may be mounted"
    for m in hc.get("mounts") or []:
        if not isinstance(m, dict) or str(m.get("type", "volume")).lower() != "volume":
            return False, "create: only volume mounts"
        if "screenbox" not in str(m.get("source", "")):
            return False, "create: only screenbox volumes may be mounted"
        vo = m.get("volumeoptions") or {}
        if isinstance(vo, dict) and vo.get("driverconfig"):
            return False, "create: volume driver options"
    for bindings in (hc.get("portbindings") or {}).values():
        for b in bindings or []:
            if str((b or {}).get("hostip", "")) not in ("127.0.0.1", "::1"):
                return False, "create: ports may be published on loopback only"
    return True, ""


def check_request(method: str, path: str, body):
    """(allowed, reason). Path rules first, then what the request may touch."""
    if not is_allowed(method, path):
        return False, f"Blocked: {method} {path}"
    if method == "POST" and re.match(r"^/v[\d.]+/volumes/create(\?|$)", path):
        try:
            vol = _lower(_load(body))
        except ValueError:
            return False, "volume: body is not JSON"
        if vol.get("driveropts") or str(vol.get("driver") or "local") != "local":
            return False, "volume: driver options (a bind of a host path)"
    if method == "POST" and re.match(r"^/v[\d.]+/containers/create(\?|$)", path):
        return _create_ok(path.partition("?")[2], body)
    m = _CONTAINER_PATH.match(path)
    if m and m.group(1) != "json":
        target, rest = m.group(1), m.group(2) or ""
        reads = method == "GET" and not rest.startswith("/archive")
        if not reads and not is_desktop_name(target):
            return False, f"Blocked: {method} on {target} (not a desktop)"
        if method == "POST" and rest == "/exec" and body:
            try:
                if _lower(_load(body)).get("privileged"):
                    return False, "exec: privileged"
            except ValueError:
                return False, "exec: body is not JSON"
    return True, ""


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP connection over Unix socket."""

    def __init__(self, socket_path):
        super().__init__("localhost")
        self.socket_path = socket_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self.socket_path)


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass  # Quiet

    def do_request(self):
        # Read request body (the policy looks at create and exec bodies)
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length) if content_length else None

        ok, why = check_request(self.command, self.path, body)
        if not ok:
            print(f"[docker-proxy] {why}", flush=True)
            self.send_error(403, why[:200])
            return

        # Forward to Docker
        conn = UnixHTTPConnection(DOCKER_SOCKET)
        try:
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in ("host", "transfer-encoding")}
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()

            # For exec/start: long-running raw stream (multiplexed stdout)
            is_exec_start = "/exec/" in self.path and "/start" in self.path
            if is_exec_start:
                # Forward response headers
                self.send_response(resp.status)
                for key, val in resp.getheaders():
                    self.send_header(key, val)
                self.end_headers()
                # Raw stream relay with long timeout (exec can run for minutes)
                docker_sock = resp.fp.raw
                if hasattr(docker_sock, '_sock'):
                    docker_sock = docker_sock._sock
                docker_sock.setblocking(False)
                import select as _select
                while True:
                    readable, _, _ = _select.select([docker_sock], [], [], 30)
                    if not readable:
                        break
                    try:
                        chunk = docker_sock.recv(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except (BlockingIOError, OSError):
                        break
            else:
                # Standard HTTP: read full body, send with Content-Length
                body = resp.read()
                self.send_response(resp.status)
                for key, val in resp.getheaders():
                    lk = key.lower()
                    if lk in ("transfer-encoding", "connection", "content-length"):
                        continue
                    self.send_header(key, val)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)
                    self.wfile.flush()
        finally:
            conn.close()

    do_GET = do_request
    do_POST = do_request
    do_PUT = do_request
    do_DELETE = do_request
    do_HEAD = do_request


class ThreadedHTTPServer(http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def process_request(self, request, client_address):
        t = threading.Thread(target=self.process_request_thread,
                             args=(request, client_address))
        t.daemon = True
        t.start()

    def process_request_thread(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)


def main():
    port = LISTEN_PORT
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    if "--socket" in sys.argv:
        global DOCKER_SOCKET
        DOCKER_SOCKET = sys.argv[sys.argv.index("--socket") + 1]

    print(f"[docker-proxy] Listening on 0.0.0.0:{port}")
    print(f"[docker-proxy] Forwarding to {DOCKER_SOCKET}")
    print(f"[docker-proxy] Allowed endpoints: {len(COMPILED)}")

    server = ThreadedHTTPServer(("0.0.0.0", port), ProxyHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[docker-proxy] Shutting down")


if __name__ == "__main__":
    main()
