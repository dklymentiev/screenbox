"""Desktop isolation and the 0.17 release-review fixes.

A desktop runs code from agents and web pages. It must not reach the Docker API, the other
desktops, the dashboard, or the data of other desktops. Docker is mocked: nothing here touches a
real container, and screenbox.globals (which starts a real manager) is replaced by a stand-in.
"""
import asyncio
import json
import os
import re
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

from screenbox.config import Config
from screenbox.manager import DesktopInfo, DesktopManager, DesktopState, desktop_network


class FakeDocker:
    """Records docker commands and answers the few that need an answer."""

    def __init__(self, api="1.52", existing_nets=()):
        self.calls = []
        self.api = api
        self.nets = set(existing_nets)

    def __call__(self, cmd, *a, **kw):
        self.calls.append(list(cmd))
        out, rc = "", 0
        if cmd[:2] == ["docker", "version"]:
            out = self.api
        elif cmd[:3] == ["docker", "network", "create"]:
            self.nets.add(cmd[-1])
        elif cmd[:3] == ["docker", "network", "inspect"]:
            rc = 0 if cmd[-1] in self.nets else 1
        elif cmd[:3] == ["docker", "network", "rm"]:
            self.nets.discard(cmd[-1])
        elif cmd[:2] == ["docker", "create"]:
            out = "cid123"
        return MagicMock(returncode=rc, stdout=out, stderr="")

    def find(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


@pytest.fixture(autouse=True)
def _fresh_subpath_probe():
    DesktopManager._subpath_ok = None
    yield
    DesktopManager._subpath_ok = None


def _manager(tmp_path, network="screenbox_screenbox"):
    config = Config(base_dir=str(tmp_path))
    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")), \
         patch.object(DesktopManager, "_start_sync_loop"):
        m = DesktopManager(config)
    # The compose setup: the server runs in a container and names the shared data volume.
    env = {"SCREENBOX_DATA_VOLUME": "screenbox_screenbox-data"}
    if network:
        env["SCREENBOX_DOCKER_NETWORK"] = network
    return m, env


def _create(m, env, docker, did="work-1"):
    with patch.dict(os.environ, env, clear=False), patch("subprocess.run", docker), \
         patch.object(DesktopManager, "wait_ready", return_value=True, create=True):
        for key in ("SCREENBOX_DOCKER_NETWORK", "SCREENBOX_DATA_VOLUME"):
            if key not in env:
                os.environ.pop(key, None)
        m.create(did)
    return docker.find("docker", "create")[0]


def test_desktop_gets_its_own_network(tmp_path):
    m, env = _manager(tmp_path)
    d = FakeDocker()
    create = _create(m, env, d)
    assert create[create.index("--network") + 1] == desktop_network("work-1") == "screenbox-net-work-1"
    # Not attached to the shared network, where the Docker proxy and every desktop live.
    assert not [c for c in d.find("docker", "network", "connect") if c[-1] == "screenbox-work-1"]
    # The dashboard joins the desktop's network to reach its VNC.
    # ...without becoming its default gateway: that moved the published ports and cut clients.
    assert ["docker", "network", "connect", "--gw-priority", "-1", "screenbox-net-work-1",
            "screenbox-dashboard"] in d.calls


def test_desktop_mounts_only_its_own_data(tmp_path):
    m, env = _manager(tmp_path)
    create = _create(m, env, FakeDocker(api="1.52"))
    mounts = [create[i + 1] for i, a in enumerate(create) if a == "--mount"]
    assert mounts == ["type=volume,src=screenbox_screenbox-data,dst=/data/screenbox/desktops/work-1,"
                      "volume-subpath=desktops/work-1"]
    assert not any(a.endswith(":/data/screenbox") for a in create)


def test_pip_install_mounts_only_the_desktops_own_host_folder(tmp_path):
    # pip install: the server runs on the host, no compose volume exists, the dossier is on disk.
    m, env = _manager(tmp_path, network=None)
    env.pop("SCREENBOX_DATA_VOLUME")
    real_exists = os.path.exists
    with patch("os.path.exists", lambda p: False if p == "/.dockerenv" else real_exists(p)):
        create = _create(m, env, FakeDocker(api="1.52"))
    assert "--mount" not in create
    own = os.path.abspath(os.path.join(m.config.base_dir, "desktops", "work-1"))
    assert f"{own}:/data/screenbox/desktops/work-1" in create
    assert not any(a.endswith(":/data/screenbox") for a in create)


def test_old_docker_refuses_instead_of_mounting_everything(tmp_path):
    # The whole volume holds the registry and every desktop's files: never give it to a desktop
    # unless the owner asks for it explicitly.
    m, env = _manager(tmp_path)
    with pytest.raises(RuntimeError, match="1.45"):
        _create(m, env, FakeDocker(api="1.44"))
    m.config._data["unsafe_full_data_mount"] = True
    m.config._save()
    create = _create(m, env, FakeDocker(api="1.44"), did="work-2")
    assert "screenbox_screenbox-data:/data/screenbox" in create


def test_without_managed_network_nothing_changes(tmp_path):
    m, env = _manager(tmp_path, network=None)
    d = FakeDocker()
    create = _create(m, env, d)
    assert "--network" not in create
    assert not d.find("docker", "network", "create")


def test_destroy_stops_gracefully_and_drops_the_network(tmp_path):
    m, env = _manager(tmp_path)
    m._desktops["work-1"] = DesktopInfo(desktop_id="work-1", state=DesktopState.RUNNING)
    d = FakeDocker(existing_nets={"screenbox-net-work-1"})
    with patch.dict(os.environ, env), patch("subprocess.run", d):
        m.destroy("work-1")
    stop = d.find("docker", "stop")
    rm = d.find("docker", "rm")
    assert stop and stop[0][:4] == ["docker", "stop", "-t", "30"]
    assert d.calls.index(stop[0]) < d.calls.index(rm[0])  # stop first: cookies and backup are written
    assert ["docker", "network", "rm", "screenbox-net-work-1"] in d.calls


@pytest.mark.parametrize("bad", ["../..", "..", "a/../../b", "/etc", ""])
def test_delete_data_refuses_a_path_as_id(tmp_path, bad):
    m, env = _manager(tmp_path)
    (tmp_path / "keep").mkdir()
    d = FakeDocker()
    with patch("subprocess.run", d), pytest.raises(ValueError):
        m.delete_data(bad)
    assert (tmp_path / "keep").exists()
    assert not d.find("docker", "volume", "rm")


# -- /api/desktop/input (the dashboard's Paste) ---------------------------------------------------

class _Routes:
    def __init__(self):
        self.h = {}

    def custom_route(self, path, methods):
        def deco(fn):
            self.h[(path, methods[0])] = fn
            return fn
        return deco


@pytest.fixture
def api(monkeypatch):
    """The HTTP routes, with a stand-in for screenbox.globals (it would start a real manager)."""
    fake = types.ModuleType("screenbox.globals")
    fake.manager = MagicMock()
    fake.manager._desktops = {"work-1": DesktopInfo(desktop_id="work-1", state=DesktopState.RUNNING)}
    fake.manager.config.docker_network = "screenbox_screenbox"
    fake.get_desktop = MagicMock()
    fake.registry = MagicMock()
    fake.guard = MagicMock()
    monkeypatch.setitem(sys.modules, "screenbox.globals", fake)
    monkeypatch.setenv("SCREENBOX_API_TOKEN", "test-token")  # read at import time
    from screenbox import http_api
    monkeypatch.setattr(http_api, "_API_TOKEN", "")
    r = _Routes()
    http_api.register(r)
    return r.h


class _Req:
    def __init__(self, body):
        self._b = body
        self.headers = {}
        self.client = MagicMock(host="127.0.0.1")
        self.query_params = {}

    async def json(self):
        return self._b


def _post(api, path, body):
    resp = asyncio.run(api[(path, "POST")](_Req(body)))
    return resp.status_code, json.loads(resp.body)


def test_paste_text_is_not_on_any_command_line(api):
    secret = "hunter2-Passw0rd!"
    seen = []

    def run(cmd, *a, **kw):
        seen.append((cmd, kw.get("env") or {}))
        return MagicMock(returncode=0, stdout="", stderr="")
    with patch("subprocess.run", run):
        status, body = _post(api, "/api/desktop/input", {"id": "work-1", "action": "type", "text": secret})
    assert status == 200 and body.get("ok")
    cmd, env = seen[-1]
    assert not any(secret in a for a in cmd)
    assert env.get("SB_TYPE_TEXT") == secret


def test_paste_failure_does_not_echo_the_text(api):
    secret = "hunter2-Passw0rd!"
    with patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="", stderr=f"bad {secret}")):
        status, body = _post(api, "/api/desktop/input", {"id": "work-1", "action": "type", "text": secret})
    assert secret not in json.dumps(body)


