"""Recording names from a desktop never reach the dashboard's HTML (third independent review)."""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dashboard"))
import rec_names  # noqa: E402

GOOD = "2026-12-11_23-59-01.mp4"


def test_only_real_recordings_are_listed(tmp_path):
    (tmp_path / GOOD).write_bytes(b"x")
    (tmp_path / "<img src=x onerror=alert(1)>.mp4").write_bytes(b"x")
    (tmp_path / "x'); fetch('api').mp4").write_bytes(b"x")
    os.symlink("/etc/passwd", tmp_path / "2026-12-11_00-00-00.mp4")
    assert [r["file"] for r in rec_names.list_recordings(str(tmp_path))] == [GOOD]


def test_stream_and_delete_refuse_links_and_other_names(tmp_path):
    (tmp_path / GOOD).write_bytes(b"x")
    os.symlink("/etc/passwd", tmp_path / "2026-12-11_00-00-00.mp4")
    assert rec_names.recording_path(str(tmp_path), GOOD)
    assert rec_names.recording_path(str(tmp_path), "2026-12-11_00-00-00.mp4") is None
    assert rec_names.recording_path(str(tmp_path), "../x.mp4") is None


def test_page_builds_the_list_without_html():
    js = open(os.path.join(os.path.dirname(__file__), "..", "dashboard", "static", "recordings.js")).read()
    body = js[js.index("const list = document.getElementById('rec-list')"):]
    body = body[:body.index("} catch(e)")]
    assert "innerHTML = recs.map" not in body
    assert not re.search(r"onclick=\"[^\"]*\$\{r\.file\}", body)
    assert "textContent" in body
