"""Watching a few other videos on this Mac for the Claude bridge (video_watch).

A YouTube video or an Internet Archive film is downloaded at up to 480p, cut into shots by the pipeline and deleted;
tools/watch.py does each of these steps. Claude then sees one frame a shot with its exact start and end, and puts
the shots it picks into a collection with those times.

The light watch (the default) runs the pipeline up to the cut: shot boundaries and preview frames, about 2.5 GB of
memory. The full watch, only when the person asks for it, runs every step (the meaning of each shot, subtitles, the
second check of the cuts) and needs about 10 GB at its peak.

Nothing is downloaded before the person's yes: plan() only estimates the time on this Mac, and start() runs only a list
that plan() showed in the last PLAN_SECONDS. One list at a time and one video at a time, in a thread of the server; the
pipeline itself is a separate process under the memory guard (pipeline/guard.py). YouTube runs go through the service's
own launch queue and budget (server/youtube.py), shared with the bridge's searches and frames.

The folder is <data folder>/watch: a library of its own (settings, films, data, sources.json, tools/watch.py) plus
speed.json, the time each watched video took on this Mac; the next estimates are made from it. Before this Mac has a
record, the estimate is cautious. A video is deleted right after its analysis; whatever a stopped server left behind
is deleted when the server starts again.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

from . import sheet as sh
from .library import ApiError

log = logging.getLogger("server.watch")

FOLDER = "watch"
SPEED = "speed.json"
BATCH = "batch.json"            # the list being watched or the last one: survives a restart of the service
GUARD = "guard.json"            # the pid of the running pipeline's memory guard (pipeline/guard.py)
GUARD_STOP_SECONDS = 30         # how long a new start waits for a guard left by a dead service to stop
CAFFEINATE = "/usr/bin/caffeinate"
SOURCES = ("youtube", "ia")
MAX_VIDEOS = 10                 # one list: a script gets 2-3 videos for each part, 8-10 in all
PLAN_SECONDS = 30 * 60          # start() runs a list shown by plan() this recently
LIGHT_UNTIL = "cut"             # the light watch: the pipeline up to the cut
PAGE = 48                       # shots on one sheet
TEXT_MAX = 120                  # the script line and the reason

# Seconds of work per second of video and seconds a video besides its length (starting the pipeline, loading
# models), before this Mac has a record of the mode: cautious, a few times what a fast Mac takes.
RATE = {"light": 0.6, "full": 1.2}
OVERHEAD = {"light": 10.0, "full": 45.0}
# Seconds of download per second of video and per video, before this Mac has a record of the source.
DL_RATE = {"youtube": 0.2, "ia": 0.4}
DL_OVERHEAD = 10.0
RECENT = 5                      # the slowest of this many latest records decides the rate: better late than early
MIN_SECONDS = 30                # shorter videos say little about the rate
KEEP = 50                       # records kept in speed.json

FULL_MIN_GB = 16                # a full watch on a Mac with less memory would push it into swap
FULL_TIGHT_GB = 24              # below this a full watch goes, with a warning to close other apps
DISK_MIN_GB = 31                # the memory guard stops the pipeline below 30 GB free on the data folder's disk


def memory_bytes() -> int:
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")


def _rate(records: list[dict], field: str, overhead: float, default: float) -> float:
    ratios = [(r[field] - overhead) / r["duration"] for r in records[-RECENT:]
              if isinstance(r.get(field), (int, float)) and (r.get("duration") or 0) >= MIN_SECONDS]
    return max(max(ratios), 0.02) if ratios else default


def _alive(pid: int) -> bool:
    """The process exists (a guard left by a dead service has launchd as its parent, which reaps it at once)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _is_our_guard(pid: int, folder: Path) -> bool:
    """The process is pipeline.guard of this watch folder (its log lies there): a pid saved long ago may name
    another program by now."""
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "pipeline.guard" in out and str(folder) in out


