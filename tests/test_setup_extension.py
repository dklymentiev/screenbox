"""Tests for docker/setup-extension.py (Operator 3.3) and the no-CDP launch rules."""

import importlib.util
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKER = ROOT / "docker"


def _load():
    spec = importlib.util.spec_from_file_location("setup_extension", DOCKER / "setup-extension.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_config_json_for_desktop_mode(tmp_path):
    mod = _load()
    cfg = mod.write_config(str(tmp_path), 8765, "tok123")
    on_disk = json.loads((tmp_path / "config.json").read_text())
    assert on_disk == cfg
    assert cfg["wsPath"] == "/extension" and cfg["mode"] == "desktop"
    assert cfg["wsHost"] == "127.0.0.1" and cfg["wsPort"] == 8765 and cfg["wsToken"] == "tok123"


def test_old_profile_copy_is_retired(tmp_path):
    mod = _load()
    old = tmp_path / "screenbox-extension"
    old.mkdir()
    (old / "background.js").write_text("// old")
    default = tmp_path / "Default"
    default.mkdir()
    prefs = {"extensions": {"settings": {
        "oldid": {"path": str(old), "location": 4},
        "keep": {"path": "/somewhere/else", "location": 1}}}, "profile": {"name": "x"}}
    (default / "Preferences").write_text(json.dumps(prefs))
    removed = mod.retire_old_copy(str(tmp_path))
    assert removed == ["oldid"]
    after = json.loads((default / "Preferences").read_text())
    assert list(after["extensions"]["settings"]) == ["keep"]
    assert after["profile"] == {"name": "x"}
    assert not old.exists()


def test_unreadable_preferences_left_alone(tmp_path):
    mod = _load()
    default = tmp_path / "Default"
    default.mkdir()
    (default / "Preferences").write_text("{not json")
    assert mod.retire_old_copy(str(tmp_path)) == []
    assert (default / "Preferences").read_text() == "{not json"


def test_no_launch_script_opens_a_debugging_port():
    for name in ("entrypoint.sh", "entrypoint-mate.sh", "start-chrome.sh"):
        text = (DOCKER / name).read_text()
        assert "remote-debugging" not in text, name
        assert "9222" not in text, name


def test_extension_has_no_debugger_permission():
    manifest = json.loads((DOCKER / "extension" / "manifest.json").read_text())
    assert "debugger" not in manifest.get("permissions", [])
    assert manifest["version"].startswith("3.3")


def test_python_side_has_no_cdp():
    src = ROOT / "src" / "screenbox"
    for path in src.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "9222" not in text, path
        assert not re.search(r"webSocketDebuggerUrl|Runtime\.evaluate", text), path


def test_browser_restart_closes_cleanly_first():
    """SIGTERM makes Chromium exit without writing pending cookies (bench scenario 4)."""
    start = (DOCKER / "start-chrome.sh").read_text()
    code = "\n".join(l for l in start.splitlines() if not l.lstrip().startswith("#"))
    assert "close-chrome.sh" in code and "pkill" not in code
    close = (DOCKER / "close-chrome.sh").read_text()
    assert close.index("wmctrl -ic") < close.index("pkill -TERM")


def test_shutdown_closes_the_browser_before_the_backup():
    ep = (DOCKER / "entrypoint.sh").read_text()
    body = ep[ep.index("_graceful_shutdown() {"):]
    assert body.index("close-chrome.sh") < body.index("sqlite3")
    assert "pkill -TERM -f 'chrome|chromium'" not in ep


def test_restore_only_replaces_damaged_files():
    ep = (DOCKER / "entrypoint.sh").read_text()
    assert "quick_check" in ep
    assert 'cp -f "$f" "$target"' not in ep


def test_icons_launch_like_the_scripts():
    entry = (DOCKER / "mate" / "google-chrome.desktop").read_text()
    assert "Exec=/opt/screenbox/bin/open-chrome.sh" in entry
    for df in ("Dockerfile", "Dockerfile.mate"):
        text = (DOCKER / df).read_text()
        assert "open-chrome.sh" in text and "close-chrome.sh" in text, df


def test_worker_cache_cleared_in_every_profile(tmp_path):
    mod = _load()
    for prof in ("Default", "Profile 1", "Profile 3"):
        (tmp_path / prof / "Service Worker" / "ScriptCache").mkdir(parents=True)
    (tmp_path / "System Profile" / "Service Worker").mkdir(parents=True)
    cleared = mod.clear_worker_cache(str(tmp_path))
    assert len(cleared) == 3
    for prof in ("Default", "Profile 1", "Profile 3"):
        assert not (tmp_path / prof / "Service Worker").exists()
    assert (tmp_path / "System Profile" / "Service Worker").exists()
