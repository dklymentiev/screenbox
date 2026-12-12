#!/usr/bin/env python3
"""Move every desktop to the current desktop image, one at a time, keeping its data.

A desktop's home (/home/screenbox: files, browser profile, logins) lives in its own Docker
volume, which survives destroy. So upgrading a desktop = destroy the container, create it again
with the same id, label, profile and resolution on the new image. What does not survive: open
windows and tabs, running programs, /tmp, packages installed outside the app catalog.

Run it INSIDE the screenbox MCP container, after `./setup.sh` has rebuilt the images and
restarted the services (see docs/guide.md, "Upgrading"):

    docker exec -i screenbox-screenbox-mcp-1 python3 - --dry-run < scripts/upgrade-desktops.py
    docker exec -i screenbox-screenbox-mcp-1 python3 - < scripts/upgrade-desktops.py
    docker exec -i screenbox-screenbox-mcp-1 python3 - --only work-1,work-2 < scripts/upgrade-desktops.py

What it does:
1. Backs up the registry (locks, agents) and every desktop's meta.json to
   /data/screenbox/backups/upgrade-<time>/.
2. Per desktop, unlocked ones first:
   - counts the cookies in its browser profile (a check that the profile came through);
   - unlocks it if it is locked, destroys the container (the home volume stays), creates it
     again with the same settings, and locks it again with the same reason;
   - checks the new desktop: running, extension connected, no browser debugging port, the
     extension version, and the same number of cookies as before.
3. Stops at the first desktop that fails, and says which one and why. Desktops before it are
   done; the ones after it are untouched.

The destroy guard allows 2 destroys a minute, so the script waits ~30 s between desktops.
"""
import argparse
import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time

BASE = os.environ.get("SCREENBOX_BASE_DIR", "/data/screenbox")
MCP_URL = os.environ.get("SCREENBOX_MCP_URL", "http://127.0.0.1:8080/mcp")
DESTROY_GAP_S = 31  # the destroy guard: at most 2 destroys a minute

ap = argparse.ArgumentParser(description="Recreate desktops on the current image, keeping their data.")
ap.add_argument("--only", default="", help="comma-separated desktop ids (default: all)")
ap.add_argument("--image", default="", help="image to create on (default: each desktop's own image setting)")
ap.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
A = ap.parse_args()


class Stop(Exception):
    """Stop here: the message says which desktop and why."""


def say(*a):
    print(*a, flush=True)


def meta(did: str) -> dict:
    try:
        return json.load(open(os.path.join(BASE, "desktops", did, "meta.json")))
    except Exception:
        return {}


def locks() -> dict:
    """desktop_id -> reason, for locked desktops."""
    try:
        c = sqlite3.connect(os.path.join(BASE, "screenbox.db"))
        rows = c.execute("select desktop_id, reason from desktop_locks where locked_by != ''").fetchall()
        return {d: (r or "protected") for d, r in rows}
    except Exception as e:
        say(f"warning: could not read locks: {e}")
        return {}


def running_desktops() -> list:
    out = subprocess.run(["docker", "ps", "--filter", "label=screenbox.desktop", "--format", "{{.Names}}"],
                         capture_output=True, text=True).stdout.split()
    if not out:  # older containers may lack the label: fall back to the name prefix
        out = [n for n in subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True,
                                         text=True).stdout.split()
               if n.startswith("screenbox-") and not any(x in n for x in ("mcp", "proxy", "dashboard"))]
    return sorted(n[len("screenbox-"):] for n in out)


def in_desktop(did: str, script: str, user: str = "screenbox") -> str:
    r = subprocess.run(["docker", "exec", "-u", user, f"screenbox-{did}", "sh", "-c", script],
                       capture_output=True, text=True, timeout=60)
    return (r.stdout or "").strip()


COOKIES = ("python3 -c \"import sqlite3,shutil,glob;n=0\n"
           "for f in glob.glob('/home/screenbox/.config/*/Default/Cookies'):\n"
           "  shutil.copy(f,'/tmp/.ck.db');n+=sqlite3.connect('/tmp/.ck.db').execute('select count(*) from cookies').fetchone()[0]\n"
           "print(n)\" 2>/dev/null || echo 0")


def cookie_count(did: str) -> int:
    try:
        return int(in_desktop(did, COOKIES) or 0)
    except Exception:
        return -1


