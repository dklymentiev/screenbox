"""Which files in a desktop's recordings folder the dashboard will touch.

The folder is writable from inside the desktop. Any *.mp4 name used to be listed and put into
the page's HTML, so a desktop could plant `<img src=x onerror=...>.mp4` and run script in the
admin's dashboard session. Only the recorder's own names pass (YYYY-MM-DD_HH-MM-SS.mp4), and
only regular files: a symlink would let the dashboard stream or delete any file it can reach.
"""
import os
import re
import stat

_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.mp4$")


def recording_path(rec_dir: str, name: str):
    """The full path of a real recording, or None."""
    if not name or not _NAME.match(name):
        return None
    path = os.path.join(rec_dir, name)
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return path if stat.S_ISREG(st.st_mode) else None


def list_recordings(rec_dir: str) -> list:
    out = []
    for name in sorted(os.listdir(rec_dir), reverse=True):
        path = recording_path(rec_dir, name)
        if path:
            st = os.lstat(path)
            out.append({"file": name, "size_mb": round(st.st_size / 1024 / 1024, 1), "created": st.st_mtime})
    return out
