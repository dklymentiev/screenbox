"""Unit tests for BrowserClient on Operator 3.3 (browser.py).

The extension only reads; clicks and typing are real input through the desktop. The mock
extension answers with the shapes Operator 3.3 really sends (captured on the bench).
"""

import pytest
from unittest.mock import MagicMock

from screenbox.browser import BrowserClient, REMOVED
from screenbox.desktop.ext_client import ExtensionError, merge_reply, modal_note

PAGE = "https://example.com/"
TREE = {"b": [{"e": [{"i": 1, "l": "Confirm", "r": [117, 217, 63, 21], "t": "button"},
                     {"i": 2, "l": "Country", "r": [10, 300, 120, 24], "t": "combobox"}],
               "p": [16, 210, 1225, 35], "s": "card"}],
        "n": 2, "t": "Example", "u": PAGE, "v": [1272, 769], "kept": {}, "dropped": {}}
ORIGIN = {"scale": 1, "x": 4, "y": 87}


def make(ext=None, url=PAGE):
    calls = []
    state = {"url": url}
    desktop = MagicMock()
    desktop.desktop_id = "test-1"
    desktop._last_ws_ms = 0

    def ext_cmd(command, params=None, timeout=10):
        calls.append((command, params or {}))
        if ext and command in ext:
            v = ext[command]
            if isinstance(v, Exception):
                raise v
            return v(params or {}) if callable(v) else v
        if command == "getUrl":
            return {"url": state["url"], "title": "Example"}
        if command == "getSemantics":
            return TREE
        if command == "locate":
            by = (params or {}).get("by", {})
            if by.get("selector") == "html":
                return {"count": 1, "matches": [], "screen": ORIGIN}
            if by.get("text") == "Confirm" or by.get("selector") == "#ok":
                return {"count": 1, "screen": ORIGIN, "matches": [
                    {"click": [184, 314], "inView": True, "label": "Confirm", "rect": [117, 217, 63, 21],
                     "ref": "r1", "tag": "button"}]}
            return {"count": 0, "matches": [], "screen": ORIGIN}
        if command == "atPoint":
            x, y = params["x"], params["y"]
            for e in TREE["b"][0]["e"]:
                ex, ey, ew, eh = e["r"]
                if ex <= x <= ex + ew and ey <= y <= ey + eh:
                    return {"element": {"label": e["l"], "rect": e["r"], "tag": e["t"]}}
            return {"element": {"tag": "body", "rect": [0, 0, 1272, 4000]}}
        if command == "waitFor":
            return {"found": True}
        if command == "extractData":
            return {"chars": 11, "text": "Hello World", "selector": "body"}
        if command == "viewRead":
            return {"text": "Visible", "viewport": [1272, 769], "scrollY": 0, "below": 0}
        if command == "getTabs":
            return {"0": {"id": 1, "url": PAGE, "active": True, "managed": True}}
        if command == "navigate":
            state["url"] = params["url"]
            return {"success": True, "url": params["url"], "tabId": 1}
        if command == "getContent":
            return {"text": "Hi", "html": "Hi", "value": "typed"}
        return {}

    desktop._ext_cmd = ext_cmd
    desktop._exec.return_value = ""
    desktop._xdotool.return_value = ""
    desktop._log = MagicMock()
    desktop.get_cursor_position.return_value = {"X": 184, "Y": 314}
    return BrowserClient(desktop), desktop, calls


