"""desktop_screenshot: an unchanged screen is one line, guidance is short, recent actions once."""

import io
from unittest.mock import MagicMock

import pytest
from PIL import Image as PILImage

from screenbox.tools import screenshot as shot


def png(color):
    buf = io.BytesIO()
    PILImage.new("RGB", (1920, 1080), color).save(buf, format="PNG")
    return buf.getvalue()


class FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self, *a, **k):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture
def env(monkeypatch):
    shot._SEEN.clear()
    screen = {"img": png((10, 20, 30))}
    d = MagicMock()
    d._grid_cols, d._grid_rows = 10, 6
    d.screenshot.side_effect = lambda **k: screen["img"]
    mcp = FakeMCP()
    shot.register(mcp, lambda _id: d, lambda: None, lambda *a, **k: "", {})
    monkeypatch.setattr(shot, "_inject_knowledge", lambda *a, **k: "", raising=False)
    monkeypatch.setattr(shot, "_recent_actions", lambda *a, **k: "[RECENT ACTIONS]  x")
    return mcp.tools["desktop_screenshot"], screen


def is_image(rv):
    first = rv[0] if isinstance(rv, list) else rv
    return type(first).__name__ == "Image"


def test_unchanged_screen_is_one_line(env):
    take, _ = env
    assert is_image(take("dsk"))
    again = take("dsk")
    assert isinstance(again, str) and again.startswith("Screen unchanged")


def test_never_two_unchanged_in_a_row(env):
    take, _ = env
    take("dsk")
    assert isinstance(take("dsk"), str)
    assert is_image(take("dsk"))


def test_changed_screen_is_an_image(env):
    take, screen = env
    take("dsk")
    screen["img"] = png((200, 200, 200))
    assert is_image(take("dsk"))


def test_other_parameters_are_an_image(env):
    take, _ = env
    take("dsk")
    assert is_image(take("dsk", cell="3"))


def test_recent_actions_only_first(env):
    take, screen = env
    first = take("dsk")
    assert "[RECENT ACTIONS]" in first[1]
    screen["img"] = png((90, 0, 0))
    second = take("dsk")
    assert not ("[RECENT ACTIONS]" in second[1])


def test_grid_guidance_is_one_line(env):
    take, _ = env
    rv = take("dsk")
    hint = rv[1].split("\n\n")[0]
    assert "\n" not in hint and "desktop_look" in hint