def test_paste_is_capped(api):
    with patch("subprocess.run") as run:
        status, body = _post(api, "/api/desktop/input", {"id": "work-1", "action": "type", "text": "x" * 10001})
    assert status == 400
    run.assert_not_called()


# -- The Docker socket proxy lets the server manage desktop networks, and nothing more ---------

def _proxy():
    import importlib.util
    # the file the proxy image is built from (docker/proxy/Dockerfile, context docker/)
    path = os.path.join(os.path.dirname(__file__), "..", "docker", "docker-proxy.py")
    spec = importlib.util.spec_from_file_location("docker_proxy", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_proxy_allows_desktop_networks_only():
    p = _proxy()
    assert p.is_allowed("POST", "/v1.52/networks/create")
    assert p.is_allowed("DELETE", "/v1.52/networks/screenbox-net-work-1")
    assert not p.is_allowed("DELETE", "/v1.52/networks/screenbox_screenbox")
    assert not p.is_allowed("DELETE", "/v1.52/networks/traefik")
    assert not p.is_allowed("DELETE", "/v1.52/networks/screenbox-net-x/../traefik")


def test_proxy_allows_listing_with_filters():
    # docker network ls --filter label=... sends a query string; "$" before it blocked the call,
    # and the dashboard got an empty list of desktop networks.
    p = _proxy()
    assert p.is_allowed("GET", "/v1.52/networks?filters=%7B%22label%22%3A%7B%22x%22%3Atrue%7D%7D")
    assert p.is_allowed("GET", "/v1.52/volumes?filters=%7B%7D")
    assert not p.is_allowed("GET", "/v1.52/networks/x/y")


def test_networks_endpoint_fails_when_docker_fails(api):
    # An empty list would tell the dashboard "no desktop networks" and open it to desktops.
    with patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="", stderr="403 Blocked")):
        resp = asyncio.run(api[("/api/desktop/networks", "GET")](_Req({})))
    assert resp.status_code == 500


