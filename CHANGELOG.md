# Changelog

## 0.17.3 -- HTTP API documented, API fixes

- **HTTP API documentation:** [docs/http-api.md](docs/http-api.md) covers all 47 routes: who may call each (admin token, agent session, anyone), request fields, real responses and errors. Every example was run against a fresh compose install.
- **The generated reference lists every route.** `docs/reference.md` showed 33 of 47 routes, some with the description of the route after them. `scripts/gen-docs.py` now reads the routes from the code, and every handler has its own one-line description.
- **Pause and resume work in the compose setup.** The Docker socket proxy refused `pause` and `unpause`, and `/api/desktop/control` still answered ok. The proxy now allows them for desktops, and `control` answers 409 with the desktop's state when an action did not happen.
- **`delete-data` removes the home volume in the compose setup.** The proxy refused the volume removal, so the browser profile stayed on disk. The proxy may now remove desktop home volumes (`screenbox-<id>-home`) and no other volume; a failed removal is logged. A `delete-data` refused by the destroy guard answers 409, not 500.
- **`/api/desktop/recordings` lists the recordings.** It looked in `~/.screenbox/recordings`, where nothing is written, and always answered `[]`.
- **`SCREENBOX_SHARE_BASE_URL` reaches the server in compose,** so share links made over the HTTP API can point at the dashboard.

## 0.17.2 -- Starts without Docker

- The MCP server starts and lists its tools when Docker is missing or not running. The Docker error (not installed, not running, permission denied) now comes back from the first desktop create, and create works as soon as Docker does. Catalogs that check a server by starting it in a sandbox without Docker (Glama) could not list Screenbox before.

## 0.17.1 -- Install without building

- **Prebuilt images.** Each release publishes the desktop, MCP server, dashboard and socket proxy images to GHCR (`ghcr.io/dklymentiev/screenbox-*`). `setup.sh` and `setup.ps1` pull the images of the checked-out release; `--build` (`-Build`) builds them from source as before. `docker-compose.yml` names the images with `SCREENBOX_VERSION`, defaulting to this release.
- **`pip install screenbox-mcp` works.** The package is published to PyPI on each release, and the stdio setup it serves was fixed end to end (it had never created a desktop):
  - a server running on the host mounts only the desktop's own folder from `~/.screenbox` instead of looking for the compose data volume;
  - the local stdio client gets its agent record, so assigning the new desktop to it no longer fails on the foreign key.
- **Desktop image built from a checkout with a strict umask** (0027) had unreadable helper scripts: no browser extension, page reads failed. The image now makes its copied files readable.
- **Official MCP Registry.** `server.json` describes the server as `io.github.dklymentiev/screenbox`; the release workflow publishes it.
- **LICENSE is the plain AGPL-3.0 text**, so GitHub and package catalogs recognize the license. The copyright line moved to the README.
- **README:** a shorter start (setup, then client setup for Claude Code, Cursor and VS Code, with the token in a header), and a VS Code section in `docs/mcp-compatibility.md`. The platform line now says what is tested: Linux; macOS and Windows through the setup scripts, amd64 images.

## 0.17.0 -- No CDP, real input, fewer agent steps

### Browser: Operator 3.3 extension, no CDP
- **The desktop browser runs without a debugging port.** Chromium starts with no `--remote-debugging-port`, and no action uses the DevTools protocol. Sites that detect CDP no longer see it.
- **The browser extension is Operator 3.3** (vendored in `docker/extension`, desktop mode). It only reads pages and manages tabs. Every click and keystroke is real input through xdotool, aimed at the screen points the extension reports.
- **Agents are told what is on the page.**
  - Replies carry `modal` and `modalNote` when a window is open over the page, and `dialogs` when a browser alert or confirm was answered.
  - `page_map` shows an open dialog on its own and leaves out elements off screen; `kept` and `dropped` say what was removed.
- **Password values never leave the page** through any read.
- **Removed actions answer with what to use instead.** These are `eval`, `dom`, `pdf`, the cookie actions, `console_*`, `network`, `emulate`, `geolocation` and `ssl_errors`. The old extension's broken cookie actions were among them.

### Fewer steps for agents
- **`real_click` reports what changed on the page.** The reply has the new address, title and text, and the new controls with their `page_map` numbers, so the next step needs no extra read.
  - It returns as soon as the page holds still, about 0.25 s when nothing happens, instead of after a fixed wait.
  - By text it scrolls a page that loads more until the item appears.
