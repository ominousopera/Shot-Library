"""Shared by the film copy and the library backup: copying with a check, drive checks, time estimates,
writing to settings.local.toml.

The check is a real one: the copy is read back from the drive bypassing the memory cache (F_NOCACHE), after
the drive's own cache is flushed (F_FULLFSYNC). Otherwise macOS would hand the check what it has just written
from memory, and a bad write would pass.
"""

from __future__ import annotations

import errno
import fcntl
import functools
import hashlib
import json
import os
import plistlib
import re
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
KEEP_LOGS = 20              # logs kept per command in data/logs; older ones are deleted
CHUNK = 8 * 2**20
SKIP_FILES = {".DS_Store", ".localized", "Icon\r"}   # macOS housekeeping files (also ._name)
PART_SUFFIX = ".part"

# Speeds for time estimates, bytes/s (write, read), and the cost of one file, s. A common portable external hard
# drive writes and reads 100–130 MB/s, slower towards the end of the disk; an external USB-C SSD 400–900 MB/s.
# The low values are used so the estimate does not promise too much.
SPEED = {"hdd": (100e6, 120e6, 0.004), "ssd": (400e6, 500e6, 0.0005)}


class Stop(Exception):
    """User-facing error: the text says what happened and what to do."""


# --- drive and settings errors ------------------------------------------------------------------

def disk_problem(e: OSError) -> tuple[str, str]:
    """(what happened, what to do) for a drive or file error: no traceback and no error numbers."""
    path = str(e.filename) if e.filename else ""
    at = f": {path}" if path else ""
    if e.errno == errno.ENOSPC:
        return f"There's no space left on the drive{at}.", "Free up space"
    if e.errno == errno.EPERM and Path(os.path.abspath(path or "/")).parts[1:2] == ("Volumes",):
        # This is how macOS refuses an app without access to an external drive: file permissions play no part.
        return (f"macOS doesn't let this app read or write {path}.",
                "Open System Settings → Privacy & Security → Files & Folders, find the app you run the command "
                "from (Terminal, or Claude if Claude runs it) and turn on Removable Volumes (Network Volumes for a "
                "network share)")
    if e.errno in (errno.EACCES, errno.EPERM):
        return (f"No permission to read or write {path or 'a file'}.",
                "Check the file's permissions in Finder (File > Get Info)")
    if e.errno == errno.EROFS:
        return f"The drive is read-only{at}.", "Use a drive you can write to"
    if e.errno in (errno.ENOENT, errno.ENOTDIR):
        return (f"{path or 'A file'} is gone: the drive may have been disconnected, or the file was moved or "
                "deleted.", "Connect the drive")
    if e.errno in (errno.EIO, errno.ENXIO, errno.ENODEV, errno.ETIMEDOUT):
        return f"The drive stopped responding{at}. It may have been disconnected.", "Connect the drive"
    return f"Disk error: {e.strerror or e}{at}.", "Check the drive"


def disk_error(e: OSError, what: str, state: str = "", resume: str = "") -> Stop:
    """Stop for a drive error: 'The backup stopped. <what happened> <state> <what to do>, then run the same
    command again<resume>.'"""
    problem, fix = disk_problem(e)
    return Stop(" ".join(x for x in (f"{what} stopped.", problem, state,
                                     f"{fix}, then run the same command again{resume}.") if x))


