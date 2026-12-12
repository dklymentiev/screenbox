"""Browser interaction through the Operator 3.3 extension and real input.

The extension (docker/extension, vendored from Operator 3.3) reads pages and manages tabs; it
cannot click, type or run page scripts, and Chromium runs with no debugging port, so there is no
CDP. Everything that acts goes through xdotool as real mouse and keyboard input, aimed at the
screen points the extension reports.

The BrowserClient wraps ExtensionClient (WebSocket to ws-bridge) and provides high-level methods.
It receives a reference to the parent Desktop for exec and input access.
"""

import base64
import logging
import math
import time
from typing import TYPE_CHECKING

from .desktop.ext_client import ExtensionError

if TYPE_CHECKING:
    from .desktop import Desktop

log = logging.getLogger("screenbox.browser")

# What used CDP, page scripts or synthetic events before Operator 3.3, and what to use instead.
# Kept as answers, so an agent that remembers an old action learns the new way in one reply.
REMOVED = {
    "eval": "eval is gone: the browser runs no agent scripts (no CDP, no page eval). Read with "
            "page_read, view_read, content(selector) or page_map.",
    "dom": "dom is gone (it was a CDP snapshot). Use page_map for controls, content(selector) for "
           "one element's text and html, page_read for the text.",
    "pdf": "pdf is gone (it was CDP). Press ctrl+p with desktop_key and save as PDF in the print "
           "dialog.",
    "performance": "performance is gone (it was CDP).",
    "console_start": "console capture is gone (it was CDP).",
    "console_stop": "console capture is gone (it was CDP).",
    "console_get": "console capture is gone (it was CDP).",
    "network": "network is gone (it was CDP).",
    "emulate": "emulate is gone (it was CDP). Window size and user agent are desktop start "
               "options (desktop profile).",
    "geolocation": "geolocation is gone (it was CDP).",
    "ssl_errors": "ssl_errors is gone (it was CDP). Accept a certificate warning on the page "
                  "itself (Advanced, then Proceed) with real clicks.",
    "cookies": "Cookie actions are gone; the browser keeps its own cookies in the desktop profile.",
    "set_cookies": "Cookie actions are gone; log in on the page instead, the profile keeps it.",
    "clear_cookies": "Cookie actions are gone; use the browser's settings page if needed.",
}


def _removed(action: str) -> dict:
    return {"error": REMOVED[action], "removed": action}


