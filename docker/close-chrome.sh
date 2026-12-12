#!/bin/bash
# Close the browser the way a person does, so it writes its profile (cookies, logins) to disk.
#
# Chromium answers SIGTERM by exiting at once, in about 0.1 s, without writing the cookies
# still waiting in memory: a login made in the last ~30 s was lost on every browser or desktop
# restart (bench scenario 4, 2026-12-11). Closing its windows takes the normal shutdown path,
# which writes them. SIGTERM and then SIGKILL stay as fallbacks for a browser that hangs.
#
# Usage: close-chrome.sh [seconds to wait for a clean close, default 8]

WAIT=${1:-8}
export DISPLAY="${DISPLAY:-:99}"

running() { pgrep -x chromium >/dev/null 2>&1 || pgrep -x chrome >/dev/null 2>&1; }

running || exit 0

for cls in chromium Chromium google-chrome Google-chrome; do
    for w in $(xdotool search --onlyvisible --class "$cls" 2>/dev/null); do
        wmctrl -ic "$w" 2>/dev/null || xdotool windowclose "$w" 2>/dev/null || true
    done
done

for _ in $(seq 1 $((WAIT * 10))); do
    running || exit 0
    sleep 0.1
done

echo "[close-chrome] browser still running after ${WAIT} s, sending SIGTERM" >&2
pkill -TERM -x chromium 2>/dev/null; pkill -TERM -x chrome 2>/dev/null
for _ in $(seq 1 30); do
    running || exit 0
    sleep 0.1
done
echo "[close-chrome] browser still running, sending SIGKILL" >&2
pkill -KILL -x chromium 2>/dev/null; pkill -KILL -x chrome 2>/dev/null
sleep 0.3
exit 0