class TestReading:
    def test_page_map_returns_the_extension_tree(self):
        b, _, calls = make()
        assert b.page_map()["n"] == 2
        assert ("getSemantics", {"compact": True}) in calls

    def test_page_map_all(self):
        b, _, calls = make()
        b.page_map(all=True)
        assert ("getSemantics", {"compact": True, "all": True}) in calls

    def test_page_map_blank_tab_skips_the_page(self):
        b, _, calls = make(url="about:blank")
        assert b.page_map()["n"] == 0
        assert not any(c == "getSemantics" for c, _ in calls)

    def test_page_map_without_extension_is_an_error_not_an_empty_page(self):
        down = TimeoutError("Extension command timed out")
        b, _, _ = make({"getUrl": down, "getSemantics": down})
        assert "error" in b.page_map()

    def test_page_read_uses_page_text_and_bounds_it(self):
        b, _, _ = make({"extractData": {"text": "x" * 50, "chars": 50}})
        r = b.page_read(max_chars=10)
        assert r["text"] == "x" * 10 and "truncated" in r

    def test_page_read_never_asks_port_9222(self):
        b, d, _ = make()
        b.page_read()
        assert not any("9222" in str(c) for c in d._exec.call_args_list)

    def test_cursor_read_maps_screen_to_viewport(self):
        b, _, calls = make()
        b.cursor_read()
        assert ("atPoint", {"x": 180, "y": 227}) in calls

    def test_content_is_bounded(self):
        b, _, _ = make({"getContent": {"text": "y" * 30000, "html": "z"}})
        r = b.get_content("main")
        assert len(r["text"]) == 20000 and r["text_truncated"] == 10000


class TestRealInput:
    def test_click_by_text_at_the_extension_screen_point(self):
        b, d, _ = make()
        r = b.real_click(text="Confirm")
        assert r["clicked"] and (r["x"], r["y"]) == (184, 314)
        d.click.assert_called_once_with(184, 314)

    def test_click_by_page_map_number(self):
        b, d, _ = make()
        r = b.real_click(element=1)
        # rect centre (148.5, 227.5) + origin (4, 87)
        d.click.assert_called_once_with(r["x"], r["y"])
        assert (r["x"], r["y"]) == (152, 314)

    def test_refuses_when_covered(self):
        b, d, _ = make({"locate": {"count": 1, "screen": ORIGIN, "matches": [
            {"click": [184, 314], "inView": True, "label": "Confirm", "rect": [117, 217, 63, 21], "tag": "button",
             "coveredBy": {"tag": "div", "label": "Cookie banner"}}]}})
        r = b.real_click(text="Confirm")
        assert r["error"] == "covered" and r["covered_by"]["label"] == "Cookie banner"
        d.click.assert_not_called()

    def test_unknown_text(self):
        b, d, _ = make()
        assert "Nothing on the page" in b.real_click(text="Nope")["error"]
        d.click.assert_not_called()

    def test_modal_after_click_is_reported(self):
        b, _, _ = make({"waitFor": {"found": True, "modal": {"label": "Confirm order", "controls": ["OK"]},
                                    "modalNote": "A window is open over the page"}})
        r = b.real_click(text="Confirm")
        assert r["modal"]["label"] == "Confirm order" and r["modalNote"]

    def test_dropdown_click_says_how_to_choose(self):
        b, _, _ = make()
        assert "dropdown" in b.real_click(element=2)["hint"]

    def test_type_clicks_then_types_for_real(self):
        b, d, _ = make()
        r = b.ext_type("#ok", "hello", clear=True)
        d.click.assert_called_once()
        d.key.assert_any_call("ctrl+a")
        d.type_text.assert_called_once_with("hello")
        assert r["typed"] and r["value"] == "typed"

    def test_click_selector_is_a_real_click(self):
        b, d, calls = make()
        b.ext_click("#ok")
        d.click.assert_called_once()
        assert not any(c in ("click", "type", "execute") for c, _ in calls)

    def test_back_and_forward_are_keys(self):
        b, d, calls = make()
        b.go_back()
        b.go_forward()
        d.key.assert_any_call("alt+Left")
        d.key.assert_any_call("alt+Right")
        assert not any(c == "execute" for c, _ in calls)


class TestRemoved:
    @pytest.mark.parametrize("name", sorted(REMOVED))
    def test_removed_actions_say_what_to_use(self, name):
        assert len(REMOVED[name]) > 20

    def test_no_cdp_left(self):
        assert not hasattr(BrowserClient, "_cdp_command")
        assert not hasattr(BrowserClient, "_cdp_eval")

    def test_eval_never_reaches_the_extension(self):
        b, _, calls = make()
        assert "removed" in b.execute_js("1+1")
        assert calls == []