def check(did: str, cookies_before: int) -> list:
    """Problems with a freshly created desktop; [] when it is fine."""
    problems = []
    for _ in range(30):  # the browser and its extension need a few seconds
        if in_desktop(did, "tail -50 /var/log/screenbox/ws-bridge.log | grep -c 'Extension connected'") not in ("", "0"):
            break
        time.sleep(2)
    else:
        problems.append("the browser extension did not connect")
    if in_desktop(did, "ps -eo args | grep -c '[r]emote-debugging'") not in ("", "0"):
        problems.append("the browser runs with a debugging port")
    ver = in_desktop(did, "python3 -c \"import json;print(json.load(open('/opt/screenbox/extension/manifest.json'))['version'])\"")
    if not ver:
        problems.append("no extension manifest")
    after = cookie_count(did)
    if cookies_before > 0 and after < cookies_before * 0.9:
        problems.append(f"cookies {cookies_before} -> {after}: the browser profile may not have come through")
    return problems, ver, after


async def main():
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    ids = [x for x in A.only.split(",") if x] or running_desktops()
    existing = set(running_desktops())
    missing = [d for d in ids if d not in existing]
    if missing:
        raise Stop(f"STOP before starting: no running desktop named {', '.join(missing)}. Nothing was changed.")
    lk = locks()
    plan = sorted(ids, key=lambda d: (d in lk, d))  # unlocked first: a problem shows on a less important one
    say(f"{len(plan)} desktop(s), in this order:")
    for d in plan:
        m = meta(d)
        say(f"  {d}: image={A.image or m.get('image') or 'default'} resolution={m.get('resolution')} "
            f"profile={m.get('profile') or '-'} label={m.get('label') or '-'}"
            + (f"  LOCKED ({lk[d]}) - unlocked for the recreate, locked again after" if d in lk else ""))
    if A.dry_run:
        say("dry run: nothing changed")
        return

    stamp = time.strftime("%Y%m%d-%H%M%S")
    bdir = os.path.join(BASE, "backups", f"upgrade-{stamp}")
    os.makedirs(bdir, exist_ok=True)
    sqlite3.connect(os.path.join(BASE, "screenbox.db")).backup(sqlite3.connect(os.path.join(bdir, "screenbox.db")))
    for d in plan:
        src = os.path.join(BASE, "desktops", d, "meta.json")
        if os.path.exists(src):
            os.makedirs(os.path.join(bdir, d), exist_ok=True)
            shutil.copy2(src, os.path.join(bdir, d, "meta.json"))
    say(f"backup: {bdir}")

    token = os.environ["SCREENBOX_API_TOKEN"]
    async with streamablehttp_client(MCP_URL, headers={"Authorization": "Bearer " + token}, timeout=600) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()

            async def manage(**a):
                x = await s.call_tool("desktop_manage", a)
                t = "".join(c.text for c in x.content if c.type == "text")
                try:
                    return json.loads(t)
                except Exception:
                    return {"raw": t[:300]}

            last_destroy = 0.0
            for i, d in enumerate(plan, 1):
                m = meta(d)
                say(f"[{i}/{len(plan)}] {d}")
                before = cookie_count(d)
                relocked = d not in lk
                try:
                    if d in lk:
                        u = await manage(action="unlock", desktop_id=d)
                        if not u.get("unlocked"):
                            relocked = True  # still locked
                            raise Stop(f"STOP at {d}: could not unlock: {u}")
                    wait = DESTROY_GAP_S - (time.time() - last_destroy)
                    if wait > 0:
                        await asyncio.sleep(wait)
                    x = await manage(action="destroy", desktop_id=d, confirm=True, save_snapshot=False)
                    last_destroy = time.time()
                    if not x.get("destroyed"):
                        raise Stop(f"STOP at {d}: not destroyed: {x}")
                    a = {"action": "create", "desktop_id": d}
                    for k in ("label", "profile", "resolution"):
                        if m.get(k):
                            a[k] = m[k]
                    if A.image or m.get("image"):
                        a["image"] = A.image or m["image"]
                    c = await manage(**a)
                    if c.get("state") != "running":
                        raise Stop(f"STOP at {d}: not running after create: {c}. Its home volume is intact; "
                                   f"create it again with: desktop_manage(action='create', desktop_id='{d}', ...)")
                finally:
                    # Whatever happened since the unlock: a locked desktop is locked again.
                    if not relocked:
                        await manage(action="lock", desktop_id=d, text=lk[d])
                problems, ver, after = check(d, before)
                say(f"    running, extension {ver or '?'}, cookies {before} -> {after}"
                    + (", locked again" if d in lk else ""))
                if problems:
                    raise Stop(f"STOP at {d}: " + "; ".join(problems))
    say(f"done: {len(plan)} desktop(s) on the new image. Backup: {bdir}")


def _find_stop(e):
    if isinstance(e, Stop):
        return e
    for sub in getattr(e, "exceptions", ()):
        found = _find_stop(sub)
        if found:
            return found
    return None


try:
    asyncio.run(main())
except BaseException as e:  # a Stop raised inside the MCP session arrives wrapped in an exception group
    stop = _find_stop(e)
    if stop is None:
        raise
    say(str(stop))
    sys.exit(1)