def on_disk_error(what: str, state: str = "", resume: str = ""):
    """Command wrapper: a drive or file error becomes a Stop with a clear message."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            try:
                return fn(*a, **kw)
            except OSError as e:
                raise disk_error(e, what, state, resume) from None
        return wrapper
    return deco


def load_settings():
    """Pipeline settings (pipeline.config): an error in settings.toml or settings.local.toml becomes a Stop
    with the file name and line where they are known, not a traceback."""
    from pipeline.config import SETTINGS_ERRORS, load_config, settings_message

    try:
        return load_config()
    except SETTINGS_ERRORS as e:
        raise Stop(settings_message(e)) from None


# --- texts ----------------------------------------------------------------------------

def gb(n: float) -> str:
    """Size for messages: 1.2 TB, 204 GB, 1.5 GB, 320 MB, 12 KB."""
    if n >= 1e12:
        return f"{n / 1e12:.1f} TB"
    if n >= 10e9:
        return f"{n / 1e9:.0f} GB"
    if n >= 1e9:
        return f"{n / 1e9:.1f} GB"
    if n >= 1e6:
        return f"{n / 1e6:.0f} MB"
    return f"{n / 1e3:.0f} KB"


def duration(sec: float) -> str:
    """Rough time for messages: about 1 h 10 min, about 25 min, under a minute."""
    if sec < 60:
        return "under a minute"
    m = round(sec / 60)
    if m < 60:
        return f"about {m} min"
    h, m = divmod(m, 60)
    m = round(m / 5) * 5
    if m == 60:
        h, m = h + 1, 0
    return f"about {h} h" + (f" {m} min" if m else "")


def files_word(n: int) -> str:
    return f"{n} file" if n == 1 else f"{n} files"


def estimate(total: int, count: int, kind: str, passes: int = 2) -> float:
    """Seconds to write and check (passes=2) or only to read (passes=1)."""
    write, read, per_file = SPEED.get(kind, SPEED["hdd"])
    t = total / read + count * per_file
    if passes == 2:
        t += total / write + count * per_file
    return t


class Progress:
    """Progress line in Terminal, rewritten in place. Writes nothing to a file or a pipe."""

    def __init__(self, what: str, total: int, count: int, passes: int = 1):
        """passes: how many times each byte is read (copy and check: 2). The screen shows the data size, not
        the sum of passes: otherwise a 112 MB copy would show "4 MB of 224 MB"."""
        self.what, self.total, self.count, self.passes = what, max(1, total), count, passes
        self.done = 0
        self.files = 0
        self.t0 = time.monotonic()
        self.last = 0.0
        self.tty = sys.stdout.isatty()

    def add(self, n: int) -> None:
        self.done += n
        now = time.monotonic()
        if self.tty and now - self.last > 0.5:
            self.last = now
            left = ""
            if self.done > 0 and now - self.t0 > 5:
                left = f", {duration((now - self.t0) * (self.total - self.done) / self.done)} left"
            sys.stdout.write(f"\r{self.what}: {gb(max(0, self.done) / self.passes)} of "
                             f"{gb(self.total / self.passes)}, {self.files} of {files_word(self.count)}{left}   ")
            sys.stdout.flush()

    def note(self, text: str) -> None:
        """A line about one file during progress: the progress line is cleared and the text goes on its own line."""
        self.close()
        print(text, file=sys.stderr)
        self.last = 0.0

    def file_done(self) -> None:
        self.files += 1
        self.add(0)

    def close(self) -> None:
        if self.tty:
            sys.stdout.write("\r" + " " * 100 + "\r")
            sys.stdout.flush()


# --- files ----------------------------------------------------------------------------

def skip_name(name: str) -> bool:
    return name in SKIP_FILES or name.startswith("._")


def part_path(dst: Path) -> Path:
    return dst.with_name(f".{dst.name}{PART_SUFFIX}")


def _nocache(f) -> None:
    try:
        fcntl.fcntl(f.fileno(), fcntl.F_NOCACHE, 1)
    except (OSError, AttributeError):
        pass


def full_sync(path: Path) -> None:
    """Flush everything the drive holds in its cache to the medium (F_FULLFSYNC flushes the whole drive cache,
    so one file on the drive is enough)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    except OSError:
        os.fsync(fd)
    finally:
        os.close(fd)


def hash_file(path: Path, progress: Progress | None = None) -> str:
    """sha256 of the file, read bypassing the memory cache."""
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        _nocache(f)
        while chunk := f.read(CHUNK):
            h.update(chunk)
            if progress:
                progress.add(len(chunk))
    return h.hexdigest()


