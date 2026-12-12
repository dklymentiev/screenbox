"""The dashboard refuses requests that arrive on a desktop network (0.17 release review).

A desktop sits on a network with the dashboard (the dashboard reaches its VNC). Without this
guard a shell in the desktop could open the dashboard, and in "auto" auth mode get a session
cookie that holds the API token.
"""
import asyncio
import ipaddress
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dashboard"))
import desktop_guard  # noqa: E402


def _req(local_ip, peer_ip="172.20.0.9"):
    r = MagicMock()
    r.transport.get_extra_info.side_effect = lambda k: {"sockname": (local_ip, 16000),
                                                       "peername": (peer_ip, 40000)}.get(k)
    return r


@pytest.fixture(autouse=True)
def _reset():
    desktop_guard._front = None
    desktop_guard._desktop_nets = []
    yield
    desktop_guard._front = None
    desktop_guard._desktop_nets = []


def _start(monkeypatch, local_ips, subnets, gateways=()):
    monkeypatch.setattr(desktop_guard, "_local_ipv4", lambda: set(local_ips))

    class Mcp:
        @staticmethod
        async def mcp_get(path):
            assert path == "/api/desktop/networks"
            return {"subnets": subnets, "gateways": list(gateways)}, 200

    async def run_once():
        task = asyncio.create_task(desktop_guard.guard_loop(Mcp))
        while desktop_guard._front is None:
            await asyncio.sleep(0.01)
        task.cancel()
    asyncio.run(run_once())


def test_requests_from_a_desktop_network_are_refused(monkeypatch):
    # 172.20.0.5: the dashboard's own network (people via the reverse proxy).
    # 172.31.0.3: its address on a desktop's network.
    _start(monkeypatch, ["172.20.0.5", "172.31.0.3"], ["172.31.0.0/16"])
    assert desktop_guard.allowed(_req("172.20.0.5"))
    assert desktop_guard.allowed(_req("127.0.0.1"))
    assert not desktop_guard.allowed(_req("172.31.0.3"))


def test_a_desktop_network_joined_later_is_refused(monkeypatch):
    _start(monkeypatch, ["172.20.0.5"], [])
    # A new desktop: the dashboard gets an address on its network after start.
    assert not desktop_guard.allowed(_req("172.32.0.2"))
    desktop_guard._desktop_nets = [ipaddress.ip_network("172.32.0.0/16")]
    assert not desktop_guard.allowed(_req("172.32.0.2"))


def test_closed_until_the_front_is_known():
    assert desktop_guard._front is None
    assert not desktop_guard.allowed(_req("172.20.0.5"))
    assert desktop_guard.allowed(_req("127.0.0.1"))


def test_stays_closed_while_mcp_is_silent(monkeypatch):
    monkeypatch.setattr(desktop_guard, "_local_ipv4", lambda: {"172.20.0.5", "172.31.0.3"})

    class Silent:
        @staticmethod
        async def mcp_get(path):
            return None, 502

    async def run():
        task = asyncio.create_task(desktop_guard.guard_loop(Silent))
        await asyncio.sleep(0.05)
        task.cancel()
    asyncio.run(run())
    assert desktop_guard._front is None
    assert not desktop_guard.allowed(_req("172.31.0.3"))
    assert not desktop_guard.allowed(_req("172.20.0.5"))


def test_published_port_reaches_the_dashboard(monkeypatch):
    # Docker may deliver the published port (127.0.0.1:16000 on the host) to the dashboard's
    # address on a desktop network. Such a connection comes from that network's gateway: the
    # host. A desktop cannot open a TCP connection from the gateway address.
    _start(monkeypatch, ["172.26.0.3", "172.31.0.3"], ["172.31.0.0/16"], ["172.31.0.1"])
    assert desktop_guard.allowed(_req("172.31.0.3", peer_ip="172.31.0.1"))
    assert not desktop_guard.allowed(_req("172.31.0.3", peer_ip="172.31.0.4"))
