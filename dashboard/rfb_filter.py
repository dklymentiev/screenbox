"""View-only filter for share links: parses the viewer-to-desk RFB 3.8 stream message by message.

The old filter passed the first 6 WebSocket frames untouched and then looked only at the first
byte of each frame, so a custom client could send key and pointer events inside the handshake
frames, or append them to an allowed message: full control through a "view-only" link.

Here the stream is cut into RFB messages whatever the framing. The handshake (version, security
choice, ClientInit) passes; after it only display messages pass; input is dropped; anything
unknown closes the connection.
"""

# client message type -> fixed length (RFB spec)
_FIXED = {0: 20, 3: 10, 4: 8, 5: 6, 150: 10}
PASS = {0, 2, 3, 150, 248}   # SetPixelFormat, SetEncodings, FramebufferUpdateRequest, ContinuousUpdates, Fence
DROP = {4, 5, 6}             # KeyEvent, PointerEvent, ClientCutText


class ViolationError(Exception):
    """The viewer sent something a view-only session never needs: close it."""


class ViewOnlyFilter:
    def __init__(self):
        self.buf = b""
        self.stage = 0  # 0 version, 1 security choice, 2 ClientInit, 3 normal messages

    def _next_len(self):
        b = self.buf
        if self.stage == 0:
            return 12
        if self.stage in (1, 2):
            return 1
        if not b:
            return None
        t = b[0]
        if t in _FIXED:
            return _FIXED[t]
        if t == 2:
            return 4 + 4 * int.from_bytes(b[2:4], "big") if len(b) >= 4 else None
        if t == 6:
            return 8 + abs(int.from_bytes(b[4:8], "big", signed=True)) if len(b) >= 8 else None
        if t == 248:
            return 9 + b[8] if len(b) >= 9 else None
        raise ViolationError(f"message type {t}")

    def feed(self, data: bytes) -> bytes:
        """Bytes to forward to the desk for this chunk; raises ViolationError to close."""
        self.buf += data
        if len(self.buf) > 1 << 20:
            raise ViolationError("oversized message")
        out = []
        while True:
            n = self._next_len()
            if n is None or len(self.buf) < n:
                break
            msg, self.buf = self.buf[:n], self.buf[n:]
            if self.stage < 3:
                if self.stage == 2:
                    msg = b"\x01"  # ClientInit: always a shared session, never disconnect others
                self.stage += 1
                out.append(msg)
            elif msg[0] in PASS:
                out.append(msg)
            elif msg[0] in DROP:
                continue
            else:
                raise ViolationError(f"message type {msg[0]}")
        return b"".join(out)
