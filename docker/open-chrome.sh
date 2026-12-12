#!/bin/bash
# Browser launcher for the menu and the desktop icon.
#
# The icons used to run /usr/bin/chromium bare: no extension, no --password-store=basic (so a
# running gnome-keyring could encrypt cookies with a key the scripted launch cannot read), and
# on a second click a second set of flags. Now an icon either opens a window in the browser
# that is already running (same profile), or starts it exactly as start-chrome.sh does.

if command -v google-chrome-stable >/dev/null 2>&1; then
    BIN=/usr/bin/google-chrome-stable
    PROFILE=/home/screenbox/.config/google-chrome
    NAME=chrome
else
    BIN=/usr/bin/chromium
    PROFILE="${CHROME_PROFILE:-/home/screenbox/.config/chromium}"
    NAME=chromium
fi

if pgrep -x "$NAME" >/dev/null 2>&1; then
    # Same profile: Chromium hands the request to the running browser, which opens a window.
    exec "$BIN" --user-data-dir="$PROFILE" "$@"
fi
exec /opt/screenbox/bin/start-chrome.sh "${1:-about:blank}"