class BrowserClient:
    """Browser interaction for a Screenbox desktop.

    - Navigation: navigate, go_back, go_forward (keys), wait_for
    - Tabs: get_tabs, new_tab, close_tab, switch_tab
    - Reading: page_map, page_read, view_read, cursor_read, get_content, get_page_info
    - Real input: real_click, ext_click (= real_click), ext_type (click + typing), chrome_search
    - Health: chrome_ready, health_check
    """

    def __init__(self, desktop: "Desktop"):
        self._d = desktop

    # -- Shortcuts to desktop internals --

    def _ext_cmd(self, command: str, params: dict = None, timeout: int = 10) -> dict:
        return self._d._ext_cmd(command, params, timeout)

    def _exec(self, cmd: list[str], timeout: int = 10) -> str:
        return self._d._exec(cmd, timeout)

    def _exec_bytes(self, cmd: list[str], timeout: int = 10) -> bytes:
        return self._d._exec_bytes(cmd, timeout)

    def _xdotool(self, *args: str) -> str:
        return self._d._xdotool(*args)

    def _log(self, tool: str, args: dict, **kwargs):
        return self._d._log(tool, args, **kwargs)

    # ================================================================
    # Navigation
    # ================================================================

    def navigate(self, url: str) -> dict:
        """Navigate the active tab to URL (chrome.tabs.update, nothing runs in the page)."""
        t0 = time.time()
        try:
            before = self._url()
            ws_t = time.time()
            result = self._ext_cmd("navigate", {"url": url}, timeout=15)
            self._d._last_ws_ms = int((time.time() - ws_t) * 1000)
            # chrome.tabs.update answers before the tab has left the old page. Wait (up to 5 s)
            # until the address changes, so the next read sees the new page, not the old one.
            if isinstance(result, dict) and result.get("success") and before != url:
                deadline = time.time() + 5
                while time.time() < deadline:
                    now = self._url()
                    if now and now != before:
                        result["url"] = now
                        break
                    time.sleep(0.1)
            self._log("navigate", {"url": url}, result=result, start_time=t0)
            return result
        except ExtensionError as e:
            self._log("navigate", {"url": url}, error=str(e), start_time=t0)
            return {"error": f"navigate failed: {e}"}
        except Exception as e:
            log.warning("Extension navigate failed (%s), falling back to the address bar", e)
            check = self._d.shell("pgrep -x chromium || pgrep -x chrome", timeout=3)
            if not (check.get("stdout") or "").strip():
                self._log("navigate", {"url": url}, error="Browser is not running", start_time=t0)
                return {"success": False, "url": url,
                        "error": "Browser is not running. "
                        "Launch it: desktop_manage(action='app_launch', app='chrome')"}
            self._log("navigate", {"url": url},
                      error=f"extension failed: {e}, typed into the address bar", start_time=t0)
            self._address_bar(url)
            return {"success": True, "url": url, "method": "address bar",
                    "warning": "The extension did not answer, so the address was typed. "
                    "page_map and page_read may not work until it reconnects."}

    def _address_bar(self, url: str):
        from .desktop import DISPLAY
        self._xdotool("key", "ctrl+l")
        self._exec(["sleep", "0.3"])
        self._xdotool("key", "ctrl+a")
        self._exec(["env", "DISPLAY=" + DISPLAY, "xdotool", "type",
                    "--clearmodifiers", "--delay", "0", url])
        self._xdotool("key", "Return")

    def _history_key(self, combo: str, what: str) -> dict:
        before = self._url()
        self._d.key(combo)
        time.sleep(0.6)
        after = self._url()
        return {"success": True, "method": f"key {combo}", "url": after,
                **({} if after != before else {"note": f"The address did not change: there may be no page {what}."})}

    def go_back(self) -> dict:
        """Back in history, with the keyboard (alt+Left)."""
        return self._history_key("alt+Left", "back")

    def go_forward(self) -> dict:
        """Forward in history, with the keyboard (alt+Right)."""
        return self._history_key("alt+Right", "forward")

    def _url(self):
        """The active tab's address; None when the extension does not answer."""
        try:
            return str((self._ext_cmd("getUrl", timeout=3) or {}).get("url") or "")
        except Exception:
            return None

    def wait_for(self, condition: str, timeout_ms: int = 10000) -> dict:
        """Wait for browser condition (url:, title:, selector:)."""
        return self._d.wait_for(condition, timeout_ms)

    # ================================================================
    # Tabs
    # ================================================================

    def get_tabs(self) -> dict:
        try:
            return self._ext_cmd("getTabs")
        except Exception as e:
            return {"error": f"getTabs failed: {e}"}

    def new_tab(self, url: str = "about:blank") -> dict:
        try:
            if url and url != "about:blank":
                return self._ext_cmd("newTab", {"url": url}, timeout=20)
        except ExtensionError as e:
            return {"error": f"newTab failed: {e}"}
        except Exception:
            pass
        self._d.key("ctrl+t")
        if url and url != "about:blank":
            time.sleep(0.5)
            self._address_bar(url)
        return {"success": True, "method": "key ctrl+t"}

    def close_tab(self, tab_id: int = None) -> dict:
        if tab_id is not None:
            try:
                return self._ext_cmd("closeTab", {"tabId": tab_id})
            except ExtensionError as e:
                return {"error": f"closeTab failed: {e}"}
            except Exception:
                pass
        self._d.key("ctrl+w")
        return {"success": True, "method": "key ctrl+w"}

    def switch_tab(self, tab_id: int) -> dict:
        try:
            return self._ext_cmd("switchTab", {"tabId": tab_id})
        except Exception as e:
            return {"error": f"switchTab failed: {e}"}

    # ================================================================
    # Reading
    # ================================================================

    @staticmethod
    def _blank(url) -> bool:
        if url is None:
            return False  # unknown: let the real call answer, with its error
        return not url or url in ("about:blank", "chrome://newtab/", "about:newtab") \
            or url.startswith("chrome://")

    def page_map(self, all: bool = False) -> dict:
        """The page's controls, narrowed by the extension: with a dialog open, the dialog; off
        screen elements left out (`kept`/`dropped` say what). all=True for the whole tree."""
        t0 = time.time()
        url = self._url()
        if self._blank(url):
            self._log("page_map", {}, result={"elements": 0, "skipped": "empty_page"}, start_time=t0)
            return {"b": [], "n": 0, "u": url, "note": "The tab is empty. Navigate to a URL first."}
        try:
            ws_t = time.time()
            result = self._ext_cmd("getSemantics", {"compact": True, **({"all": True} if all else {})},
                                   timeout=20)
            self._d._last_ws_ms = int((time.time() - ws_t) * 1000)
            self._log("page_map", {}, result={"elements": result.get("n", "?")}, start_time=t0)
            return result
        except Exception as e:
            self._log("page_map", {}, error=str(e), start_time=t0)
            return {"error": f"page_map failed: {e}"}

    def page_read(self, max_chars: int = 15000) -> dict:
        """The page's text (visible text of the body), up to max_chars."""
        t0 = time.time()
        url = self._url()
        if self._blank(url):
            self._log("page_read", {"skipped": "empty_page"}, start_time=t0)
            return {"chars": 0, "text": "", "url": url}
        try:
            result = self._ext_cmd("extractData", {"extractor": "pageText",
                                                   "args": {"max": max(200, min(max_chars, 20000))}}, timeout=15)
            text = str(result.get("text") or "")
            if len(text) > max_chars:
                result["text"] = text[:max_chars]
                result["truncated"] = f"{len(text) - max_chars} more characters; use view_read while scrolling, or content(selector)."
            self._log("page_read", {"max_chars": max_chars}, start_time=t0)
            return result
        except Exception as e:
            self._log("page_read", {}, error=str(e), start_time=t0)
            return {"error": f"page_read failed: {e}"}

    def view_read(self, limit: int = 6000) -> dict:
        """Text of the visible viewport, with scroll position and how much is below."""
        t0 = time.time()
        try:
            result = self._ext_cmd("viewRead", {"limit": limit}, timeout=10)
            self._log("view_read", {}, start_time=t0)
            return result
        except Exception as e:
            self._log("view_read", {}, error=str(e), start_time=t0)
            return {"error": f"view_read failed: {e}"}

    def _origin(self) -> dict:
        """Screen position of the viewport's top-left corner and the zoom scale:
        screen = origin + viewport * scale. Taken from the extension's locate."""
        r = self._ext_cmd("locate", {"by": {"selector": "html"}}, timeout=5) or {}
        sc = r.get("screen") or {}
        return {"x": float(sc.get("x", 0)), "y": float(sc.get("y", 0)), "scale": float(sc.get("scale", 1) or 1)}

    def cursor_read(self) -> dict:
        """What is under the mouse cursor: the element and what lies under it."""
        t0 = time.time()
        try:
            pos = self._d.get_cursor_position()
            cx, cy = pos.get("X", 0), pos.get("Y", 0)
            o = self._origin()
            vx, vy = (cx - o["x"]) / o["scale"], (cy - o["y"]) / o["scale"]
            result = self._ext_cmd("atPoint", {"x": vx, "y": vy})
            self._log("cursor_read", {"screen_x": cx, "screen_y": cy, "vp_x": vx, "vp_y": vy}, start_time=t0)
            return result
        except Exception as e:
            self._log("cursor_read", {}, error=str(e), start_time=t0)
            return {"error": f"cursor_read failed: {e}"}

    def get_content(self, selector: str = None) -> dict:
        """Text and html of one element (password values blanked). Bounded to 20k characters."""
        t0 = time.time()
        try:
            ws_t = time.time()
            result = self._ext_cmd("getContent", {"selector": selector or "body"})
            self._d._last_ws_ms = int((time.time() - ws_t) * 1000)
            for k in ("text", "html"):
                v = result.get(k)
                if isinstance(v, str) and len(v) > 20000:
                    result[k] = v[:20000]
                    result[k + "_truncated"] = len(v) - 20000
            self._log("get_content", {"selector": selector}, start_time=t0)
            return result
        except Exception as e:
            self._log("get_content", {"selector": selector}, error=str(e), start_time=t0)
            return {"error": f"getContent failed: {e}"}

    def get_page_info(self) -> dict:
        """Address, title, scroll position, page height and what is below: a few numbers.
        The controls themselves are page_map's job (this used to list 100 elements with their
        rects, ~2k chars a call, and agents polled it to watch a page grow)."""
        try:
            u = self._ext_cmd("getUrl", timeout=5) or {}
            v = self._ext_cmd("viewRead", {"limit": 1}, timeout=5) or {}
            out = {"url": u.get("url"), "title": u.get("title"), "scrollY": v.get("scrollY"),
                   "pageHeight": v.get("pageHeight"), "below": v.get("below"), "viewport": v.get("viewport")}
            for k in ("modal", "modalNote", "dialogs"):
                if u.get(k) or v.get(k):
                    out[k] = u.get(k) or v.get(k)
            return out
        except Exception as e:
            return {"error": f"page_info failed: {e}"}

    # ================================================================
    # Real input on page elements
    # ================================================================

    @staticmethod
    def _elements(tree: dict) -> list:
        """Flat list of controls from a getSemantics tree (blocks `b` hold `e` lists)."""
        out = list(tree.get("e") or [])
        for blk in tree.get("b") or []:
            out.extend(blk.get("e") or [])
        return out

    def _target(self, selector: str = "", text: str = "", element: int = 0, load_more: bool = True):
        """(match, None) or (None, error). A match has `click` [x, y] in screen pixels,
        `label`, `tag`, `rect`, `inView` and `coveredBy` when something sits on top.

        By text or selector, a page that loads more as it is scrolled (catalogs, feeds) is
        scrolled down until the match appears or the page stops growing, so the agent does not
        have to drive End + wait_for by hand (C4 on the benchmark: 28 calls)."""
        if element:
            tree = self._ext_cmd("getSemantics", {"compact": True}, timeout=20) or {}
            hit = [e for e in self._elements(tree) if e.get("i") == element]
            if not hit:
                return None, (f"No element {element} in the current page_map. Read page_map again; "
                              f"numbers change when the page changes.")
            e = hit[0]
            x, y, w, h = e["r"]
            o = self._origin()
            vx, vy = x + w / 2, y + h / 2
            top = (self._ext_cmd("atPoint", {"x": vx, "y": vy}, timeout=5) or {}).get("element") or {}
            m = {"label": str(e.get("l", ""))[:60], "tag": e.get("t"), "rect": [x, y, w, h], "inView": True,
                 "click": [round(o["x"] + vx * o["scale"]), round(o["y"] + vy * o["scale"])]}
            tr = top.get("rect")
            if tr and not self._inside(tr, m["rect"]) and not self._inside(m["rect"], tr):
                m["coveredBy"] = {"tag": top.get("tag"), "label": top.get("label")}
            return m, None
        by = {"selector": selector} if selector else {"text": text}
        r = self._ext_cmd("locate", {"by": by}, timeout=10) or {}
        matches = r.get("matches") or []
        if not matches and load_more:
            matches = self._scroll_for(by)
        if not matches:
            what = f"selector {selector!r}" if selector else f"text {text!r}"
            return None, f"Nothing on the page matches {what}, also after scrolling to the end. Check page_map."
        return matches[0], None

    def _scroll_for(self, by: dict, rounds: int = 8) -> list:
        """Scroll down with the real mouse wheel while the page keeps growing, until `by` is
        found. [] when the page ends (stops growing) without it."""
        try:
            v = self._ext_cmd("viewRead", {"limit": 1}, timeout=5) or {}
            if not v.get("below") and not v.get("pageHeight"):
                return []
            vw, vh = (int(x) for x in v.get("viewport", [1200, 800]))
            o = self._origin()
            self._xdotool("mousemove", str(int(o["x"] + vw * o["scale"] / 2)), str(int(o["y"] + vh * o["scale"] / 2)))
        except Exception:
            return []
        height = int(v.get("pageHeight") or 0)
        for _ in range(rounds):
            self._d.scroll("down", 30)
            grown = False
            for _ in range(10):  # up to 1 s for the next batch to arrive
                time.sleep(0.1)
                m = (self._ext_cmd("locate", {"by": by}, timeout=10) or {}).get("matches") or []
                if m:
                    return m
                v2 = self._ext_cmd("viewRead", {"limit": 1}, timeout=5) or {}
                if int(v2.get("pageHeight") or 0) > height:
                    height, grown = int(v2.get("pageHeight") or 0), True
            if not grown:
                return []  # the page does not load more: the text is not there
        return []

    @staticmethod
    def _inside(inner, outer, slack=2):
        return (inner[0] >= outer[0] - slack and inner[1] >= outer[1] - slack and
                inner[0] + inner[2] <= outer[0] + outer[2] + slack and
                inner[1] + inner[3] <= outer[1] + outer[3] + slack)

    def _bring_into_view(self, selector: str, text: str, m: dict):
        """Scroll with the real mouse wheel until the match is in view (at most 8 rounds)."""
        try:
            vw, vh = (int(v) for v in (self._ext_cmd("viewRead", {"limit": 1}, timeout=5) or {}).get("viewport", [1200, 800]))
            o = self._origin()
            # the wheel scrolls what is under the pointer: put it over the page
            self._xdotool("mousemove", str(int(o["x"] + vw * o["scale"] / 2)), str(int(o["y"] + vh * o["scale"] / 2)))
        except Exception:
            vh = 800
        for _ in range(8):
            if m.get("inView"):
                return m
            dy = m["rect"][1] + m["rect"][3] / 2 - vh / 2
            clicks = max(1, min(15, math.ceil(abs(dy) / 100)))
            self._d.scroll("down" if dy > 0 else "up", clicks)
            time.sleep(0.3)
            m2, _ = self._target(selector, text, load_more=False)
            if not m2:
                return m
            m = m2
        return m

    # -- What a click changed ------------------------------------------------------------

    def _snapshot(self) -> dict:
        """Cheap view of the page for a before/after comparison (two tab/page reads, ~10 ms)."""
        snap = {"url": "", "title": "", "lines": []}
        try:
            u = self._ext_cmd("getUrl", timeout=3) or {}
            snap["url"], snap["title"] = str(u.get("url") or ""), str(u.get("title") or "")
        except Exception:
            pass
        try:
            v = self._ext_cmd("viewRead", {"limit": 4000}, timeout=3) or {}
            snap["lines"] = [x.strip() for x in str(v.get("text") or "").split(" | ") if x.strip()]
        except Exception:
            snap["lines"] = None  # the page did not answer (navigating, or a dialog)
        return snap

    def _controls(self) -> list:
        """(number, type, label) of the controls page_map would list now."""
        try:
            tree = self._ext_cmd("getSemantics", {"compact": True}, timeout=10) or {}
            return [(e.get("i"), e.get("t"), str(e.get("l", ""))[:60]) for e in self._elements(tree)]
        except Exception:
            return []

    def _settle(self, before: dict, max_s: float = 1.2, quiet_s: float = 0.15, first_s: float = 0.25) -> dict:
        """Wait only as long as the page is changing: return once it has changed and then held
        still for `quiet_s`, or when nothing changed within `first_s`. A navigation gets up to
        `max_s` plus the time the new page needs to answer."""
        t0 = time.time()
        last, last_change, changed = before, None, False
        while True:
            time.sleep(0.08)
            now = self._snapshot()
            if now["url"] != before["url"] and now["lines"] is None and time.time() - t0 < 6:
                continue  # a new page is loading: wait for it to answer
            if now != last:
                last, last_change, changed = now, time.time(), True
            elapsed = time.time() - t0
            if changed and time.time() - last_change >= quiet_s:
                return last
            if not changed and elapsed >= first_s:
                return last
            if elapsed >= max_s:
                return last

    @staticmethod
    def _diff(before: dict, after: dict) -> dict:
        """What changed, in a few short lines: so the agent need not read the page again."""
        out = {}
        if after.get("url") and after["url"] != before.get("url"):
            out["url"] = after["url"]
        if after.get("title") and after["title"] != before.get("title"):
            out["title"] = after["title"][:80]
        b, a = before.get("lines") or [], after.get("lines") or []
        if before.get("lines") is not None and after.get("lines") is not None:
            bs, as_ = set(b), set(a)
            new = [x[:100] for x in a if x not in bs]
            gone = [x for x in b if x not in as_]
            if new:
                out["appeared"] = new[:8] + ([f"... {len(new) - 8} more"] if len(new) > 8 else [])
            if gone:
                out["gone"] = len(gone)
        return out or {"nothing": "no visible change on the page"}

    def real_click(self, selector: str = "", text: str = "", element: int = 0, report: bool = True) -> dict:
        """Click a page element with the real mouse: by page_map number (element), visible text,
        or CSS selector. When something is on top of it, nothing is clicked. The reply says what
        changed on the page (new text, address, an open window), so no extra read is needed."""
        t0 = time.time()
        args = {"selector": selector, "text": text, "element": element}
        try:
            m, err = self._target(selector, text, element)
            if m is None:
                self._log("real_click", args, error=err, start_time=t0)
                return {"error": err}
            if not element and not m.get("inView"):
                m = self._bring_into_view(selector, text, m)
            info = {"tag": m.get("tag"), "text": str(m.get("label", ""))[:60]}
            if m.get("coveredBy"):
                result = {"error": "covered", "target": info, "covered_by": m["coveredBy"],
                          "hint": "Something is on top of it, likely a dialog or banner: close that first."}
                self._log("real_click", args, result=result, start_time=t0)
                return result
            before = self._snapshot() if report else None
            controls_before = self._controls() if report else []
            sx, sy = (int(v) for v in m["click"])
            self._d.click(sx, sy)
            result = {"clicked": True, "x": sx, "y": sy, "target": info}
            if str(info.get("tag", "")).lower() in ("select", "combobox", "listbox"):
                result["hint"] = ("This is a dropdown list and is now open: type the option (e.g. 'Japan') and "
                                  "press Return, or real_click the option by its text.")
            if report:
                after = self._settle(before)
                result["changed"] = self._diff(before, after)
                # New controls with their page_map numbers: the next step (a wizard page, a
                # dialog's buttons) can be taken at once, without reading page_map again.
                seen = {(t, l) for _, t, l in controls_before}
                new = [{"i": i, "t": t, "l": l} for i, t, l in self._controls() if (t, l) not in seen and l]
                if new:
                    result["changed"]["controls"] = new[:12]
                # Any window over the page, or a browser dialog that was answered: waitFor makes
                # the extension look at the page and the reply carries both signals.
                try:
                    look = self._ext_cmd("waitFor", {"selector": "html", "timeout": 300}, timeout=5) or {}
                    for k in ("modal", "modalNote", "dialogs"):
                        if look.get(k):
                            result[k] = look[k]
                except Exception:
                    pass
            self._log("real_click", args, result=result, start_time=t0)
            return result
        except Exception as e:
            self._log("real_click", args, error=str(e), start_time=t0)
            return {"error": f"real_click failed: {e}"}

    def ext_click(self, selector: str) -> dict:
        """click(selector): a real mouse click since 3.3 (there are no synthetic clicks)."""
        return self.real_click(selector=selector)

    def ext_type(self, selector: str, text: str, clear: bool = False) -> dict:
        """type(selector, text): click the field with the real mouse, then type with the keyboard.
        No settle wait after focusing the field: nothing on the page is expected to change."""
        clicked = self.real_click(selector=selector, report=False) if selector else {"clicked": True}
        if not clicked.get("clicked"):
            return clicked
        if clear:
            self._d.key("ctrl+a")
            self._d.key("BackSpace")
        self._d.type_text(text)
        result = {"typed": True, "chars": len(text), "target": clicked.get("target")}
        if selector:
            try:
                got = self._ext_cmd("getContent", {"selector": selector}, timeout=5) or {}
                if got.get("value") is not None:
                    result["value"] = str(got["value"])[:200]
            except Exception:
                pass
        return result

    def _active_title(self) -> str:
        try:
            return str(self._xdotool("getactivewindow", "getwindowname") or "").strip()
        except Exception:
            return ""

    def _file_names(self) -> list:
        try:
            got = self._ext_cmd("fileInputs", timeout=5)
            items = got.values() if isinstance(got, dict) else (got or [])
            return [n for it in items if isinstance(it, dict) for n in (it.get("names") or [])]
        except Exception:
            return []

    def attach_file(self, path: str, selector: str = "", text: str = "") -> dict:
        """Attach a file that is on the desktop to a page's file field, with real input:
        click the field (or the button that opens the picker, by text), type the path into the
        file chooser, press its Open button (alt+o), then check that the page got the file.
        Enter after a typed path is ignored by the GTK chooser, so it is not relied on."""
        import shlex
        t0 = time.time()
        args = {"path": path, "selector": selector, "text": text}
        if not path.startswith("/"):
            return {"error": "path must be absolute, e.g. /home/screenbox/report.pdf"}
        q = shlex.quote(path)
        size = (self._d.shell(f"test -f {q} && stat -c %s {q}", timeout=5).get("stdout") or "").strip()
        if not size.isdigit():
            return {"error": f"No file at {path} on the desktop. Put it there first with "
                             f"desktop_file(action='upload')."}
        name = path.rsplit("/", 1)[-1]
        browser_title = self._active_title()
        clicked = self.real_click(selector=selector or ("" if text else "input[type=file]"), text=text, report=False)
        if not clicked.get("clicked"):
            if not selector and not text:
                clicked["hint"] = ("The file field is hidden behind a styled button: pass text= with "
                                   "the button's label (e.g. 'Choose file').")
            self._log("attach_file", args, error=str(clicked.get("error")), start_time=t0)
            return clicked
        chooser = ""
        for _ in range(20):
            time.sleep(0.2)
            title = self._active_title()
            if title and title != browser_title and "Chromium" not in title and "Chrome" not in title:
                chooser = title
                break
        if not chooser:
            result = {"error": "No file chooser opened after the click. Check that it was the "
                               "file field or its button (page_map), then try again."}
            self._log("attach_file", args, error=result["error"], start_time=t0)
            return result
        self._d.type_text(path)
        time.sleep(0.4)
        self._d.key("alt+o")
        for attempt in range(2):
            for _ in range(15):
                time.sleep(0.2)
                if self._active_title() != chooser:
                    break
            else:
                if attempt == 0:
                    self._d.key("Return")
                    continue
                result = {"error": f"The file chooser '{chooser}' is still open. Look at it with "
                                   "desktop_screenshot; press Escape to close it."}
                self._log("attach_file", args, error=result["error"], start_time=t0)
                return result
            break
        time.sleep(0.3)
        names = self._file_names()
        result = {"attached": name in names, "file": name, "size": int(size), "page_has": names[:10]}
        if not result["attached"]:
            result["hint"] = "The chooser closed but the page shows no such file: read page_map or view_read."
        self._log("attach_file", args, result=result, start_time=t0)
        return result

    def chrome_search(self, text: str) -> dict:
        """Find text on the page and answer with the lines that hold it: a table row, a list
        item, a paragraph line. Reads the page; nothing is typed or highlighted. Finding one
        row in a 400-row table used to cost the whole table (4.3k tokens) through page_read."""
        t0 = time.time()
        needle = (text or "").strip()
        if not needle:
            return {"error": "search needs text"}
        try:
            got = self._ext_cmd("extractData", {"extractor": "pageText", "args": {"max": 20000}}, timeout=15) or {}
            low = needle.lower()
            lines = [ln.strip() for ln in str(got.get("text") or "").splitlines() if low in ln.lower()]
            result = {"found": len(lines), "lines": [ln[:200] for ln in lines[:10]]}
            if len(lines) > 10:
                result["more"] = f"{len(lines) - 10} more lines; search a more exact text"
            if not lines and got.get("truncated"):
                result["note"] = "The page is longer than the part read; scroll and search again, or use page_read."
            self._log("chrome_search", {"text": needle}, result={"found": len(lines)}, start_time=t0)
            return result
        except Exception as e:
            self._log("chrome_search", {"text": needle}, error=str(e), start_time=t0)
            return {"error": f"search failed: {e}"}

    # ================================================================
    # Removed in 3.3 (CDP, page scripts, synthetic events)
    # ================================================================

    def execute_js(self, script: str) -> dict:
        return _removed("eval")

    def get_cookies(self, url: str = None) -> dict:
        return _removed("cookies")

    def set_cookies(self, cookies: list) -> dict:
        return _removed("set_cookies")

    def clear_cookies(self, url: str = None) -> dict:
        return _removed("clear_cookies")

    def save_pdf(self) -> bytes:
        return b""

    def dom_snapshot(self) -> dict:
        return _removed("dom")

    def performance_metrics(self) -> dict:
        return _removed("performance")

    def emulate_device(self, width: int, height: int, device_scale: float = 1.0,
                       mobile: bool = False, user_agent: str = None) -> dict:
        return _removed("emulate")

    def set_geolocation(self, latitude: float, longitude: float, accuracy: float = 100) -> dict:
        return _removed("geolocation")

    def ignore_ssl_errors(self, ignore: bool = True) -> dict:
        return _removed("ssl_errors")

    def console_start(self) -> dict:
        return _removed("console_start")

    def console_stop(self) -> dict:
        return _removed("console_stop")

    def console_get(self, clear: bool = False) -> dict:
        return _removed("console_get")

    def network_get(self) -> dict:
        return _removed("network")

    # ================================================================
    # Screenshot and health
    # ================================================================

    def browser_screenshot(self, quality: int = 75) -> bytes:
        """The active tab's viewport as JPEG.

        Cut from the desktop's own screen capture at the viewport's screen position (from the
        extension): about 0.3 s. chrome.tabs.captureVisibleTab takes ~15 s in Chromium without
        a GPU on the virtual display, so it is only the fallback when the browser is not the
        window on top."""
        try:
            title = str(self._xdotool("getactivewindow", "getwindowname") or "")
            if "Chromium" in title or "Chrome" in title:
                o = self._origin()
                vw, vh = (self._ext_cmd("viewRead", {"limit": 1}, timeout=5) or {}).get("viewport", [0, 0])
                full = self._d.screenshot(quality=95, _log=False)
                if full and vw and vh:
                    import io
                    from PIL import Image as PILImage
                    im = PILImage.open(io.BytesIO(full))
                    box = (int(o["x"]), int(o["y"]), int(o["x"] + vw * o["scale"]), int(o["y"] + vh * o["scale"]))
                    box = (max(0, box[0]), max(0, box[1]), min(im.width, box[2]), min(im.height, box[3]))
                    if box[2] - box[0] > 50 and box[3] - box[1] > 50:
                        out = io.BytesIO()
                        im.crop(box).convert("RGB").save(out, format="JPEG", quality=quality)
                        return out.getvalue()
        except Exception as e:
            log.debug("screen crop failed: %s", e)
        try:
            result = self._ext_cmd("screenshot", {"quality": quality}, timeout=25) or {}
            data = result.get("data") or result.get("screenshot") or ""
            if "," in data[:64]:
                data = data.split(",", 1)[1]
            return base64.b64decode(data) if data else b""
        except Exception:
            return b""

    def chrome_ready(self) -> dict:
        """Is the browser up with the extension connected?"""
        try:
            tabs = self._ext_cmd("getTabs", timeout=5)
            n = len(tabs) if isinstance(tabs, (list, dict)) else 0
            return {"ready": True, "tabs": n}
        except Exception as e:
            return {"ready": False, "error": str(e)}

    def health_check(self) -> dict:
        """Xvnc, VNC, browser process, WS bridge, extension."""
        checks = {}
        script = (
            "echo XVFB=$(xdpyinfo -display :99 >/dev/null 2>&1 && echo 1 || echo 0);"
            "echo VNC=$(bash -c 'echo >/dev/tcp/localhost/5900' 2>/dev/null && echo 1 || echo 0);"
            "echo CHROME=$( (pgrep -x chromium || pgrep -f google-chrome) >/dev/null && echo 1 || echo 0);"
            "echo WS=$(bash -c 'echo >/dev/tcp/localhost/8765' 2>/dev/null && echo 1 || echo 0);"
            "echo READY=$(test -f /tmp/.screenbox-ready && echo 1 || echo 0)"
        )
        try:
            out = self._exec(["bash", "-c", script], timeout=10)
            names = {"XVFB": "xvfb", "VNC": "vnc", "CHROME": "chrome", "WS": "ws_bridge", "READY": "ready_file"}
            for line in out.strip().split("\n"):
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    if k in names:
                        checks[names[k]] = v == "1"
        except Exception as e:
            checks["error"] = str(e)
        if checks.get("chrome"):
            checks["extension"] = bool(self.chrome_ready().get("ready"))
        checks["healthy"] = all(checks.get(k, False) for k in ("xvfb", "vnc", "chrome"))
        if not checks["healthy"]:
            failed = [k for k in ("xvfb", "vnc", "chrome", "ws_bridge") if not checks.get(k, False)]
            self._log("health_check", {}, error=f"unhealthy: {','.join(failed)}")
        return checks