def write_copy(src: Path, dst: Path, progress: Progress | None = None, sync: bool = True,
               expect: str | None = None, check: bool = False) -> str:
    """Copies src to a hidden dst.part, computing the source's sha256, and carries over the modification time.
    The file gets the name dst only once it is written in full. Returns the source's sha256.
    sync: flush the file to the medium at once (for large files; small ones are flushed in a batch).
    expect: the expected source checksum. On a mismatch dst is left alone and the partial copy is removed
    (restore: a file damaged in the backup neither replaces nor deletes the file on the Mac).
    check: read the partial copy back before it takes the name dst. If it reads back different from the
    source, dst is left alone, the partial copy is removed and the result is "" (restore: a copy written
    wrong never replaces the file on the Mac)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = part_path(dst)
    h = hashlib.sha256()
    st = src.stat()
    try:
        with open(src, "rb", buffering=0) as fi, open(tmp, "wb", buffering=0) as fo:
            _nocache(fi)
            _nocache(fo)
            while chunk := fi.read(CHUNK):
                h.update(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[fo.write(view):]
                if progress:
                    progress.add(len(chunk))
            if sync:
                try:
                    fcntl.fcntl(fo.fileno(), fcntl.F_FULLFSYNC)
                except OSError:
                    os.fsync(fo.fileno())
        if expect is not None and h.hexdigest() != expect:
            tmp.unlink(missing_ok=True)
            return h.hexdigest()
        if check and hash_file(tmp, progress) != h.hexdigest():
            tmp.unlink(missing_ok=True)
            return ""
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return h.hexdigest()


def clean_parts(root: Path) -> int:
    """Removes partial copies (.name.part) left in the destination folder by an earlier interrupted run."""
    n = 0
    if not root.is_dir():
        return 0
    for dirpath, _, names in os.walk(root):
        for name in names:
            if name.startswith(".") and name.endswith(PART_SUFFIX):
                (Path(dirpath) / name).unlink(missing_ok=True)
                n += 1
    return n


def read_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# --- drives ---------------------------------------------------------------------------

def volume_root(path: Path) -> Path | None:
    """/Volumes/NAME for a path on an external drive, otherwise None (a folder on the Mac itself)."""
    parts = Path(os.path.abspath(path)).parts
    if len(parts) >= 3 and parts[1] == "Volumes":
        return Path("/", "Volumes", parts[2])
    return None


def require_disk(path: Path) -> None:
    """The drive that holds path is connected. Otherwise a Stop with a clear message."""
    vol = volume_root(path)
    if vol is not None and not os.path.ismount(vol):
        raise Stop(f"The drive \"{vol.name}\" isn't connected: {vol} not found. Connect the drive and run the "
                   "command again.")


def require_folder(path: Path, what: str) -> None:
    """The path is a folder or does not exist yet; if a file sits in its place (or higher up), a Stop that says
    so, not "the drive is disconnected"."""
    p = Path(os.path.abspath(path))
    while not p.exists() and p != p.parent:
        p = p.parent
    if not p.is_dir():
        hint = "Check data_dir in settings.local.toml." if what == "data folder" else f"Choose a folder for the {what}."
        raise Stop(f"{p} is a file, not a folder. {hint}")


def disk_kind(path: Path) -> str:
    """ssd or hdd from diskutil's answer about the volume that holds path; unknown if diskutil doesn't answer or
    doesn't know (a disk image), and the time estimate then treats it as a hard drive. diskutil understands only
    the mount point, not a folder on the volume: for any folder it would say "hard drive"."""
    p = Path(os.path.abspath(path))
    while not p.exists() and p != p.parent:
        p = p.parent
    while not os.path.ismount(p) and p != p.parent:
        p = p.parent
    try:
        out = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", str(p)], capture_output=True, timeout=10).stdout
        info = plistlib.loads(out)
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError):
        return "unknown"
    if info.get("SolidState") is True:
        return "ssd"
    if info.get("SolidState") is False:
        return "hdd"
    return "unknown"


def kind_label(kind: str) -> str:
    """' (SSD)', ' (hard drive)' or nothing if the drive type is unknown."""
    return {"ssd": " (SSD)", "hdd": " (hard drive)"}.get(kind, "")


def free_bytes(path: Path) -> int:
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    st = os.statvfs(p)
    return st.f_bavail * st.f_frsize


def inside(a: Path, b: Path) -> bool:
    """a is b or lies inside b."""
    a, b = Path(os.path.realpath(a)), Path(os.path.realpath(b))
    return a == b or a.is_relative_to(b)


# --- service --------------------------------------------------------------------------

def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


HEALTH_BYTES = 256 * 1024     # a real /api/health answer is a few hundred bytes; the limit has a wide margin


def service_answer(port: int, nonce: str | None = None, films: bool = False,
                   timeout: float = 2) -> dict | None:
    """The GET /api/health answer on 127.0.0.1 if Shot Library is on the port (this copy or another), else None.
    films=True also asks the service to check the films folder (?films=1, tools.doctor). An answer over
    HEALTH_BYTES, not JSON, with thousands of nested brackets or not over HTTP means another program, not a
    traceback."""
    import http.client
    import urllib.request

    q = "&".join((["films=1"] if films else []) + ([f"nonce={nonce}"] if nonce else []))
    url = f"http://127.0.0.1:{port}/api/health" + (f"?{q}" if q else "")
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(HEALTH_BYTES + 1)
        d = json.loads(body) if len(body) <= HEALTH_BYTES else None
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return None
    return d if isinstance(d, dict) and d.get("service") == "shot-library" else None


def service_key(data_dir: Path) -> bytes | None:
    """The service key from its data folder (service.key, server/identity.py) or None."""
    try:
        text = (Path(data_dir) / "service.key").read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return bytes.fromhex(text) if re.fullmatch(r"[0-9a-f]{64}", text) else None


def signed(answer: dict, data_dir: Path, port: int, nonce: str) -> bool | None:
    """Whether the /api/health answer is signed with this data folder's key: True or False; None when there is
    nothing to check against (no key, no signature in the answer, or it is not a string). It is the same
    signature the bridge recognizes the service by (server/identity.py). Only port_proof is taken from the
    answer; the port and the nonce are our own."""
    import hmac

    from server.identity import port_proof

    key = service_key(data_dir)
    got = answer.get("port_proof")
    if key is None or not isinstance(got, str):
        return None
    want = port_proof(key, port, nonce)
    # compare_digest raises on a non-ASCII string; such a signature, or one of another length, just doesn't match.
    if len(got) != len(want) or not got.isascii():
        return False
    return hmac.compare_digest(got, want)


def new_nonce() -> str:
    import secrets

    return secrets.token_hex(16)


def listener(port: int) -> tuple[int, str] | None:
    """(pid, program name) of whatever listens on the port on this Mac (lsof), or None."""
    try:
        out = subprocess.run(["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-F", "pc"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    pid = None
    for line in out.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("c") and pid is not None:
            return pid, line[1:]
    return (pid, "") if pid is not None else None


def command_of(pid: int) -> str:
    try:
        return subprocess.run(["/bin/ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def is_server(pid: int) -> bool:
    """The process is a Shot Library server (python -m server serve)."""
    return "-m server serve" in command_of(pid)


def program_name(found: tuple[int, str] | None) -> str:
    """' (python3.13, pid 4242)' for a message, or nothing."""
    if not found:
        return ""
    pid, name = found
    return f" ({name}, pid {pid})" if name else f" (pid {pid})"


def port_owner(port: int, data_dir: Path) -> tuple[str, str]:
    """Who is on the service port: free (nobody); service (our service: it answers with the signature of its
    data folder's key, or it is still starting: the port is taken, and it starts answering after reading the
    index); other-service (Shot Library with another key, that is, another data folder); program (some other
    program). The second item is ' (name, pid N)' for a message.
    A doubt is settled in favor of "our service": then the command refuses instead of touching live data."""
    if not port_open(port):
        return "free", ""
    nonce = new_nonce()
    answer = service_answer(port, nonce)
    found = listener(port)
    if answer is not None:
        if signed(answer, data_dir, port, nonce) is not False:
            return "service", ""          # signature matched or can't be checked (no key, no signature): treat as ours
        return "other-service", program_name(found)
    if found and is_server(found[0]):
        return "service", ""              # starting: the port is taken, the index is still being read
    return "program", program_name(found)


def holders(paths: list[Path]) -> list[str]:
    """Processes that have these files open (lsof): "python (pid 123)"."""
    files = [str(p) for p in paths if p.exists()]
    if not files:
        return []
    try:
        out = subprocess.run(["/usr/sbin/lsof", "-F", "pc", "--", *files], capture_output=True, text=True,
                             timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found, pid = [], None
    for line in out.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("c") and pid and int(pid) != os.getpid():
            found.append(f"{line[1:]} (pid {pid})")
    return sorted(set(found))


# --- settings.local.toml -------------------------------------------------------------

def set_local(key: str, value: str, path: Path) -> None:
    """Writes key = "value" into the personal settings file: replaces the line with this key before the first
    table, or adds it. The rest of the file stays as it is. The file is checked after the change."""
    text = path.read_text(encoding="utf-8") if path.exists() else (
        "# Personal settings for this Mac, on top of settings.toml. Not tracked by git.\n")
    line = f"{key} = {json.dumps(value, ensure_ascii=False)}"
    lines = text.splitlines()
    head_end = next((i for i, s in enumerate(lines) if s.lstrip().startswith("[")), len(lines))
    pat = re.compile(rf"^\s*{re.escape(key)}\s*=")
    for i in range(head_end):
        if pat.match(lines[i]):
            lines[i] = line
            break
    else:
        lines.insert(head_end, line)
    new = "\n".join(lines) + "\n"
    if tomllib.loads(new).get(key) != value:
        raise Stop(f"Couldn't write {key} to {path}. Check the file by hand.")
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, path)


def ask(prompt: str, answer: str | None = None, out=print) -> bool:
    """Explicit confirmation: the user types yes. Without Terminal it is a refusal, with a line saying so."""
    if answer is None:
        if not sys.stdin.isatty():
            out(f"{prompt.strip()} No answer: the command isn't running in Terminal, so it can't ask. Run it in "
                "Terminal, or add --yes to confirm without the question.")
            return False
        try:
            answer = input(prompt)
        except EOFError:
            return False
    return answer.strip().lower() == "yes"