# -- The server gives each desktop its ws-bridge token and connects with it --------------------

def test_new_desktop_gets_a_bridge_token(tmp_path):
    m, env = _manager(tmp_path)
    create = _create(m, env, FakeDocker())
    envs = [create[i + 1] for i, a in enumerate(create) if a == "-e"]
    tok = [e.split("=", 1)[1] for e in envs if e.startswith("SCREENBOX_WS_TOKEN=")]
    assert tok and len(tok[0]) >= 24
    assert "SCREENBOX_CONTROLLER_AUTH=1" in envs
    assert m.get("work-1").ws_token == tok[0]
    # Never listed.
    assert tok[0] not in json.dumps(m.list_desktops())


def test_controller_sends_the_token():
    from screenbox.desktop.ext_client import ExtensionClient
    assert ExtensionClient(8765, token="a/b+c")._path() == "/controller?token=a%2Fb%2Bc"
    assert ExtensionClient(8765)._path() == "/controller"


# -- The proxy is the boundary: the server may manage desktops, nothing else -------------------



def _create_body(**host):
    return json.dumps({"Image": "screenbox:latest", "HostConfig": {
        "Binds": ["screenbox-w-home:/home/screenbox"], **host}}).encode()


def test_proxy_create_allows_a_normal_desktop():
    p = _proxy()
    ok, why = p.check_request("POST", "/v1.52/containers/create?name=screenbox-work-1", _create_body())
    assert ok, why


@pytest.mark.parametrize("host", [
    {"Privileged": True},
    {"CapAdd": ["SYS_ADMIN"]},
    {"Devices": [{"PathOnHost": "/dev/sda"}]},
    {"PidMode": "host"},
    {"NetworkMode": "host"},
    {"IpcMode": "host"},
    {"UsernsMode": "host"},
    {"SecurityOpt": ["apparmor=unconfined"]},
    {"Binds": ["/:/host"]},
    {"Binds": ["/var/run/docker.sock:/var/run/docker.sock"]},
    {"Mounts": [{"Type": "bind", "Source": "/etc", "Target": "/x"}]},
    {"VolumesFrom": ["screenbox-screenbox-mcp-1"]},
])
def test_proxy_create_refuses_host_access(host):
    p = _proxy()
    ok, _ = p.check_request("POST", "/v1.52/containers/create?name=screenbox-work-1", _create_body(**host))
    assert not ok


def test_proxy_create_refuses_other_images_and_names():
    p = _proxy()
    body = json.dumps({"Image": "alpine", "HostConfig": {}}).encode()
    assert not p.check_request("POST", "/v1.52/containers/create?name=screenbox-w", body)[0]
    assert not p.check_request("POST", "/v1.52/containers/create?name=evil", _create_body())[0]
    assert not p.check_request("POST", "/v1.52/containers/create", _create_body())[0]
    assert not p.check_request("POST", "/v1.52/containers/create?name=screenbox-w", b"not json")[0]


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1.52/containers/screenbox-screenbox-mcp-1/exec"),
    ("POST", "/v1.52/containers/screenbox-screenbox-socket-proxy-1/exec"),
    ("POST", "/v1.52/containers/screenbox-dashboard/exec"),
    ("DELETE", "/v1.52/containers/traefik"),
    ("POST", "/v1.52/containers/postgres/stop"),
    ("POST", "/v1.52/containers/0123456789ab/exec"),
])
def test_proxy_refuses_containers_that_are_not_desktops(method, path):
    assert not _proxy().check_request(method, path, None)[0]