- **`type(selector, text)`** clicks the field and types with real keystrokes.
- **`search(text)`** answers with the page lines that hold the text, a table row for example.
- **`attach(path, selector | text)`** puts a desktop file into a page's file field through the file chooser.
- **`page_read` keeps table cells apart and reads the full length; `page_info` is a few numbers.**
- **`desktop_chrome screenshot`** is cut from the screen capture: 0.7 s instead of about 15 s.
- **`desktop_screenshot` answers an unchanged screen in one line,** never twice in a row. Its guidance is one line, and recent actions come only with an agent's first screenshot.
- **Shorter server instructions and tool texts**, about 9.4k tokens on connect instead of 11.2k. Browser pages go through `desktop_chrome`; screenshot, look and click are for other windows.

### Reliability
- **Logins survive browser and desktop restarts.**
  - Chromium exits on SIGTERM without writing the cookies still in memory. `close-chrome.sh` now closes the browser through its windows. The container stop backs up the profile after that, and a start restores a backup file only when the profile's own file is missing or damaged.
  - Menu and desktop icons start the browser like the scripts do.
- **File upload works behind the Docker socket proxy.** The proxy refuses `docker cp`, so the file is sent in base64 chunks through `docker exec`.
- **`navigate` waits until the tab has left the old page; `wait_for` keeps trying while a page is loading.**
- **Extension errors are not retried into a second timeout.**
- **The desktop extension's cached service worker is cleared in every browser profile at start.**

### Safety
- **No bulk destroy.**
  - A locked desktop is refused, at most 2 destroys run per minute, and every refusal is logged.
  - The test suite never adopts or destroys real desktops.
- **Desktop DNS is configurable** (`SCREENBOX_DESKTOP_DNS` or `desktop_dns`). Default unchanged: `8.8.8.8,1.1.1.1`. Put a LAN resolver first when desktops must reach names on the host's network.

