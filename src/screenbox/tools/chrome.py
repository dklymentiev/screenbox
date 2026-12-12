"""desktop_chrome dispatcher tool."""
import json
import time
from mcp.server.fastmcp import Image

from . import inject_knowledge as _inject_knowledge


def register(mcp, get_desktop, get_manager, log_action, app_catalog):

    @mcp.tool()
    def desktop_chrome(desktop_id: str, action: str,
                       url: str = "", selector: str = "", script: str = "", path: str = "",
                       tab_id: int = 0, timeout_ms: int = 10000,
                       text: str = "", condition: str = "",
                       clear: bool = False,
                       element: int = 0,
                       all: bool = False,
                       intent: str = "",
                       step: str = ""):
        """Chrome on the desktop: read pages, manage tabs, click and type with real input.

        Find:  search(text): the lines on the page that hold it (a table row, a list item)
        Read:  page_map (controls with numbers; with a dialog open you get the dialog;
               all=true for everything) | page_read | view_read | content(selector) |
               cursor_read | page_info | screenshot
        Act:   real_click(element=N | text | selector): by text it also reaches items an endless
               list has not loaded yet (it scrolls for you); the reply says what changed |
               type(selector, text, clear?) |
               click(selector) | search(text) | back | forward |
               attach(path, selector? | text=<button label>?)  (a file already on the desktop)
        Tabs:  navigate(url) | tabs | new_tab(url?) | close_tab(tab_id?) | switch_tab(tab_id)
        Wait:  wait_for(condition "url:..." | "title:..." | "selector:...", timeout_ms?) | ready

        Replies carry `modal`/`modalNote` when a window is open over the page and `dialogs`
        when a browser alert/confirm was answered. Clicks and typing are real mouse and
        keyboard input; there is no CDP and no page script (eval, dom, pdf, cookies,
        console, network, emulate, geolocation, ssl_errors are gone and say what to use).
        """
        t0 = time.time()
        d = get_desktop(desktop_id)

        b = d.browser
        from ..browser import REMOVED

        if action in REMOVED:
            result = {"error": REMOVED[action], "removed": action}
        elif action == "page_map":
            result = b.page_map(all=all)
            # The knowledge hints screenshot and look give, for agents that
            # work the page as text and take no screenshots.
            hints = _inject_knowledge(desktop_id, d)
            if hints and isinstance(result, dict) and "error" not in result:
                result["knowledge"] = hints
        elif action == "page_read":
            result = b.page_read()
        elif action == "view_read":
            result = b.view_read()
        elif action == "cursor_read":
            result = b.cursor_read()
        # Navigation
        elif action == "navigate":
            result = b.navigate(url)
        elif action == "content":
            result = b.get_content(selector or None)
        elif action == "tabs":
            result = b.get_tabs()
        elif action == "new_tab":
            result = b.new_tab(url or "about:blank")
        elif action == "close_tab":
            result = b.close_tab(tab_id or None)
        elif action == "switch_tab":
            result = b.switch_tab(tab_id)
        elif action == "back":
            result = b.go_back()
        elif action == "forward":
            result = b.go_forward()
        elif action == "wait_for":
            result = b.wait_for(condition, timeout_ms)
        elif action == "screenshot":
            data = b.browser_screenshot()
            if not data:
                return json.dumps({"error": "Browser screenshot failed: the browser window is not "
                                            "visible. Use desktop_screenshot for the whole screen."})
            log_action(desktop_id, "desktop_chrome",
                       {"action": "screenshot"}, f"[{len(data)} bytes]", t0,
                       intent=intent, step=step)
            return Image(data=data, format="jpeg")
        elif action == "search":
            result = b.chrome_search(text)
        elif action == "semantics":
            result = b.page_map(all=all)
        elif action == "extract":
            result = b.cursor_read()
        elif action == "page_info":
            result = b.get_page_info()
        elif action == "ready":
            result = b.chrome_ready()
        elif action == "real_click":
            result = b.real_click(selector, text, element)
        elif action == "click":
            result = b.ext_click(selector)
        elif action == "type":
            result = b.ext_type(selector, text, clear)
        elif action == "attach":
            result = b.attach_file(path, selector, text)
        else:
            return json.dumps({"error": f"Unknown chrome action: {action}",
                               "available": [
                                   "page_map", "page_read", "view_read", "cursor_read",
                                   "content", "page_info", "screenshot",
                                   "real_click", "type", "click", "attach", "search", "back", "forward",
                                   "navigate", "tabs", "new_tab", "close_tab", "switch_tab",
                                   "wait_for", "ready"]})

        warning = log_action(desktop_id, "desktop_chrome", {"action": action}, result, t0, intent=intent, step=step)
        # compact JSON: indentation was about a quarter of every reply's tokens
        return json.dumps(result, separators=(",", ":"), ensure_ascii=False) + warning