def test_proxy_allows_desktop_containers():
    p = _proxy()
    for method, path in [("POST", "/v1.52/containers/screenbox-work-1/exec"),
                         ("DELETE", "/v1.52/containers/screenbox-work-1?force=1"),
                         ("POST", "/v1.52/containers/screenbox-work-1/stop?t=30"),
                         ("GET", "/v1.52/containers/0123456789ab/json")]:
        assert p.check_request(method, path, None)[0], path


def test_proxy_exec_cannot_be_privileged():
    body = json.dumps({"Cmd": ["sh"], "Privileged": True}).encode()
    assert not _proxy().check_request("POST", "/v1.52/containers/screenbox-work-1/exec", body)[0]


@pytest.mark.parametrize("name", ["../theirs/snapshot-1-auto.tar.gz", "/data/screenbox/x.tar.gz",
                                  "snapshot-../../x", "other.tar.gz"])
def test_snapshot_name_is_not_a_path(tmp_path, name):
    m, _ = _manager(tmp_path)
    m._desktops["work-1"] = DesktopInfo(desktop_id="work-1", state=DesktopState.RUNNING)
    m.config.snapshot_dir("work-1").mkdir(parents=True, exist_ok=True)
    with patch("subprocess.run", FakeDocker()), pytest.raises(ValueError):
        m.restore("work-1", name)
    with pytest.raises(ValueError):
        m.snapshot_clone("work-1", "work-2", name)


@pytest.mark.parametrize("body", [
    {"Image": "screenbox:latest", "hostconfig": {"privileged": True}},
    {"Image": "screenbox:latest", "HOSTCONFIG": {"CAPADD": ["SYS_ADMIN"]}},
    {"image": "alpine", "HostConfig": {}},
    {"Image": "screenbox:latest", "HostConfig": {"binds": ["/:/host"]}},
    {"Image": "screenbox:latest", "HostConfig": {"Mounts": [{"type": "bind", "Source": "/", "Target": "/h"}]}},
])
def test_proxy_create_policy_ignores_key_case(body):
    # Docker decodes JSON keys case-insensitively; the policy read only the canonical spelling.
    ok, _ = _proxy().check_request("POST", "/v1.52/containers/create?name=screenbox-w",
                                   json.dumps(body).encode())
    assert not ok


def test_proxy_exec_privileged_any_case():
    body = json.dumps({"Cmd": ["sh"], "privileged": True}).encode()
    assert not _proxy().check_request("POST", "/v1.52/containers/screenbox-w/exec", body)[0]


def test_proxy_refuses_volume_driver_options():
    p = _proxy()
    bind_root = json.dumps({"Name": "hostroot", "DriverOpts": {"type": "none", "o": "bind", "device": "/"}}).encode()
    assert not p.check_request("POST", "/v1.52/volumes/create", bind_root)[0]
    assert p.check_request("POST", "/v1.52/volumes/create", json.dumps({"Name": "screenbox-w-home"}).encode())[0]
    body = json.dumps({"Image": "screenbox:latest", "HostConfig": {"Mounts": [
        {"Type": "volume", "Source": "screenbox-x", "Target": "/h",
         "VolumeOptions": {"DriverConfig": {"Name": "local", "Options": {"o": "bind", "device": "/"}}}}]}}).encode()
    assert not p.check_request("POST", "/v1.52/containers/create?name=screenbox-w", body)[0]


def test_proxy_ports_only_on_loopback_and_desktop_networks():
    p = _proxy()
    open_port = json.dumps({"Image": "screenbox:latest", "HostConfig": {
        "PortBindings": {"5900/tcp": [{"HostIp": "0.0.0.0", "HostPort": "5900"}]}}}).encode()
    assert not p.check_request("POST", "/v1.52/containers/create?name=screenbox-w", open_port)[0]
    proxy_net = json.dumps({"Image": "screenbox:latest", "HostConfig": {"NetworkMode": "screenbox_docker-proxy"}}).encode()
    assert not p.check_request("POST", "/v1.52/containers/create?name=screenbox-w", proxy_net)[0]


