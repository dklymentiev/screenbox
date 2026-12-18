# Security Policy

## Reporting Vulnerabilities

If you discover a security vulnerability in Screenbox, please report it responsibly.

**Report:** Use [GitHub private vulnerability reports](https://github.com/dklymentiev/screenbox/security/advisories/new) (preferred).
**Response time:** We aim to acknowledge within 48 hours.

Please include:
- Description of the vulnerability
- Steps to reproduce
- Impact assessment
- Suggested fix (if any)

Do NOT open a public GitHub issue for security vulnerabilities.

## Supported Versions

| Version | Supported |
|---------|-----------|
| 0.17.x  | Yes       |
| < 0.17  | No        |

## Security Architecture

Screenbox runs full virtual desktops in Docker containers. AI agents and the web pages they
open run code inside them, so a desktop is treated as untrusted.

### What a desktop can reach

- **Its own network only.** Each desktop has a Docker network shared only with the MCP server
  and the dashboard (which reach its VNC and extension bridge). Desktops cannot reach each
  other or the Docker API proxy, and are not on Docker's default bridge. They do reach the
  internet, and through it the host's published ports; bind those to 127.0.0.1 (the default).
- **Its own data only.** A desktop mounts its own folder of the data volume (`desktops/<id>`),
  not the registry or other desktops' files. This needs Docker Engine 25+ (API 1.45+); on older
  engines desktops are not created, unless `unsafe_full_data_mount: true` is set in the
  config (then every desktop gets the whole volume: only for fully trusted desktops).
- **No host access.** No host network, memory and CPU limits. No bind mounts with Docker Compose; a server installed with pip runs on the host and mounts only the desktop's own folder, `~/.screenbox/desktops/<id>`.
- **The dashboard refuses requests that arrive from a desktop network.**

### Authentication

- **MCP API:** every request needs a key (`X-API-Key` or `Authorization: Bearer`), the API
  token or a registered agent's key (`SCREENBOX_REQUIRE_AUTH`, default true). An MCP session
  belongs to the key that opened it: a request with another key is refused. Every tool that
  takes a `desktop_id` checks it first: an agent can use only desktops not assigned to, or
  leased by, another agent. Registering agents, unlocking and reloading are admin-only.
  Desktop ids, snapshot names and profile names are never paths.
- **Dashboard:** in `token` mode (default) open it once with `?token=<API token>`; the browser
  then holds a session id (not the token). `auto` mode gives any browser that reaches it a
  session: use it only behind a login (a reverse proxy with SSO). Requests whose `Host` is not
  loopback or listed in `SCREENBOX_DASHBOARD_HOSTS` are refused (DNS rebinding).
- **ws-bridge (extension bridge inside a desktop):** the server gives each desktop a token;
  the extension and the server's controller connection both present it. Connections from a
  web page (any browser `Origin` other than an extension's) are refused, and each reply goes
  only to the controller that asked.
- **Desktop shell, file uploads, archive extraction and snapshot restore** run as the
  unprivileged `screenbox` user.
- **Snapshots are encrypted** with `age` (`encrypt_snapshots`, default on); the key is
  `age-key.txt` in the data folder. Back it up: without it the snapshots cannot be restored.
- **Logs never hold keys, tokens or typed text.** Shell commands are logged as given: do not
  put secrets in commands.
- **Share links are view-only:** the viewer's RFB stream is parsed message by message; key,
  pointer and clipboard messages are dropped and anything unknown closes the session.

### Docker API proxy

The MCP server talks to Docker only through `docker-proxy.py`, on an internal network that only
the server joins. It allows a fixed list of endpoints and, on top of that:

- actions on containers (anything but reading their state) only on desktops (`screenbox-<id>`),
  never on the server, the proxy, the dashboard or unrelated containers;
- `containers/create` only with a desktop name and a screenbox image (more prefixes with
  `SCREENBOX_PROXY_IMAGES`), and without privileged mode, added capabilities, devices, host
  namespaces, unconfined security options, host bind mounts or volumes-from;
- no privileged `exec`.

The proxy holds the Docker socket, which is root on the host: do not publish its port.

### Known limits

- Desktops are containers, not virtual machines. A kernel or Docker escape from a desktop
  would reach the host.
- Agents with the API token are admins: give agents their own registered keys instead.
- The browser extension answers page `confirm()` dialogs with OK and reports them; a page can
  also write misleading dialog records. Treat page content as untrusted input.
- **VNC and RDP have no password.** They are published on 127.0.0.1 by default: every local
  user of the host can view and control every desktop. Never set `port_bind_address` to a
  public or LAN address.
- **Without the compose setup (no `SCREENBOX_DOCKER_NETWORK`) desktops share Docker's default
  bridge** and can reach each other's VNC. Use the compose deployment for any shared host.
- **Root inside a desktop is reachable** for code running in it (for example through
  `desktop_manage install` of a package, which runs as root by design). Treat a desktop as
  fully controlled by whatever runs in it; the boundaries above are between desktops and
  towards the host.
- **The server, the dashboard and the desktop user share uid 1000.** A desktop can therefore
  write in its own data folder (`desktops/<id>/`), which the server also writes. Do not give
  untrusted code a desktop on a host whose registry you cannot restore from a backup.
- **Desktops without an owner** (created by an admin, or adopted from existing containers) can
  be used by every registered agent. Assign desktops to agents, or create them with each
  agent's own key. `smart_acquire` can lease a desktop whose lease has expired.
- **Knowledge is shared:** the global knowledge base is written by every agent and read by
  every agent. Treat it as untrusted text.
- **The Docker socket proxy policy is defense in depth,** not a complete sandbox: it limits what
  a compromised MCP server can ask Docker for (desktop containers only, screenbox images and
  volumes, no privileged mode, host namespaces, host mounts, volume driver options or ports
  beyond loopback). Network connect and create are not filtered yet. Only the MCP server can
  reach it.
- **The dashboard checks `Host` but not `Origin`;** another web page served from the same host
  name on a different port could make requests with your dashboard session. Do not run
  untrusted web apps on the dashboard's host name.

### Recommendations

- **Do not expose the MCP API or the dashboard to the public internet.** Use them locally, over
  a VPN, or behind a reverse proxy with its own login.
- **Use unique API tokens.** Generate with `openssl rand -hex 32`.
- **Review agent actions** in the dashboard logs before granting autonomous access.

## Dependencies

- Docker Engine 20.10+
- Python 3.10+
- Chromium (inside container)
- ImageMagick (inside container, for screenshots)

We recommend keeping all dependencies up to date.
