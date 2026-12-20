"""Test a new external drive for fakes and defects: fill its free space with test files, read them back
and compare every byte.

  uv run python -m tools.disktest run /Volumes/FILMS       write, then read back and check (2 TB: about 10-12 h)
  uv run python -m tools.disktest run /Volumes/FILMS --keep    keep the test files after a good check
  uv run python -m tools.disktest write /Volumes/FILMS     only write; disconnect the drive, connect it, then:
  uv run python -m tools.disktest verify /Volumes/FILMS    read back and check the files already written
  uv run python -m tools.disktest remove /Volumes/FILMS    delete the test folder

A fake drive reports more space than it really has. Whatever is written past its real size is lost or
replaces what was written earlier. Only filling the drive and reading it back shows this.

Everything goes into one folder on the drive, ShotLibraryDiskTest. The rest of the drive isn't read or
touched, and some space is left free. The test refuses to fill the Mac's own disk or the project
folder: there it runs only with --size. If it stops (Ctrl+C, the cable came out), run the same
command again: writing continues where it stopped. After a good check the test files are deleted.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import os
import re
import secrets
import shlex
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from .common import (PROJECT, SPEED, Stop, disk_kind, duration, files_word, free_bytes, gb, inside, read_json,
                     require_disk, volume_root, write_json)

DIR_NAME = "ShotLibraryDiskTest"
STATE = "disktest.json"
VERSION = 1

SECTOR = 4096              # every sector carries its own tag: where it belongs (file and sector number)
BLOCK = 2**20              # data is generated in 1 MiB blocks, and losses are counted in them too
CHUNK = 8 * BLOCK          # one write or one read
FILE_SIZE = 2**30          # a 1 GiB test file: about 1860 files on 2 TB
RESERVE = 2 * 10**9        # left free on an external drive
BOOT_RESERVE = 20 * 10**9  # left free on the Mac's own disk (only with --size): the system needs space
MAX_READ_ERRORS = 20       # no point reading further: the drive is faulty, and each error costs seconds
MAX_REGIONS = 100          # bad places listed in the report

OURS = re.compile(r"^(\d{5}\.dat|disktest\.json|\.disktest\.json\.\d+\.tmp|\.DS_Store)$")
TAG = struct.Struct("<8sII")   # sector tag: run id, file number, sector number in the file
KEY = struct.Struct("<II")
SECTORS = BLOCK // SECTOR
ZERO = bytes(SECTOR)
ONES = b"\xff" * SECTOR

CMD = "uv run python -m tools.disktest"


def cmd(action: str, root: Path) -> str:
    return f"{CMD} {action} {shlex.quote(str(root))}"


def fname(i: int) -> str:
    return f"{i:05d}.dat"


def at(off: int) -> str:
    return f"{gb(off)} (byte {off:,})"


# --- data -----------------------------------------------------------------------------

def run_id(seed: bytes) -> bytes:
    return hashlib.sha256(seed).digest()[:8]


def pattern(seed: bytes, file_no: int, offset: int, length: int) -> bytearray:
    """Contents of file file_no: length bytes from offset (both multiples of BLOCK). Each block is a SHAKE-128
    stream from the seed, the file number and the block number: it doesn't compress and doesn't repeat within a
    file or across files. The first 16 bytes of each sector are replaced with a tag that shows whose data the
    drive returned. It is generated again for the check, so no hashes need storing. The buffer is allocated in
    full at once: growing a bytearray step by step on macOS inflates the process memory by hundreds of MB."""
    rid = run_id(seed)
    out = bytearray(length)
    for n, b in enumerate(range(offset // BLOCK, (offset + length) // BLOCK)):
        base = n * BLOCK
        out[base:base + BLOCK] = hashlib.shake_128(seed + KEY.pack(file_no, b)).digest(BLOCK)
        s0 = b * SECTORS
        for k in range(SECTORS):
            TAG.pack_into(out, base + k * SECTOR, rid, file_no, s0 + k)
    return out


# --- state ----------------------------------------------------------------------------

def file_len(st: dict, i: int) -> int:
    return min(st["file_size"], st["total"] - i * st["file_size"])


def load_state(folder: Path) -> dict | None:
    st = read_json(folder / STATE)
    try:
        ok = (st.get("version") == VERSION and len(bytes.fromhex(st["seed"])) == 16
              and all(isinstance(st.get(k), int) for k in ("file_size", "total", "files", "written"))
              and st["file_size"] % BLOCK == 0 and st["total"] % BLOCK == 0 and st["file_size"] > 0
              and st["files"] == -(-st["total"] // st["file_size"]) and 0 <= st["written"] <= st["files"])
    except (KeyError, TypeError, ValueError):
        ok = False
    return st if ok else None


def save_state(folder: Path, st: dict) -> None:
    write_json(folder / STATE, st)


def bytes_in(st: dict, count: int) -> int:
    return sum(file_len(st, i) for i in range(count))


def nocache(fd: int) -> None:
    """Bypass the macOS memory cache: what is written doesn't stay in memory, what is read comes from the drive."""
    try:
        import fcntl
        fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)
    except (OSError, AttributeError, ImportError):
        pass


