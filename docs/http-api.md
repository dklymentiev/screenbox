# Screenbox HTTP API

Besides the MCP endpoint (`/mcp`), the Screenbox server answers plain HTTP calls under `/api/`.
The dashboard is built on them, and you can use them from scripts, CI jobs or your own
orchestrator: create a desktop, click and type in it, take a screenshot, hand it to an agent,
share a view-only link.

Every example on this page was run against a fresh Screenbox 0.17.3 started with
`docker compose`; the responses are the real ones, with tokens shortened.

- [Base URL and token](#base-url-and-token)
- [Who may call what](#who-may-call-what)
- [Quick start](#quick-start)
- [Desktops](#desktops)
- [Input and screen](#input-and-screen)
- [Recording and logs](#recording-and-logs)
- [Agents and sessions](#agents-and-sessions)
- [Assignments](#assignments)
- [Share links](#share-links)
- [Knowledge](#knowledge)
- [Health and events](#health-and-events)
- [All routes](#all-routes)

## Base URL and token

With the default `docker-compose.yml` the server listens on `http://localhost:8080`.
`./setup.sh` writes the admin token to `.env` as `SCREENBOX_API_TOKEN`.

```bash
export SB=http://localhost:8080
export SB_TOKEN=$(grep ^SCREENBOX_API_TOKEN= .env | cut -d= -f2)
```

Admin calls send the token in the `Authorization` header:

```
Authorization: Bearer <SCREENBOX_API_TOKEN>
```

The `/api/` routes take the token **only** from this header. The `X-API-Key` header and the
`?token=` URL form described in the README work for `/mcp`, not here.

A missing or wrong token gets:

```
HTTP 401
{"error":"Unauthorized"}
```

When the server runs over stdio (`SCREENBOX_TRANSPORT=stdio`, local use) and no token is set,
every call is allowed. Over the network the server refuses to start without a token.

Bodies are JSON (`Content-Type: application/json`). Times are Unix seconds (`1797620251.17`),
except log entries, which carry ISO 8601 timestamps.

## Who may call what

There are three kinds of caller.

| Caller | How it proves itself | What it may do |
|---|---|---|
| Admin | `Authorization: Bearer <SCREENBOX_API_TOKEN>` | Every route. |
| Agent | `session_token` in the JSON body, from [`/api/agent/login`](#post-apiagentlogin) | Assign a desktop to itself, list its desktops, create and revoke share links for its own desktops. |
| Anyone | nothing | `/api/health`, `/api/agent/login`, `/api/agent/logout`, `/api/desktop/share/validate`. |

An agent session token is accepted by four routes only: `assign`, `my`, `share` (POST) and
`share` (DELETE). Everything else needs the admin token.

## Quick start

Create a desktop, open a page, click, type, take a screenshot, remove the desktop:

```bash
curl -s -X POST $SB/api/desktop/create -H "Authorization: Bearer $SB_TOKEN" \
  -H "Content-Type: application/json" -d '{"id":"work-1","url":"https://example.com"}'
# {"ok":true,"desktop_id":"work-1","state":"running"}

curl -s -X POST $SB/api/desktop/input -H "Authorization: Bearer $SB_TOKEN" \
  -H "Content-Type: application/json" -d '{"id":"work-1","action":"click","x":400,"y":300}'
# {"ok":true,"action":"click"}

curl -s -X POST $SB/api/desktop/input -H "Authorization: Bearer $SB_TOKEN" \
  -H "Content-Type: application/json" -d '{"id":"work-1","action":"type","text":"hello"}'
# {"ok":true,"action":"type"}

curl -s "$SB/api/desktop/screenshot?id=work-1" -H "Authorization: Bearer $SB_TOKEN" -o shot.jpg

curl -s -X POST $SB/api/desktop/destroy -H "Authorization: Bearer $SB_TOKEN" \
  -H "Content-Type: application/json" -d '{"id":"work-1"}'
# {"ok":true,"desktop_id":"work-1","destroyed":true}
```

The examples below leave out the two headers; every admin call carries them.

## Desktops

### POST /api/desktop/create

Admin. Creates a desktop and starts it. Returns when the container is running; the browser
inside needs a few more seconds to draw its first page.

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Letters, digits, `_` and `-`, up to 63 characters, starting with a letter or digit. |
| `label` | no | A name shown in the dashboard. |
| `url` | no | The page the browser opens. |
| `resolution` | no | `WIDTHxHEIGHT`, default from config (`1920x1080`). |
| `image` | no | Docker image, default from config (`screenbox:latest`). |
| `profile` | no | A saved profile to start from; its screen size is used when `resolution` is empty. |

```bash
curl -X POST $SB/api/desktop/create -d '{"id":"doc2","label":"Docs test","url":"https://example.com"}'
```

```json
{"ok":true,"desktop_id":"doc2","state":"running"}
```

| Code | Reason |
|---|---|
| 400 | `{"error":"Missing id"}` |
| 500 | The desktop could not be created: invalid id, desktop limit reached, Docker error. The message says which. |

### GET /api/desktop/list

Admin. All desktops, including saved ones (destroyed, with data kept).

```json
[{"id":"doc2","name":"screenbox-doc2","state":"running","label":"Docs test",
  "created_at":1797620251.17,"last_tool_call":null,
  "rdp_port":16080,"vnc_port":16081,"ws_port":16082,"novnc_port":16080,
  "resolution":"1920x1080","image":"","acquired_by":null,"acquired_at":null,
  "assigned_to":null,"assigned_name":null}]
```

`state` is one of `running`, `paused`, `stopped`, `saved`. `acquired_by` is the agent that
holds the desktop's lease right now; `assigned_to` is the agent it is assigned to
([Assignments](#assignments)).

### GET /api/desktop/status?id=

Admin. One desktop.

```json
{"id":"doc2","state":"running","label":"Docs test","created_at":1797620251.17,
 "last_tool_call":null,"rdp_port":16080,"vnc_port":16081,"ws_port":16082,
 "acquired_by":null,"acquired_at":null}
```

| Code | Reason |
|---|---|
| 400 | `{"error":"Missing id"}` |
| 404 | `{"error":"Not found"}` |

### POST /api/desktop/control

Admin. Pause, resume, stop or start a desktop.

| Field | Meaning |
|---|---|
| `id` | Desktop id. |
| `action` | `pause` (freezes the container, saves a snapshot first), `resume` (or `unpause`), `stop`, `start`. |

```bash
curl -X POST $SB/api/desktop/control -d '{"id":"doc2","action":"pause"}'
```

```json
{"ok":true,"desktop_id":"doc2","action":"pause"}
```

An action that does not fit the desktop's state is refused, with the state:

```json
HTTP 409
{"error":"Could not resume desktop 'doc2' (state: running)","state":"running"}
```

| Code | Reason |
|---|---|
| 400 | `Missing id or action`, or `Invalid action: reboot` |
| 404 | No such desktop. |
| 409 | The action did not happen; `state` says what the desktop is. |

### POST /api/desktop/destroy

Admin. Removes the desktop's container. By default it saves a snapshot of the home folder
first, so the desktop can come back; `"auto_snapshot": false` skips that.

```bash
curl -X POST $SB/api/desktop/destroy -d '{"id":"doc2","auto_snapshot":false}'
```

```json
{"ok":true,"desktop_id":"doc2","destroyed":true}
```

After destroy the desktop stays in the list with `state: "saved"` until its data is deleted.

| Code | Reason |
|---|---|
| 400 | `Missing id` |
| 409 | Refused by a safety guard: the desktop is locked, or the destroy limit (`destroy_max_per_minute` in config, default 2) is reached. `{"error":"...","destroyed":false}` |
| 500 | Docker error. |

### POST /api/desktop/delete-data

Admin. Deletes everything saved for a desktop: its data folder (recordings, knowledge,
snapshots) and its home volume. Use after destroy. This cannot be undone.

```bash
curl -X POST $SB/api/desktop/delete-data -d '{"id":"doc2"}'
```

```json
{"ok":true,"desktop_id":"doc2","deleted":true}
```

The same guard as destroy applies (locked desktops, at most 2 a minute by default):

```json
HTTP 409
{"error":"delete_data refused for 'doc2': at most 2 destroys per minute. Bulk removal is blocked on purpose; wait a minute and destroy one desktop at a time.","deleted":false}
```

### GET /api/desktop/stats

Admin. Memory, CPU and disk of every running desktop, read from the container's cgroup.

```json
{"doc1":{"total_rss_mb":435.3,"mem_limit_mb":2048,"disk_total_mb":5,"disk_quota_mb":2048,"host_cores":8}}
```

### GET /api/desktop/ip?id=

Admin. The desktop's address on its own Docker network.

```json
{"id":"doc1","ip":"172.21.0.3","networks":{"screenbox-net-doc1":"172.21.0.3"}}
```

404 `No IP found` when the desktop is not running.

### GET /api/desktop/networks

Admin. Subnets and gateways of the desktop networks (the dashboard uses them to show which
addresses belong to Screenbox).

```json
{"subnets":["172.21.0.0/16"],"gateways":["172.21.0.1"]}
```

## Input and screen

### POST /api/desktop/input

Admin. Sends mouse and keyboard input to a desktop. Coordinates are screen pixels.

| `action` | Fields |
|---|---|
| `mousemove` | `x`, `y` |
| `click` | `x`, `y`, `button` (1 left, 2 middle, 3 right; default 1) |
| `mousedown`, `mouseup` | `x`, `y`, `button` |
| `type` | `text`, at most 10 000 characters. Pasted through the clipboard, never put on a command line. |
| `key` | `combo` such as `Return`, `ctrl+a`, `ctrl+shift+t`: letters, digits, `+`, `_`, `-` only. |
| `scroll` | `x`, `y`, `direction` (`up` or `down`, default `down`), `clicks` (default 3) |

```bash
curl -X POST $SB/api/desktop/input -d '{"id":"doc2","action":"click","x":400,"y":300}'
curl -X POST $SB/api/desktop/input -d '{"id":"doc2","action":"type","text":"hello"}'
curl -X POST $SB/api/desktop/input -d '{"id":"doc2","action":"key","combo":"ctrl+a"}'
curl -X POST $SB/api/desktop/input -d '{"id":"doc2","action":"scroll","x":400,"y":300,"direction":"down","clicks":2}'
```

```json
{"ok":true,"action":"click"}
```

| Code | Reason |
|---|---|
| 400 | `Missing id or action`, `Missing field: 'x'`, `Missing text`, `Text too long (at most 10 000 characters)`, `Invalid key combo`, `Unknown action: ...` |
| 404 | No such desktop. |

### GET /api/desktop/screenshot?id=

Admin. A JPEG of the screen (`Content-Type: image/jpeg`).

```bash
curl "$SB/api/desktop/screenshot?id=doc2" -o shot.jpg
```

| Code | Reason |
|---|---|
| 404 | `Desktop not found` (plain text) |
| 503 | The screenshot could not be taken (the desktop is still starting, paused or stopped). |

### POST /api/desktop/overlay

Admin. Draws a visible cursor, click dots and a mouse trail on the screen, for recordings and
demos. `text` lists the switches, `1` on, `0` off.

```bash
curl -X POST $SB/api/desktop/overlay -d '{"id":"doc2","text":"enabled=1,cursor=1,dots=0,trail=0"}'
```

```json
{"ok":true,"enabled":true,"cursor":true,"dots":false,"trail":false}
```

## Recording and logs

### GET /api/desktop/record?id=

Admin. Whether the desktop is recording.

```json
{"recording":false,"pid":null}
```

### POST /api/desktop/record

Admin. Starts or stops a screen recording (MP4, saved in the desktop's data folder).

```bash
curl -X POST $SB/api/desktop/record -d '{"id":"doc2","action":"start"}'
# {"recording":true,"file":"2026-12-18_18-57-53.mp4"}
curl -X POST $SB/api/desktop/record -d '{"id":"doc2","action":"stop"}'
# {"stopped":true,"file":"2026-12-18_18-57-53.mp4"}
```

400 `action must be start or stop`.

### GET /api/desktop/recordings?id=

Admin. The desktop's recordings, newest first.

```json
[{"file":"2026-12-18_18-57-53.mp4","size_mb":0.1,"created":1797620279.74}]
```

### GET /api/logs/{desktop_id}/recent

Admin. The desktop's action log: every tool call with its arguments, result and timing.

| Query | Meaning |
|---|---|
| `limit` | How many entries, default 100, at most 500. |
| `after` | Only entries with a timestamp after this ISO 8601 value; use it to poll for new ones. |

```json
[{"timestamp":"2026-12-18T18:26:07.611Z","level":"info","msg":"record_start",
  "service":"screenbox","desktop_id":"doc1","session_id":"9b9c09a3...",
  "tool":"record_start","args":{"fps":10,"file":"2026-12-18_18-26-05.mp4"},
  "duration_ms":null,"agent_id":"admin","result":{"started":true},"exec_ms":136}]
```

### GET /api/logs/{desktop_id}/download

Admin. The whole action log as a file, one JSON object per line
(`Content-Type: application/x-ndjson`).

## Agents and sessions

Several agents can share one Screenbox. Each gets its own key; a desktop an agent creates
over MCP belongs to it, and other agents cannot touch it. See
[Authentication](../README.md#authentication) in the README for how ownership works over MCP.

### POST /api/agent/register

Admin. Registers an agent. The key is shown **once**; store it.

```bash
curl -X POST $SB/api/agent/register -d '{"agent_id":"bot1","display_name":"Docs bot"}'
```

```json
{"agent_id":"bot1","api_key":"4bc4e644...","note":"Save this key -- it cannot be retrieved later"}
```

| Code | Reason |
|---|---|
| 400 | `agent_id required` |
| 409 | `Agent 'bot1' already registered` |

### POST /api/agent/login

Public, at most 10 tries a minute from one address. Exchanges the agent's key for a session
token.

```bash
curl -X POST $SB/api/agent/login -d '{"agent_id":"bot1","api_key":"4bc4e644..."}'
```

```json
{"session_token":"e8017272...","agent_id":"bot1","desktops":[]}
```

`desktops` lists the desktops already assigned to the agent.

| Code | Reason |
|---|---|
| 400 | `agent_id and api_key required` |
| 401 | `Invalid credentials or agent suspended` |
| 429 | `Too many attempts, try again later` |

### POST /api/agent/logout

Public. Ends a session. Answers `{"ok":true}` whether or not the token was valid.

```bash
curl -X POST $SB/api/agent/logout -d '{"session_token":"e8017272..."}'
```

### GET /api/agent/list

Admin.

```json
[{"id":"bot1","display_name":"Docs bot","created_at":1797618364.72,"status":"active"}]
```

### POST /api/agent/suspend, /api/agent/activate

Admin. A suspended agent cannot log in and its sessions stop working; activate lets it back.
Body `{"agent_id":"bot1"}`, answer `{"ok":true,"agent_id":"bot1"}`, 404 `Agent not found`.

### POST /api/agent/reset-key

Admin. Issues a new key; the old one stops working at once. Same answer shape as register.

### POST /api/agent/delete

Admin. Deletes the agent, its sessions and its desktop assignments. Its desktops stay.
Body `{"agent_id":"bot1"}`, answer `{"ok":true,"agent_id":"bot1"}`, 404 `Agent not found`.

### GET /api/sessions

Admin. Active agent sessions. Tokens are shown only by their first 8 characters.

```json
[{"token_prefix":"e8017272...","agent_id":"bot1","display_name":"Docs bot",
  "source_ip":"172.20.0.1","started_at":1797618364.83,"duration_s":0,"idle_s":0,"status":"active"}]
```

## Assignments

An assignment ties a desktop to one agent, so an orchestrator can hand out desktops and each
agent can ask which ones are its own.

### POST /api/desktop/assign

Admin or agent. The admin names the agent; an agent with a session token assigns the desktop
to itself.

```bash
# admin
curl -X POST $SB/api/desktop/assign -d '{"desktop_id":"doc1","agent_id":"bot1"}'
# agent, no admin token
curl -X POST $SB/api/desktop/assign -H "Content-Type: application/json" \
  -d '{"session_token":"e8017272...","desktop_id":"doc1"}'
```

```json
{"ok":true,"desktop_id":"doc1","agent_id":"bot1"}
```

| Code | Reason |
|---|---|
| 400 | `desktop_id and agent_id required` |
| 401 | `Invalid session` |
| 409 | `Desktop 'doc1' already assigned to 'bot1'` |

### POST /api/desktop/my

Agent. The desktops assigned to the caller.

```bash
curl -X POST $SB/api/desktop/my -H "Content-Type: application/json" -d '{"session_token":"e8017272..."}'
```

```json
{"agent_id":"bot1","desktops":[{"id":"doc1","state":"running","assigned_at":null}]}
```

### POST /api/desktop/unassign

Admin. Body `{"desktop_id":"doc1"}`, answer `{"ok":true,"desktop_id":"doc1"}`,
404 `Desktop not assigned`.

### GET /api/desktop/assignments

Admin.

```json
[{"desktop_id":"doc1","agent_id":"bot1","display_name":"Docs bot","assigned_at":1797618364.87}]
```

## Share links

A share link lets someone watch a desktop in a browser, view only, without any token, until
the link expires. The viewer page is served by the dashboard at `/s/<token>`.

### POST /api/desktop/share

Admin, or an agent for a desktop assigned to it. `ttl` is the lifetime in seconds,
60 to 86400, default 3600.

```bash
curl -X POST $SB/api/desktop/share -d '{"desktop_id":"doc1","ttl":600}'
```

```json
{"token":"7PwJiMXB...","desktop_id":"doc1","expires_at":1797618964.93,
 "url":"http://localhost:16000/s/7PwJiMXB..."}
```

`url` starts with `SCREENBOX_SHARE_BASE_URL`: set it in `.env` to the dashboard's address as
viewers reach it (`http://localhost:16000` on one machine, `https://screens.example.com`
behind a proxy). Without it the link uses the host the API was called on, which is the API
port and not the dashboard.

| Code | Reason |
|---|---|
| 400 | `desktop_id required`, `ttl must be 60-86400 seconds` |
| 401 | `Invalid session` |
| 403 | `Desktop not assigned to you` |
| 404 | `Desktop not found` |

### DELETE /api/desktop/share

Admin (any link), or the agent that created the link.

```bash
curl -X DELETE $SB/api/desktop/share -d '{"token":"7PwJiMXB..."}'
```

```json
{"ok":true,"revoked":"7PwJiMXB..."}
```

| Code | Reason |
|---|---|
| 400 | `token required` |
| 403 | `Not your share link` |
| 404 | `Share not found` |

### GET /api/desktop/shares

Admin. Active links; `?desktop_id=` narrows to one desktop.

```json
[{"token":"7PwJiMXB...","desktop_id":"doc1","created_by":"bot1",
  "created_at":1797618364.93,"expires_at":1797618964.93}]
```

### DELETE /api/desktop/shares

Admin. Revokes every link, or every link of one desktop with `{"desktop_id":"doc1"}`.

```json
{"ok":true,"revoked_count":1}
```

### GET /api/desktop/share/validate?token=

Public. What the viewer page calls to check a link.

```json
{"desktop_id":"doc1","state":"running","label":"Docs test","expires_at":1797618964.93}
```

404 `Invalid or expired share link`.

## Knowledge

Knowledge is a set of short facts about a site or app ("the login button is top right") that
Screenbox gives an agent when it works there. Entries are global, or belong to one desktop
when `desktop_id` is given. `kind` is `app` (default) or `site`, and is part of the address:
read and delete with the same `kind` you wrote with.

### POST /api/knowledge/upload

Admin. Writes facts into an entry. `mode` is `merge` (default, skips duplicates) or
`replace`.

```bash
curl -X POST $SB/api/knowledge/upload -d '{"slug":"example-site","app":"Example site","kind":"site",
  "facts":[{"text":"The login button is top right","triggers":["login"]}]}'
```

```json
{"ok":true,"imported":1,"skipped":0,"total":1,"slug":"example-site","app":"Example site"}
```

### POST /api/knowledge/{slug}/facts

Admin. Adds one fact. Without `triggers`, the words of the text longer than 3 letters become the triggers.

```bash
curl -X POST $SB/api/knowledge/example-site/facts -d '{"text":"Search is under the magnifier icon","kind":"site"}'
# {"ok":true,"total":2}
```

### GET /api/knowledge/{slug}?kind=

Admin. One entry with its facts.

```json
{"name":"example-site","kind":"site","tags":[],"facts":[
  {"text":"The login button is top right","triggers":["login"],"added":"2026-12-18T18:26:17+00:00","source":"upload"},
  {"text":"Search is under the magnifier icon","triggers":["search","under","magnifier","icon"],"added":"2026-12-18T18:26:17+00:00","source":"dashboard"}]}
```

### GET /api/knowledge

Admin. All entries, global or for `?desktop_id=`.

```json
[{"slug":"example-site","name":"example-site","kind":"site","facts":2,"scope":"global","app":"example-site","facts_count":2}]
```

### GET /api/knowledge/desktops

Admin. Ids of the desktops that have knowledge of their own.

### DELETE /api/knowledge/{slug}/facts/{index}?kind=

Admin. Deletes one fact by its position (from 0).

```json
{"ok":true,"removed":"The login button is top right","total":1}
```

### DELETE /api/knowledge/{slug}?kind=

Admin. Deletes the whole entry. `{"ok":true,"slug":"example-site"}`, 404 `not found`.

### POST /api/knowledge/compile

Admin. Reads a desktop's session log and asks the configured LLM which facts are worth
keeping. Needs `SCREENBOX_LLM_ENDPOINT`, `SCREENBOX_LLM_MODEL` and `SCREENBOX_LLM_KEY`.

| Field | Meaning |
|---|---|
| `desktop_id` | Required. |
| `session_id` | Default `latest`. |
| `task` | What the agent was doing; helps the model judge. |

```json
{"candidates":[...],"suggested_target":{"slug":"example-site","kind":"app"},
 "session_id":"9b9c09a3...","log_entries_analyzed":42}
```

Without an LLM configured: 500 `LLM not configured. Set SCREENBOX_LLM_KEY.`

### POST /api/knowledge/merge

Admin. Takes candidate facts (from compile) into an entry. `mode: "preview"` (default) shows
what would change; `mode: "apply"` writes it.

```json
{"facts":[...],"target":"example-site","kind":"app","mode":"preview"}
```

400 `facts and target required`.

### GET /api/knowledge/importable, POST /api/knowledge/import-server

Admin. Used by the dashboard's import dialog: the first lists the stored entries, the second
reports how many facts an entry has (`slug`, `kind`, `desktop_id`). Neither changes anything.

## Health and events

### GET /api/health

Public. For load balancers and monitoring.

```json
{"ok":true,"desktops":1,"issues":[],"ts":1797620223.49}
```

`ok` is false, with a reason in `issues`, when the desktop image is missing.

### GET /api/events

Admin. A server-sent event stream. The first message is the current list; after that, one
message per change (created, paused, destroyed, recording started, ...), and a keepalive
comment every 30 seconds.

```bash
curl -N $SB/api/events -H "Authorization: Bearer $SB_TOKEN"
```

```
data: {"event": "init", "desktops": [{"id": "doc1", "state": "running", "label": "Docs test"}], "ts": 1797618374.08}
```

## All routes

| Method | Path | Who | Section |
|---|---|---|---|
| GET | `/api/health` | anyone | [Health](#health-and-events) |
| GET | `/api/events` | admin | [Health](#health-and-events) |
| GET | `/api/desktop/list` | admin | [Desktops](#desktops) |
| GET | `/api/desktop/status` | admin | [Desktops](#desktops) |
| GET | `/api/desktop/stats` | admin | [Desktops](#desktops) |
| POST | `/api/desktop/create` | admin | [Desktops](#desktops) |
| POST | `/api/desktop/destroy` | admin | [Desktops](#desktops) |
| POST | `/api/desktop/delete-data` | admin | [Desktops](#desktops) |
| POST | `/api/desktop/control` | admin | [Desktops](#desktops) |
| GET | `/api/desktop/ip` | admin | [Desktops](#desktops) |
| GET | `/api/desktop/networks` | admin | [Desktops](#desktops) |
| POST | `/api/desktop/input` | admin | [Input](#input-and-screen) |
| GET | `/api/desktop/screenshot` | admin | [Input](#input-and-screen) |
| POST | `/api/desktop/overlay` | admin | [Input](#input-and-screen) |
| GET, POST | `/api/desktop/record` | admin | [Recording](#recording-and-logs) |
| GET | `/api/desktop/recordings` | admin | [Recording](#recording-and-logs) |
| GET | `/api/logs/{desktop_id}/recent` | admin | [Recording](#recording-and-logs) |
| GET | `/api/logs/{desktop_id}/download` | admin | [Recording](#recording-and-logs) |
| POST | `/api/agent/register` | admin | [Agents](#agents-and-sessions) |
| POST | `/api/agent/login` | anyone | [Agents](#agents-and-sessions) |
| POST | `/api/agent/logout` | anyone | [Agents](#agents-and-sessions) |
| GET | `/api/agent/list` | admin | [Agents](#agents-and-sessions) |
| POST | `/api/agent/suspend` | admin | [Agents](#agents-and-sessions) |
| POST | `/api/agent/activate` | admin | [Agents](#agents-and-sessions) |
| POST | `/api/agent/reset-key` | admin | [Agents](#agents-and-sessions) |
| POST | `/api/agent/delete` | admin | [Agents](#agents-and-sessions) |
| GET | `/api/sessions` | admin | [Agents](#agents-and-sessions) |
| POST | `/api/desktop/assign` | admin, agent | [Assignments](#assignments) |
| POST | `/api/desktop/unassign` | admin | [Assignments](#assignments) |
| GET | `/api/desktop/assignments` | admin | [Assignments](#assignments) |
| POST | `/api/desktop/my` | agent | [Assignments](#assignments) |
| POST | `/api/desktop/share` | admin, agent | [Share links](#share-links) |
| DELETE | `/api/desktop/share` | admin, agent | [Share links](#share-links) |
| GET | `/api/desktop/shares` | admin | [Share links](#share-links) |
| DELETE | `/api/desktop/shares` | admin | [Share links](#share-links) |
| GET | `/api/desktop/share/validate` | anyone | [Share links](#share-links) |
| GET | `/api/knowledge` | admin | [Knowledge](#knowledge) |
| GET | `/api/knowledge/desktops` | admin | [Knowledge](#knowledge) |
| GET | `/api/knowledge/importable` | admin | [Knowledge](#knowledge) |
| POST | `/api/knowledge/import-server` | admin | [Knowledge](#knowledge) |
| POST | `/api/knowledge/upload` | admin | [Knowledge](#knowledge) |
| GET | `/api/knowledge/{slug}` | admin | [Knowledge](#knowledge) |
| POST | `/api/knowledge/{slug}/facts` | admin | [Knowledge](#knowledge) |
| DELETE | `/api/knowledge/{slug}` | admin | [Knowledge](#knowledge) |
| DELETE | `/api/knowledge/{slug}/facts/{index}` | admin | [Knowledge](#knowledge) |
| POST | `/api/knowledge/compile` | admin | [Knowledge](#knowledge) |
| POST | `/api/knowledge/merge` | admin | [Knowledge](#knowledge) |

The generated [reference](reference.md) lists the same routes with the handler names, and is
rebuilt from the code by `scripts/gen-docs.py`.