class TestTabsAndHealth:
    def test_navigate(self):
        b, _, _ = make()
        assert b.navigate("https://a.example/")["success"]

    def test_navigate_refused_is_not_typed_into_the_address_bar(self):
        b, d, _ = make({"navigate": ExtensionError("not allowed")})
        assert "not allowed" in b.navigate("https://a.example/")["error"]
        d._xdotool.assert_not_called()

    def test_ready_via_extension(self):
        b, _, _ = make()
        assert b.chrome_ready() == {"ready": True, "tabs": 1}

    def test_ready_fails_without_extension(self):
        b, _, _ = make({"getTabs": TimeoutError("timed out")})
        assert b.chrome_ready()["ready"] is False

    def test_screenshot_decodes_data_url(self):
        # browser not on top: the extension's capture is the fallback
        b, d, _ = make({"screenshot": {"screenshot": "data:image/jpeg;base64,aGVsbG8="}})
        d._xdotool.return_value = "Terminal"
        assert b.browser_screenshot() == b"hello"

    def test_screenshot_is_cut_from_the_screen(self):
        import io
        from PIL import Image as PILImage
        buf = io.BytesIO()
        PILImage.new("RGB", (1920, 1080), (1, 2, 3)).save(buf, format="JPEG")
        b, d, calls = make()
        d._xdotool.return_value = "Page - Chromium"
        d.screenshot.return_value = buf.getvalue()
        out = PILImage.open(io.BytesIO(b.browser_screenshot()))
        assert out.size == (1272, 769)  # the viewport, from origin (4, 87)
        assert not any(c == "screenshot" for c, _ in calls)


class TestReplySignals:
    def test_modal_and_dialogs_reach_the_result(self):
        r = merge_reply({"type": "response", "id": 1, "result": {"url": PAGE},
                         "modal": {"label": "Delete?", "controls": ["Delete", "Cancel"]},
                         "dialogs": [{"type": "confirm", "message": "Sure?", "answer": True}]})
        assert r["modal"]["label"] == "Delete?" and r["dialogs"][0]["type"] == "confirm"
        assert r["modalNote"] == 'A window is open over the page: "Delete?". Work inside it first (its controls: Delete, Cancel).'

    def test_plain_reply_unchanged(self):
        assert merge_reply({"type": "response", "id": 1, "result": {"a": 1}}) == {"a": 1}

    def test_modal_note_without_controls(self):
        assert modal_note({"label": "Hi"}).endswith("first.")


class TestAttach:
    def _desk(self, titles, names, exists=True):
        b, d, calls = make({"fileInputs": {"0": {"index": 0, "names": names, "count": len(names)}}})
        seq = iter(titles)
        last = {"t": titles[-1]}
        def xdo(*a):
            if a[:2] == ("getactivewindow", "getwindowname"):
                try:
                    last["t"] = next(seq)
                except StopIteration:
                    pass
                return last["t"]
            return ""
        d._xdotool.side_effect = xdo
        d.shell.return_value = {"stdout": "420\n" if exists else ""}
        b._ext_cmd = d._ext_cmd
        return b, d, calls

    def test_attaches_with_real_input_and_checks_the_page(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda s: None)
        b, d, _ = self._desk(["Page - Chromium", "Open File", "Open File", "Page - Chromium"], ["f.txt"])
        # the file field: locate by selector input[type=file]
        b._target = lambda selector="", text="", element=0: ({"click": [10, 20], "inView": True, "label": "", "tag": "input", "rect": [0, 0, 5, 5]}, None)
        r = b.attach_file("/home/screenbox/f.txt")
        assert r["attached"] is True and r["size"] == 420
        d.type_text.assert_called_once_with("/home/screenbox/f.txt")
        d.key.assert_any_call("alt+o")

    def test_missing_file_says_upload_first(self):
        b, d, _ = self._desk(["x"], [], exists=False)
        assert "desktop_file" in b.attach_file("/home/screenbox/nope.txt")["error"]
        d.click.assert_not_called()

    def test_relative_path_refused(self):
        b, _, _ = self._desk(["x"], [])
        assert "absolute" in b.attach_file("f.txt")["error"]


