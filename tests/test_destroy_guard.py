"""Destroy safety: no bulk destroy, locked desktops stay, tests never adopt real desktops.

Background: on 2026-12-10 the teardown of tests/test_filesystem_api.py destroyed every live
desktop on the host, because the manager adopts all screenbox-* containers it finds and the
fixture destroyed everything the manager knew. These tests pin the three guards that make
that impossible. Docker is mocked; nothing here touches a real container.
"""
from unittest.mock import MagicMock, patch

import pytest

from screenbox.config import Config
from screenbox.manager import (DesktopInfo, DesktopManager, DesktopState,
                               DestroyRefused)

PS_OUTPUT = "\n".join(
    f"screenbox-{d}\tUp 2 hours\tid{d}\t" for d in ("work-1", "work-2", "work-3", "work-4", "work-5")
)


def _docker(stdout=""):
    return MagicMock(returncode=0, stdout=stdout, stderr="")


def _manager(tmp_path, adopt=True, stdout=PS_OUTPUT, **cfg):
    config = Config(base_dir=tmp_path)
    config._data["adopt_existing"] = adopt
    config._data.update(cfg)
    with patch("subprocess.run", return_value=_docker(stdout)), \
         patch.object(DesktopManager, "_start_sync_loop"), \
         patch.object(DesktopManager, "_get_container_ports", return_value={}):
        m = DesktopManager(config)
    for d in ("work-1", "work-2", "work-3", "work-4", "work-5"):
        m._desktops.setdefault(d, DesktopInfo(desktop_id=d, state=DesktopState.RUNNING))
    return m


def _removed(run_mock):
    return [c.args[0][-1] for c in run_mock.call_args_list
            if c.args and c.args[0][:2] == ["docker", "rm"]]


def test_bulk_destroy_stops_after_two(tmp_path):
    m = _manager(tmp_path)
    refused = 0
    with patch("subprocess.run", return_value=_docker()) as run:
        for d in ("work-1", "work-2", "work-3", "work-4", "work-5"):
            try:
                m.destroy(d)
            except DestroyRefused:
                refused += 1
    assert len(_removed(run)) == 2
    assert refused == 3


def test_rate_limit_resets_after_a_minute(tmp_path):
    m = _manager(tmp_path)
    with patch("subprocess.run", return_value=_docker()), patch("time.monotonic") as clock:
        clock.return_value = 1000.0
        m.destroy("work-1")
        m.destroy("work-2")
        clock.return_value = 1061.0
        assert m.destroy("work-3") is True


def test_locked_desktop_is_not_destroyed(tmp_path):
    m = _manager(tmp_path)
    m.protection_check = lambda did: did == "work-1"
    with patch("subprocess.run", return_value=_docker()) as run:
        with pytest.raises(DestroyRefused, match="locked"):
            m.destroy("work-1")
    assert _removed(run) == []


def test_locked_desktop_data_is_not_deleted(tmp_path):
    m = _manager(tmp_path)
    m.protection_check = lambda did: True
    with patch("subprocess.run", return_value=_docker()) as run:
        with pytest.raises(DestroyRefused):
            m.delete_data("work-1")
    assert not any(c.args[0][:3] == ["docker", "volume", "rm"] for c in run.call_args_list)


def test_broken_protection_check_fails_closed(tmp_path):
    m = _manager(tmp_path)
    def boom(did):
        raise RuntimeError("db gone")
    m.protection_check = boom
    with patch("subprocess.run", return_value=_docker()) as run:
        with pytest.raises(DestroyRefused):
            m.destroy("work-4")
    assert _removed(run) == []


def test_manager_without_adopt_ignores_existing_containers(tmp_path):
    config = Config(base_dir=tmp_path)
    config._data["adopt_existing"] = False
    with patch("subprocess.run", return_value=_docker(PS_OUTPUT)), \
         patch.object(DesktopManager, "_start_sync_loop"):
        m = DesktopManager(config)
    assert m._desktops == {}


def test_filesystem_fixture_does_not_adopt():
    """The fixture that caused the incident must build a non-adopting manager."""
    src = open(__file__.replace("test_destroy_guard.py", "test_filesystem_api.py")).read()
    assert "adopt_existing" in src and "False" in src
