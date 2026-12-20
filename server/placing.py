"""AE and PR buttons: prepares a card's file exactly as its Download does and hands it to the host.

- a library shot: the export with the card's defaults (frame-accurate, with sound, handles as in [export]), the same
  range a collection item holds (shifts, a range up to another shot);
- a Moving Image Archive clip, a YouTube, Vimeo or NASA video, an Internet Archive film: the file the card's
  Download gives (server/cardfiles.py); an archive clip of the search results: the file of its Download
  (Archive.download);
- a finished download of the Download tab's history: its file as it is, found by the history's own record;
- a photo card: its full-size photo as its Download saves it (CardFiles.photo_file), placed as a still.
After Effects or Premiere Pro must find the file later, so it stays on disk next to the project open in that app:
<the project's folder>/Shot Library/<collection>, as the bin it goes into (Placer.where). The panel tells the
project's file (server/hosts.py, Hosts.project); it is input and is checked on every press: an absolute path of an
After Effects or Premiere Pro project whose folder exists, symlinks resolved, outside the films folder, the data
folder and the service's own folder (compared as folders on disk, by device and inode), and writable (a hidden probe file is written and removed). A project not saved
yet, not told, or failing a check sends the files to the Download tab's latest folder instead, and the answer says
so and why (fallback). A shot's export (it lives in the export cache, which is cleaned), an archive clip and a
downloaded video are copied into the folder; a photo is saved there. An identical file already in the folder is
reused, so the host finds the item it imported before. A finished download of the Download tab's history goes in
as it is, from where it was saved. Then server/hosts.py hands the files to the extension in the host.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import downloader as dlm
from .archive import Archive, ArchiveError
from .cardfiles import VIDEO_KINDS, CardFiles
from .config import PROJECT_ROOT
from .downloader import Downloader, DownloadError
from .hosts import Clip, HostError, Hosts
from .library import ApiError, Library
from .messages import message

ROOT_BIN = "Shot Library"
PROJECT_FILES = {"ae": (".aep", ".aepx"), "pr": (".prproj",)}   # project files a panel may tell
NAME_BYTES = 200             # bytes of UTF-8 in a collection's folder name (a macOS name holds 255)
JOB_POLL = 0.5               # s between looks at a running download
FREE_RESERVE = 200 * 1024 * 1024
HASH_CHUNK = 1024 * 1024
# What one card of "Picked" may fail with: it is left out and named, the other cards still go.
CARD_ERRORS = (ApiError, ArchiveError, DownloadError)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(HASH_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _copy(src: Path, folder: Path, size: int) -> Path:
    """src copied whole into a hidden file of folder; the caller puts it in place and removes it."""
    if shutil.disk_usage(folder).free < size + FREE_RESERVE:
        raise ApiError(507, "host_no_space", folder=str(folder), need=f"{size / 1e6:.0f} MB")
    tmp = folder / f".shot-library-{secrets.token_hex(6)}.part"
    try:
        with open(src, "rb") as a, open(tmp, "xb") as b:
            shutil.copyfileobj(a, b, HASH_CHUNK)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise ApiError(500, "host_copy_failed", folder=str(folder), reason=e.strerror or "write error") from None
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _put(tmp: Path, target: Path) -> None:
    """tmp under the name target, never over a file already there: FileExistsError then. A hard link refuses an
    existing name by itself; a drive without hard links (exFAT, some network shares) gets a look first and a
    rename."""
    try:
        os.link(tmp, target)
        return
    except FileExistsError:
        raise
    except OSError:
        pass
    if target.exists():
        raise FileExistsError(str(target))
    os.rename(tmp, target)


def keep(src: Path, folder: Path, name: str) -> Path:
    """src copied into folder as name. An identical file already there (same size and sha256) is used as it is;
    another file of that name is never overwritten: the copy takes "name (2).ext" and so on. The copy is written
    under a hidden name and gets its own name only once whole, so two presses preparing the same file at once end
    with one file, and a copy cut short leaves no half file under the name."""
    stem, ext = os.path.splitext(name)
    size = src.stat().st_size
    digest: list[str] = []

    def same(target: Path) -> bool:
        if not (target.is_file() and target.stat().st_size == size):
            return False
        if not digest:
            digest.append(_sha256(src))
        return _sha256(target) == digest[0]

    tmp: Path | None = None
    try:
        for k in range(1, 100):
            target = folder / (name if k == 1 else f"{stem} ({k}){ext}")
            if target.exists():
                if same(target):
                    return target
                continue
            if tmp is None:
                tmp = _copy(src, folder, size)
            try:
                _put(tmp, target)
            except FileExistsError:
                # Another press put a file under this name meanwhile: most likely this very file.
                if same(target):
                    return target
                continue
            except OSError as e:
                raise ApiError(500, "host_copy_failed", folder=str(folder),
                               reason=e.strerror or "write error") from None
            return target
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    raise ApiError(500, "host_copy_failed", folder=str(folder), reason="too many files with this name")


def folder_name(name: str) -> str:
    """A collection's name as a folder name, mirroring its bin: no slash or colon (Finder shows one as the other),
    control characters as spaces, no leading dot (a hidden folder), at most NAME_BYTES bytes."""
    s = "".join("-" if ch in "/:" else ch if ch.isprintable() else " " for ch in name)
    s = " ".join(s.split()).lstrip(". ")
    while len(s.encode("utf-8")) > NAME_BYTES:
        s = s[:-1]
    return s.rstrip() or "Collection"


def _key(part: str) -> str:
    return unicodedata.normalize("NFC", part).casefold()


def inside(path: Path, root: Path) -> bool:
    """path is root or below it. Without case and Unicode form, as a Mac drive compares names: a path that only
    differs in case still counts as inside."""
    a, b = [_key(x) for x in path.parts], [_key(x) for x in root.parts]
    return a[:len(b)] == b


def _stat(path: Path) -> os.stat_result | None:
    try:
        return os.stat(path)
    except (OSError, ValueError):
        return None


def within(path: Path, roots: list[Path]) -> bool:
    """path is one of roots or below one, compared as folders on disk: path and each of its folders that exists has
    the device and inode of a root. macOS reaches the startup disk's data a second way, /System/Volumes/Data/...,
    which resolve() doesn't unfold, and names differ in case or Unicode form; neither changes the inode. By name too
    (inside), for a root that isn't there now, such as a drive not connected."""
    if any(inside(path, r) for r in roots):
        return True
    ids = {(s.st_dev, s.st_ino) for s in map(_stat, roots) if s is not None}
    return any((s.st_dev, s.st_ino) in ids for s in map(_stat, [path, *path.parents]) if s is not None)


