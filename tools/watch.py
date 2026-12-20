"""Watching long videos on this Mac for the service (server/watch.py): a YouTube video or an Internet Archive film is
downloaded at up to 480p, run through the same pipeline as the films of the library and deleted.

The watch folder is a library of its own: its settings build on the project's settings, and its films folder, data
folder and films.csv live inside it. Nothing goes into the library's films folder or data folder.

Each source goes through these steps, and the next source starts only after the previous one is deleted:
1. Download (server/downloader.py, the code of the Download tab): the address is built from the source and the
   number (downloader.bridge_url), yt-dlp runs with --ignore-config and --no-plugin-dirs, without cookies, through
   the service's own proxy that refuses addresses of this Mac and the local network; the download reads the
   checked answer only; size, time and stall limits stop it. One video stream at up to 480p (the lowest the site
   has when none is that low); an Internet Archive file comes with its sound, which step 2 drops: the pipeline
   does not read sound.
2. The downloaded file is opened only as a file and only in the containers of the downloader's whitelist
   (INPUT_GUARD): ffprobe checks it, ffmpeg copies its video stream into an MP4 of our own (or encodes it to
   H.264 when the codec does not go into MP4), and the download is deleted. The pipeline sees only that MP4.
   Nothing in the downloaded file is run: its video stream is only decoded.
3. The pipeline (prepare, cut, subs, embed, recut, index) runs under the memory guard (pipeline/guard.py),
   with --only for this film. The MP4 and its proxy are deleted right after, whatever the result; the shots,
   their preview frames, frame vectors and the index stay in the folder.

YouTube: every yt-dlp run for YouTube (details and download) goes through the service's launch queue and budget
(server/youtube.py: 60 runs per 10 minutes, 2 s apart, a 30-minute pause after a robot check), shared with the
bridge's searches and frames. A robot check stops the list.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .common import PROJECT, Stop, gb, read_json, write_json

MARKER = ".shot-library-watch"
SETTINGS = "settings.toml"
SOURCES = "sources.json"
CATALOG_COLUMNS = ("file_hash", "filename", "title", "year", "director", "rights", "attribution", "notes", "kind",
                   "era", "country", "mixed")
# The folders of the Base model, which tools.models always installs; the cutting model lies in pipeline/weights.
MODEL_DIRS = ("siglip2-base-patch16-256", "siglip2-onnx")

WATCH_HEIGHT = 480                  # px: the tallest stream taken; the pipeline's proxy is 360 px anyway
MAX_GB = 4.0                        # one download; a 480p stream of a two-hour film is well under it
HEAVY_PER_HOUR = 1.5e9              # bytes per hour: a heavier stream (an archive original) only when no other
MAX_MINUTES = 90                    # one download
STALL_SECONDS = 300                 # no output and no file change for this long stops the download
REMUX_SECONDS = 20 * 60             # copying or encoding the video stream
PIPELINE_SECONDS = 4 * 3600         # one source through the pipeline
CLONE_SECONDS = 600                 # copying the model files into the watch folder
SOURCE_RE = re.compile(r"(youtube|ia):(.+)")
# Video codecs the pipeline may decode. Anything else in the downloaded file is refused before the pipeline sees
# it: a decoder is the one part that reads the stream itself.
CODECS = ("h264", "hevc", "vp9", "vp8", "av1", "mpeg4", "mpeg2video", "mpeg1video", "theora")
COPY_CODECS = ("h264", "hevc", "vp9", "av1", "mpeg4")   # go into MP4 without encoding


# --- the watch folder -----------------------------------------------------------------------------

def settings_text(work: Path, extends: Path | None = None) -> str:
    return (f"extends = {json.dumps(str(extends or PROJECT / SETTINGS))}\n"
            f"films_dir = {json.dumps(str(work / 'films'))}\n"
            f"data_dir = {json.dumps(str(work / 'data'))}\n"
            f"films_csv = {json.dumps(str(work / 'films.csv'))}\n")


def make_folder(work: Path, models: Path, extends: Path | None = None) -> Path:
    """The watch folder's layout, settings and model files. The service keeps it inside its data folder
    (server/watch.py) and never deletes it as a whole. extends: the settings file the folder's settings build on
    (the project's settings.toml without it)."""
    models = models_of(models)
    for d in ("films", "data", "dl", "incoming", "logs"):
        (work / d).mkdir(parents=True, exist_ok=True)
    (work / SETTINGS).write_text(settings_text(work, extends), encoding="utf-8")
    (work / "films.csv").write_text(",".join(CATALOG_COLUMNS) + "\n", encoding="utf-8")
    clone_models(work, models)
    (work / MARKER).write_text("Shot Library watches videos for Claude here. Each video is deleted after its "
                               "analysis.\n", encoding="utf-8")
    return work


def models_of(models: Path) -> Path:
    """The library's models folder; Stop when it doesn't have what the pipeline needs."""
    models = models.expanduser().absolute()
    missing = [d for d in MODEL_DIRS if not (models / d).is_dir()]
    if missing:
        raise Stop(f"The search model files aren't in {models} ({', '.join(missing)} missing). Download them "
                   "in Terminal: uv run python -m tools.models")
    return models


def clone_models(work: Path, models: Path) -> None:
    """The library's model files in the watch folder. cp -c makes APFS clones: they take no extra space and are not
    shared with the library. The copy there goes first: it may be left by a failed try or be older than a model
    installed since, and cp -R into an existing folder would put the models into models/models."""
    models = models_of(models)
    dst = work / "data" / "models"
    if dst.is_dir() and not dst.is_symlink():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = subprocess.run(["cp", "-c", "-R", str(models), str(dst)], capture_output=True, text=True,
                             timeout=CLONE_SECONDS)
    except subprocess.TimeoutExpired:
        shutil.rmtree(dst, ignore_errors=True)
        raise Stop(f"The model files weren't copied in {CLONE_SECONDS // 60} min: the disk of {work} may be slow "
                   "or busy. Try again.") from None
    if res.returncode != 0:
        shutil.rmtree(dst, ignore_errors=True)
        err = res.stderr.strip()
        if re.search(r"not supported|ENOTSUP|clonefile", err, re.I):
            raise NoClone(f"The disk of {work} can't clone files (it isn't APFS), so the model files weren't "
                          "copied. Put the folder on an APFS disk.")
        raise Stop(f"The model files weren't copied: {err[:300]}")


class NoClone(Stop):
    """The folder's disk can't make APFS clones (cp -c)."""


# --- download -------------------------------------------------------------------------------------

def parse_source(text: str) -> tuple[str, str]:
    from server.downloader import BRIDGE_SOURCES

    m = SOURCE_RE.fullmatch(text.strip())
    if not m or not BRIDGE_SOURCES[m.group(1)][0].fullmatch(m.group(2)):
        raise Stop(f"{text!r} isn't a source. Write youtube:<11-character id> or ia:<archive.org identifier>.")
    return m.group(1), m.group(2)


def source_key(source: str, vid: str) -> str:
    return f"{source}-{vid}"


def pick_stream(video: list[dict], duration: float | None, height: int = WATCH_HEIGHT) -> dict | None:
    """The stream to watch from the downloader's list (parse_formats): a video-only stream when there is one; the
    tallest at or below height, then H.264 or MP4 (they go into MP4 without encoding), a direct file before HLS
    segments, the smaller file. A stream heavier than HEAVY_PER_HOUR (an archive's original) only when nothing
    lighter is that tall. With nothing that low, the shortest stream."""
    if not video:
        return None
    pool = [v for v in video if not v["has_audio"]] or video

    def heavy(v: dict) -> bool:
        return bool(v["size"] and duration and v["size"] / duration * 3600 > HEAVY_PER_HOUR)

    low = [v for v in pool if v["h"] <= height]
    if low:
        light = [v for v in low if not heavy(v)] or low
        return max(light, key=lambda v: (v["h"], v["codec"] == "h264", v.get("ext") in ("mp4", "m4v"),
                                         v.get("direct", True), -(v["size"] or 0)))
    return min(pool, key=lambda v: (v["h"], heavy(v), v["size"] or 0))


# yt-dlp chooses by this rule only when the chosen stream has no usable id: up to 480p, video alone when the site
# has it, else the lowest.
FALLBACK_FORMAT = f"bv*[height<=?{WATCH_HEIGHT}]/b[height<=?{WATCH_HEIGHT}]/wv*/w"
WATCH_PRESET = "watch"


def _downloader_class():
    from server.downloader import Downloader

    class WatchDownloader(Downloader):
        """The Download tab's downloader with one more kind of download: a single video stream for watching.
        Everything else (link checks, the proxy, the checked answer, limits, the temporary folder, ffprobe with
        the whitelist) is the parent's."""

        def fetch_thumb(self, pid, d):
            return None         # no cover: nothing goes online besides the details and the stream

        def build_args(self, job, exe, work, info_json):
            if job.preset != WATCH_PRESET:
                return super().build_args(job, exe, work, info_json)
            from dataclasses import replace

            # The "best" arguments with one stream id download exactly that stream into MP4.
            args = super().build_args(replace(job, preset="best"), exe, work, info_json)
            if not job.fmt:
                args[args.index("-f") + 1] = FALLBACK_FORMAT
            return args

    return WatchDownloader


@dataclass
class Fetched:
    path: Path
    bytes: int
    info: dict
    title: str
    duration: float | None
    seconds: float
    stream: dict | None = None


class Captured(logging.Handler):
    """yt-dlp error lines that the downloader writes to its log from one thread: they tell a robot check from other
    refusals. The probe and the download of a watch run in the caller's thread (fetch); lines of other downloads
    (the service's Download tab) come from other threads and are left out."""

    def __init__(self, thread: int):
        super().__init__(logging.INFO)
        self.thread = thread
        self.lines: list[str] = []

    def emit(self, record):
        if record.thread == self.thread:
            self.lines.append(record.getMessage())


def make_downloader(work: Path, settings=None, ytdlp: str = "", **kw):
    """ytdlp: the path to yt-dlp from [downloader] ytdlp (empty: Homebrew's, then the one on PATH). kw: passed to
    the Downloader (its runner, resolver and pictures)."""
    from server.downloader import Settings

    s = settings or Settings(ytdlp=ytdlp, max_gb=MAX_GB, max_minutes=MAX_MINUTES, stall_seconds=STALL_SECONDS,
                             check_updates=False, auto_update=False, max_jobs=1)
    d = _downloader_class()(work / "dl", s, forbidden=(work / "data", work / "films"), start_threads=False, **kw)
    d.add_folder(str(work / "incoming"))
    return d


class Budget:
    """The service's YouTube launch queue and budget (server/youtube.py), shared with the bridge's searches and
    frames, for the runs of a watch."""

    def __init__(self, yt):
        self.yt = yt
        self.runs = 0
        self.waited = 0.0             # seconds spent waiting for the queue and the budget

    def launch(self, what: str, fn):
        """fn() as one launch of the YouTube budget. The launch takes its place in the shared queue (the GAP pause,
        BUDGET, the pause after a robot check) and leaves it before fn() runs: a download takes minutes, and the
        bridge's searches and frames must not wait for it. A robot check in this thread's yt-dlp lines becomes
        yt_robot and pauses the budget; other errors pass through. The time spent waiting for the queue and the
        budget adds up in waited, so the watch's speed record leaves it out."""
        from server.downloader import DownloadError
        from server.youtube import YouTubeError, classify

        t0 = time.monotonic()
        try:
            while True:
                try:
                    self.yt._launch(lambda: None, lambda _exe: None, what)
                    break
                except YouTubeError as e:
                    if e.code != "yt_busy":
                        raise
                    # The budget is spent: wait until the oldest run leaves the window, as the bridge would.
                    time.sleep(e.params.get("seconds", 60))
        finally:
            self.waited += time.monotonic() - t0
        self.runs += 1
        cap = Captured(threading.get_ident())
        dl_log = logging.getLogger("server.downloader")
        # The service logs at INFO; a logger set higher (in tests) is lowered for the launch: the lines are needed.
        level = None if dl_log.isEnabledFor(logging.INFO) else dl_log.level
        if level is not None:
            dl_log.setLevel(logging.INFO)
        dl_log.addHandler(cap)
        try:
            return fn()
        except DownloadError as e:
            if e.code in ("dl_robot", "dl_rate_limited") or classify(cap.lines) == "yt_robot":
                self.yt.robot_pause()
                raise YouTubeError(503, "yt_robot") from e
            raise
        finally:
            dl_log.removeHandler(cap)
            if level is not None:
                dl_log.setLevel(level)


def fetch(d, source: str, vid: str, budget: Budget | None, say=print) -> Fetched:
    """Downloads one video stream into the folder's incoming. Runs the parent's probe and download in this thread.
    budget: needed for a YouTube source."""
    import uuid

    from server.downloader import DownloadError, Job, _gb

    t0 = time.monotonic()
    waited = budget.waited if budget is not None else 0.0

    def run(what, fn):
        return budget.launch(what, fn) if source == "youtube" else fn()

    view = run("watch details", lambda: d.probe_video(source, vid))
    p, raw = d._probe(view["id"])
    stream = pick_stream(p["video"], p["duration"])
    fmt = stream["id"] if stream and stream.get("id") else None
    need = (stream or {}).get("size") or 0
    if need > MAX_GB * 1e9:
        raise DownloadError(400, "dl_too_big", size=_gb(need), max=_gb(MAX_GB * 1e9))
    folder = Path(d.folders[0])
    free = shutil.disk_usage(folder).free
    if need * 1.1 > free:
        raise DownloadError(507, "dl_no_space", folder=folder.name, need=_gb(need * 1.1), free=_gb(free))
    job = Job(id=uuid.uuid4().hex[:12], url=p.get("source") or p["page"], probe=p, preset=WATCH_PRESET,
              height=WATCH_HEIGHT, audio_format="wav", start=None, end=None, folder=folder, raw=raw,
              expected=need or None, fmt=fmt)
    with d.lock:
        d.jobs[job.id] = job
        d.order.append(job.id)
    say(f"  downloading {p['title'][:60]!r}, {_mmss(p['duration'])}, stream "
        f"{(stream or {}).get('w', '?')}x{(stream or {}).get('h', '?')} {(stream or {}).get('codec') or '?'}"
        f"{', about ' + gb(need) if need else ''}")

    def download():
        d._run(job)
        if job.state != "done":
            raise DownloadError(500, job.error or "dl_failed", **(job.error_params or {}))
        return job

    run("watch download", download)
    # The download's own time: waiting for the YouTube queue and budget says nothing about this Mac's speed.
    queued = budget.waited - waited if budget is not None else 0.0
    return Fetched(path=job.path, bytes=job.bytes or 0, info=job.info, title=p["title"], duration=p["duration"],
                   seconds=time.monotonic() - t0 - queued, stream=stream)


def _mmss(sec) -> str:
    if not sec:
        return "?"
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# --- the file the pipeline reads ------------------------------------------------------------------

def own_mp4(src: Path, dst: Path, info: dict, ffmpeg: str = "ffmpeg", runner=None) -> str:
    """Copies the video stream of the downloaded file into an MP4 written by our ffmpeg, or encodes it to H.264
    when the codec does not go into MP4. Opens src only as a file, only in the downloader's container whitelist.
    Returns how: copy or h264. Raises Stop for a file without a known video stream."""
    from server.downloader import INPUT_GUARD, Runner, RunnerStopped
    from server.export import EVEN_FRAME

    codec = info.get("video_codec")
    if codec not in CODECS:
        raise Stop(f"The downloaded file has no video stream the pipeline reads ({codec or 'none found'}).")
    runner = runner or Runner()
    head = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *INPUT_GUARD, "-i", str(src),
            "-map", "0:v:0", "-an", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1"]
    tail = ["-movflags", "+faststart", "-f", "mp4", str(dst)]
    tries = []
    if codec in COPY_CODECS:
        tries.append(("copy", ["-c:v", "copy"]))
    tries.append(("h264", ["-vf", EVEN_FRAME, "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"]))
    last = ""
    for how, mid in tries:
        try:
            res = runner.run([*head, *mid, *tail], timeout=REMUX_SECONDS)
        except RunnerStopped:
            raise Stop("ffmpeg was stopped.") from None
        except subprocess.TimeoutExpired:
            dst.unlink(missing_ok=True)
            raise Stop(f"ffmpeg didn't finish the video in {REMUX_SECONDS // 60} min.") from None
        if res.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
            return how
        dst.unlink(missing_ok=True)
        if res.returncode < 0:      # stopped by a signal (the service stops): no second try
            raise Stop("ffmpeg was stopped.")
        last = (res.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        last = last[0][:300]
    raise Stop(f"ffmpeg couldn't read the downloaded video: {last}")


def sha256(path: Path) -> str:
    from .common import hash_file

    return hash_file(path)


def add_to_catalog(work: Path, file_hash: str, filename: str, title: str, note: str) -> None:
    """One row in FOLDER/films.csv. The title is cleaned text from the site's answer. A source tried again after a
    failure gives the same file: its row is already there, and a second one would stop the pipeline for every film."""
    with open(work / "films.csv", encoding="utf-8", newline="") as f:
        if any(r.get("file_hash") == file_hash for r in csv.DictReader(f)):
            return
    row = {"file_hash": file_hash, "filename": filename, "title": title.replace("\n", " ")[:200], "notes": note}
    buf = io.StringIO()
    csv.DictWriter(buf, fieldnames=CATALOG_COLUMNS, lineterminator="\n").writerow(row)
    with open(work / "films.csv", "a", encoding="utf-8") as f:
        f.write(buf.getvalue())


# --- pipeline -------------------------------------------------------------------------------------

GUARD_PEAK_RE = re.compile(r"\[guard\] (?:\d\d:\d\d:\d\d )?finished in (\d+) s, exit code (-?\d+), "
                           r"peak memory by process, MB: (.*?);")


def guard_result(text: str) -> tuple[dict[str, float], str]:
    """The guard's peak memory by process (MB) and the last line of the output."""
    peaks: dict[str, float] = {}
    m = None
    for m in GUARD_PEAK_RE.finditer(text):
        pass
    if m:
        for part in m.group(3).split(","):
            name, _, mb = part.strip().rpartition(" ")
            try:
                peaks[name] = float(mb)
            except ValueError:
                pass
    last = [ln for ln in text.splitlines() if ln.strip()][-1:] or [""]
    return peaks, last[0][:300]


def run_pipeline(work: Path, file_hash: str, log_path: Path, until: str | None = None, on_start=None) -> dict:
    """pipeline all --only this film, under the memory guard, output to log_path. Returns the exit code, the
    seconds and the guard's peak memory by process (MB). until: the last pipeline step (all of them without it).
    on_start(proc): called with the guard's process, so a caller can stop its process group."""
    # --with-parent: the guard stops the pipeline when this process is gone (the service killed, a crash).
    cmd = [sys.executable, "-m", "pipeline.guard", "--with-parent", "--log", str(log_path.with_suffix(".guard.log")),
           "--", sys.executable, "-m", "pipeline", "all", "--settings", str(work / SETTINGS), "--only", file_hash[:16],
           *(["--until", until] if until else [])]
    t0 = time.monotonic()
    with open(log_path, "wb") as out:
        proc = subprocess.Popen(cmd, cwd=PROJECT, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True)
        if on_start is not None:
            on_start(proc)
        try:
            code = proc.wait(PIPELINE_SECONDS)
        except BaseException:
            # Too long, or the watch was stopped: the guard stops the pipeline's whole process group on SIGTERM.
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                code = proc.wait(120)
            except subprocess.TimeoutExpired:
                # the guard didn't end on SIGTERM: the whole group is killed
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                code = proc.wait(10)
            if sys.exc_info()[0] is not subprocess.TimeoutExpired:
                raise
    peaks, last = guard_result(log_path.read_text(encoding="utf-8", errors="replace"))
    return {"code": code, "seconds": round(time.monotonic() - t0, 1), "peak_mb": peaks, "last": last}


def drop_media(work: Path, filename: str | None, file_hash: str | None) -> None:
    """Deletes the source's MP4 and its proxy: no copy of the video stays on disk. Also the download's work folder
    (incoming) and the pipeline's temporary files (data/tmp): a pipeline stopped by a signal (the memory guard, the
    time limit, the service stopping) leaves its unfinished proxy there."""
    if filename:
        (work / "films" / filename).unlink(missing_ok=True)
    if file_hash:
        (work / "data" / "proxies" / f"{file_hash}.mp4").unlink(missing_ok=True)
    for sub in ("incoming", "data/tmp"):
        empty_folder(work / sub)


def empty_folder(folder: Path) -> None:
    """Deletes what lies in folder, not the folder itself."""
    for x in folder.iterdir() if folder.is_dir() else ():
        if x.is_dir() and not x.is_symlink():
            shutil.rmtree(x, ignore_errors=True)
        else:
            x.unlink(missing_ok=True)


# --- add ------------------------------------------------------------------------------------------

def add(work: Path, sources: list[str], say=print, until: str | None = None, downloader=None,
        budget: Budget | None = None, on_pipeline=None, ffmpeg_runner=None) -> int:
    """Downloads, analyses and deletes each source in turn. Returns 0, 1 if a source failed, 3 after a robot check.
    until: the last pipeline step ("cut" is the light watch: cuts and preview frames); a source done before is
    skipped unless it was done with fewer steps than asked now. downloader: the caller's own. budget: the service's
    YouTube budget, needed for a YouTube source. on_pipeline: see run_pipeline's on_start. ffmpeg_runner: runs the
    ffmpeg of own_mp4, so a caller can stop it (Runner.stop)."""
    from server.downloader import DownloadError
    from server.messages import MESSAGES, message
    from server.youtube import YouTubeError

    work = work.expanduser().absolute()
    if not (work / MARKER).is_file():       # the folder's files are deleted below: only in a watch folder
        raise Stop(f"{work} isn't a watch folder of Shot Library.")
    parsed = [parse_source(s) for s in sources]
    if budget is None and any(source == "youtube" for source, _ in parsed):
        raise Stop("YouTube is turned off in settings ([youtube] bridge = false), so its videos can't be watched.")
    d = downloader or make_downloader(work)
    if not d.ytdlp():
        raise Stop("yt-dlp isn't installed: brew install yt-dlp")
    if not d.ffmpeg():
        raise Stop("ffmpeg isn't installed: brew install ffmpeg")
    reg = read_json(work / SOURCES)
    failed = 0
    try:
        for source, vid in parsed:
            key = source_key(source, vid)
            old = reg.get(key, {})
            if old.get("state") == "done" and (until is not None or old.get("until") is None):
                say(f"{key}: already watched")
                continue
            say(f"{key}:")
            rec: dict = {"source": source, "id": vid, "until": until, "started": time.time()}
            filename = file_hash = None
            before = budget.runs if budget is not None else 0
            try:
                got = fetch(d, source, vid, budget, say)
                rec.update(title=got.title, duration=got.duration, bytes=got.bytes, download_s=round(got.seconds, 1),
                           stream=got.stream, codec=got.info.get("video_codec"),
                           frame=f"{got.info.get('width')}x{got.info.get('height')}")
                filename = f"{key}.mp4"
                t1 = time.monotonic()
                rec["remux"] = own_mp4(got.path, work / "films" / filename, got.info, d.ffmpeg() or "ffmpeg",
                                       runner=ffmpeg_runner)
                drop_media(work, None, None)              # the download itself is gone before analysis
                file_hash = sha256(work / "films" / filename)
                rec.update(remux_s=round(time.monotonic() - t1, 1), hash=file_hash,
                           youtube_runs=(budget.runs if budget is not None else 0) - before)
                add_to_catalog(work, file_hash, filename, got.title, key)
                say(f"  downloaded {gb(got.bytes)} in {got.seconds:.0f} s; analysing")
                res = run_pipeline(work, file_hash, work / "logs" / f"{key}.log", until, on_pipeline)
                rec["pipeline"] = res
                rec["state"] = "done" if res["code"] == 0 else "failed"
                peak = max(res["peak_mb"].values(), default=0)
                say(f"  {'analysed' if res['code'] == 0 else 'pipeline stopped'} in {res['seconds']:.0f} s, "
                    f"peak memory {peak:.0f} MB; {res['last'][:160]}")
                if res["code"] != 0:
                    failed += 1
                    if res["code"] == 3:      # the guard stopped it: memory or disk, do not go on
                        say("The memory guard stopped the pipeline: the list stops here.")
                        return 1
            except YouTubeError as e:
                rec.update(state="robot" if e.code == "yt_robot" else "failed", error=e.code)
                if e.code == "yt_robot":
                    say("  YouTube asked to confirm this isn't a robot (a robot check); YouTube runs stop for 30 min.")
                    return 3
                rec["message"] = message(e.code, **e.params)
                say(f"  YouTube: {rec['message']}")
                failed += 1
            except DownloadError as e:
                # The watch's own text where the download one names a folder or a button the watch doesn't have
                case = "watch" if f"{e.code}:watch" in MESSAGES else e.params.get("case")
                rec.update(state="failed", error=e.code, message=message(e.code, **{**e.params, "case": case}))
                say(f"  download failed: {rec['message']}")
                failed += 1
            except Stop as e:
                rec.update(state="failed", error=str(e))
                say(f"  {e}")
                failed += 1
            finally:
                drop_media(work, filename, file_hash)
                rec.setdefault("state", "stopped")    # the service stopped: the next list starts this source again
                rec["finished"] = time.time()
                reg[key] = rec
                write_json(work / SOURCES, reg)
    finally:
        d.stop()
    return 1 if failed else 0