class TestClickV2:
    """Benchmark 2026-12-11 (Claude agents): after every click agents re-read the page, each
    click waited a fixed 0.4 s, typing took 1.3 s a field, lazy lists needed End + wait_for."""

    def test_click_reports_what_changed(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda s: None)
        import itertools
        views = itertools.chain([{"text": "Step 1 | Next"}], itertools.repeat({"text": "Step 2 of 3: terms | Next | Start date"}))
        b, d, _ = make({"viewRead": lambda p: next(views)})
        r = b.real_click(text="Confirm")
        assert r["clicked"]
        assert "Step 2 of 3: terms" in r["changed"]["appeared"]
        assert r["changed"]["gone"] == 1

    def test_quiet_click_says_nothing_changed(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda s: None)
        b, _, _ = make()
        assert "nothing" in b.real_click(text="Confirm")["changed"]

    def test_quiet_click_returns_fast(self):
        import time as _t
        b, _, _ = make()
        t0 = _t.time()
        b.real_click(text="Confirm")
        assert _t.time() - t0 < 0.6  # was a fixed 0.4 s sleep plus reads; now ~0.25 s when quiet

    def test_type_does_not_wait_for_the_page(self, monkeypatch):
        b, d, calls = make()
        b._settle = lambda *a, **k: (_ for _ in ()).throw(AssertionError("type must not settle"))
        r = b.ext_type("#ok", "hi")
        assert r["typed"]

    def test_lazy_list_is_scrolled_until_the_text_appears(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda s: None)
        state = {"h": 1000, "scrolls": 0}
        def locate(p):
            by = p["by"]
            if by.get("selector") == "html":
                return {"matches": [], "screen": ORIGIN}
            if state["scrolls"] >= 2 and by.get("text") == "Details 73":
                return {"screen": ORIGIN, "matches": [{"click": [50, 400], "inView": True, "label": "Details 73",
                                                       "rect": [10, 300, 80, 20], "tag": "button"}]}
            return {"matches": [], "screen": ORIGIN}
        def view(p):
            return {"text": "x", "viewport": [1272, 769], "pageHeight": state["h"], "below": 200}
        b, d, _ = make({"locate": locate, "viewRead": view})
        def scroll(direction, amount):
            state["scrolls"] += 1
            state["h"] += 1200
        d.scroll.side_effect = scroll
        r = b.real_click(text="Details 73")
        assert r["clicked"] and state["scrolls"] == 2

    def test_missing_text_on_a_static_page_stops_quickly(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda s: None)
        b, d, _ = make({"viewRead": {"text": "x", "viewport": [1272, 769], "pageHeight": 900, "below": 0}})
        r = b.real_click(text="Nope")
        assert "Nothing on the page" in r["error"]
        assert d.scroll.call_count <= 1


def test_click_lists_new_controls_with_numbers(monkeypatch):
    """C1 benchmark: agents read page_map after each wizard step to get the next fields."""
    monkeypatch.setattr("time.sleep", lambda s: None)
    trees = iter([TREE, {"b": [{"e": [{"i": 1, "l": "Start date", "r": [10, 10, 100, 20], "t": "input"},
                                      {"i": 2, "l": "Confirm", "r": [117, 217, 63, 21], "t": "button"}]}], "n": 2}])
    b, _, _ = make({"getSemantics": lambda p: next(trees, TREE)})
    r = b.real_click(text="Confirm")
    assert {"i": 1, "t": "input", "l": "Start date"} in r["changed"]["controls"]
    assert all(c["l"] != "Confirm" for c in r["changed"]["controls"])


def test_search_returns_the_matching_lines_only():
    """Scenario 2 (prod, 2026-12-11): finding one row read the whole 400-row table (4.3k
    tokens). search answers with the lines that hold the text."""
    rows = "\n".join(f"SKU-{i:04d}\tProduct {i}\t${20 + i % 60}.00" for i in range(1, 401))
    b, d, calls = make({"extractData": {"text": "Inventory\n" + rows, "chars": 9999}})
    r = b.chrome_search("SKU-0373")
    assert r["found"] == 1
    assert r["lines"] == ["SKU-0373\tProduct 373\t$33.00"]
    assert len(json_dumps(r)) < 300
    d._xdotool.assert_not_called()  # a read, no Ctrl+F on the screen


def json_dumps(x):
    import json
    return json.dumps(x)