class Elsewhere(Exception):
    """Why a press's files can't go next to the project: the message code and its parameters."""

    def __init__(self, code: str, **params):
        super().__init__(code)
        self.code, self.params = code, params


@dataclass
class Spot:
    """Where a press's files go: folder; fallback, the sentence for the page when it is the Download tab's folder and
    not the project's; project, the project file told when the files go next to it (the extension checks it is still
    the open one); made, the folders this press created, deepest first, removed again if they stay empty."""
    folder: Path
    fallback: str | None = None
    project: str | None = None
    made: list[Path] = field(default_factory=list)


def tidy_now(made: list[Path]) -> None:
    for d in made:
        try:
            d.rmdir()
        except OSError:
            break


@contextmanager
def tidy(spot: Spot):
    """Removes the folders the press created next to the project when it fails and they are still empty."""
    try:
        yield
    except BaseException:
        tidy_now(spot.made)
        raise


def same_folder(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except (OSError, RuntimeError):
        return a == b


def length_of(path: Path) -> float | None:
    """The file's length in s by ffprobe, for a file whose card doesn't say it: Premiere places one clip after
    another by these lengths."""
    d = dlm.ffprobe(path).get("duration")
    return float(d) if isinstance(d, (int, float)) and d > 0 else None


class Placer:
    def __init__(self, lib: Library, archive: Archive, downloader: Downloader, hosts: Hosts):
        self.lib, self.mia, self.dl, self.hosts = lib, archive, downloader, hosts
        self.cards = CardFiles(lib, archive, downloader)
        # Picked presses by (host, collection): the state of each card, for the page while it waits (run_view).
        # The last one stays until the next press of the same collection.
        self.runs: dict[tuple[str, str], dict] = {}
        self.runs_lock = threading.Lock()

    def folder(self) -> Path:
        try:
            return self.cards.folder()
        except ApiError as e:
            if e.code == "link_no_folder":
                raise ApiError(400, "host_no_folder") from None
            raise

    def protected(self) -> list[Path]:
        """Folders a press never writes into: the films folder, the service's data folder and the service's own
        folder."""
        roots = [Path(self.lib.data), PROJECT_ROOT]
        films = getattr(getattr(self.lib, "exporter", None), "films_dir", None)
        if films:
            roots.append(Path(films))
        out = []
        for r in roots:
            try:
                out.append(r.resolve())
            except (OSError, RuntimeError):
                out.append(Path(os.path.abspath(r)))
        return out

    def where(self, host: str, board: str | None) -> Spot:
        """Where a press's files go: next to the project, <its folder>/Shot Library[/<collection>], created if
        missing; or the Download tab's latest folder, with a sentence for the page that says so and why."""
        h = self.hosts.host(host)
        sub = [ROOT_BIN] + ([folder_name(self.lib.board_name(board))] if board else [])
        told = self.hosts.project(host)
        made: list[Path] = []
        try:
            return Spot(self.project_folder(host, told, sub, made), project=told, made=made)
        except Elsewhere as e:
            why = message(e.code, app=h.app, **e.params)
        try:
            fb = self.folder()
        except ApiError as e:
            if e.code == "host_no_folder":
                raise ApiError(400, "host_no_place", why=why, button=h.button) from None
            raise
        return Spot(fb, message("host_fallback", folder=str(fb), why=why))

    def project_folder(self, host: str, told: str | None, sub: list[str], made: list[Path]) -> Path:
        """The folder sub inside the folder of the project file told by the host's panel, checked as input; Elsewhere
        when it can't be used. made gets the folders created on the way, deepest first."""
        if told is None:
            raise Elsewhere("host_where_unknown")
        if told == "":
            raise Elsewhere("host_where_unsaved")
        p = Path(told)
        if not p.is_absolute() or "\0" in told or p.suffix.lower() not in PROJECT_FILES[host]:
            raise Elsewhere("host_where_bad")
        try:
            home = p.parent.resolve(strict=True)
        except (OSError, RuntimeError):
            raise Elsewhere("host_where_missing", project=str(p.parent)) from None
        if not home.is_dir():
            raise Elsewhere("host_where_missing", project=str(p.parent))
        roots = self.protected()

        def allowed(path: Path) -> None:
            if within(path, roots):
                raise Elsewhere("host_where_protected")

        target = home.joinpath(*sub)
        allowed(target.resolve())          # symlinks among the parts that exist already
        missing = [home.joinpath(*sub[:i]) for i in range(len(sub), 0, -1) if not home.joinpath(*sub[:i]).exists()]
        try:
            target.mkdir(parents=True, exist_ok=True)
            made.extend(missing)
            real = target.resolve(strict=True)
            allowed(real)                  # a "Shot Library" folder that is a link somewhere else
            probe = real / f".shot-library-{secrets.token_hex(6)}.part"
            with open(probe, "xb"):
                pass
            probe.unlink()
        except OSError:
            raise Elsewhere("host_where_readonly", project=str(home)) from None
        except Elsewhere:
            tidy_now(missing)
            raise
        return real

    # --- library shots ----------------------------------------------------------------------------

    def shot_clip(self, shot: str, mode: str = "exact", audio: bool = True, margin: bool | None = None,
                  start: int = 0, end: int = 0, to: str | None = None,
                  folder: Path | None = None) -> tuple[Clip, str]:
        out, head, tail = self.lib.export_moment(shot, mode, audio, margin, start, end, to)
        path, name = self.lib.export_file(out["key"])
        kept = keep(path, folder or self.folder(), name)
        duration = float(out["duration"])
        trim = head > 0.0005 or tail > 0.0005
        return Clip(kept, round(head, 4) if trim else None, round(duration - tail, 4) if trim else None, duration), name

    # --- external items ---------------------------------------------------------------------------

    def archive_clip(self, d: dict, folder: Path) -> tuple[Clip, str]:
        """The file of an archive clip's Download (Archive.download's answer d), kept in folder with its
        origin record."""
        src = self.mia.dir / d["filename"]
        kept = keep(src, folder, d["filename"])
        record = src.with_suffix(".json")
        if record.is_file() and not kept.with_suffix(".json").exists():
            try:
                shutil.copyfile(record, kept.with_suffix(".json"))
            except OSError:
                pass        # the origin record is a convenience; the clip itself is in place
        dur = d.get("duration")
        return Clip(kept, None, None, float(dur) if isinstance(dur, (int, float)) and dur > 0 else length_of(kept)), \
            d["filename"]

    def video_wait(self, job: str) -> Path:
        """Waits for a download to finish; its file, or the download's own error. The downloader stops a download
        after [downloader] max_minutes itself; the wait ends a little later in any case."""
        deadline = time.monotonic() + self.dl.s.max_minutes * 60 + 120
        while time.monotonic() < deadline:
            state, path, code, params = self.dl.job_state(job)
            if state == "done" and path is not None:
                return path
            if state == "gone":
                raise ApiError(404, "dl_job_unknown")
            if state in ("failed", "canceled"):
                raise ApiError(502, code or "dl_canceled", **params)
            time.sleep(JOB_POLL)
        raise ApiError(504, "dl_timeout", min=self.dl.s.max_minutes)

    def video_done(self, got: dict, folder: Path | None = None) -> tuple[Clip, str]:
        """The file of a started video card (CardFiles.video_start), once its download is done; copied into folder
        when that is another folder than the Download tab's, where it downloaded."""
        path = got["path"] if "path" in got else self.video_wait(got["job"])
        if folder is not None and not same_folder(path.parent, folder):
            path = keep(path, folder, path.name)
        dur = got.get("duration")
        return Clip(path, duration=dur if isinstance(dur, (int, float)) and dur > 0 else length_of(path)), path.name

    def link_clip(self, link: dict, folder: Path) -> tuple[Clip, str]:
        if link["kind"] == "archive":
            return self.archive_clip(self.cards.archive_file(link), folder)
        if link["kind"] in VIDEO_KINDS:
            return self.video_done(self.cards.video_start(link, folder), folder)
        if link["kind"] == "photo":
            path, info = self.cards.photo_file(link, folder)
            return Clip(path, still=True, size=(info["width"], info["height"])), path.name
        raise ApiError(400, "host_nothing")

    # --- AE and PR --------------------------------------------------------------------------------

    def _place(self, host: str, clips: list[Clip], board: str | None, label: str, spot: Spot | None = None) -> dict:
        bin_path = [ROOT_BIN] + ([self.lib.board_name(board)] if board else [])
        folder = str(clips[0].path.parent) if clips else ""
        fallback = spot.fallback if spot else None
        try:
            res = self.hosts.place(host, clips, bin_path, label, spot.project if spot and not fallback else None)
        except HostError as e:
            kept = (message("host_kept_one", name=clips[0].path.name, folder=folder) if len(clips) == 1
                    else message("host_kept_many", folder=folder)) if clips else ""
            raise ApiError(e.status, e.code, **e.params, kept=kept) from None
        return res | {"bin": "/".join(bin_path), "folder": folder, "files": [c.path.name for c in clips]} \
            | ({"fallback": fallback} if fallback else {})

    def place_shot(self, host: str, shot: str, board: str | None = None, **opts) -> dict:
        self.hosts.host(host)
        if board:
            self.lib.board_name(board)
        self.ready(host)
        spot = self.where(host, board)
        with tidy(spot):
            clip, _ = self.shot_clip(shot, **opts, folder=spot.folder)
        return self._place(host, [clip], board, clip.path.name, spot)

    def ready(self, host: str) -> None:
        """Before a card that takes a while to prepare: whether the host can take a job now, so a closed or busy
        host is said at once instead of after a download."""
        try:
            self.hosts.check(host)
        except HostError as e:
            raise ApiError(e.status, e.code, **e.params, kept="") from None

    def place_link(self, host: str, board: str, link_id: int) -> dict:
        self.hosts.host(host)
        link = self.lib.board_link(board, link_id)
        if link["kind"] not in ("archive", "photo") and link["kind"] not in VIDEO_KINDS:
            raise ApiError(400, "host_nothing")
        self.ready(host)
        spot = self.where(host, board)
        with tidy(spot):
            clip, _ = self.link_clip(link, spot.folder)
        return self._place(host, [clip], board, clip.path.name, spot)

    def place_archive(self, host: str, clip_id: str) -> dict:
        """An archive clip of the search results or the Archives tab: the file its Download gives."""
        self.hosts.host(host)
        self.ready(host)
        spot = self.where(host, None)
        with tidy(spot):
            clip, _ = self.archive_clip(self.mia.download(clip_id), spot.folder)
        return self._place(host, [clip], None, clip.path.name, spot)

    def download_clip(self, hid: str) -> Clip:
        """The file of a finished download in the Download tab's history. The path comes from the history's own
        record, never from the request; nothing is copied, the file stays where the download put it."""
        h = self.dl._history(hid)
        path = Path(h["path"]) if h.get("state") == "done" and isinstance(h.get("path"), str) else None
        if path is None:
            raise ApiError(400, "host_dl_unfinished")
        info = h.get("info") if isinstance(h.get("info"), dict) else {}
        if not path.is_file():
            raise ApiError(404, "host_file_gone", name=path.name, folder=str(path.parent))
        # As the row says: a file Premiere opens without a converted copy, with a picture (not a sound-only file).
        if not h.get("premiere") or not info.get("video_codec"):
            raise ApiError(400, "host_cant_open")
        dur = info.get("duration")
        if not (isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur > 0):
            dur = length_of(path)
        return Clip(path, duration=float(dur) if dur else None)

    def place_download(self, host: str, hid: str) -> dict:
        """A finished download of the Download tab's history, as it is on disk."""
        self.hosts.host(host)
        clip = self.download_clip(hid)
        self.ready(host)
        return self._place(host, [clip], None, clip.path.name)

    def place_picked(self, host: str, board: str) -> dict:
        """Every picked shot, video and photo of a collection, in collection order, one after another from the
        playhead. Downloads of videos start first and run while shots are cut and photos fetched. A card that fails
        is left out and named in failed. Nothing prepared: the first card's error."""
        self.hosts.host(host)
        name = self.lib.board_name(board)
        todo = self.lib.picked(board)
        self.ready(host)
        spot = self.where(host, board)
        run = {"running": True, "phase": "prepare", "app": self.hosts.host(host).app,
               "cards": [{"src": x["src"], "id": x["id"], "state": "waiting"} for x in todo]}
        with self.runs_lock:
            self.runs[(host, board)] = run
        try:
            with tidy(spot):
                clips, failed, ready = self._prepare(todo, spot.folder, run["cards"])
            self._mark(run, phase="place")
            res = self._place(host, clips, board, f"{len(clips)} clips from {name}", spot)
            # The host places the clips in order and leaves out the ones past the comp's end, the last ones.
            for k, i in enumerate(ready):
                self._mark(run, i, "placed" if k < res.get("placed", 0) else "skipped")
            return res | {"failed": failed, "cards": self.run_view(host, board)["cards"]}
        finally:
            self._mark(run, running=False)

    def _mark(self, run: dict, i: int | None = None, state: str | None = None, **more) -> None:
        with self.runs_lock:
            if i is not None:
                run["cards"][i] = {k: v for k, v in run["cards"][i].items() if k in ("src", "id", "job")} \
                    | {"state": state} | more
            else:
                run.update(more)

    def run_view(self, host: str, board: str) -> dict:
        """The state of each card of the running or last Picked press of a collection: waiting, preparing (a cut,
        an archive clip, a photo), downloading (a video, with its percent), ready (waits for the host), placed,
        skipped (didn't fit before the comp's end), failed (with its message)."""
        self.hosts.host(host)
        with self.runs_lock:
            run = self.runs.get((host, board))
            if run is None:
                return {"running": False, "phase": None, "cards": []}
            cards = [dict(c) for c in run["cards"]]
            out = {"running": run["running"], "phase": run["phase"], "app": run["app"]}
        for c in cards:
            job = c.pop("job", None)
            if c["state"] == "downloading" and job:
                f = self.dl.job_fraction(job)
                c["percent"] = int(f * 100) if f is not None else 0
        return out | {"cards": cards}

    def _prepare(self, todo: list[dict], folder: Path, cards: list[dict]
                 ) -> tuple[list[Clip], list[dict], list[int]]:
        run = {"cards": cards}
        started: dict[int, dict | Exception] = {}
        for i, x in enumerate(todo):
            if x["src"] == "link" and x["kind"] in VIDEO_KINDS:
                try:
                    started[i] = self.cards.video_start(x, folder)
                    if "job" in started[i]:
                        self._mark(run, i, "downloading", job=started[i]["job"])
                except CARD_ERRORS as e:
                    started[i] = e
        clips, failed, ready = [], [], []
        for i, x in enumerate(todo):
            if i not in started:
                self._mark(run, i, "preparing")
            try:
                if x["src"] == "item":
                    if x.get("missing"):
                        raise ApiError(404, "source_missing", title=x.get("title_en") or x.get("title_ru") or "")
                    clip, _ = self.shot_clip(x["shot"], start=x.get("shift_start") or 0, end=x.get("shift_end") or 0,
                                             to=x.get("to"), folder=folder)
                elif i in started:
                    got = started[i]
                    if isinstance(got, Exception):
                        raise got
                    clip, _ = self.video_done(got, folder)
                else:
                    clip, _ = self.link_clip(x, folder)
            except CARD_ERRORS as e:
                text = message(e.code, **e.params)
                failed.append({"title": self._title(x), "error": e.code, "message": text})
                self._mark(run, i, "failed", message=text)
                continue
            clips.append(clip)
            ready.append(i)
            self._mark(run, i, "ready")
        if not clips:
            f = failed[0]
            raise ApiError(400 if f["error"] == "host_nothing" else 502, "host_none_ready", first=f["message"],
                           n=len(failed))
        return clips, failed, ready

    @staticmethod
    def _title(x: dict) -> str:
        if x["src"] == "item":
            return x.get("title_en") or x.get("title_ru") or x.get("shot") or ""
        return x.get("title") or x.get("url") or ""