def flush(fd: int) -> None:
    """Flush the drive's own cache to the medium too (F_FULLFSYNC), not only the system cache."""
    try:
        import fcntl
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    except (OSError, AttributeError, ImportError):
        os.fsync(fd)


# --- where the test may run -----------------------------------------------------------

def boot_disk(path: Path) -> bool:
    """path is on the Mac's startup disk (the system volume, the data volume or the home folder)."""
    dev = os.stat(path).st_dev
    for p in ("/", "/System/Volumes/Data", str(Path.home())):
        try:
            if os.stat(p).st_dev == dev:
                return True
        except OSError:
            pass
    return False


def check_place(root: Path, limited: bool, project: Path) -> int:
    """Whether the test may write here; returns how much space to leave free."""
    if inside(root, project) and not limited:
        raise Stop(f"{root} is inside the project folder. The disk test fills all free space, so here it runs only "
                   "with a size limit, for example --size 1G. To test a drive, give the drive's path, for example "
                   "/Volumes/FILMS.")
    if boot_disk(root):
        if not limited:
            raise Stop(f"{root} is on the Mac's own disk. The disk test fills all free space, so it runs only on an "
                       "external drive, for example /Volumes/FILMS. To try it on the Mac, limit it with --size, "
                       "for example --size 1G.")
        return BOOT_RESERVE
    return RESERVE


def open_root(path: Path) -> tuple[Path, Path]:
    root = Path(os.path.abspath(Path(path).expanduser()))
    require_disk(root)
    if not root.is_dir():
        raise Stop(f"Folder not found: {root}. Connect the drive and give its path, for example /Volumes/FILMS.")
    return root, root / DIR_NAME


def gone(root: Path) -> bool:
    """The drive is disconnected. A missing test folder on a connected drive is not a disconnect but data loss:
    a fake drive that overwrites its beginning damages the file system records too."""
    vol = volume_root(root)
    return not os.path.ismount(vol) if vol is not None else not root.is_dir()


def disconnected(root: Path, action: str) -> Stop:
    return Stop(f"The drive was disconnected. Connect it and run {cmd(action, root)} to continue. If it keeps "
                "dropping off, try another cable or USB port.")


# --- progress -------------------------------------------------------------------------