class Watcher:
    """add(folder, source, until, say, on_pipeline) runs one source through tools/watch.py and writes its record
    into sources.json; memory, disk_free and clock are the machine's own unless the caller gives others."""

    def __init__(self, data: Path, youtube=None, ia=None, settings_file: Path | None = None, add=None,
                 memory=memory_bytes, disk_free=None, clock=time.time, programs=None, awake=None):
        """programs(): the names of the programs a watch needs (yt-dlp, ffmpeg) that this Mac lacks. awake(): a new
        runner (popen, stop) for the caffeinate that keeps the Mac awake during a list; server.downloader.Runner
        without it."""
        self.data = Path(data)
        self.folder = self.data / FOLDER
        self.yt, self.ia = youtube, ia
        self.settings_file = settings_file
        self._add_fn = add
        self.memory = memory
        self.disk_free = disk_free or (lambda p: shutil.disk_usage(p).free)
        self.clock = clock
        self.programs = programs or (lambda: [])
        self.awake = awake
        self.awake_runner = None
        self.lock = threading.Lock()
        self.plans: dict[str, float] = {}
        self.batch: dict | None = None
        self.thread: threading.Thread | None = None
        self.stopping = threading.Event()
        self.downloader = None
        self.ffmpeg = None              # the runner of the ffmpeg that copies a download into the folder's MP4
        self.proc = None
        self._stop_old_guard()
        if (self.folder / "films").is_dir():
            self._drop_leftovers()
        self._load_batch()

    # --- the folder -------------------------------------------------------------------------------------

    def _drop_leftovers(self) -> None:
        """What a stopped server left: the videos, the download's work folders (incoming) and its own files
        (dl/downloads), proxies and the pipeline's temporary files (data/tmp, an unfinished proxy among them).
        Nothing of a watched video stays on disk."""
        for sub in ("films", "incoming", "dl/downloads", "data/proxies", "data/tmp"):
            d = self.folder / sub
            for x in d.iterdir() if d.is_dir() else ():
                if x.is_dir():
                    shutil.rmtree(x, ignore_errors=True)
                else:
                    x.unlink(missing_ok=True)

    def _stop_old_guard(self) -> None:
        """A service that died without stopping (SIGKILL, a crash) can leave its pipeline running: the guard also
        stops on its own once its parent is gone, and this makes sure before the leftovers are deleted from under
        it. The pid counts only while it is still this folder's pipeline.guard."""
        path = self.folder / GUARD
        if not path.exists():
            return
        try:
            pid = int(json.loads(path.read_text(encoding="utf-8"))["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            pid = 0
        if pid > 1 and _is_our_guard(pid, self.folder):
            log.warning("watch: stopping the pipeline a previous run of the service left (pid %d)", pid)
            for sig, wait in ((signal.SIGTERM, GUARD_STOP_SECONDS), (signal.SIGKILL, 5)):
                try:
                    os.killpg(pid, sig)
                except (ProcessLookupError, PermissionError):
                    break
                end = time.monotonic() + wait
                while time.monotonic() < end and _alive(pid):
                    time.sleep(0.2)
                if not _alive(pid):
                    break
        path.unlink(missing_ok=True)

    def _load_batch(self) -> None:
        """The last list from batch.json. One that has no end was cut short by a stop of the service: the video being
        watched is marked stopped, the ones after it not started, and the status says so."""
        try:
            b = json.loads((self.folder / BATCH).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(b, dict) or b.get("mode") not in RATE or not isinstance(b.get("items"), list):
            return
        items = [x for x in b["items"] if isinstance(x, dict) and x.get("source") in SOURCES
                 and isinstance(x.get("id"), str) and isinstance(x.get("state"), str)]
        self.batch = {"mode": b["mode"], "items": items, "started": b.get("started"), "stopped": b.get("stopped"),
                      "finished": b.get("finished")}
        if self.batch["finished"] is None:
            for x in items:
                if x["state"] in ("downloading", "analysing"):
                    x["state"] = "stopped"
                elif x["state"] == "waiting":
                    x["state"] = "not started"
            self.batch.update(stopped=self.batch["stopped"] or "server", finished=self.clock())
            self._save_batch(self.batch)

    def _save_batch(self, batch: dict) -> None:
        try:
            tmp = self.folder / (BATCH + ".tmp")
            tmp.write_text(json.dumps(batch, indent=1), encoding="utf-8")
            tmp.replace(self.folder / BATCH)
        except OSError as e:      # the list still runs; only a restart would forget it
            log.warning("watch: the list's state wasn't saved: %s", e.strerror or type(e).__name__)

    def _ensure(self) -> None:
        from tools import watch as tw
        from tools.common import Stop

        try:
            if (self.folder / tw.MARKER).is_file():
                # Written again each time: the paths in the settings go stale when the project or the data folder moves,
                # and the settings may name a model installed after the folder was made.
                (self.folder / tw.SETTINGS).write_text(tw.settings_text(self.folder, self.settings_file),
                                                       encoding="utf-8")
                tw.clone_models(self.folder, self.data / "models")
                return
            tw.make_folder(self.folder, self.data / "models", self.settings_file)
        except tw.NoClone as e:
            raise ApiError(500, "watch_no_clone") from e
        except Stop as e:
            raise ApiError(500, "watch_no_models", reason=str(e)) from e

    def _records(self) -> dict:
        try:
            return json.loads((self.folder / "sources.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def speed(self) -> list[dict]:
        try:
            runs = json.loads((self.folder / SPEED).read_text(encoding="utf-8")).get("runs")
        except (OSError, ValueError, AttributeError):
            return []
        return [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []

    def _note_speed(self, rec: dict, mode: str) -> None:
        pipe = rec.get("pipeline") or {}
        if not rec.get("duration") or not isinstance(pipe.get("seconds"), (int, float)):
            return
        runs = self.speed() + [{
            "mode": mode, "source": rec.get("source"), "duration": rec["duration"],
            "download": round((rec.get("download_s") or 0) + (rec.get("remux_s") or 0), 1),
            "seconds": pipe["seconds"], "peak_mb": max((pipe.get("peak_mb") or {}).values(), default=None),
            "at": round(self.clock())}]
        tmp = self.folder / (SPEED + ".tmp")
        try:
            tmp.write_text(json.dumps({"runs": runs[-KEEP:]}, indent=1), encoding="utf-8")
            tmp.replace(self.folder / SPEED)
        except OSError as e:      # the list goes on; the estimate keeps the earlier runs
            log.warning("watch: the speed record wasn't saved: %s", e.strerror or type(e).__name__)

    # --- the list and its estimate ----------------------------------------------------------------------

    def _details(self, source: str, vid: str) -> tuple[str, float | None]:
        """Title and length: a YouTube video from the service's memory or one details request; an Internet
        Archive film only from the service's own recent results (archive_search)."""
        if source == "youtube":
            if self.yt is None or not getattr(self.yt, "bridge", True):
                raise ApiError(404, "watch_off", source="YouTube")
            hit = self.yt.known(vid)
            if hit is None or not hit.get("duration"):
                info, _ = self.yt.video(vid)
                return info.get("title") or vid, info.get("duration")
            return hit.get("title") or vid, hit.get("duration")
        if self.ia is None:
            raise ApiError(404, "watch_off", source="Internet Archive")
        from .openarchives import clip_id

        _, title, length = self.ia.length(clip_id(vid))
        return title or vid, length

    def _items(self, videos: list[dict]) -> list[dict]:
        from server.downloader import BRIDGE_SOURCES

        if not 1 <= len(videos) <= MAX_VIDEOS:
            raise ApiError(400, "watch_count", max=MAX_VIDEOS)
        out, keys = [], set()
        for v in videos:
            source, vid = v.get("source"), v.get("id")
            if source not in SOURCES or not isinstance(vid, str) or not BRIDGE_SOURCES[source][0].fullmatch(vid):
                raise ApiError(400, "bad_body", field="video")
            line, reason = (str(v.get("line") or "").strip()[:TEXT_MAX], str(v.get("reason") or "").strip()[:TEXT_MAX])
            if not line or not reason:
                raise ApiError(400, "bad_body", field="line" if not line else "reason")
            key = f"{source}-{vid}"
            if key in keys:
                raise ApiError(400, "watch_twice", video=vid)
            keys.add(key)
            out.append({"key": key, "source": source, "id": vid, "line": line, "reason": reason})
        for x in out:
            x["title"], x["duration"] = self._details(x["source"], x["id"])
        return out

    def _watched(self, key: str, mode: str, records: dict) -> bool:
        """Done before with at least the steps asked now: a full watch covers a light one."""
        rec = records.get(key) or {}
        return rec.get("state") == "done" and (mode == "light" or rec.get("until") is None)

    def estimate(self, item: dict, mode: str, runs: list[dict] | None = None) -> float | None:
        """Seconds for one video on this Mac: download and analysis, from speed.json; None for an unknown length."""
        d = item.get("duration")
        if not d:
            return None
        runs = self.speed() if runs is None else runs
        work = _rate([r for r in runs if r.get("mode") == mode], "seconds", OVERHEAD[mode], RATE[mode])
        dl = _rate([r for r in runs if r.get("source") == item["source"]], "download", DL_OVERHEAD,
                   DL_RATE[item["source"]])
        return round(OVERHEAD[mode] + work * d + DL_OVERHEAD + dl * d, 1)

    def _checks(self, mode: str) -> str | None:
        """Refuses what this Mac cannot do; returns a warning code for what it can do with care."""
        missing = self.programs()
        if missing:
            raise ApiError(503, "watch_no_program", program=missing[0])
        free = self.disk_free(self.data)
        if free < DISK_MIN_GB * 1e9:
            raise ApiError(507, "watch_disk", free=round(free / 1e9), need=DISK_MIN_GB)
        if mode != "full":
            return None
        gb = self.memory() / 2**30
        if gb < FULL_MIN_GB:
            raise ApiError(400, "watch_full_memory", gb=round(gb), need=FULL_MIN_GB)
        return "memory_tight" if gb < FULL_TIGHT_GB else None

    def _plan(self, videos: list[dict], full: bool) -> dict:
        mode = "full" if full else "light"
        warning = self._checks(mode)
        items = self._items(videos)
        runs, records = self.speed(), self._records()
        for x in items:
            x["watched"] = self._watched(x["key"], mode, records)
            x["seconds"] = 0 if x["watched"] else self.estimate(x, mode, runs)
        known = [x["seconds"] for x in items if x["seconds"] is not None]
        return {"key": mode + "|" + ",".join(x["key"] for x in items), "mode": mode, "items": items,
                "seconds": round(sum(known), 1), "unknown": sum(x["seconds"] is None for x in items),
                "runs": sum(r.get("mode") == mode for r in runs), "memory_gb": round(self.memory() / 2**30),
                "warning": warning, "running": self.running()}

    def plan(self, videos: list[dict], full: bool = False) -> dict:
        """The list as it would run, with the time on this Mac. Nothing is downloaded; start() takes this list
        within PLAN_SECONDS."""
        p = self._plan(videos, full)
        with self.lock:
            now = self.clock()
            self.plans = {k: t for k, t in self.plans.items() if now - t <= PLAN_SECONDS}
            self.plans[p["key"]] = now
        return p

    # --- the run ----------------------------------------------------------------------------------------

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self, videos: list[dict], full: bool = False) -> dict:
        """Runs a list that plan() showed: in the background, one video at a time."""
        p = self._plan(videos, full)
        with self.lock:
            if self.running():
                done = sum(x["state"] in ("done", "failed") for x in self.batch["items"])
                raise ApiError(409, "watch_busy", done=done, total=len(self.batch["items"]))
            t = self.plans.pop(p["key"], None)
            if t is None or self.clock() - t > PLAN_SECONDS:
                raise ApiError(409, "watch_not_planned")
            self._ensure()
            for x in p["items"]:
                x["state"] = "done" if x["watched"] else "waiting"
            self.batch = {"mode": p["mode"], "items": p["items"], "started": self.clock(), "stopped": None,
                          "finished": None}
            self._save_batch(self.batch)
            self.stopping.clear()
            self.thread = threading.Thread(target=self._run, args=(self.batch,), name="watch", daemon=True)
            self.thread.start()
        return self.status()

    def _run(self, batch: dict) -> None:
        self._hold_awake()
        try:
            self._run_list(batch)
        except Exception:  # noqa: BLE001 - logged here: the thread would otherwise end with a bare traceback
            log.exception("watch: the list stopped")
        finally:
            self._end_list(batch)
            self._release_awake()

    def _end_list(self, batch: dict) -> None:
        """The list has ended, also when an error stopped it between videos: nothing stays waiting or in progress,
        and the list gets its end time."""
        for item in batch["items"]:
            if item["state"] == "waiting":
                item["state"] = "not started"
            elif item["state"] in ("downloading", "analysing"):
                item.update(state="failed", error=item.get("error") or "the list stopped")
        batch["finished"] = self.clock()
        self._save_batch(batch)

    def _hold_awake(self) -> None:
        """Keeps the Mac from idle sleep while the list runs: caffeinate -i ends with the list (done, failed or
        stopped), and -w ends it on its own if the service dies first. A closed lid on battery still sleeps the Mac:
        macOS forces that."""
        if self.awake is None:
            from server.downloader import Runner

            runner = Runner()
        else:
            runner = self.awake()
        self.awake_runner = runner
        if self.stopping.is_set():      # stop() came before the runner was set: nothing may start now
            runner.stop()
            return
        try:
            runner.popen([CAFFEINATE, "-i", "-w", str(os.getpid())])
        except OSError as e:            # the list still runs; the Mac may sleep when it is idle
            log.warning("watch: the Mac isn't kept awake during the list: %s", e)

    def _release_awake(self) -> None:
        runner, self.awake_runner = self.awake_runner, None
        if runner is not None:
            runner.stop()

    def _run_list(self, batch: dict) -> None:
        for item in batch["items"]:
            if item["state"] != "waiting":
                continue
            if self.stopping.is_set() or batch["stopped"]:
                item["state"] = "not started"
                continue
            item.update(state="downloading", began=self.clock())
            self._save_batch(batch)
            try:
                code = self._one(item, batch["mode"])
            except Exception as e:  # noqa: BLE001 - one video's trouble must not stop the server's thread silently
                from tools.common import Stop

                if isinstance(e, Stop):      # its text says what happened and what to do
                    log.warning("watch: %s: %s", item["key"], e)
                else:
                    log.exception("watch: %s", item["key"])
                item.update(state="failed", error=str(e)[:200] if isinstance(e, Stop) else type(e).__name__)
                self._save_batch(batch)
                continue
            rec = self._records().get(item["key"]) or {}
            item["took"] = round(self.clock() - item["began"], 1)
            state = rec.get("state") or "failed"
            item["state"] = "done" if state == "done" else ("stopped" if state == "stopped" else "failed")
            if state == "done":
                self._note_speed(rec, batch["mode"])
                item["shots"] = self._count(rec.get("hash"))
            else:
                item["error"] = rec.get("error") or str((rec.get("pipeline") or {}).get("last") or "")[:200] or state
                if rec.get("message"):          # the readable text of a download or YouTube error code
                    item["message"] = str(rec["message"])[:300]
            if code == 3 or state == "robot":
                batch["stopped"] = "robot"
            elif (rec.get("pipeline") or {}).get("code") == 3:
                batch["stopped"] = "memory"
            elif self.stopping.is_set():
                batch["stopped"] = "server"
            self._save_batch(batch)

    def _one(self, item: dict, mode: str) -> int:
        until = LIGHT_UNTIL if mode == "light" else None

        def say(text: str) -> None:
            if text.startswith("  downloaded"):
                item["state"] = "analysing"
                self._save_batch(self.batch)

        source = f"{item['source']}:{item['id']}"
        try:
            if self._add_fn is not None:
                return self._add_fn(self.folder, source, until, say, self._pipeline)
            return self._add(source, until, say)
        finally:
            (self.folder / GUARD).unlink(missing_ok=True)      # the pipeline has ended: no guard to look for

    def _add(self, source: str, until: str | None, say) -> int:
        from tools import watch as tw

        from server.downloader import Runner

        d = tw.make_downloader(self.folder, ytdlp=self._ytdlp())
        self.downloader, self.ffmpeg = d, Runner()
        if self.stopping.is_set():      # stop() came before they were set: nothing may start now
            d.stop()
            self.ffmpeg.stop()
        budget = tw.Budget(self.yt) if self.yt is not None else None
        try:
            return tw.add(self.folder, [source], say=say, until=until, downloader=d, budget=budget,
                          on_pipeline=self._pipeline, ffmpeg_runner=self.ffmpeg)
        finally:
            self.downloader = self.ffmpeg = None

    def _ytdlp(self) -> str:
        """[downloader] ytdlp of the service's settings: a watch runs the same yt-dlp as the Download tab and the
        check before a list (programs)."""
        if self.settings_file is None:
            return ""
        from .config import read
        from .downloader import Settings

        try:
            return Settings.from_toml(read(self.settings_file).get("downloader", {})).ytdlp
        except (OSError, ValueError):     # checked when the service started; the default yt-dlp then
            return ""

    def _pipeline(self, proc) -> None:
        self.proc = proc
        try:
            (self.folder / GUARD).write_text(json.dumps({"pid": proc.pid}), encoding="utf-8")
        except OSError as e:
            log.warning("watch: the pipeline's pid wasn't saved: %s", e.strerror or type(e).__name__)
        if self.stopping.is_set():      # the service stopped while the video was being prepared
            self._kill(proc)

    def stop(self) -> None:
        """With the server: the download, the pipeline and the caffeinate of the list stop; the next start deletes
        what they left."""
        self.stopping.set()
        d, ff, proc = self.downloader, self.ffmpeg, self.proc
        if d is not None:
            d.stop()
        if ff is not None:
            ff.stop()
        if proc is not None:
            self._kill(proc)
        self._release_awake()

    @staticmethod
    def _kill(proc) -> None:
        """The pipeline's guard stops its whole process group on SIGTERM."""
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass

    def status(self) -> dict:
        """The list being run or the last one: each video's state, shots and time; seconds left by speed.json,
        so the estimate follows this Mac after every video."""
        b = self.batch
        if b is None:
            return {"running": False, "mode": None, "items": [], "left": 0, "stopped": None}
        runs, now, left = self.speed(), self.clock(), 0.0
        items = []
        for x in b["items"]:
            est = self.estimate(x, b["mode"], runs)
            if x["state"] == "waiting":
                left += est or 0
            elif x["state"] in ("downloading", "analysing"):
                left += max((est or 0) - (now - x.get("began", now)), 0)
            items.append({k: x.get(k) for k in ("key", "source", "id", "title", "duration", "line", "reason",
                                                "state", "shots", "error", "message", "took")} | {"seconds": est})
        return {"running": self.running(), "mode": b["mode"], "items": items, "left": round(left),
                "stopped": b["stopped"]}

    # --- what was seen ----------------------------------------------------------------------------------

    def _db(self) -> sqlite3.Connection:
        from .search import open_readonly

        conn = open_readonly(self.folder / "data" / "library.db")
        conn.row_factory = sqlite3.Row
        return conn

    def _count(self, file_hash: str | None) -> int | None:
        if not file_hash:
            return None
        try:
            with self._db() as conn:
                return conn.execute("SELECT count(*) FROM shots s JOIN films f ON f.id = s.film_id "
                                    "WHERE f.file_hash = ? AND s.is_black = 0 AND s.is_transition = 0",
                                    (file_hash,)).fetchone()[0]
        except sqlite3.Error:
            return None

    def shots(self, source: str, vid: str, page: int = 1) -> dict:
        """One page of a watched video's shots: number, start and end in seconds, one preview frame each (the
        middle one of the shot's previews)."""
        key = f"{source}-{vid}"
        rec = self._records().get(key) or {}
        if rec.get("state") != "done" or not rec.get("hash"):
            raise ApiError(404, "watch_not_watched")
        try:
            with self._db() as conn:
                film = conn.execute("SELECT id, width, height FROM films WHERE file_hash = ?",
                                    (rec["hash"],)).fetchone()
                rows = conn.execute("SELECT start_time, end_time, thumb_paths FROM shots WHERE film_id = ? AND "
                                    "is_black = 0 AND is_transition = 0 ORDER BY shot_no",
                                    (film["id"],)).fetchall() if film else []
        except sqlite3.Error as e:
            raise ApiError(404, "watch_not_watched") from e
        pages = max(1, -(-len(rows) // PAGE))
        if not 1 <= page <= pages:
            raise ApiError(400, "bad_param", field="page")
        first = (page - 1) * PAGE
        out = []
        for i, r in enumerate(rows[first:first + PAGE]):
            thumbs = json.loads(r["thumb_paths"] or "[]")
            out.append({"n": first + i + 1, "start": round(r["start_time"], 2), "end": round(r["end_time"], 2),
                        "thumb": thumbs[len(thumbs) // 2] if thumbs else None})
        ratio = film["height"] / film["width"] if film and film["width"] and film["height"] else 9 / 16
        return {"key": key, "source": source, "id": vid, "title": rec.get("title"), "duration": rec.get("duration"),
                "mode": "full" if rec.get("until") is None else "light", "count": len(rows), "page": page,
                "pages": pages, "ratio": round(ratio, 4), "shots": out}

    def sheet(self, source: str, vid: str, page: int = 1, cols: int = 8, w: int = 190) -> tuple[bytes, int]:
        s = self.shots(source, vid, page)
        if not s["shots"]:
            raise ApiError(404, "watch_no_shots")
        root = (self.folder / "data").resolve()
        cells = []
        for x in s["shots"]:
            p = (root / x["thumb"]).resolve() if x["thumb"] else None
            cells.append((p if p is not None and root in p.parents and p.is_file() else None, _mmss(x["start"])))
        return sh.render(cells, cols, w, ratio=s["ratio"], first=s["shots"][0]["n"])


def _mmss(t: float) -> str:
    m, s = divmod(t, 60)
    return f"{int(m)}:{s:04.1f}"
