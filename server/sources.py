"""Where a film's file is: found by content, not by name.

The index remembers the file's path, size and modification time at processing, and the pipeline
computed its sha256 (the film hash) at the same time. After a move to another drive or a copy through a
sync tool the name may be in another Unicode normalization and the modification time different.
So the file is looked for like this:

1. The file at the index path with the same size and modification time: this is the very file
   whose hash was computed at processing. Nothing is read. This is the usual case.
2. Otherwise a file whose sha256 is already computed (data/source-hashes.json) and matches the film
   hash, if its size and time have not changed since.
3. Otherwise files of the same size in the films folder whose hash is not computed yet. The hash is
   computed once and remembered. A small file (up to INLINE_BYTES) is hashed right in the request,
   a large one in the background: the request gets "the file is being checked, try later", and when
   the server starts, checking of all index films begins by itself (check_all).

Cutting from a file whose hash does not match the film hash is not allowed. The films folder is only
read; hidden and system folders (names starting with a dot, @ or #) are not scanned, while a file
may have any name, including one starting with a dot, @ or #.
The hash file lives in data/, not in user.db and not in the index: the index is replaced whole,
and a file's hash does not depend on the index build.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .config import drive_offline

log = logging.getLogger("server.sources")

STORE_VERSION = 1
INLINE_BYTES = 64 * 2**20   # files up to this size are checked right in the request
SKIP_PREFIXES = (".", "@", "#")   # hidden and system folders of macOS and NAS drives (.Trashes, @eaDir, #recycle)
SKIP_FILES = {".DS_Store", ".localized", "Icon\r"}   # and macOS system files (also ._name)


class SourceError(Exception):
    """code: films_offline (no films folder: the external drive is not connected), films_folder_missing (no films
    folder, and it isn't on a disconnected drive: a typo in films_dir or a moved folder), films_no_access (macOS
    does not let this process list the films folder), source_missing (no file of the same size), source_changed
    (there is one, with different content), source_checking (the hash is still being computed)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Want:
    """What to look for: a film by its index record."""
    file_hash: str
    size: int
    path: str = ""          # relative to the films folder, as at processing
    mtime_ns: int = -1


