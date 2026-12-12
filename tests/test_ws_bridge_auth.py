"""ws-bridge access (independent review before the 0.17 release).

Only /extension connections needed the token; any other connection was a controller whose
commands reached the extension, and every reply went to every controller. A web page in the
desktop's own Chromium could open ws://127.0.0.1:8765/ and read other tabs (logged-in mail),
and see every page read an agent made.
"""
import base64
import json
import os
import socket
import subprocess
import sys
import time

import pytest

from tests.conftest import free_port, ws_decode_frame, ws_encode_frame

WS_BRIDGE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "docker", "ws-bridge.py")
TOKEN = "t0ken-for-tests"


@pytest.fixture(params=["shared", "local"])
def bridge(request):
    """shared: the server gave the desktop its token (controllers must send it).
    local: the token was made inside the desktop (old way; the server does not know it)."""
    port = free_port()
    env = dict(os.environ, SCREENBOX_WS_TOKEN=TOKEN)
    if request.param == "shared":
        env["SCREENBOX_CONTROLLER_AUTH"] = "1"
    proc = subprocess.Popen([sys.executable, WS_BRIDGE_PATH, str(port)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield port, request.param
    proc.kill()
    proc.wait()


def _connect(port, path, origin=None):
    """Returns (socket or None, status line)."""
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode()
    hs = (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
          f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n")
    if origin:
        hs += f"Origin: {origin}\r\n"
    s.sendall((hs + "\r\n").encode())
    data = b""
    try:
        while b"\r\n\r\n" not in data:
            c = s.recv(4096)
            if not c:
                break
            data += c
    except OSError:
        pass
    status = data.split(b"\r\n")[0].decode(errors="replace")
    if " 101 " in status + " ":
        return s, status
    s.close()
    return None, status


def _open_or_closed(sock):
    """A socket the bridge accepted, then closed at once, counts as refused."""
    if sock is None:
        return "refused"
    sock.settimeout(0.5)
    try:
        if sock.recv(1) == b"":
            return "refused"
    except socket.timeout:
        return "open"
    except OSError:
        return "refused"
    return "open"


def _send(s, msg):
    s.sendall(ws_encode_frame(json.dumps(msg), masked=True))


def _recv(s, timeout=3):
    return json.loads(ws_decode_frame(s, timeout))


def test_a_web_page_cannot_connect(bridge):
    port, _ = bridge
    for path in ("/controller", "/", f"/extension?token={TOKEN}"):
        s, status = _connect(port, path, origin="https://evil.example")
        assert s is None, f"{path}: {status}"


def test_extension_origin_connects(bridge):
    port, _ = bridge
    s, status = _connect(port, f"/extension?token={TOKEN}", origin="chrome-extension://abcdefghijklmnop")
    assert _open_or_closed(s) == "open", status
    s.close()


def test_controller_token(bridge):
    port, mode = bridge
    s, _ = _connect(port, "/controller")
    if mode == "shared":
        assert _open_or_closed(s) == "refused"
        s2, _ = _connect(port, f"/controller?token={TOKEN}")
        assert _open_or_closed(s2) == "open"
        s2.close()
    else:  # the server cannot know a token made inside the desktop
        assert _open_or_closed(s) == "open"
        s.close()


def test_reply_goes_only_to_the_asker(bridge):
    port, _ = bridge
    ext, _ = _connect(port, f"/extension?token={TOKEN}")
    time.sleep(0.2)
    a, _ = _connect(port, f"/controller?token={TOKEN}")
    b, _ = _connect(port, f"/controller?token={TOKEN}")
    time.sleep(0.1)
    # Both controllers number their commands from 1: the bridge must not mix them up.
    _send(a, {"id": 1, "type": "getContent"})
    _send(b, {"id": 1, "type": "getUrl"})
    got = [_recv(ext), _recv(ext)]
    for m in got:
        _send(ext, {"type": "response", "id": m["id"], "result": m["type"]})
    ra, rb = _recv(a), _recv(b)
    assert (ra["id"], ra["result"]) == (1, "getContent")
    assert (rb["id"], rb["result"]) == (1, "getUrl")
    with pytest.raises(Exception):
        _recv(a, timeout=0.5)  # a never sees b's reply
    for s in (ext, a, b):
        s.close()
