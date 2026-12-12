"""Share links are view-only (second independent review before 0.17).

The old filter passed the first 6 frames untouched and checked only the first byte of each
later frame: input could ride in the handshake frames or after an allowed message.
"""
import os
import struct
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dashboard"))
from rfb_filter import ViewOnlyFilter, ViolationError  # noqa: E402

HANDSHAKE = b"RFB 003.008\n" + b"\x01" + b"\x01"
KEY = struct.pack(">BBxxI", 4, 1, 0x61)            # KeyEvent 'a' down
POINTER = struct.pack(">BBHH", 5, 1, 100, 100)      # click
UPDATE = struct.pack(">BBHHHH", 3, 1, 0, 0, 800, 600)
ENCODINGS = struct.pack(">BxH", 2, 2) + struct.pack(">ii", 0, -223)
CUT = struct.pack(">BxxxI", 6, 3) + b"abc"


def _through(*chunks):
    f = ViewOnlyFilter()
    return b"".join(f.feed(c) for c in chunks)


def test_handshake_and_display_messages_pass():
    out = _through(HANDSHAKE, ENCODINGS, UPDATE)
    assert out == HANDSHAKE + ENCODINGS + UPDATE


def test_input_inside_the_handshake_frames_is_dropped():
    # One frame: handshake plus a key and a click; then more frames.
    out = _through(HANDSHAKE + KEY + POINTER, b"", b"", b"", b"", b"", UPDATE)
    assert out == HANDSHAKE + UPDATE


def test_input_appended_to_an_allowed_message_is_dropped():
    out = _through(HANDSHAKE, UPDATE + KEY + POINTER + CUT + UPDATE)
    assert out == HANDSHAKE + UPDATE + UPDATE


def test_input_split_across_frames_is_dropped():
    out = _through(HANDSHAKE, KEY[:3], KEY[3:] + UPDATE)
    assert out == HANDSHAKE + UPDATE


def test_exclusive_client_init_becomes_shared():
    out = _through(b"RFB 003.008\n" + b"\x01" + b"\x00")
    assert out.endswith(b"\x01")


@pytest.mark.parametrize("msg", [struct.pack(">BxBx", 251, 1) + b"\x00" * 20, b"\xff\x00" + b"\x00" * 10, b"\x07"])
def test_unknown_or_resize_messages_close_the_session(msg):
    f = ViewOnlyFilter()
    f.feed(HANDSHAKE)
    with pytest.raises(ViolationError):
        f.feed(msg)
