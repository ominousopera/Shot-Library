"""Shot collections: storing pieces, showing them against the current index, and the archive.

A collection item is a piece of a film: the film hash and the positions of the first frame and of the one
after the last on the film's frame-rate grid (like Shot.start_frame and end_frame). The editor adds exactly
what plays in the player: a shot or a piece spanning several shots, with shifted edges.
The shot number is not stored in a collection: shot numbers change when the index is rebuilt, grid
positions do not. Hidden shots survive a rebuild the same way: by film and time (userdb.py).

Showing after a rebuild: the preview and the shot page link come from the shot that now covers the start
of the piece; export uses exactly the stored positions. If the film is no longer in the index, the item
stays in the collection marked missing, is left out of the archive and named in the list.

Archive: ZIP without compression (video is already compressed), with one folder named after the
collection in Latin letters:
  <Name>/list.txt                          list: film, timecodes, rights, caption
  <Name>/<number>_<caption start>_<name as in a normal download>.mov   (archive_name)
Exact-mode files with sound come from the export cache (server/export.py) or are cut by it:
the same cache key, the same names, the same limit on concurrent ffmpeg runs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING

from . import links as lk
from . import text
from .export import ExportError, Options, Shot, latin_words, rights_text, timecode

if TYPE_CHECKING:
    from .library import Library

log = logging.getLogger("server.boards")

# Limits.
MAX_BOARDS = 500              # collections in total
# 600: each script line should get as many options as possible. The grid is still a single page:
# its images load lazily. The archive has its own limit: 30 minutes of material.
MAX_ITEMS = 600               # shots in a collection
MAX_NAME = 80                 # characters in a name
ARCHIVE_MAX_SECONDS = 1800.0  # total archive length: 30 minutes of material
ARCHIVE_CACHE_SHARE = 0.5     # an archive takes at most half of the export cache (20 GB -> 10 GB)
ARCHIVES_KEPT = 2             # ready archives kept on disk, older ones are deleted
ARCHIVE_TTL = 6 * 3600        # a ready archive lives this many seconds
FREE_RESERVE = 2 * 2**30      # this much disk space always stays free
FOLDER_LIMIT = 40             # length of the folder name in the archive
NOTE_LIMIT = 24               # length of the caption start in an archive file name

LIST_NAME = "list.txt"
# The version is part of the build hash: a ready archive built with another layout is not served but built again.
ARCHIVE_VERSION = 4           # changes with the archive layout
# External collection items are not part of the version: the build hash covers their list when a collection has them
# (Archives.start), so adding one makes the ready archive out of date.


def slug(text: str, limit: int) -> str:
    """Latin words joined by hyphens (Cyrillic is transliterated), whole words up to limit characters:
    "Metro, crowd" -> Metro-crowd."""
    out = ""
    for w in latin_words(text):
        nxt = f"{out}-{w}" if out else w
        if len(nxt) > limit:
            break
        out = nxt
    return out


def folder_name(name: str, board_id: str) -> str:
    """Collection name in Latin letters for the folder and the archive."""
    return slug(name, FOLDER_LIMIT) or f"collection-{board_id}"


def archive_name(n: int, total: int, note: str, filename: str) -> str:
    """File name in a collection archive: the number in collection order, the start of the caption (if there
    is one) and the normal download name. This way a Finder folder and a Premiere bin sort in script order:
    012_0-14-Night-streets_Forest-Lake_1975_00-10-02-05_00-10-08-11.mov."""
    width = max(3, len(str(total)))
    return "_".join(x for x in (f"{n:0{width}d}", slug(note, NOTE_LIMIT), filename) if x)


def gb(n: int) -> str:
    """Size in gigabytes for a message: 10, 2.5, 0.4 (not "0 GB" for a small cache)."""
    x = n / 2**30
    return f"{x:.0f}" if x >= 10 or x == int(x) else f"{x:.1f}"


def clean_name(name: str) -> str:
    """Collection name or caption: on one line, without invisible characters (the same set as the bridge,
    server/text.py), with spaces collapsed."""
    return text.clean(name or "")


# --- piece against the current index ----------------------------------------------------------

@dataclass
class Placed:
    """Where the piece stands in the current index."""
    film: dict                # film record of the index
    fps: Fraction
    lo: int                   # positions on the film grid
    hi: int
    first: dict               # shot that covers the start (or the nearest one)
    last: dict                # shot that covers the last frame
    first_row: int
    last_row: int
    shots: int                # how many index shots the piece touches

    @property
    def start_time(self) -> float:
        """Time of the first frame: at a shot edge, the shot's exact timestamp; otherwise the grid position."""
        return float(self.first["start_time"]) if self.lo == self.first["start_frame"] else float(self.lo / self.fps)

    @property
    def end_time(self) -> float:
        return float(self.last["end_time"]) if self.hi == self.last["end_frame"] else float(self.hi / self.fps)


