"""desktop_file upload behind the docker socket proxy.

The proxy refuses `docker cp -` (archive upload) and exec with stdin, which made 21 of 24
uploads fail. Plain exec with arguments passes, so the file goes in as base64 chunks.
"""

import base64
from types import SimpleNamespace

from screenbox.manager import EXEC_CHUNK, upload_by_exec


def fake_run(record):
    def run(cmd, **kw):
        record.append(cmd)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    return run


def test_chunks_fit_the_argument_limit_and_rebuild_the_file():
    data = bytes(range(256)) * 700  # 179 200 bytes: four chunks
    calls = []
    assert upload_by_exec("screenbox-x", "/home/screenbox/up/f.bin", data, run=fake_run(calls))
    chunks = [c[-2] for c in calls if "base64 -d >> \"$2\"" in " ".join(c)]
    assert len(chunks) == -(-len(data) // EXEC_CHUNK)
    assert all(len(c) < 131072 for c in chunks)
    assert b"".join(base64.b64decode(c) for c in chunks) == data
    flat = [" ".join(c) for c in calls]
    assert any("mv -f" in f for f in flat)
    assert all(c[:2] == ["docker", "exec"] for c in calls)


def test_upload_runs_as_the_desktop_user_not_root():
    # As root, a symlink planted at <path>.sbupload made root write into any file.
    calls = []
    assert upload_by_exec("screenbox-x", "/home/screenbox/f.txt", b"abc", run=fake_run(calls))
    for c in calls:
        assert c[2:4] == ["-u", "screenbox"], c[:5]
        assert "chown" not in " ".join(c)


def test_empty_file():
    calls = []
    assert upload_by_exec("screenbox-x", "/tmp/empty.txt", b"", run=fake_run(calls))
    assert any("mv -f" in " ".join(c) for c in calls)


def test_a_failed_chunk_fails_the_upload():
    def run(cmd, **kw):
        bad = "base64 -d" in " ".join(cmd)
        return SimpleNamespace(returncode=1 if bad else 0, stdout=b"", stderr=b"no space")
    assert upload_by_exec("screenbox-x", "/tmp/f.txt", b"abc", run=run) is False


def test_path_goes_as_an_argument_not_into_the_script():
    calls = []
    upload_by_exec("screenbox-x", "/tmp/a b;rm -rf ~.txt", b"x", run=fake_run(calls))
    for c in calls:
        script = c[c.index("-c") + 1]
        assert "rm -rf" not in script


def test_file_upload_makes_the_folder_as_the_desktop_user(tmp_path):
    # A folder made by root first left the user (and so the upload) unable to write into it.
    from unittest.mock import MagicMock, patch

    from screenbox.config import Config
    from screenbox.manager import DesktopInfo, DesktopManager, DesktopState
    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")), \
         patch.object(DesktopManager, "_start_sync_loop"):
        m = DesktopManager(Config(base_dir=str(tmp_path)))
    m._desktops["w1"] = DesktopInfo(desktop_id="w1", state=DesktopState.RUNNING)
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        refused = cmd[:2] == ["docker", "cp"]
        return SimpleNamespace(returncode=1 if refused else 0, stdout=b"", stderr=b"refused")
    with patch("subprocess.run", run),          patch("screenbox.manager.upload_by_exec", lambda *a, **k: run(["docker", "exec", "-u", "screenbox"]) and True):
        assert m.file_upload("w1", "/home/screenbox/new/f.txt", b"abc")
    as_root = [c for c in calls if c[:4] == ["docker", "exec", "-u", "root"]]
    assert as_root == [], as_root


def test_upload_tar_extracts_as_the_desktop_user(tmp_path):
    # As root, with `chown -R` on any dest_dir, an archive could take over /etc.
    from unittest.mock import MagicMock, patch

    from screenbox.config import Config
    from screenbox.manager import DesktopInfo, DesktopManager, DesktopState
    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")), \
         patch.object(DesktopManager, "_start_sync_loop"):
        m = DesktopManager(Config(base_dir=str(tmp_path)))
    m._desktops["w1"] = DesktopInfo(desktop_id="w1", state=DesktopState.RUNNING)
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    with patch("subprocess.run", run), \
         patch("screenbox.manager.upload_by_exec", lambda c, p, d, run=None: calls.append(["upload", c, p]) or True):
        assert m.file_upload_tar("w1", b"tgz", "/home/screenbox/proj")
    flat = [" ".join(map(str, c)) for c in calls]
    assert not any("-u root" in f for f in flat), flat
    assert not any("chown" in f for f in flat), flat
    assert any(" tar " in f" {f} " and "-u screenbox" in f for f in flat), flat