def sha256_file(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def name_problem(rel: str) -> str | None:
    """What is wrong with a path that should name a file inside the films folder, as a phrase for a message ("is an
    absolute path"), or None for a plain relative path: parts separated by /, none of them empty, "." or "..", no
    backslash and no NUL. films.csv is edited by hand, so a name from it is checked before it becomes a path."""
    if not rel:
        return "is empty"
    if "\x00" in rel:
        return "has a NUL character in it"
    if "\\" in rel:
        return "has a backslash (\\) in it, and folders are separated by /"
    if rel.startswith("/"):
        return "is an absolute path"
    parts = rel.split("/")
    if ".." in parts:
        return "goes up a folder with .."
    if any(p in ("", ".") for p in parts):
        return "has an empty or . part between slashes"
    return None


def find_inside(root: Path, rel: str) -> tuple[Path | None, str]:
    """The regular file at rel inside root and "", or None and why not: "name" (name_problem refuses rel), "link" (a
    symbolic link on the way, to a file or a folder: links aren't followed, so no name leads out of root), "outside"
    (it resolves outside root all the same) or "missing". rel is a films.csv name or an index path, relative to
    root with / between folders. A part that isn't there as written is looked for by listing its folder and
    comparing names in NFC: macOS may store Cyrillic in another Unicode normalization than films.csv or the index
    has, and a copy to another drive may change it. PermissionError goes to the caller: macOS doesn't let this
    process list the folder (stat works without the permission, a listing does not). Any other OSError, such as a
    drive disconnected on the way, counts as missing."""
    if name_problem(rel) is not None:
        return None, "name"
    parts = rel.split("/")
    path = root
    try:
        for i, part in enumerate(parts):
            step = path / part
            try:
                st = step.lstat()
            except FileNotFoundError:
                want = unicodedata.normalize("NFC", part)
                step = next((p for p in path.iterdir() if unicodedata.normalize("NFC", p.name) == want), None)
                if step is None:
                    return None, "missing"
                st = step.lstat()
            if stat.S_ISLNK(st.st_mode):
                return None, "link"
            if not (stat.S_ISREG(st.st_mode) if i == len(parts) - 1 else stat.S_ISDIR(st.st_mode)):
                return None, "missing"
            path = step
        if not path.resolve().is_relative_to(root.resolve()):
            return None, "outside"
    except PermissionError:
        raise
    except OSError:
        return None, "missing"
    return path, ""


class Sources:
    def __init__(self, films_dir: Path, store: Path, hasher=sha256_file):
        self.films_dir = films_dir
        self.store = store
        self.hasher = hasher
        self.lock = threading.Lock()
        self.wake = threading.Condition(self.lock)
        self.known: dict[str, dict] = self._load()   # path -> {size, mtime_ns, sha256}
        self.queue: list[str] = []                   # paths waiting for a hash; the first is hashed first
        self.busy: str | None = None
        self.failed: set[str] = set()
        self.worker: threading.Thread | None = None

    # --- hash file -------------------------------------------------------------------

    def _load(self) -> dict[str, dict]:
        return load_store(self.store)

    def _save(self, rel: str | None = None) -> None:
        """Writes the hash file. rel: which record changed; the others are taken from the file on disk,
        so as not to overwrite records the move command (tools.films) added while the server was not running."""
        if rel is not None:
            disk = self._load()
            disk[rel] = self.known[rel]
            self.known = {**self.known, **disk}
        write_store(self.store, self.known)

    # --- folder --------------------------------------------------------------------

    def _inside(self, path: Path) -> bool:
        try:
            return path.resolve().is_relative_to(self.films_dir.resolve())
        except OSError:
            return False

    def scan(self, sizes: set[int] | None = None) -> dict[int, list[str]]:
        """Files of the films folder by size: size -> paths relative to the folder. sizes: only these."""
        out: dict[int, list[str]] = {}
        root = self.films_dir
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(SKIP_PREFIXES))
            for name in sorted(filenames):
                # Among files only macOS system files are skipped. A film may be called
                # "#reel-2.mp4", and it must still be found after a move.
                if name in SKIP_FILES or name.startswith("._"):
                    continue
                p = Path(dirpath) / name
                try:
                    if p.is_symlink():
                        continue
                    st = p.stat()
                except OSError:
                    continue
                if sizes is not None and st.st_size not in sizes:
                    continue
                out.setdefault(st.st_size, []).append(str(p.relative_to(root)))
        return out

    def _stat(self, rel: str) -> os.stat_result | None:
        try:
            p = self.films_dir / rel
            return p.stat() if p.is_file() and not p.is_symlink() else None
        except OSError:
            return None

    def _indexed(self, want: Want) -> str | None:
        """The index path, if the file there has the same size and time (allowing for name normalization).
        PermissionError: as in _old_path."""
        path = self._old_path(want)
        if path is None:
            return None
        try:
            st = path.stat()
        except PermissionError:
            raise
        except OSError:
            return None       # the file went away, or the drive was disconnected, after _old_path saw it
        if st.st_size == want.size and st.st_mtime_ns == want.mtime_ns:
            return str(path.relative_to(self.films_dir))
        return None

    def _old_path(self, want: Want) -> Path | None:
        """The file at the index path, if it exists, by the rule films.csv names follow (find_inside: each part
        compared in NFC, no links, nothing outside the films folder). PermissionError: macOS does not let this
        process list the folder. Any other OSError, such as a drive disconnected during the listing, counts as
        "no file here"."""
        return find_inside(self.films_dir, want.path)[0] if want.path else None

    def _known_hash(self, rel: str, st: os.stat_result) -> str | None:
        rec = self.known.get(rel)
        if rec and rec["size"] == st.st_size and rec["mtime_ns"] == st.st_mtime_ns:
            return rec["sha256"]
        return None

    # --- lookup --------------------------------------------------------------------

    def online(self) -> bool:
        """The films folder is in place. If it is missing, most often the external drive is not connected."""
        try:
            return self.films_dir.is_dir()
        except OSError:
            return False

    def missing(self) -> str:
        """Error code for a missing films folder: films_offline if its drive isn't connected, films_folder_missing
        otherwise (the drive is connected or the folder is on the Mac: the path itself is wrong)."""
        return "films_offline" if drive_offline(self.films_dir) else "films_folder_missing"

    def access(self) -> str:
        """Whether this process can read the films folder (/api/health?films=1 for tools.doctor): folder_access."""
        return folder_access(self.films_dir)

    def locate(self, want: Want) -> Path:
        """Path to the film's file, or SourceError."""
        if not self.online():
            raise SourceError(self.missing())
        try:
            return self._locate(want)
        except PermissionError:
            raise SourceError("films_no_access") from None

    def _locate(self, want: Want) -> Path:
        rel = self._indexed(want)
        if rel is not None:
            return self.films_dir / rel
        cands = self.scan({want.size}).get(want.size, [])
        pending = []
        for rel in cands:
            st = self._stat(rel)
            if st is None or not self._inside(self.films_dir / rel):
                continue
            with self.lock:
                h = self._known_hash(rel, st)
            if h is None and st.st_size <= INLINE_BYTES:
                h = self._hash_now(rel, st)
            if h == want.file_hash:
                return self.films_dir / rel
            if h is None:
                pending.append(rel)
        if pending:
            self._enqueue(pending, front=True)
            raise SourceError("source_checking")
        if not self.online():
            raise SourceError(self.missing())   # the drive was disconnected during the search
        # No file has the same content. If a file is at the index path, it was replaced or
        # changed; otherwise the film is simply not in the folder.
        raise SourceError("source_changed" if self._old_path(want) is not None else "source_missing")

    def _hash_now(self, rel: str, st: os.stat_result) -> str | None:
        try:
            h = self.hasher(self.films_dir / rel)
        except OSError as e:
            log.error("could not read %s: %s", rel, e)
            return None
        st2 = self._stat(rel)
        if st2 is None or (st2.st_size, st2.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            return None   # the file changed while it was read (still being copied)
        with self.lock:
            self.known[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": h}
            try:
                self._save(rel)
            except OSError as e:
                # The hash stays in memory and the film is found; it is read again only after a restart. A data
                # folder that can't be written to must not look like a films folder macOS doesn't let us read.
                log.warning("the film hashes weren't saved: %s", e.strerror or type(e).__name__)
        return h

    # --- background check ------------------------------------------------------------

    def check_all(self, films: list[dict]) -> None:
        """Queues the files that will have to be read to find the index films.
        films: index records (file_hash, file_size, path, file_mtime_ns)."""
        wants = [want_of(f) for f in films]
        try:
            todo = [w for w in wants if self._indexed(w) is None]
        except PermissionError as e:
            # Nothing can be checked without the permission. A cut says so (films_no_access) and looks again.
            log.warning("films can't be checked: macOS doesn't let the service read the films folder (%s)", e)
            return
        if not todo:
            return
        by_size = self.scan({w.size for w in todo})
        paths = []
        for w in todo:
            for rel in by_size.get(w.size, []):
                st = self._stat(rel)
                with self.lock:
                    if st is not None and self._known_hash(rel, st) is None:
                        paths.append(rel)
        if paths:
            log.info("checking films: %d files to read in full", len(paths))
            self._enqueue(paths)

    def _enqueue(self, paths: list[str], front: bool = False) -> None:
        with self.lock:
            for rel in paths:
                if front:
                    self.failed.discard(rel)   # a request retries what could not be read
                if rel == self.busy or rel in self.failed:
                    continue
                if rel in self.queue:
                    if not front:
                        continue
                    self.queue.remove(rel)
                if front:
                    self.queue.insert(0, rel)
                else:
                    self.queue.append(rel)
            if self.worker is None or not self.worker.is_alive():
                self.worker = threading.Thread(target=self._run, name="sources", daemon=True)
                self.worker.start()
            self.wake.notify_all()

    def _run(self) -> None:
        while True:
            with self.lock:
                if not self.queue:
                    self.busy = None
                    self.wake.notify_all()
                    return
                rel = self.busy = self.queue.pop(0)
            st = self._stat(rel)
            if st is None:
                continue
            with self.lock:
                if self._known_hash(rel, st) is not None:
                    continue
            if self._hash_now(rel, st) is None:
                with self.lock:
                    self.failed.add(rel)   # unreadable or changed: retried on the next request
            else:
                log.info("checked %s", rel)

    def wait(self, timeout: float | None = None) -> bool:
        """Waits until the queue is empty. True: it is empty."""
        with self.lock:
            return self.wake.wait_for(lambda: not self.queue and self.busy is None, timeout)

    def status(self) -> dict:
        with self.lock:
            return {"queued": len(self.queue) + (self.busy is not None), "hashed": len(self.known)}


def load_store(store: Path) -> dict[str, dict]:
    try:
        d = json.loads(store.read_text())
    except (OSError, ValueError):
        return {}
    # The file is damaged or foreign ([] or null instead of a dict): start empty, hashes will be computed again.
    if not isinstance(d, dict) or d.get("version") != STORE_VERSION or not isinstance(d.get("files"), dict):
        return {}
    return {k: v for k, v in d["files"].items()
            if isinstance(v, dict) and {"size", "mtime_ns", "sha256"} <= v.keys()}


def folder_access(root: Path) -> str:
    """Whether this process can read the films folder: ok; offline: no folder (the drive is not connected);
    no_access: macOS does not allow reading (its switch in Files & Folders is off, or macOS asked again after
    Shot Library was installed anew); error: the drive does not respond. An is_dir check does not see this: without
    permission macOS allows stat but not listing the folder or reading a file (cutting then fails with
    "Operation not permitted"). The folder listing and one byte of the first file in it, or in the first
    subfolder with files, are read. Nothing is written. Used by the service (/api/health?films=1) and tools.doctor."""
    try:
        if not root.is_dir():
            return "offline"
        with os.scandir(root) as it:
            entries = sorted((e for e in it if not e.name.startswith(SKIP_PREFIXES)), key=lambda e: e.name)
        first = next((e for e in entries if e.is_file(follow_symlinks=False)), None)
        for d in entries if first is None else ():
            if d.is_dir(follow_symlinks=False):
                with os.scandir(d.path) as it:
                    first = next((e for e in it if not e.name.startswith(SKIP_PREFIXES)
                                  and e.is_file(follow_symlinks=False)), None)
                if first is not None:
                    break
        if first is not None:
            with open(first.path, "rb") as fh:
                fh.read(1)
    except PermissionError:
        return "no_access"
    except OSError:
        return "error"
    return "ok"


def write_store(store: Path, files: dict[str, dict]) -> None:
    store.parent.mkdir(parents=True, exist_ok=True)
    tmp = store.with_name(f"{store.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps({"version": STORE_VERSION, "files": files}, ensure_ascii=False, indent=0))
    os.replace(tmp, store)


def record(films_dir: Path, store: Path, entries: dict[str, str]) -> None:
    """Adds already checked files to the hash file: path relative to the films folder -> sha256.
    This way the server finds films on a new drive at once, without reading them again (Mac OS Extended stores
    the modification time to the second, so a copy is not recognized by its index record)."""
    files = load_store(store)
    for rel, sha in entries.items():
        st = (films_dir / rel).stat()
        files[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": sha}
    write_store(store, files)


def want_of(f: dict) -> Want:
    return Want(file_hash=f["file_hash"], size=f.get("file_size") or -1, path=f.get("path") or "",
                mtime_ns=f.get("file_mtime_ns") or -1)