def covering(conn, film_id: int, slot: int) -> dict | None:
    """Shot of the film that contains position slot. For a position in a fade or dissolve (they are not in
    the index): the nearest shot before it, or the first shot at the very start of the film."""
    r = conn.execute("SELECT * FROM shots WHERE film_id = ? AND start_frame <= ? ORDER BY start_frame DESC LIMIT 1",
                     (film_id, slot)).fetchone()
    if r is None:
        r = conn.execute("SELECT * FROM shots WHERE film_id = ? ORDER BY start_frame LIMIT 1", (film_id,)).fetchone()
    return dict(r) if r is not None else None


# --- archive -----------------------------------------------------------------------------------

@dataclass
class Job:
    id: str
    board_id: str
    folder: str
    total: int                       # files in the archive (without skipped items)
    skipped: int = 0                 # items that are not in the index
    done: int = 0
    state: str = "running"           # running, ready, failed
    error: dict | None = None        # {"code", "params"} when failed
    size: int = 0
    started: float = field(default_factory=time.time)
    seconds: float = 0.0

    def to_json(self) -> dict:
        out = {"job": self.id, "board": self.board_id, "state": self.state, "done": self.done, "total": self.total,
               "skipped": self.skipped, "size": self.size, "filename": f"{self.folder}.zip",
               "seconds": round(self.seconds or (time.time() - self.started), 1)}
        if self.state == "ready":
            out["url"] = f"/media/archives/{self.id}"
        return out


TEXT = {
    "head": "Collection “{name}”",
    "summary": "{n} · {dur}. Archive built {date}.",
    "files": ["{n} file", "{n} files"],
    "film": "Film",
    "director": "dir.",
    "tc": "In and Out",
    "length": "Length",
    "frames": ["{n} frame", "{n} frames"],
    "fps": "fps",
    "rights": "Rights",
    "attribution": "Credit",
    "missing_head": "Left out of the archive because the film is no longer in the library",
    "note": "Timecodes are the film's timecodes of the first and last frame of each file. "
            "Files are frame-accurate, MOV, H.264, PCM audio.",
    "sec": "s",
    "part": "Script",
    "links": ["Also listed: {n} link to an archive shot, a video or a photo. Its file is not in this archive.",
              "Also listed: {n} links to archive shots, videos and photos. Their files are not in this archive."],
}


def plural(n: int, forms: list[str]) -> str:
    return forms[0 if n == 1 else 1].format(n=n)


def number(x: float, digits: int = 1) -> str:
    return f"{x:.{digits}f}"


def total_text(seconds: float) -> str:
    m, s = divmod(round(seconds), 60)
    return f"{m} min {s} s" if m else f"{number(seconds)} s"


