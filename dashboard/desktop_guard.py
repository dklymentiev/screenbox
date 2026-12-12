"""Refuse dashboard requests that come from a desktop.

Every desktop has its own Docker network, and the dashboard sits on each of them to reach the
desktop's VNC. That also lets a desktop (an agent with a shell in it) reach the dashboard, which
in "auto" auth mode hands a session cookie to any browser visit. So the dashboard serves only the
addresses it had for people: the ones on its own networks (published port, reverse proxy) and
loopback. A connection that arrives on its address in a desktop network is refused.

Until the MCP server has answered, only loopback is served (fail closed). The "front"
addresses are fixed once it answers: every local IPv4 address of the container that
is not inside a desktop network's subnet (the MCP server reports those subnets). Desktop
networks joined later are never front.
"""
import asyncio
import ipaddress
import logging

log = logging.getLogger("dashboard.desktop_guard")

_front: set | None = None      # local addresses that serve people
_desktop_nets: list = []        # subnets of the desktop networks, refreshed
_gateways: set = set()          # their gateways: the host, e.g. the published port


def _local_ipv4() -> set:
    """Local IPv4 addresses of this container (from the kernel's routing trie)."""
    out, prev = set(), None
    try:
        for line in open("/proc/net/fib_trie", encoding="ascii", errors="ignore"):
            line = line.strip()
            if line.startswith("|--"):
                prev = line.split()[-1]
            elif "/32 host LOCAL" in line and prev:
                out.add(prev)
    except OSError:
        pass
    return out


def _in_desktop_net(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in _desktop_nets)


async def _fetch_subnets(mcp_client) -> list | None:
    global _gateways
    body, status = await mcp_client.mcp_get("/api/desktop/networks")
    if status != 200 or not isinstance(body, dict):
        return None
    _gateways = {g for g in body.get("gateways") or [] if g}
    nets = []
    for s in body.get("subnets") or []:
        try:
            nets.append(ipaddress.ip_network(s, strict=False))
        except ValueError:
            pass
    return nets


async def guard_loop(mcp_client):
    """Fix the front addresses once the MCP server answers, then keep the subnets fresh."""
    global _front, _desktop_nets
    warned = False
    while _front is None:
        nets = await _fetch_subnets(mcp_client)
        if nets is not None:
            _desktop_nets = nets
            _front = {ip for ip in _local_ipv4() if not _in_desktop_net(ip)} | {"127.0.0.1"}
            log.info("Desktop guard: serving on %s", ", ".join(sorted(_front)))
        else:
            # Fail closed: without the list of desktop networks nothing tells a person from a
            # desktop (after a restart the dashboard is still on every desktop network).
            if not warned:
                log.warning("Desktop guard: waiting for the MCP server; serving loopback only")
                warned = True
            await asyncio.sleep(2)
    while True:
        await asyncio.sleep(15)
        nets = await _fetch_subnets(mcp_client)
        if nets is not None:
            _desktop_nets = nets
            _front = {ip for ip in _front if not _in_desktop_net(ip)}


def _ip(request, key) -> str:
    info = request.transport.get_extra_info(key) if request.transport else None
    ip = info[0] if info else ""
    return ip[7:] if ip.startswith("::ffff:") else ip


def allowed(request) -> bool:
    local = _ip(request, "sockname")
    if local in ("127.0.0.1", "::1"):
        return True
    if _front is None:
        return False  # starting: only loopback until the front addresses are known
    if _in_desktop_net(local):
        # Docker may deliver the published port here; that connection comes from the network's
        # gateway (the host). Anything else on a desktop network is a desktop.
        return _ip(request, "peername") in _gateways
    return local in _front