class Meter:
    """Progress line: how much is done, the speed over the last minute and an estimate from it. A shingled (SMR)
    drive can get several times slower during a long write: an estimate from the recent speed copes with that, one
    from the average would promise too much. In Terminal the line is rewritten in place; to a file it is written
    once every 5 minutes."""

    def __init__(self, what: str, total: int, done: int = 0, slow_note: bool = False):
        self.what, self.total, self.done, self.slow_note = what, max(1, total), done, slow_note
        self.t0 = self.tp = self.shown = time.monotonic()
        self.dp = done
        self.speed = 0.0
        self.peak = 0.0
        self.tty = sys.stdout.isatty()

    def add(self, n: int) -> None:
        self.done += n
        now = time.monotonic()
        if now - self.tp >= 2:
            inst = (self.done - self.dp) / (now - self.tp)
            a = min(1.0, (now - self.tp) / 60)
            self.speed = inst if not self.speed else self.speed + a * (inst - self.speed)
            if now - self.t0 > 60:
                self.peak = max(self.peak, self.speed)
            self.tp, self.dp = now, self.done
        if now - self.shown >= (1 if self.tty else 300):
            self.shown = now
            self.show()

    def line(self) -> str:
        s = f"{self.what}: {gb(self.done)} of {gb(self.total)} ({100 * self.done // self.total}%)"
        if self.speed > 0:
            s += f", {self.speed / 1e6:.0f} MB/s, {duration((self.total - self.done) / self.speed)} left"
            if self.slow_note and self.speed < 0.5 * self.peak:
                s += " (the drive slowed down: normal for long writes)"
        return s

    def show(self) -> None:
        if self.tty:
            sys.stdout.write("\r" + self.line().ljust(110))
        else:
            sys.stdout.write(self.line() + "\n")
        sys.stdout.flush()

    def close(self) -> None:
        if self.tty:
            sys.stdout.write("\r" + " " * 110 + "\r")
            sys.stdout.flush()


# --- writing --------------------------------------------------------------------------

class WriteFail(Exception):
    def __init__(self, file_no: int, offset: int, err: OSError):
        super().__init__(str(err))
        self.file_no, self.offset, self.err = file_no, offset, err