def list_text(name: str, rows: list[dict], missing: list[dict], links: list[dict] | tuple = ()) -> str:
    """Text list of the archive. rows: files in order, missing: items without a film, links: external
    collection items (checked links.link_json records). An external item is a line under its caption, at
    its place in the overall collection order (place), without a number: there is no file behind it.
    Without external items the text has no trace of them."""
    T = TEXT
    # Collection name, captions, titles, directors and credits go into the file with the same cleaning as
    # in the bridge: no invisible text and no extra lines are left in the list.
    c = text.clean
    name = c(name)
    rows = [{**r, **{k: c(r[k]) for k in ("note", "title_en", "director", "attribution") if isinstance(r.get(k), str)}}
            for r in rows]
    missing = [{**m, **{k: c(m[k]) for k in ("title", "film") if isinstance(m.get(k), str)}} for m in missing]
    links = [{**x, **{k: c(x[k]) for k in ("note", "title", "source") if isinstance(x.get(k), str)}} for x in links]
    total = sum(r["duration"] for r in rows)
    out = [T["head"].format(name=name),
           T["summary"].format(n=plural(len(rows), T["files"]), dur=total_text(total),
                               date=datetime.now().strftime("%Y-%m-%d")),
           T["note"]]
    if links:
        out.append(plural(len(links), T["links"]))
    out.append("")
    width = len(str(len(rows)))
    part = ""
    # Files and external items in one sequence, by place in the collection. A file's number i is its number
    # in the archive (files are named by it), not its place: external items and shots without a film don't count.
    seq = [(r.get("place") or i, 0, i, r) for i, r in enumerate(rows, 1)]
    seq += [(x.get("place") or len(rows) + k, 1, k, x) for k, x in enumerate(links, 1)]
    for _, is_link, i, r in sorted(seq, key=lambda s: s[:3]):
        pad = " " * (width + 2)
        if r.get("note") and r["note"] != part:   # item caption: a heading over adjacent items with that caption
            part = r["note"]
            out.append(f"{T['part']}: {part}")
            out.append("")
        if is_link:
            head, *rest = lk.list_lines(r)
            out.append(f"{'–'.rjust(width)}  {head}")
            out.extend(f"{pad}{line}" for line in rest)
            out.append("")
            continue
        film = r["title_en"] + (f", {r['year']}" if r.get("year") else "")
        if r.get("director"):
            film += f", {T['director']} {r['director']}"
        out.append(f"{str(i).rjust(width)}. {r['filename']}")
        out.append(f"{pad}{T['film']}: {film}")
        out.append(f"{pad}{T['tc']}: {r['tc_in']} – {r['tc_out']}")
        out.append(f"{pad}{T['length']}: {number(r['duration'], 2)} {T['sec']}, "
                   f"{plural(r['frames'], T['frames'])}, "
                   f"{number(r['fps'], 3).rstrip('0').rstrip('.')} {T['fps']}")
        out.append(f"{pad}{T['rights']}: {rights_text(r.get('rights'))}")
        if r.get("attribution"):
            out.append(f"{pad}{T['attribution']}: {r['attribution']}")
        out.append("")
    if missing:
        out.append(T["missing_head"] + ":")
        for m in missing:
            out.append(f"  – {m['title'] or m['film']}, {number(m['start'], 2)}–{number(m['end'], 2)} {T['sec']}")
        out.append("")
    return "\n".join(out)