def test_snapshot_is_not_saved_in_plaintext_when_encryption_fails(tmp_path):
    m, _ = _manager(tmp_path)
    m._desktops["work-1"] = DesktopInfo(desktop_id="work-1", state=DesktopState.RUNNING)
    d = FakeDocker()

    def run(cmd, *a, **kw):
        r = d(cmd, *a, **kw)
        if cmd[:2] == ["docker", "exec"] and "tar" in cmd:
            r.stdout = b"tar-bytes"
        return r
    with patch("subprocess.run", run), patch.object(DesktopManager, "_age_encrypt", return_value=None):
        assert m.snapshot("work-1") is None
    snaps = list(m.config.snapshot_dir("work-1").glob("snapshot-*")) if m.config.snapshot_dir("work-1").exists() else []
    assert snaps == []


def test_server_image_has_age():
    df = open(os.path.join(os.path.dirname(__file__), "..", "docker", "mcp", "Dockerfile")).read()
    assert re.search(r"apt-get install[^\n]*\\\n[^\n]*\bage\b", df) or " age " in df


@pytest.mark.parametrize("raw", [
    b'{"Image":"screenbox:latest","HostConfig":{"Privileged":true,"CapAdd":["SYS_ADMIN"]},"hostconfig":{}}',
    b'{"Image":"screenbox:latest","hostconfig":{},"HostConfig":{"Privileged":true}}',
    b'{"Image":"screenbox:latest","HostConfig":{"Privileged":false,"privileged":true}}',
    b'{"Image":"screenbox:latest","image":"alpine"}',
])
def test_proxy_refuses_keys_repeated_in_another_case(raw):
    # Docker reads the last of two keys that match case-insensitively; the policy read another.
    assert not _proxy().check_request("POST", "/v1.52/containers/create?name=screenbox-w", raw)[0]


def test_proxy_exec_refuses_repeated_keys():
    raw = b'{"Cmd":["sh"],"Privileged":false,"privileged":true}'
    assert not _proxy().check_request("POST", "/v1.52/containers/screenbox-w/exec", raw)[0]


# -- Desktop control, recordings and delete-data answer what really happened (0.17.3) ---------

def test_proxy_allows_pause_of_desktops_only():
    p = _proxy()
    assert p.check_request("POST", "/v1.52/containers/screenbox-work-1/pause", None)[0]
    assert p.check_request("POST", "/v1.52/containers/screenbox-work-1/unpause", None)[0]
    assert not p.check_request("POST", "/v1.52/containers/postgres/pause", None)[0]


def test_control_reports_an_action_that_did_not_happen(api):
    from screenbox import globals as g
    g.manager.pause.return_value = False
    status, body = _post(api, "/api/desktop/control", {"id": "work-1", "action": "pause"})
    assert status == 409 and "Could not pause" in body["error"] and body["state"] == "running"
    g.manager.pause.return_value = True
    status, body = _post(api, "/api/desktop/control", {"id": "work-1", "action": "pause"})
    assert status == 200 and body["ok"]


def test_recordings_are_listed_from_the_desktops_data_folder(api, tmp_path):
    from screenbox import globals as g
    g.manager.config.base_dir = tmp_path
    rec = tmp_path / "desktops" / "work-1" / "recordings"
    rec.mkdir(parents=True)
    (rec / "2026-12-18_10-00-00.mp4").write_bytes(b"x" * 10)
    req = _Req(None); req.query_params = {"id": "work-1"}
    resp = asyncio.run(api[("/api/desktop/recordings", "GET")](req))
    assert [r["file"] for r in json.loads(resp.body)] == ["2026-12-18_10-00-00.mp4"]
    req.query_params = {"id": "../../etc"}
    assert asyncio.run(api[("/api/desktop/recordings", "GET")](req)).status_code == 400


def test_delete_data_refused_is_a_conflict(api):
    from screenbox import globals as g
    from screenbox.manager import DestroyRefused
    g.manager.delete_data.side_effect = DestroyRefused("at most 2 destroys per minute")
    status, body = _post(api, "/api/desktop/delete-data", {"id": "work-1"})
    assert status == 409 and body["deleted"] is False


def test_proxy_lets_delete_data_remove_only_desktop_home_volumes():
    p = _proxy()
    assert p.check_request("DELETE", "/v1.52/volumes/screenbox-work-1-home", None)[0]
    assert p.check_request("DELETE", "/v1.52/volumes/screenbox-work-1-home?force=1", None)[0]
    assert not p.check_request("DELETE", "/v1.52/volumes/screenbox_screenbox-data", None)[0]
    assert not p.check_request("DELETE", "/v1.52/volumes/postgres-data", None)[0]