def write_file(folder: Path, st: dict, i: int, meter: Meter, pool: ThreadPoolExecutor) -> None:
    """One test file. The next chunk is generated in another thread while this one is written."""
    seed, n = bytes.fromhex(st["seed"]), file_len(st, i)
    off = 0
    try:
        fd = os.open(folder / fname(i), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    except OSError as e:
        raise WriteFail(i, 0, e) from e
    try:
        nocache(fd)
        fut = pool.submit(pattern, seed, i, 0, min(CHUNK, n))
        while off < n:
            data = fut.result()
            nxt = off + len(data)
            if nxt < n:
                fut = pool.submit(pattern, seed, i, nxt, min(CHUNK, n - nxt))
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            meter.add(len(data))
            off = nxt
        flush(fd)
    except OSError as e:
        raise WriteFail(i, off, e) from e
    finally:
        os.close(fd)


def new_plan(root: Path, size: int | None, reserve: int, file_size: int | None) -> dict:
    free = free_bytes(root)
    room = (free - reserve) // BLOCK * BLOCK
    if size is not None:
        if size > room:
            raise Stop(f"--size {gb(size)} is more than there's room for: {gb(free)} free, and {gb(reserve)} must "
                       "stay free. Choose a smaller size.")
        total = size // BLOCK * BLOCK
    else:
        total = room
    if total < BLOCK:
        raise Stop(f"Not enough free space for the test: {gb(free)} free, and {gb(reserve)} must stay free.")
    if file_size is None:
        file_size = FILE_SIZE if size is None else min(FILE_SIZE, max(BLOCK, total // 8 // BLOCK * BLOCK))
    return {"version": VERSION, "seed": secrets.token_hex(16), "file_size": file_size, "total": total,
            "files": -(-total // file_size), "written": 0, "limited": size is not None,
            "started": datetime.now().isoformat(timespec="seconds"), "path": str(root)}


def write(path: Path, size: int | None = None, *, out=print, project: Path = PROJECT,
          reserve: int | None = None, file_size: int | None = None, report_dir: Path | None = None,
          action: str = "write") -> int:
    """Writes the test files (or finishes an interrupted write). 0 means everything is written."""
    root, folder = open_root(path)
    st = load_state(folder) if folder.is_dir() else None
    if st is None:
        if folder.is_dir() and any(OURS.match(p.name) and p.name != ".DS_Store" for p in folder.iterdir()):
            raise Stop(f"{folder} has test files but its settings file {STATE} is missing or damaged, so they can't "
                       f"be checked. Delete them with {cmd('remove', root)} and start again.")
        keep_free = check_place(root, size is not None, project) if reserve is None else reserve
        st = new_plan(root, size, keep_free, file_size)
        kind = disk_kind(root)
        out(f"Disk test of {root} ({'SSD' if kind == 'ssd' else 'hard drive'}, {gb(free_bytes(root))} free): "
            f"writing {gb(st['total'])} in {files_word(st['files'])} to {DIR_NAME}, leaving {gb(keep_free)} free.")
        w, r, _ = SPEED.get(kind, SPEED["hdd"])
        took = st["total"] / w + (st["total"] / r if action == "run" else 0)
        out(f"{'Writing and checking' if action == 'run' else 'Writing'} will take {duration(took)}, maybe longer if "
            "the drive slows down. Keep it connected and the Mac awake. Ctrl+C stops the test; the same command "
            "continues it.")
        try:
            folder.mkdir(exist_ok=True)
            save_state(folder, st)
        except OSError as e:
            raise Stop(f"Can't write to {root}: {e.strerror or e}. If the drive is new, format it first "
                       "(docs/disk-and-start.md, step 1).") from e
    else:
        if size is not None and size // BLOCK * BLOCK != st["total"]:
            raise Stop(f"{folder} already has a disk test of {gb(st['total'])}. Continue it without --size, or delete "
                       f"it with {cmd('remove', root)} and start again.")
        keep_free = check_place(root, bool(st.get("limited")), project) if reserve is None else reserve
        if st["written"] == st["files"]:
            out(f"All {files_word(st['files'])} of the test are already written ({gb(st['total'])}).")
            return 0
        partial = sum((folder / fname(i)).stat().st_size for i in range(st["written"], st["files"])
                      if (folder / fname(i)).is_file())
        need = st["total"] - bytes_in(st, st["written"]) - partial
        free = free_bytes(root)
        if need + keep_free > free:
            raise Stop(f"Not enough free space to continue the test: {gb(need)} left to write, {gb(free)} free, and "
                       f"{gb(keep_free)} must stay free. Something else took space on the drive. Delete the test with "
                       f"{cmd('remove', root)} and start again.")
        out(f"Continuing the disk test in {folder}: {st['written']} of {files_word(st['files'])} written, "
            f"{gb(need)} left to write.")

    t0 = time.monotonic()
    meter = Meter("Writing", st["total"], bytes_in(st, st["written"]), slow_note=True)
    pool = ThreadPoolExecutor(1)
    try:
        for i in range(st["written"], st["files"]):
            write_file(folder, st, i, meter, pool)
            st["written"] = i + 1
            save_state(folder, st)
    except KeyboardInterrupt:
        meter.close()
        out(f"Stopped. On the drive: {st['written']} of {st['files']} test files, "
            f"{gb(bytes_in(st, st['written']))} in {folder}. To continue: {cmd(action, root)}  To delete them: "
            f"{cmd('remove', root)}")
        return 130
    except WriteFail as e:
        meter.close()
        if gone(root):
            raise disconnected(root, action) from None
        if e.err.errno in (errno.ENOSPC, errno.EDQUOT) and e.file_no == 0:
            raise Stop(f"The drive ran out of space before the first test file was written. Something else is "
                       f"writing to it. Delete the test with {cmd('remove', root)} and start again.") from None
        if e.err.errno in (errno.ENOSPC, errno.EDQUOT):
            # Space ran out earlier than planned (something else wrote to the drive): check what is written.
            (folder / fname(e.file_no)).unlink(missing_ok=True)
            st["files"], st["total"], st["written"] = e.file_no, e.file_no * st["file_size"], e.file_no
            save_state(folder, st)
            out(f"The drive filled up before the planned size, maybe something else wrote to it. The test goes on "
                f"with what's written: {gb(st['total'])}.")
            return 0
        name = fname(e.file_no)
        # A write error can come from the cable or the port too: as in the table in docs/disk-and-start.md, the
        # drive goes back to the seller only if it happens again.
        msg = (f"Disk test FAILED: write error in {name} at {at(e.offset)}: {e.err.strerror or e.err}. The drive or "
               "the cable is faulty. Connect the drive with another cable to another USB port. Delete the test files "
               f"({cmd('remove', root)}) and run the test again ({cmd('run', root)}). If it fails again, return the "
               "drive to the seller: don't put the films on it.")
        out(msg)
        write_report(report_dir, root, st, msg, [], time.monotonic() - t0, "Writing")
        return 1
    except OSError as e:   # writing the state file
        meter.close()
        if gone(root):
            raise disconnected(root, action) from None
        raise Stop(f"Couldn't write {folder / STATE}: {e.strerror or e}. The drive may be faulty. To continue: "
                   f"{cmd(action, root)}") from e
    finally:
        pool.shutdown(cancel_futures=True)
    meter.close()
    out(f"Written: {gb(st['total'])} in {files_word(st['files'])}, took {duration(time.monotonic() - t0)}.")
    return 0


# --- check ----------------------------------------------------------------------------

class Result:
    """Result of the check: how much matched, how much was lost and how, the first bad places. Constant memory."""

    def __init__(self):
        self.good = 0
        self.lost = {"moved": 0, "empty": 0, "missing": 0, "changed": 0, "unreadable": 0}
        self.files_bad: set[int] = set()
        self.regions: list[list] = []      # [file, from, to, kind, first offset, where it came from]
        self.more = 0
        self.errors: list[tuple[int, int, str]] = []

    @property
    def bad(self) -> int:
        return sum(self.lost.values())

    def add_bad(self, i: int, start: int, length: int, kind: str, first: int, source: str = "") -> None:
        self.lost[kind] += length
        self.files_bad.add(i)
        last = self.regions[-1] if self.regions else None
        if last and last[0] == i and last[2] == start and last[3] == kind:
            last[2] = start + length
        elif len(self.regions) < MAX_REGIONS:
            self.regions.append([i, start, start + length, kind, first, source])
        else:
            self.more += 1


def read_at(fd: int, offset: int, length: int) -> bytes:
    parts, got = [], 0
    while got < length:
        b = os.pread(fd, length - got, offset + got)
        if not b:
            break
        parts.append(b)
        got += len(b)
    return b"".join(parts)


def compare(res: Result, i: int, off: int, got: bytes, want: bytes) -> None:
    """A chunk didn't match: go through it block by block, find the first wrong byte and work out what the drive
    returned."""
    for b in range(0, len(want), BLOCK):
        w, g = want[b:b + BLOCK], got[b:b + BLOCK]
        if g == w:
            res.good += len(w)
            continue
        k = next(k for k in range(0, len(w), SECTOR) if g[k:k + SECTOR] != w[k:k + SECTOR])
        sec, ws = g[k:k + SECTOR], w[k:k + SECTOR]
        first = off + b + k + next((j for j in range(len(sec)) if sec[j] != ws[j]), len(sec))
        source = ""
        if len(sec) < SECTOR:
            kind = "missing"
        elif sec == ZERO or sec == ONES:
            kind = "empty"
        else:
            rid, f, s = TAG.unpack_from(sec)
            if rid == ws[:8] and (f, s) != TAG.unpack_from(ws)[1:]:
                # The whole sector came from elsewhere: the bad place starts at the sector, not after the tag.
                kind, source, first = "moved", f"{fname(f)} at {gb(s * SECTOR)}", off + b + k
            else:
                kind = "changed"
        res.add_bad(i, off + b, len(w), kind, first, source)


def check_file(root: Path, folder: Path, st: dict, i: int, res: Result, meter: Meter,
               pool: ThreadPoolExecutor) -> None:
    seed, n = bytes.fromhex(st["seed"]), file_len(st, i)
    try:
        fd = os.open(folder / fname(i), os.O_RDONLY)
    except FileNotFoundError:
        if gone(root):
            raise disconnected(root, "verify") from None
        res.add_bad(i, 0, n, "missing", 0)
        meter.add(n)
        return
    except OSError as e:
        if gone(root):
            raise disconnected(root, "verify") from None
        res.errors.append((i, 0, e.strerror or str(e)))
        res.add_bad(i, 0, n, "unreadable", 0)
        meter.add(n)
        return
    try:
        nocache(fd)
        off = 0
        fut = pool.submit(pattern, seed, i, 0, min(CHUNK, n))
        while off < n:
            want = fut.result()
            nxt = off + len(want)
            if nxt < n:
                fut = pool.submit(pattern, seed, i, nxt, min(CHUNK, n - nxt))
            try:
                got = read_at(fd, off, len(want))
            except OSError as e:
                if gone(root):
                    raise disconnected(root, "verify") from None
                res.errors.append((i, off, e.strerror or str(e)))
                res.add_bad(i, off, len(want), "unreadable", off)
                if len(res.errors) >= MAX_READ_ERRORS:
                    return
            else:
                if got == want:
                    res.good += len(want)
                else:
                    compare(res, i, off, got, want)
            meter.add(len(want))
            off = nxt
    finally:
        os.close(fd)


def delete_test(folder: Path) -> tuple[int, int, list[str]]:
    """Deletes only the test's own files from the test folder, then the folder itself if it is empty."""
    n = size = 0
    other = []
    for p in sorted(folder.iterdir()):
        if OURS.match(p.name) and p.is_file() and not p.is_symlink():
            size += p.stat().st_size
            p.unlink()
            n += p.suffix == ".dat"
        else:
            other.append(p.name)
    try:
        folder.rmdir()
    except OSError:
        pass
    return n, size, other


def verify(path: Path, keep: bool = False, *, out=print, report_dir: Path | None = None) -> int:
    """Reads the written files and compares them with what should be there. 0 means everything matched."""
    root, folder = open_root(path)
    if not folder.is_dir():
        raise Stop(f"There's no disk test on {root}: {folder} not found. Start one with: {cmd('run', root)}  If you "
                   "wrote a test there and didn't delete it, the drive lost it: return the drive to the seller.")
    st = load_state(folder)
    if st is None:
        msg = (f"Disk test FAILED: its settings file {folder / STATE} is missing or damaged, so the test files can't "
               "be checked. If you didn't delete it, the drive lost data written to it: return it to the seller. "
               f"To delete the test and start again: {cmd('remove', root)}")
        out(msg)
        return 1
    count = st["written"]
    if count == 0:
        raise Stop(f"Nothing to check yet: no test file is fully written. Continue writing: {cmd('run', root)}")
    total = bytes_in(st, count)
    kind = disk_kind(root)
    out(f"Checking {gb(total)} in {files_word(count)} in {folder}. Reading will take "
        f"{duration(total / SPEED.get(kind, SPEED['hdd'])[1])}.")
    if count < st["files"]:
        out(f"Writing isn't finished ({count} of {files_word(st['files'])}): checking only what's written.")
    t0 = time.monotonic()
    res = Result()
    meter = Meter("Checking", total)
    pool = ThreadPoolExecutor(1)
    try:
        for i in range(count):
            check_file(root, folder, st, i, res, meter, pool)
            if len(res.errors) >= MAX_READ_ERRORS:
                break
    except KeyboardInterrupt:
        meter.close()
        out(f"Stopped. Nothing was deleted. To check again from the start: {cmd('verify', root)}  To delete the test "
            f"files: {cmd('remove', root)}")
        return 130
    finally:
        pool.shutdown(cancel_futures=True)
        meter.close()
    took = time.monotonic() - t0

    if not res.bad:
        line = (f"Disk test passed: {gb(total)} in {files_word(count)} written and read back, every byte matches. "
                f"Checking took {duration(took)}.")
        if count < st["files"]:
            # The test isn't fully written: this is not "passed" yet.
            line = (f"Disk test not finished: {count} of {files_word(st['files'])} written so far. What's written "
                    f"({gb(total)}) reads back correctly, every byte matches. Checking took {duration(took)}.")
            out(line + f" To continue the test: {cmd('run', root)}")
        elif keep:
            out(line + f" The test files are kept in {folder}; to delete them: {cmd('remove', root)}")
        else:
            delete_test(folder)
            out(line + " The test files were deleted.")
        write_report(report_dir, root, st, line, res.regions, took, "Checking")
        return 0

    msg = verdict(res, total, folder, root)
    out(msg)
    write_report(report_dir, root, st, msg, res.regions, took, "Checking", res)
    return 1


def verdict(res: Result, total: int, folder: Path, root: Path) -> str:
    """The verdict in plain words: what happened and what to do."""
    first = res.regions[0] if res.regions else None
    where = f"{fname(first[0])} from {at(first[4])}" if first else ""
    keep = (f"Return the drive to the seller: don't put the films on it. The test files are still in {folder}; "
            f"to delete them: {cmd('remove', root)}")
    lost = res.lost
    short = lost["moved"] + lost["empty"] + lost["missing"]
    if short >= lost["changed"] and short >= lost["unreadable"]:
        what = "data written later replaced data written earlier" if lost["moved"] >= lost["empty"] + lost["missing"] \
            else "part of the data came back empty or missing"
        src = f", it holds what was written to {first[5]}" if first and first[5] else ""
        return (f"Disk test FAILED: the drive holds less than it claims. Of {gb(total)} written, only {gb(res.good)} "
                f"read back correctly: {what}. First bad place: {where}{src}.\n{keep}")
    if lost["unreadable"] >= lost["changed"]:
        i, off, err = res.errors[0]
        return (f"Disk test FAILED: read error at {fname(i)}, {at(off)}: {err}. Read errors in all: {len(res.errors)}"
                f"{' (stopped counting)' if len(res.errors) >= MAX_READ_ERRORS else ''}. The drive is faulty.\n{keep}")
    # Damaged bytes can come from the cable too, so the advice, as in the table in docs/disk-and-start.md, is to
    # return the drive only if it happens again.
    return (f"Disk test FAILED: the drive returned damaged data. {gb(lost['changed'])} in "
            f"{files_word(len(res.files_bad))} {'doesn' if len(res.files_bad) == 1 else 'don'}'t match what was written. "
            f"First bad place: {where}. The drive or the cable is faulty. Connect the drive with another cable to "
            f"another USB port. Delete the test files ({cmd('remove', root)}) and run the test again "
            f"({cmd('run', root)}). If it fails again, return the drive to the seller: don't put the films on it.")


KIND = {"moved": "data from another place", "empty": "empty (zeros)", "missing": "missing (file shorter)",
        "changed": "damaged data", "unreadable": "read error"}


def write_report(report_dir: Path | None, root: Path, st: dict, line: str, regions: list, took: float, what: str,
                 res: Result | None = None) -> None:
    if report_dir is None:
        return
    try:
        report_dir.mkdir(exist_ok=True)     # not its parents: a typo in data_dir doesn't make a new data folder
        lines = [f"# Disk test of {root}", "", f"{datetime.now():%Y-%m-%d %H:%M}. Test started {st.get('started')}: "
                 f"{gb(st['total'])} in {files_word(st['files'])} of {gb(st['file_size'])}, written: {st['written']}. "
                 f"{what} took {duration(took)}.", "", line.replace("\n", " "), ""]
        if res is not None:
            lines += [f"Read back correctly: {gb(res.good)}. Lost: "
                      + ", ".join(f"{KIND[k]} {gb(v)}" for k, v in res.lost.items() if v) + ".", ""]
            for i, off, err in res.errors[:MAX_REGIONS]:
                lines.append(f"- read error: {fname(i)} at {at(off)}: {err}")
        if regions:
            lines += ["", "| File | From | To | First wrong byte | What came back |", "|---|---|---|---|---|"]
            for i, a, b, kind, first, src in regions:
                lines.append(f"| {fname(i)} | {gb(a)} | {gb(b)} | {first:,} | {KIND[kind]}{': ' + src if src else ''} |")
            if res is not None and res.more:
                lines.append(f"\nAnd {res.more} more bad places.")
        path = report_dir / f"disk-test-{datetime.now():%Y-%m-%d-%H%M%S}.md"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


# --- removal --------------------------------------------------------------------------

def remove(path: Path, *, out=print) -> int:
    root, folder = open_root(path)
    if not folder.exists() and not folder.is_symlink():
        out(f"Nothing to delete: {folder} not found.")
        return 0
    if folder.is_symlink() or not folder.is_dir():
        raise Stop(f"{folder} isn't a folder made by the disk test. Nothing was deleted.")
    try:
        n, size, other = delete_test(folder)
    except OSError as e:
        if gone(root):
            raise disconnected(root, "remove") from None
        raise Stop(f"Couldn't delete the test files in {folder}: {e.strerror or e}. Run the command again; if it "
                   "fails again, delete the folder in Finder.") from e
    if other:
        out(f"Deleted {files_word(n)}, {gb(size)}. Left in {folder}, because the disk test didn't make them: "
            f"{', '.join(other[:5])}{' and more' if len(other) > 5 else ''}.")
    else:
        out(f"Deleted the disk test folder {folder}: {files_word(n)}, {gb(size)}.")
    return 0


# --- command --------------------------------------------------------------------------

def parse_size(s: str) -> int:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?)b?\s*", s.lower())
    if not m:
        raise argparse.ArgumentTypeError(f"{s!r} isn't a size; write it like 500M, 2G or 1.5T")
    n = int(float(m.group(1)) * {"": 1, "k": 1e3, "m": 1e6, "g": 1e9, "t": 1e12}[m.group(2)])
    if n < BLOCK:
        raise argparse.ArgumentTypeError("the size must be at least 2M")
    return n


def default_report_dir() -> Path | None:
    try:
        from pipeline.config import load_config

        return load_config().data_dir / "reports"
    except Exception:   # the settings are broken: the report is not essential
        return None


def keep_awake() -> None:
    """The Mac doesn't sleep while the test runs (the system caffeinate, which lives as long as the command)."""
    try:
        subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m tools.disktest", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    helps = {"run": "write the test files, then read them back and check",
             "write": "only write the test files (check them later with verify)",
             "verify": "read back and check the test files already written",
             "remove": "delete the test folder from the drive"}
    parsers = {}
    for name, h in helps.items():
        x = sub.add_parser(name, help=h)
        x.add_argument("path", type=Path, help="the drive or a folder on it, for example /Volumes/FILMS")
        parsers[name] = x
    for name in ("run", "write"):
        parsers[name].add_argument("--size", type=parse_size,
                                   help="write only this much, for example 1G (needed to try it on the Mac's own disk)")
    for name in ("run", "verify"):
        parsers[name].add_argument("--keep", action="store_true", help="keep the test files after a good check")
    a = p.parse_args(argv)
    try:
        if a.command == "remove":
            code = remove(a.path)
        else:
            keep_awake()
            report = default_report_dir()
            code = 0
            if a.command in ("run", "write"):
                code = write(a.path, a.size, report_dir=report, action=a.command)
            if code == 0 and a.command in ("run", "verify"):
                code = verify(a.path, a.keep, report_dir=report)
    except Stop as e:
        sys.exit(str(e))
    sys.exit(code)


if __name__ == "__main__":
    main()