class Archives:
    """Builds collection archives. One archive is built at a time; its files are cut in as many threads
    as export allows ffmpeg runs (max_jobs)."""

    def __init__(self, lib: "Library"):
        self.lib = lib
        self.root = lib.exporter.root / "archives"
        self.lock = threading.Lock()
        self.jobs: dict[str, Job] = {}
        self.running: Job | None = None

    # --- files ---------------------------------------------------------------------

    def path(self, job_id: str) -> Path:
        return self.root / f"{job_id}.zip"

    def _from_disk(self, job_id: str) -> Job | None:
        meta = self.root / f"{job_id}.json"
        zp = self.path(job_id)
        if not (meta.is_file() and zp.is_file()):
            return None
        try:
            d = json.loads(meta.read_text())
            if d.get("size") != zp.stat().st_size:
                return None
            return Job(id=job_id, board_id=d["board"], folder=d["folder"], total=d["total"],
                       skipped=d.get("skipped", 0), done=d["total"], state="ready", size=d["size"],
                       started=d.get("started", 0.0), seconds=d.get("seconds", 0.0))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def cleanup(self, keep: str | None = None) -> None:
        """Deletes old archives: older than ARCHIVE_TTL and all beyond ARCHIVES_KEPT, except keep."""
        if not self.root.is_dir():
            return
        for part in self.root.glob("*.part"):
            if self.running is None or not part.name.startswith(self.running.id):
                part.unlink(missing_ok=True)

        def mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:   # the file disappeared during cleanup
                return 0.0

        zips = sorted(self.root.glob("*.zip"), key=mtime, reverse=True)
        now = time.time()
        kept = 0
        for z in zips:
            if z.stem == keep:
                continue
            if kept < ARCHIVES_KEPT - (1 if keep else 0) and now - mtime(z) < ARCHIVE_TTL:
                kept += 1
                continue
            z.unlink(missing_ok=True)
            z.with_suffix(".json").unlink(missing_ok=True)
            self.jobs.pop(z.stem, None)

    def get(self, job_id: str) -> Job | None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is not None and (job.state != "ready" or self.path(job_id).is_file()):
                return job
        job = self._from_disk(job_id)
        if job is not None:
            with self.lock:
                self.jobs[job_id] = job
        return job

    # --- start ---------------------------------------------------------------------

    def start(self, board: dict, items: list[dict], links: list[dict] | tuple = (), picked: bool = False) -> Job:
        """Checks the limits and starts a build (or returns a ready identical archive). links: external
        collection items (links.link_json): they go into the archive only as lines of list.txt, their files
        are not downloaded. A collection with links only gets the same answer as an empty one: there is
        nothing to download.
        picked: items and links hold only what is marked "Pick" (Library._chosen); the folder and file get
        a -picked suffix and the build hash gets a mark, so a ZIP of the whole collection never stands in for
        a ZIP of the picks, even if everything is picked."""
        lib = self.lib
        links = list(links)
        placed = [(it, lib.place(it)) for it in items]
        present = [(it, p) for it, p in placed if p is not None]
        missing = [it for it, p in placed if p is None]
        if not present:
            from .library import ApiError
            raise ApiError(400, "archive_empty" if not items else "archive_all_missing")
        total = sum(float((p.hi - p.lo) / p.fps) for _, p in present)
        if total > ARCHIVE_MAX_SECONDS + 1e-6:
            from .library import ApiError
            raise ApiError(413, "archive_too_long", max=int(ARCHIVE_MAX_SECONDS // 60), length=math.ceil(total / 60))
        folder = folder_name(board["name"], board["id"]) + ("-picked" if picked else "")
        # What list.txt and the file names say about the films: an archive built before films.csv was corrected is
        # not served with the old title or rights.
        films = {p.film["file_hash"]: [p.film.get(k) for k in ("title", "year", "director", "rights", "attribution")]
                 for _, p in present}
        digest = hashlib.sha1(json.dumps(
            [ARCHIVE_VERSION, board["name"], lib.exporter.s.digest(), films,
             [(p.film["file_hash"], p.lo, p.hi) + ((it["note"],) if it.get("note") else ()) for it, p in present],
             [(m["film_hash"], m["first_slot"], m["end_slot"]) for m in missing]]
            # Everything list.txt says about external items, and their places among the shots. Without
            # them the hash covers only the shots.
            + ([[[x.get(k) for k in ("place", "kind", "title", "source", "year", "start", "end", "url", "note")]
                 for x in links], [it.get("place") for it, _ in present]] if links else [])
            + (["picked"] if picked else [])
            ).encode()).hexdigest()[:16]
        ready = self._from_disk(digest)
        with self.lock:   # check and write in one step: two clicks in a row give one build
            job = self.jobs.get(digest)
            if job is not None and job.state == "running":
                return job
            if ready is not None:
                os.utime(self.path(digest))
                self.jobs[digest] = ready
                return ready
            if self.running is not None and self.running.state == "running":
                from .library import ApiError
                raise ApiError(503, "archive_busy")
            job = Job(id=digest, board_id=board["id"], folder=folder, total=len(present),
                      skipped=len(missing))
            self.jobs[digest] = job
            self.running = job
        threading.Thread(target=self._run, args=(job, board, present, missing, links), daemon=True,
                         name=f"archive-{digest}").start()
        return job

    def _fail(self, job: Job, code: str, **params) -> None:
        job.state = "failed"
        job.error = {"code": code, "params": params}
        job.seconds = time.time() - job.started

    def _run(self, job: Job, board: dict, present: list, missing: list[dict], links: list[dict] | tuple = ()) -> None:
        lib = self.lib
        part = self.root / f"{job.id}.{os.getpid()}.part"
        limit = int(lib.exporter.s.cache_gb * 2**30 * ARCHIVE_CACHE_SHARE)
        rows: list[dict] = []
        # Files are cut in max_jobs threads (Exporter itself holds the ffmpeg limit shared with normal
        # export) and written to the archive in collection order.
        pool = ThreadPoolExecutor(max_workers=max(1, lib.exporter.s.max_jobs), thread_name_prefix="archive")
        futures = []
        try:
            # Folder and cleanup are inside try: any error here (no space or permission, a file gone
            # during cleanup) marks the job as failed and frees the queue.
            self.root.mkdir(parents=True, exist_ok=True)
            self.cleanup(keep=job.id)
            with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
                futures = [pool.submit(lib.export_placed, p) for _, p in present]
                for i, ((it, p), fut) in enumerate(zip(present, futures), 1):
                    try:
                        res = fut.result()
                    except ExportError as e:
                        raise _ItemError(i, it, p, e.code, e.params) from None
                    except Exception as e:  # noqa: BLE001  ApiError and others
                        raise _ItemError(i, it, p, getattr(e, "code", "export_failed"),
                                         getattr(e, "params", {})) from None
                    if job.size + res.size > limit:
                        raise _Stop("archive_too_big", max=gb(limit), done=i - 1, total=job.total)
                    if shutil.disk_usage(self.root).free < res.size + FREE_RESERVE:
                        raise _Stop("export_no_space")
                    name = archive_name(i, job.total, it.get("note") or "", res.filename)
                    try:
                        zf.write(res.path, f"{job.folder}/{name}")
                    except FileNotFoundError:   # the cache evicted the file meanwhile: cut it again
                        res = lib.export_placed(p)
                        zf.write(res.path, f"{job.folder}/{name}")
                    job.size += res.size
                    rows.append(lib.archive_row(p, res, name) | {"note": it.get("note") or "", "place": it.get("place")})
                    job.done = i
                zf.writestr(f"{job.folder}/{LIST_NAME}",
                            list_text(board["name"], rows, [lib.missing_row(m) for m in missing], links))
            os.replace(part, self.path(job.id))
            job.size = self.path(job.id).stat().st_size
            job.seconds = time.time() - job.started
            (self.root / f"{job.id}.json").write_text(json.dumps(
                {"board": job.board_id, "folder": job.folder, "total": job.total,
                 "skipped": job.skipped, "size": job.size, "started": job.started, "seconds": job.seconds},
                ensure_ascii=False))
            job.state = "ready"
            log.info("collection archive %s: %d files, %.1f MB, %.1f s", job.board_id, job.total,
                     job.size / 2**20, job.seconds)
        except _ItemError as e:
            from .messages import message
            self._fail(job, "archive_item_failed", n=e.n, total=job.total, title=e.title, tc=e.tc,
                       reason=message(e.code, **e.params))
        except _Stop as e:
            self._fail(job, e.code, **e.params)
        except OSError:
            log.exception("collection archive %s: write to disk failed", job.board_id)
            self._fail(job, "archive_disk")
        except Exception:  # noqa: BLE001
            log.exception("collection archive %s failed", job.board_id)
            self._fail(job, "internal")
        finally:
            # On error, cuts not yet started are cancelled; started ones finish into the cache.
            # The queue is freed whatever happens, even if the cleanup itself fails.
            try:
                pool.shutdown(wait=False, cancel_futures=True)
                part.unlink(missing_ok=True)
            except OSError:
                pass
            finally:
                if job.state == "running":
                    self._fail(job, "internal")
                with self.lock:
                    if self.running is job:
                        self.running = None


class _Stop(Exception):
    def __init__(self, code: str, **params):
        super().__init__(code)
        self.code, self.params = code, params


class _ItemError(Exception):
    def __init__(self, n: int, item: dict, p: Placed, code: str, params: dict):
        super().__init__(code)
        self.n, self.code, self.params = n, code, params
        self.title = (item.get("title") or "").split(" / ")[-1] or item["film_hash"][:8]
        self.tc = timecode(p.lo, p.fps)


def piece_shot(p: Placed) -> tuple[Shot, Options]:
    """Shot and shift for exporting exactly positions p.lo .. p.hi. The shot covering the start is used:
    if the start matches its first frame, ffmpeg gets its exact timestamp, as in a normal download.
    The cache key is built from the final positions, so the file is the same."""
    f = p.first
    shot = Shot(f"{p.film['file_hash'][:8]}-{f['shot_no']}", f["start_time"], f["end_time"], f["start_frame"],
                f["end_frame"])
    return shot, Options("exact", True, False, p.lo - f["start_frame"], p.hi - f["end_frame"])