### Security (release review)
- **Each desktop has its own Docker network.** Its only other members are the MCP server and the dashboard. Before, every desktop shared a network with the Docker socket proxy (no auth; it can create containers, i.e. root on the host), the dashboard and every other desktop (VNC without a password, ws-bridge, RDP). Desktops are also off Docker's default bridge.
- **The Docker socket proxy is reachable only from the MCP server** (internal network `docker-proxy`). It now also allows creating desktop networks and removing `screenbox-net-*` ones, and its list rules accept a query string (filtered lists were refused).
- **A desktop mounts only its own data folder** (`desktops/<id>`, by volume subpath, Docker API 1.45+), not the whole data volume with the registry and other desktops' files. Older engines refuse to create desktops unless `unsafe_full_data_mount: true` is set.
- **The dashboard refuses requests from desktop networks,** before auth: in `auto` mode it handed a session cookie with the API token to any visit. Until the MCP server reports the desktop networks, only loopback is served. The published port still works when Docker delivers it on a desktop network (it comes from the network's gateway, the host).
- **Operator: `config.json` is no longer web-accessible.** Any page could read the bridge token from `chrome-extension://<id>/config.json`.
- **Paste:** at most 10 000 characters; the text goes through an environment variable, not a command line (`ps` showed it); typing runs off the event loop; errors never echo the text.
- **`delete_data` validates the desktop id** (an id like `../..` reached outside `desktops/`). The dashboard's storage delete goes through the MCP server, with its lock and rate checks.
- **Destroy and stop give the desktop 30 s** (`docker stop -t 30`) to close the browser and back up its profile; destroy used to kill it at once. Profile backups are written to a temp file and moved into place, and the root-run restore skips symlinks.
- **ws-bridge no longer logs the path of a rejected connection** (it carried the token).
- **`upgrade-desktops.py` relocks a locked desktop whatever happens** between unlock and lock.
- **The MCP endpoint needs a key on every request** (`SCREENBOX_REQUIRE_AUTH`, default true). Anonymous calls used to pass: over the network the caller fell back to the server's own user name. Registering agents, unlocking and reloading are admin-only; every `desktop_manage` action on a desktop checks it is not assigned to another agent; acquire, release and heartbeat work only for the caller; an MCP `login` no longer becomes every client's identity. Desktop ids and profile names are never paths. API keys are compared in constant time.
- **ws-bridge:** the server gives each new desktop its token and presents it as controller; web-page origins are refused; each reply goes only to the controller that asked.
- **Dashboard:** the browser cookie is a session id, not the API token; `Host` must be loopback or listed in `SCREENBOX_DASHBOARD_HOSTS` (DNS rebinding); `token` is the default auth mode (`auto` only behind a login).
- **Docker socket proxy policy:** container actions only on desktops (never the server, the proxy or the dashboard); `create` only with a desktop name, a screenbox image and no privileged mode, capabilities, devices, host namespaces or host mounts; no privileged exec.
- **No root paths for the desktop user:** package names restored at start are checked (and `--` ends the apt options); the profile restore and file uploads run as the desktop user.
- **SECURITY.md** describes what is enforced, and lists the known limits.
- **Profiles:** the city-specific Windows workstation profile is gone; `windows-workstation.json` is the same machine.
- **Logs never hold keys:** API keys, session and share tokens are scrubbed from every log entry; the server's own logs (`system`, `events`) are admin-only.
- **Recordings list** shows only the recorder's own file names and regular files, built without HTML: a desktop could plant a file name that ran script in the dashboard.
- **Knowledge targets are slugs,** not paths.
- **Docker proxy refuses JSON with a key repeated in another case** (Docker keeps the last match).
- **Ownership:** `create` does not hand an existing unowned desktop to the caller; `smart_acquire` takes only desktops not assigned to another agent; `--http` and `--sse` always run behind authentication; knowledge session ids are not paths.
- **Docker proxy policy reads JSON keys in any case** (Docker accepts `hostconfig` as well as `HostConfig`; a lower-case body created a privileged container). It also refuses volume driver options (a bind of a host path), mounts of non-screenbox volumes, ports published beyond loopback and foreign network modes.
- **A desktop leased by another agent is refused** to `desktop_manage` actions too (destroy, share, restore, pause).
- **Typed and clipboard text never reaches the logs**, in any tool (`type_text` logged it in full).
- **Snapshot encryption works:** the server image has `age`; with encryption on, a failed encryption saves nothing instead of a plaintext snapshot.
- **Snapshot restore works behind the socket proxy** (it needed exec with stdin, which the proxy refuses): the snapshot is uploaded as a file and extracted by the desktop user.
- **Dashboard escapes the desktop fields agents set** (image, resolution, agent name); image names are checked on create.
- **`pytest tests/` passes on a clean machine:** the Docker tests are opt-in (`--integration`).
- **A new desktop never takes over the default route of the server or the dashboard** (`--gw-priority -1`): it moved their published ports for a few seconds on every create.
- **Root-run steps in a desktop** no longer touch what its user controls: system scripts are root-owned, the keyring folder is made by the user, snapshot restore extracts as the user, `install` takes package names only.
- Existing desktops get the isolation when recreated (`scripts/upgrade-desktops.py`); until then they keep the shared network, without the socket proxy on it. A local `docker-compose.override.yml` that sets the proxy's or the server's `networks` must keep the server on `docker-proxy`.

### Dashboard
- **Live tiles appear about 1 s after a page load,** and reconnect to a re-rendered tile.
- **Paste.** A clipboard button in the open desktop's header, and a "Paste" pill on the fullscreen view, type the local clipboard into the desktop where its cursor is (passwords too). The text is not logged.
- **The fullscreen view's controls are readable pills, and tile names have room.**

### Upgrading
- **New `scripts/upgrade-desktops.py`** recreates desktops on the new image one at a time.
  - It keeps each desktop's settings and home volume, and relocks locked ones.
  - It checks each desktop and stops at the first failure.
  - The README's "Upgrading" section covers the backup, the update and the rollback.

### Docs
- **Tool count corrected** -- the README said 21 MCP tools and listed 19; the server registers 23. The two wait tools (`desktop_wait_stable`, `desktop_wait_change`) and the two beta recipe tools (`desktop_recipes`, `desktop_replay`) now have their own tables.

## 0.16.1 (2026-11-12) -- Input reliability

### Dashboard
- **Mouse buttons no longer stick after a viewer drops** -- Xvnc keeps one button state for all VNC clients and does not release it when a client disconnects. A browser viewer closed mid-click left the button pressed, and the X server then dropped every click from other sources (xdotool, MCP tools) while motion and keys still worked. The VNC proxy now follows the viewer's pointer messages and, when a session ends with buttons held, sends a "no buttons" event at the same point.
- **Proxy sessions end when either side closes** -- before, a session waited for the desktop to send data, so on a still screen it could linger for days and its cleanup never ran.
- **Screenshot loop starts again** -- a relative import killed it at start, so every running desktop showed as "starting".
- **Live view stays connected on "starting"** -- that state only means the dashboard has no screenshot of the desktop yet.

### Packaging
- **`mcp` pinned below 2.0** -- mcp 2.x renamed `FastMCP`, so a fresh install could not start the MCP server.

### Tests
- **Unit suite green again** -- 19 tests had drifted from the code (renamed tool, destroy keeping saved data, Docker pulled in through a module import); 369 pass.

### WS bridge
- **Dead controllers are dropped** -- a controller that vanished without a TCP close stayed registered; the list is now capped and checked, and TCP keepalive detects dead peers.
- **Sends are capped at 5 s** -- one stalled client can no longer freeze the bridge lock for everyone.

## 0.16.0 (2026-03-29) -- Persistence & Cross-Platform Build

### Desktop Persistence
- **Browser history survives restart** -- periodic backup (every 30s) using SQLite backup API with `nolock=1` to read Chrome's locked databases. Restore on container start with `exit_type=Normal` to prevent Chrome crash recovery wipe.
- **Installed packages auto-restore** -- `desktop_manage(action="install")` records packages in `~/.screenbox/installed-packages.txt`. Entrypoint re-installs missing packages on container start (as root, before dropping to screenbox user).
- **Browser profile migration safety** -- Chrome-to-Chromium profile migration only runs when Google Chrome binary is not installed (previously deleted Chrome profile on every start).
- **XFCE settings preserved** -- `cp -n` instead of `cp -f` for default configs, user customizations survive restarts.
- **Graceful Chrome shutdown** -- entrypoint sends SIGTERM to Chrome and waits up to 5s before force kill.

### Build & Setup
- **One-command setup** -- `setup.ps1` (Windows) and `setup.sh` (Linux/macOS) build all images, start services, create demo desktop. Full progress output with elapsed time per step.
- **Docker build DNS fix** -- `dns: [8.8.8.8, 1.1.1.1]` in docker-compose.yml for all services. Resolves build hangs on Windows/WSL2.
- **BuildKit OOM fix** -- MCP and dashboard images build with `DOCKER_BUILDKIT=0` (legacy builder). BuildKit OOM-kills tesseract-ocr install on systems with limited memory.
- **Split MCP Dockerfile** -- monolithic `RUN` with 3x apt-get split into 4 separate layers for better caching and lower peak memory.
- **Apple Silicon support** -- `FROM --platform=linux/amd64` in desktop Dockerfile ensures consistent builds on ARM Macs via Rosetta.
- **Docker preflight check** -- setup scripts verify Docker daemon is running before attempting builds.

### Dashboard
- **Two-step destroy** -- destroy removes container but keeps data (state -> "saved"). Saved desktops shown as cards with Launch/Delete buttons. Delete data removes home volume + dossier permanently. No more orphaned data on disk.
- **VNC thumbnails** -- live VNC streams replace screenshot polling for desktop cards. CPU usage dropped from 84% to 0.3%.
- **Overlay toggles** -- trail/dots toggle switches in preview toolbar.
- **Show saved state persisted** -- toggle state saved in localStorage.
- **Removed ghost image option** -- `screenbox:xfce` dropdown removed, only `screenbox:latest` available.
- **Duplicate card fix** -- pending desktop cards no longer duplicate when SSE event arrives before refresh cycle.

### MCP Server
- **Health check via Docker API** -- image existence check uses httpx to Docker API (works through tcp proxy) instead of subprocess `docker image inspect`.
- **cgroup v1/v2 stats** -- CPU/RAM stats work on both cgroup versions (Docker Desktop, older kernels).
- **Memory limit increased** -- 512MB to 2GB (MCP with tesseract needs more under load).
- **Ghost cleanup safety** -- skips cleanup if `docker ps` returns empty (prevents deleting all desktops when proxy is not ready).
- **MCP session stability** -- removed `stateless_http=True` that caused session drops.

### Docker Proxy
- **Image inspect endpoint** -- added `GET /v1.43/images/{name}/json` to proxy whitelist for health checks.

### Infrastructure
- **Desktop DNS** -- `--dns 8.8.8.8` on `docker create` for reliable package installs inside desktops.
- **gnome-keyring in image** -- pre-installed for Chrome cookie encryption, auto-unlocked with empty password.
- **Click indicator default config** -- writes config on start so indicator renders immediately.
- **Integration test fix** -- replaced `python3 -c` JSON parsing with `grep` (works on Windows without Python).

## 0.15.0 (2026-03-22) -- Knowledge Compilation Pipeline

### Knowledge Compilation
- **Compile session logs into knowledge** -- LLM analyzes action logs and extracts declarative knowledge facts (what the agent learned about apps, OS, and workflows)
- **MCP tools** -- `desktop_compile_knowledge(desktop_id, session_id, task)` and `desktop_merge_knowledge(desktop_id, facts, target, mode)` for agents to compile and merge knowledge programmatically
- **HTTP API** -- `POST /api/knowledge/compile` and `POST /api/knowledge/merge` for dashboard integration
- **Preview + Apply workflow** -- preview merge diff (new/updated/unchanged facts) before applying changes
- **Configurable LLM** -- any OpenAI-compatible endpoint via `SCREENBOX_LLM_ENDPOINT`, `SCREENBOX_LLM_MODEL`, `SCREENBOX_LLM_KEY` env vars (OpenRouter, Ollama, Claude API, etc.)

### Knowledge Quality
- **Declarative facts only** -- compilation prompt enforces declarative style ("dialog dismissed with Enter") instead of imperative ("press Enter to close dialog"), preventing agents from executing hints as commands
- **Three knowledge levels** -- os (desktop environment), app (application-specific), flow (multi-step processes)
- **Trigger-based deduplication** -- preview_merge compares candidates vs existing facts by trigger overlap to prevent duplicates

### Agent Workflow
- **Intent parameter mandatory** -- MCP instructions now require `intent` on every tool call, explaining WHY the action is performed. Logged for knowledge compilation quality.

## 0.14.0 (2026-03-18) -- Shared volume data architecture, desktop profiles

### Data Architecture
- **Shared volume for all desktop data** -- single `screenbox-data` volume mounted in MCP, desktop containers, and dashboard
- **Desktop dossier pattern** -- `desktops/{id}/` holds profile.json, meta.json, recordings/, knowledge/
- **Removed docker cp** -- profile.json written to shared volume before container start, no proxy dependency
- **Removed host bind mounts** -- recordings stored in shared volume, cross-platform compatible (Linux/macOS/Windows)
- **Dashboard reads from shared volume** -- no more separate bind mounts for desktops/recordings

### Desktop Profiles
- **Profile delivery via shared volume** -- MCP writes profile, entrypoint reads from `$SCREENBOX_PROFILE` env var
- **Profile Extension baking** -- profile data embedded into inject script at boot (fixes race condition)
- **User-Agent quoting fix** -- `--user-agent` passed as single quoted argument, no more word-splitting
- **Device emulation improvements** -- Chrome DevTools Protocol overrides for viewport, user-agent, and device metrics (cross-platform testing)
- **Cross-platform testing** -- emulate different devices for UI/compatibility testing

### Recordings
- **Recordings in shared volume** -- FFmpeg writes to `desktops/{id}/recordings/`, dashboard reads same path
- **Large screen guard** -- screens >1920x1080 get clear error instead of silent corrupt MP4 files
- **Dashboard recording routes** -- backward compatible, checks new and old paths

### Fixes
- Fixed `import os` shadowing in manage.py that broke share/snapshot actions
- Fixed `profile_json` parameter rename caused by replace_all
- Fixed recording filename extraction regex for new paths

## 0.13.6 (2026-03-18) -- Security hardening, desktop lock, browser detect

### Security (Incident Response)
- **Destroy/pause/resume require authentication** -- unauthenticated requests blocked
- **Desktop lock/unlock** -- protect desktops from accidental deletion. Lock requires auth, unlock requires admin
- **Source IP in action logs** -- every tool call logs client IP for forensics
- **Snapshot verification** -- `snapshot_saved` now checks file exists, not just request parameter

### Browser
- **Auto-detect Google Chrome vs Chromium** in entrypoint.sh and start-chrome.sh
- **Removed Chrome restrictions** -- no more --disable-sync, --disable-extensions-except
- **Extension symlink on Desktop** for manual Chrome install (Load unpacked)
- **pgrep checks both chromium and chrome** process names

### Infrastructure
- **Auto-snapshot every 15 min** for running desktops (config: auto_snapshot_minutes=15)
- **Disk usage via manager.exec** instead of docker CLI subprocess

## 0.13.5 (2026-03-18) -- Stateless sessions, Docker sync, stability

### Critical Fixes
- **Stateless HTTP sessions** (`stateless_http=True`) -- MCP restart no longer kills agent sessions
- **Periodic Docker sync** every 30s -- removes ghost desktops from dashboard, updates states
- **VNC reconnect** skips non-running desktops -- no more infinite reconnect loops
- **Knowledge search** returns full fact texts on empty query + fallback to global knowledge
- **SECURITY.md** added with vulnerability reporting policy and security architecture

### Per-component versioning
- MCP server: 0.13.5
- Dashboard: 0.13.5

## 0.13.4 (2026-03-18) -- Container limits, knowledge flows, bugfixes

### Configuration
- Max desktops increased from 5 to 10
- Container create timeout increased from 30s to 120s

### Knowledge
- Demo LibreOffice Calc flow (6 facts): install, paste data, save as xlsx
- Demo Form Filling flow updated with explicit submit step

### Known Issues
- VNC WebSocket reconnect loop on dashboard
- Desktop create timeout for remote agents
- Knowledge list_all doesn't fallback to global flows

## 0.13.3 (2026-03-17) -- Dashboard screenshot fix, unified architecture

### Architecture
- Dashboard `/api/desktop/screenshot` now uses `manager.exec` (same as MCP tools) instead of direct `docker exec` + `docker cp` via subprocess
- One screenshot path for all consumers: MCP tools, HTTP API, dashboard
- Removed `_screenshot_safe()` workaround (docker cp blocked by proxy whitelist)

### Eval CSP Guidance
- `desktop_chrome(action="eval")` blocked by CSP now returns guidance to use semantic tools (page_read, page_map, type, click)

## 0.13.2 (2026-03-17) -- Custom Docker proxy, screenshot reliability

### Docker Proxy
- **Custom Python Docker API proxy** replaces socat/tecnativa proxy which dropped binary stdout from exec (screenshots failed 60-70%)
- Endpoint whitelist for security (same as tecnativa: containers, exec, images, networks, volumes)
- Proper exec/start raw stream relay via `select()` -- no data loss
- Screenshot now works **10/10** through proxy (was 3-4/10 with socat)
- New files: `docker/docker-proxy.py`, `docker/proxy/Dockerfile`

### Screenshot Diagnostics
- `_exec_bytes` logs stderr and return code on empty stdout
- `_screenshot_raw` logs DISPLAY value on failure
- Removed false "ImageMagick not found" diagnostic

## 0.13.1 (2026-03-17) -- Chrome lifecycle reliability

### Chrome Lifecycle (Epic #93)
- **Extension reconnect** after MCP restart -- stale socket detection via `getpeername()` + `MSG_PEEK`
- **`app_launch(app="chrome")`** now uses `start-chrome.sh` -- launches Chromium with Screenbox extension, verifies process + extension ping, returns honest `launched: false` when binary missing
- **`navigate`** checks browser is running before xdotool fallback -- returns `success: false` instead of silently typing into nothing
- **`shell()`** auto-sets `DISPLAY=:99` via env prefix
- **`page_map`** returns instantly on `about:blank` / `chrome://newtab` instead of 20s timeout
- **Screenshot diagnostics** -- empty bytes now report reason (X display, ImageMagick availability)
- **Better error messages** -- "Browser is not running. Launch it: `app_launch(app='chrome')`"
- New file: `docker/start-chrome.sh` -- single source of truth for Chrome launch with extension

### Knowledge & Dashboard
- Knowledge API auto-detects `kind` (flow/site/os) instead of defaulting to app
- Dashboard proxy no longer hardcodes `kind=app` in GET/DELETE requests
- Eval CSP errors return guidance to use Chrome semantic tools instead

## 0.13.0 (2026-03-17) -- Per-request agent auth

### Auth Redesign
- **Per-request identity** via `X-API-Key` header or Bearer token (no more per-connection sessions)
- **Admin key** (`SCREENBOX_ADMIN_KEY` env) grants full access to all desktops
- `SCREENBOX_API_TOKEN` (Bearer) also treated as admin for backward compatibility
- Admin bypasses all ownership/assignment checks
- New files: `request_context.py` (contextvar identity), `auth_middleware.py` (Starlette middleware)
- Identity resolves: per-request contextvar > MCP guard session > env var
- Stdio transport auto-authenticates from env at startup

### Agent Onboarding
- Register: `desktop_manage(action="register", agent_id="my-bot")` -> get api_key
- Pass api_key via `X-API-Key` header on every request
- Desktop created by agent is auto-assigned to that agent (owner = creator)
- Admin-created desktops are shared (accessible to all)
- Agents can only access own desktops + shared desktops
- Admin can access/manage all desktops

### Improved Logging
- Extension client logs now include host:port for connection debugging
- page_map errors include full traceback

### Per-component versioning
- MCP server: 0.13.0
- Dashboard: 0.12.0

## 0.12.0 (2026-03-15) -- Desktop sharing, dual transport, security

### Desktop Sharing
- View-only share links via `/s/{token}` with configurable TTL (default 1 hour)
- Server-side RFB protocol filtering: drops KeyEvent, PointerEvent, ClientCutText
- Token re-validation every 30s during active VNC sessions (revoke takes effect promptly)
- Agent creates shares for own desktops (session_token), admin for any (Bearer token)
- MCP tool: `desktop_manage(action="share"/"unshare")`
- Dashboard: share button on cards, clipboard copy, toast notification
- New file: `dashboard/share.html` -- public view-only VNC viewer with expiry countdown
- API: POST/DELETE `/api/desktop/share`, GET `/api/desktop/shares`, GET `/api/desktop/share/validate`

### Dual Transport (`SCREENBOX_TRANSPORT=both`)
- **Breaking:** Default transport changed from `streamable-http` to `both`
- `/mcp` -- streamable-http for new MCP clients (Claude Code 2.1.76+)
- `/sse` + `/messages/` -- SSE for legacy MCP clients
- `/api/*` -- HTTP API for all clients
- One port, one server, one process -- no extra overhead
- Removed `--http` hardcode from Dockerfile CMD; transport controlled by env var only

### Security (from audit)
- **[CRITICAL fix]** Server-side view-only enforcement via RFB message filtering in share VNC proxy
- **[HIGH fix]** Active session expiry: token re-validated every 30s, WebSocket closed on revoke
- HTML escaping in error pages (XSS prevention)
- URL sanitization: `X-Forwarded-Host` no longer trusted for share URL construction
- `urllib.parse.urlencode` for query params in mcp_client
- `PYTHONDONTWRITEBYTECODE=1` in dashboard Dockerfile (prevents stale .pyc issues)

### Cleanup
- Standardized on `SCREENBOX_API_TOKEN` everywhere (removed `SCREENBOX_MCP_API_TOKEN`)
- New `mcp_delete()` helper in dashboard mcp_client

### Per-component versioning
- MCP server: 0.12.0
- Dashboard: 0.12.0

## 0.11.0 (2026-03-14) -- MCP as single controller

**Breaking:** Docker socket proxy removed. MCP server now has direct docker.sock access.
Dashboard is docker-free -- all operations proxy through MCP HTTP API.

### Architecture
- MCP HTTP API: REST endpoints for all desktop lifecycle operations (/api/desktop/*)
- SSE event stream: real-time state changes via GET /api/events
- Dashboard proxies create/destroy/control/record through MCP API
- Dashboard state from MCP SSE (no more docker ps polling)
- Screenshots fetched from MCP API (no more docker exec in dashboard)
- docker-socket-proxy service removed from docker-compose.yml
- Docker CLI removed from dashboard Docker image (~40MB smaller)

### New MCP API endpoints
- POST /api/desktop/create, /destroy, /control, /record
- GET /api/desktop/list, /status, /screenshot, /record, /recordings, /ip
- POST /api/desktop/input (xdotool proxy for dashboard remote control)
- GET /api/events (SSE stream with keepalive)
- GET /api/health

### New files
- `src/screenbox/events.py` -- EventBus pub/sub for SSE
- `dashboard/mcp_client.py` -- async HTTP client for MCP API
- `dashboard/mcp_events.py` -- SSE consumer + screenshot loop

### Dashboard UI
- Recording player as overlay modal (click outside or Esc to close)
- Modal confirmation dialog for recording delete (replaces browser alert)
- Recordings tab CSS fix (content no longer bleeds under VNC stream)
- Styled thin scrollbars for logs and recordings lists

### Security
- MCP API requires SCREENBOX_API_TOKEN (was open without it)
- Dashboard cookie-based auth (HttpOnly, SameSite=Strict) replaces ?token= in URL
- VNC/RDP proxy routes now require authentication
- ws-bridge: timing-safe token comparison (hmac.compare_digest)
- .mcp.json added to .dockerignore (prevent token leak into image)

### Setup & Update
- setup.sh: handles both install and update, cross-platform (Linux/macOS/Windows)
- setup.sh generates .mcp.json for Claude Code auto-discovery
- setup.sh auto-detects install vs update, runs docker compose down/up
- Simplified upgrade: `git pull && ./setup.sh`

### Knowledge
- Renamed desktop_search_knowledge -> desktop_knowledge_search
- Empty call returns full list of all knowledge files
- Knowledge select button (browse server files) + upload button (local machine)
- Knowledge directory shared between MCP and dashboard

### MCP Instructions
- Chrome semantics (page_read/page_map) as priority #1 for browser content
- GUI app readiness rules: verify window loaded before typing/pasting
- Shell cat > file preferred over GUI paste for saving text

### Bug fixes
- Chrome + extension always start (not only when CHROME_URL is set)
- Service Worker cache cleared before Chrome launch (stale token fix)
- Auto-connect recovered desktops to managed network (VNC proxy fix)
- Fix destroy API parameter name (save_snapshot -> auto_snapshot)
- Fix get_desktops() mutation bug (shallow copy mutated cache dicts)
- Fix NameError in knowledge import (path -> rel_path)
- Recordings mount changed from read-only to read-write (delete support)
- Recording button visibility (add 'available' field to status response)
- Recordings path sync between MCP and dashboard (SCREENBOX_RECORDINGS_HOST_DIR)
- Default image screenbox:xfce -> screenbox:latest
- Manager: added stop() and start() methods

### Per-component versioning
- MCP server: 0.11.0
- Dashboard: 0.11.0
- Desktop image: 0.10.1 (Chrome always starts, SW cache fix)

## 0.10.0 (2026-03-14) -- Knowledge v2 + Dashboard WebSocket

- Knowledge system v2: 4 types (app, os, flow, site) with cross-references
- Dashboard WebSocket real-time state updates (replaces 3s polling)
- Server-side state overrides with auto-clear for smooth transitions
- Docker LABEL org.screenbox.desktop.version on desktop images

## 0.9.2 (2026-03-13) -- Agent auth + coverage

- Capability-based agent auth: HMAC-SHA256 signed tokens with desktop ACLs
- Token format: {agent, desktops[], exp?} -- stateless, no database
- CLI: `python -m screenbox token create --agent X --desktops a,b,c [--exp 3600]`
- Wildcard access: `--desktops '*'` for admin tokens
- Auth is opt-in: enabled via SCREENBOX_MASTER_SECRET env var
- Auto-generated master secret at ~/.screenbox/master-secret
- Neighbor cell hints in desktop_look: suggests adjacent cells when elements are at edge
- New tests: auth (25), grid (15), input (20), browser (34), vision (16), ocr (26) -- 349 unit + 90 integration = 439 total

## 0.9.1 (2026-03-13) -- Bug fixes + open-source prep

- Fix: desktop_manage(action="create") -32602 error -- accept null params from MCP clients
- Fix: MCP auto-discovers dashboard-created desktops (no restart needed)
- Fix: DNS rebinding protection disabled for network deployments (SCREENBOX_HOST != 127.0.0.1)
- License changed from Apache-2.0 to AGPL-3.0
- Added CONTRIBUTING.md
- Added GitHub Actions CI (lint + test on Python 3.10/3.11/3.12)
- Return type hints on all public methods
- README updated for AGPL-3.0
- 213 unit tests passing

## 0.9.0 (2026-03-13) -- Pre-release hardening

- Streamable HTTP transport (stateless, survives container restarts)
- Encrypted snapshots with age + auto-snapshot timer
- Session tokens, lease TTL, smart acquire for multi-agent
- Desktop recovery: MCP picks up externally-created containers
- Security: shlex.quote injection fixes, mandatory API token, docker socket proxy
- Renamed desktop_find -> desktop_debug (hidden from agents)
- Named Docker volumes for persistent desktop data
- 149 unit tests passing

## 0.8.0 (2026-03-11) -- MATE + XFCE dual image

- MATE desktop image (screenbox:mate, full DE)
- XFCE lightweight image (screenbox:xfce, ~920MB)
- Configurable image per desktop
- Dashboard create form with image/resolution selection
- Smoke tests for both images
- Action replay prototype (beta)

## 0.7.0 (2026-03-10) -- Agent workflow polish

- screenbox_info and screenbox_logs tools
- Knowledge injection: auto-hints based on OCR context
- Grid state persists across Desktop instances
- Workflow hints in screenshot/look responses
- Click observe mode (image+OCR after click)
- Window API: minimize/activate fixes, DE internals filtered

## 0.6.0 (2026-03-08) -- XFCE desktop

- Replace MATE with XFCE for lightweight desktop
- Screenbox dark theme (custom xfwm4 + gtk.css)
- Single-port dashboard (HTTP+WS on 16000)
- Removed Papirus icons (-202MB), use Adwaita
- Chromium launch fixes (wrapper, stale locks, extension)

## 0.5.0 (2026-03-07) -- Xvnc + xrdp

- Replace KasmVNC with Xvnc (TigerVNC) + xrdp
- Screenshot 1000x1000 normalization
- Blue-white click indicator, gaze overlay
- Tesseract OCR in MCP server image
- Unified Docker network

## 0.4.0 (2026-03-06) -- Architecture v2

- Clean architecture migration from monolithic mcp_server.py
- Pre-release security fixes, mixin split
- Docker-compose split (MCP + dashboard)
- Branded error pages, dark overlay theme
