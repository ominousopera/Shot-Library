"""The user's Vimeo cookie: an optional way in for Vimeo videos that yt-dlp gets only after a sign-in.

The user sets it with `uv run python -m tools.vimeo_cookie set` (the value of the `vimeo` cookie from their own
browser). It lives in vimeo-cookie.txt in the data folder, in the Netscape format yt-dlp reads, readable by the user
only (0600 from the moment the file is created). Nothing here prints, logs or returns the value.

It is used only for yt-dlp runs on Vimeo (still frames, frame sheets, the downloader's probe and download), and
only after Vimeo refused a video without a sign-in: then one more run goes with a copy of the file. Each run gets
its own copy (yt-dlp writes cookies back into the file it was given), 0600, deleted right after the run. Never for
YouTube, archive.org or any other site; the server's own requests to Vimeo (oEmbed, covers) go without it.
"""

from __future__ import annotations

import os
import re
import stat
import time
from pathlib import Path

FILE = "vimeo-cookie.txt"
COPY = "vimeo-cookie.txt"           # the per-run copy, in the run's own temporary folder
# Where the runs' temporary folders are, in the data folder: frames (server/frames.py, DIR/WORK, any name) and the
# downloader (server/downloader.py, downloads/COOKIE_PREFIX*). A crash can leave a copy there until the next start.
RUN_DIRS = (("board_frames/.work", ""), ("downloads", "cookie-"))
NAME = "vimeo"                      # the cookie Vimeo keeps a sign-in in
DOMAIN = ".vimeo.com"
LIFETIME = 365 * 24 * 3600          # the expiry written into the file; Vimeo ends the sign-in itself when it wants
MAX_FILE = 16 * 1024
# Visible ASCII without spaces, quotes, commas, semicolons and backslashes: a value that cannot break the file's
# line or smuggle in another cookie.
VALUE_RE = re.compile(r"[!#-&(-+\--:<-\[\]-_a-~]{16,4096}")
HEADER = "# Netscape HTTP Cookie File\n# Written by tools.vimeo_cookie. Don't share this file: it signs in to Vimeo as you.\n"
# Cookie values in text: a "Cookie:" header, a "cookies" field of a yt-dlp answer, a vimeo=... pair.
TEXT_RE = re.compile(r"(?i)(\bcookies?\b[\"']?\s*[:=]\s*[\"']?|\bvimeo=)[^\s\"',;]+")


def path(data_dir: Path) -> Path:
    return Path(data_dir) / FILE


def valid(value: str) -> bool:
    return isinstance(value, str) and VALUE_RE.fullmatch(value) is not None


def write(data_dir: Path, value: str, now: float | None = None) -> Path:
    """Writes the cookie file at once and atomically: a temporary file created with 0600 in the same folder, then
    renamed over the old one. ValueError for a value VALUE_RE does not take."""
    if not valid(value):
        raise ValueError("bad cookie value")
    target = path(data_dir)
    tmp = target.with_name(f".{FILE}.{os.getpid()}.tmp")
    expires = int((now if now is not None else time.time()) + LIFETIME)
    text = HEADER + "\t".join((DOMAIN, "TRUE", "/", "TRUE", str(expires), NAME, value)) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def set_at(data_dir: Path) -> float | None:
    """When the cookie file was written (seconds since the epoch), or None if there is none. A link or anything
    other than a plain file does not count. The file is not read."""
    try:
        st = os.lstat(path(data_dir))
    except OSError:
        return None
    return st.st_mtime if stat.S_ISREG(st.st_mode) else None


def remove(data_dir: Path) -> bool:
    """Deletes the cookie file and the per-run copies a crash left behind; False if there was no cookie file."""
    for base, prefix in RUN_DIRS:
        root = Path(data_dir) / base
        try:
            if root.is_symlink() or not root.is_dir():
                continue
            runs = [d for d in root.iterdir() if d.name.startswith(prefix) and not d.is_symlink() and d.is_dir()]
        except OSError:
            continue
        for d in runs:
            try:
                if stat.S_ISREG(os.lstat(d / COPY).st_mode):
                    (d / COPY).unlink()
            except OSError:
                pass
    p = path(data_dir)
    try:
        if not stat.S_ISREG(os.lstat(p).st_mode):
            return False
        p.unlink()
    except FileNotFoundError:
        return False
    return True


def copy_to(data_dir: Path, folder: Path) -> Path | None:
    """A copy of the cookie file for one yt-dlp run, in folder (the run's own temporary folder), 0600 from creation.
    None if there is no cookie file (or it can't be read, or is not a plain file). The caller deletes the copy."""
    if set_at(data_dir) is None:
        return None
    try:
        fd = os.open(path(data_dir), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            body = f.read(MAX_FILE + 1)
    except OSError:
        return None
    if not body or len(body) > MAX_FILE:
        return None
    dst = Path(folder) / COPY
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(body)
    return dst


def drop(copy: Path | None) -> None:
    if copy is not None:
        Path(copy).unlink(missing_ok=True)


def strip(obj):
    """A yt-dlp answer without cookies: every "cookies" field and every Cookie header removed, at any depth."""
    if isinstance(obj, dict):
        return {k: strip(v) for k, v in obj.items()
                if not (isinstance(k, str) and k.lower() in ("cookies", "cookie"))}
    if isinstance(obj, list):
        return [strip(v) for v in obj]
    return obj


def scrub(text: str) -> str:
    """Text for a log line or an error with any cookie value cut out."""
    return TEXT_RE.sub(lambda m: m.group(1) + "<hidden>", text)
