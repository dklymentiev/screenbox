#!/usr/bin/env python3
"""Pre-launch extension setup for Screenbox (Operator 3.3).

1. Write config.json into the extension: the ws-bridge port, this desktop's token, the
   bridge path (/extension) and desktop mode (every tab is the agent's).
2. Retire the old screenbox extension: before Operator, a copy lived in the profile
   (<profile>/screenbox-extension) and was registered in Preferences, so Chrome loaded it
   next to the --load-extension one. Its entry and directory are removed.
3. Clear the Service Worker and Code Cache dirs, so Chrome does not run a cached worker
   from an older extension.

Chrome loads the extension with --load-extension=/opt/screenbox/extension; no CDP is used.
"""

import json
import os
import shutil

EXTENSION_DIR = os.environ.get("SCREENBOX_EXTENSION_DIR", "/opt/screenbox/extension")
PROFILE_DIR = os.environ.get("CHROME_PROFILE", "/home/screenbox/.config/chromium")
WS_PORT = int(os.environ.get("WS_BRIDGE_PORT", "8765"))
WS_TOKEN = os.environ.get("SCREENBOX_WS_TOKEN", "")
OLD_COPY = "screenbox-extension"


def write_config(ext_dir: str = EXTENSION_DIR, ws_port: int = WS_PORT, token: str = WS_TOKEN) -> dict:
    """Write the extension's config.json and return what was written."""
    cfg = {
        "wsScheme": "ws",
        "wsHost": "127.0.0.1",
        "wsPort": int(ws_port),
        "wsPath": "/extension",
        "wsToken": token,
        "mode": "desktop",
    }
    path = os.path.join(ext_dir, "config.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, path)
    print(f"[setup-extension] config.json written: port={ws_port}, mode=desktop, token={'set' if token else 'none'}")
    return cfg


def retire_old_copy(profile_dir: str = PROFILE_DIR) -> list:
    """Remove the pre-Operator extension copy and its Preferences entry. Returns removed ids."""
    default_dir = os.path.join(profile_dir, "Default")
    old_dir = os.path.abspath(os.path.join(profile_dir, OLD_COPY))
    removed = []
    prefs_file = os.path.join(default_dir, "Preferences")
    if os.path.exists(prefs_file):
        try:
            with open(prefs_file) as f:
                prefs = json.load(f)
        except Exception:
            prefs = None  # unreadable: leave it to Chrome, never overwrite it with less
        settings = ((prefs or {}).get("extensions") or {}).get("settings") or {}
        for eid, info in list(settings.items()):
            if os.path.abspath(str(info.get("path", ""))) == old_dir:
                del settings[eid]
                removed.append(eid)
        if removed:
            tmp = prefs_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(prefs, f)
            os.replace(tmp, prefs_file)
            print(f"[setup-extension] Old extension entry removed: {', '.join(removed)}")
    if os.path.isdir(old_dir):
        shutil.rmtree(old_dir, ignore_errors=True)
        print(f"[setup-extension] Old extension copy removed: {old_dir}")
    return removed


def browser_profiles(profile_dir: str = PROFILE_DIR) -> list:
    """Default and every other browser profile (Profile 1, Profile 2, ...) a person created."""
    try:
        names = sorted(os.listdir(profile_dir))
    except OSError:
        return []
    return [os.path.join(profile_dir, n) for n in names
            if n == "Default" or (n.startswith("Profile ") and os.path.isdir(os.path.join(profile_dir, n)))]


def clear_worker_cache(profile_dir: str = PROFILE_DIR) -> list:
    """Drop cached extension service workers in EVERY browser profile. The old screenbox extension
    had the same id (same path), so a profile that kept its cached worker ran the old code with an
    old token and never connected (seen on a desktop with a second profile, "Profile 1")."""
    cleared = []
    for prof in browser_profiles(profile_dir):
        for cache_dir in ("Service Worker", "Code Cache"):
            cache_path = os.path.join(prof, cache_dir)
            if os.path.exists(cache_path):
                shutil.rmtree(cache_path, ignore_errors=True)
                cleared.append(os.path.join(os.path.basename(prof), cache_dir))
    if cleared:
        print(f"[setup-extension] Cleared caches: {', '.join(cleared)}")
    return cleared


def setup():
    write_config()
    retire_old_copy()
    clear_worker_cache()


if __name__ == "__main__":
    setup()
