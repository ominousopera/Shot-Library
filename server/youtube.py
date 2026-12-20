"""YouTube for the Claude bridge: video search, covers and storyboards through yt-dlp from Homebrew, no API key.

Search and storyboard details come from yt-dlp, which the server runs as a separate process and which goes
only to www.youtube.com. Videos are not downloaded. The switch is [youtube] bridge: with false the
/api/youtube/bridge/* routes answer yt_bridge_off, and yt-dlp is not run for them.

Rules:
- yt-dlp is called with an argument list, the query is one argument after "--" with the ytsearchN: prefix,
  so it cannot leave its place and become a flag;
- FLAGS: no outside config or plugins are read, no disk cache, no cookies or login,
  no retries;
- the YouTube answer is data: the video id is checked against a pattern, video and cover addresses are built
  here from the id, no address from the answer is used; title and channel are cleaned by the rules of
  server/text.py and cut. An answer larger than MAX_JSON bytes is rejected;
- one process at a time, launches no more often than once per GAP seconds, at most BUDGET per BUDGET_WINDOW;
  a launch lasts at most TIMEOUT, then the process is stopped with its children. A refusal over the limit
  names in the Retry-After header how many seconds remain until the nearest launch frees up;
- nothing is written to disk. Answers live in memory for CACHE_SECONDS, per sent text;
- a robot check (429, 403, "not a bot", captcha) is not bypassed: search pauses for ROBOT_PAUSE,
  and the bridge says so.

The server gives the bridge:
- search: one results page (--flat-playlist), the text as given (Russian after the glossary), the order as
  on YouTube; full video details are not requested during search;
- a cover sheet: the server itself fetches https://i.ytimg.com/vi/<id>/mqdefault.jpg, the address is built here
  from the id, and only for videos from results the server saw itself;
- a video storyboard: one full yt-dlp request per video (VIDEO_FLAGS: -J without --flat-playlist,
  nothing is downloaded) gives the title, chapters and storyboard sheet addresses. These addresses come from the
  answer, so each is checked (board_url): https, host exactly i.ytimg.com, path
  /sb/<this video's id>/storyboard…, no redirects. The server fetches the needed sheets, cuts out
  frames and puts together one sheet with timecodes;
- spoken words (say): the same full request gives the subtitle track
  addresses; the server picks one (server/ytcaptions.py, pick_track), fetches its file from
  www.youtube.com/api/timedtext, searches the words in its own memory and shows PLACE_FRAMES frames around
  each place (plan_places). The say words do not go online.
yt-dlp launches for search and for videos count against one budget (GAP, BUDGET) and share one
pause after a robot check. Pictures are fetched by server/ytimg.py, with its own per-minute limit; subtitle
files by server/ytcaptions.py, with its own limit but the shared pause after a robot check. This file
does not go online itself.
"""

from __future__ import annotations

import json
import logging
import math
import re
import subprocess
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Callable

from . import text, ytcaptions, ytimg
from .downloader import Runner, _kill, _read_stream
from .ytimg import ID_RE, board_url   # ID_RE: video id, one pattern for the whole server

log = logging.getLogger("server.youtube")

SITE = "www.youtube.com"
THUMB_HOST = ytimg.HOST             # covers: the browser fetches them on the collection page (img-src in the page
                                    # policy), the server itself for the Claude bridge (server/ytimg.py)
# Player on the collection page: on a click on a video card the browser embeds it from here
# (frame-src in the page policy); the page builds the address from this prefix and the video id from the database.
EMBED_HOST = "www.youtube-nocookie.com"
EMBED_PREFIX = f"https://{EMBED_HOST}/embed/"
RESULTS = 20                        # videos per search: the first YouTube results page
MAX_QUERY = 300
TIMEOUT = 15.0                      # s per yt-dlp launch
MAX_JSON = 2_000_000                # bytes in an answer (real ones: 30–60 KB)
MAX_ENTRIES = 60                    # more entries from one answer are not parsed
STDERR_LINES = 50                   # how many last yt-dlp error lines are kept in memory
GAP = 2.0                           # s between launch starts
# yt-dlp launches per BUDGET_WINDOW: one every 10 s on average, below the rate at which YouTube starts
# refusing a client without sign-in. A picking run over a whole script needs searches for every line and a
# storyboard for each chosen video, so a smaller budget runs out before the storyboards.
BUDGET = 60
BUDGET_WINDOW = 600.0
CACHE_SECONDS = 15 * 60
CACHE_KEYS = 64
ROBOT_PAUSE = 30 * 60               # s without launches after a robot check
TITLE_MAX = 200
CHANNEL_MAX = 100


# Fixed flags. --ignore-config and --no-plugin-dirs: config and plugins from the home folder are not
# read (the config could hold cookies). --no-cache-dir: nothing on disk. No retries:
# a YouTube refusal is a reason to stop, not to try again.
BASE_FLAGS = ("--ignore-config", "--no-plugin-dirs", "--no-warnings", "--color", "never", "--no-cache-dir",
              "--socket-timeout", "10", "--retries", "0", "--extractor-retries", "0")
# youtubetab:approximate_date: yt-dlp turns the "3 years ago" label from the same results page into an
# approximate date (the timestamp field). It adds no requests to YouTube; without the flag the field is missing.
FLAGS = BASE_FLAGS + ("--flat-playlist", "-J", "--playlist-end", str(RESULTS),
                      "--extractor-args", "youtubetab:approximate_date")
# Full request for one video for the bridge: details, chapters and storyboard addresses. -J downloads
# nothing; --no-playlist: a video link is not expanded into a playlist.
VIDEO_FLAGS = BASE_FLAGS + ("--no-playlist", "-J")

# --- Claude bridge: covers and storyboards ------------------------------------------------------

VIDEO_TIMEOUT = 40.0                # s for the full request
MAX_VIDEO_JSON = 12_000_000         # bytes in a full request answer: it is much larger than a search one
# How many videos from results the server remembers: for the cover sheet and for collections (known). A picking
# run over a whole script sees thousands of videos before it adds them to a collection, and a video the server
# no longer remembers cannot be added. 20,000 entries take about 12 MB, up to 19 MB with the longest titles.
SEEN_MAX = 20_000
COVERS_MAX = 24                     # covers per sheet (one results page has 20)
FRAMES_MAX = 48                     # frames per storyboard sheet
SPRITES_MAX = 16                    # YouTube storyboard sheets per one sheet of ours
FRAME_STEP_MIN = 1.0                # s: no denser frames (a 15 s video has a storyboard frame every 0.15 s)
PLACE_FRAMES = 4                    # frames around one place with the say words: 12 places per sheet of 48
CHAPTERS_MAX = 60
CHAPTER_MAX = 80
BOARD_FRAGMENTS_MAX = 1000          # sheets in one storyboard (10 h at one frame per 10 s, 9 frames per sheet: 400)
BOARD_URLS_CHARS = 300_000          # chars in all URLs of one storyboard: more is not kept (real ones up to 60 KB)
BOARD_STEPS = (1, 2, 5, 10)         # seconds between the frames of a YouTube storyboard
BOARD_EVEN_SIDE = 27               # the short side of the smallest storyboard, its frames are spread evenly
FPS_MIN = 1e-4                      # storyboard frames per second: one frame per 2.8 hours, never rarer
RAW_SLACK = 8                       # raw text from an answer is cut to the limit × this many chars before cleaning


def normalize(q, glossary=None) -> str:
    """Query text: one line without invisible characters, at most MAX_QUERY, Russian after the glossary."""
    s = text.clean(q, MAX_QUERY)
    if s and glossary is not None:
        g = glossary.translate(s)
        if g.changed:
            s = text.clean(g.text, MAX_QUERY)
    return s


# --- errors ----------------------------------------------------------------------------------------

class YouTubeError(Exception):
    """Error for a person: message code from messages.py, HTTP status and parameters."""

    def __init__(self, status: int, code: str, **params):
        super().__init__(code)
        self.status, self.code, self.params = status, code, params


# Order matters: first what is surely not a robot check (NOT_ROBOT_RE), then the robot check,
# then "no such video" (NOT_FOUND_RE), then the other "video unavailable" reasons.
# yt-dlp words the rate limit on full requests as "Video unavailable. This content isn't available,
# try again later. The current session has been rate-limited by YouTube for up to an hour…", and the captcha
# as "… YouTube is requiring a captcha challenge before playback" (extractor/youtube/_video.py): both lines
# are about the robot check, even though they start like "video unavailable".
ROBOT_RE = re.compile(r"not a bot|HTTP Error 429|Too Many Requests|HTTP Error 403|captcha|unusual traffic|"
                      r"google\.com/sorry|Sign in to confirm|rate-limited|rate limit|try again later", re.I)
# A video YouTube does not serve without login: a property of the video, not a robot check.
NOT_ROBOT_RE = re.compile(r"confirm your age|age[- ]restricted|inappropriate for some users|Private video|"
                          r"members[- ]only|Join this channel", re.I)
NETWORK_RE = re.compile(r"nodename nor servname|Name or service not known|getaddrinfo failed|Failed to resolve|"
                        r"Network is unreachable|No route to host|Connection refused|timed out|"
                        r"Temporary failure in name resolution|Connection reset|Remote end closed|EOF occurred|"
                        r"Unable to connect", re.I)
UNAVAILABLE_RE = re.compile(r"Video unavailable|This video is not available|has been removed|"
                            r"not available in your country|Premieres in|live event will begin|"
                            r"This live stream recording is not available|is not a valid URL|"
                            r"No video formats found|Requested format is not available|DRM protected", re.I)
# No video with this id: most often a typo in the id (capital I instead of lowercase l).
# For a made-up id yt-dlp writes exactly "ERROR: [youtube] <id>: This video
# is unavailable"; some yt-dlp versions write "Video unavailable. This video is unavailable".
# The line must end with these words: the rate limit and the captcha continue after them, and
# they are handled earlier (ROBOT_RE).
NOT_FOUND_RE = re.compile(r"This video is unavailable\.?\s*$|Incomplete YouTube ID", re.I | re.M)
OUTDATED_RE = re.compile(r"Unable to extract|Please report this issue|Unable to download (?:API|webpage)|"
                         r"KeyError|TypeError|HTTP Error 4\d\d", re.I)


def classify(errors: list[str]) -> str:
    out = "\n".join(errors[-5:])
    # "Sign in to confirm your age" is an age-restricted video, not a robot check:
    # it must not set the half-hour pause. But "Video unavailable … rate-limited" is a limit on the
    # IP address: taken as "video unavailable", it would make Claude try other videos and burn
    # the whole launch budget on an already limited address.
    if NOT_ROBOT_RE.search(out):
        return "yt_no_video"
    if ROBOT_RE.search(out):
        return "yt_robot"
    if NOT_FOUND_RE.search(out):
        return "yt_not_found"
    if UNAVAILABLE_RE.search(out):
        return "yt_no_video"
    if NETWORK_RE.search(out):
        return "yt_no_network"
    if OUTDATED_RE.search(out):
        return "yt_outdated"
    return "yt_failed"


# --- parsing the answer ------------------------------------------------------------------------------

def _seconds(x) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        ok = math.isfinite(x) and 0 < x <= 7 * 24 * 3600
    except OverflowError:       # an integer hundreds of digits long does not fit in a float
        return None
    return round(float(x), 1) if ok else None


def _short(x, limit: int) -> str:
    """Raw text from the answer, cut with a margin before cleaning: a title of megabytes does not go through
    character-by-character cleaning whole while the request holds the yt-dlp queue."""
    return text.clean(x[:limit * RAW_SLACK], limit) if isinstance(x, str) else ""


def _channel(e: dict) -> str:
    """Channel name: channel, then uploader, then the channel handle (uploader_id like @name).
    For some YouTube results yt-dlp finds no channel name; the handle comes from another part of the page and
    is sometimes there. The channel id (channel_id, UC…) means nothing to a person and is not used. Empty if
    there is nothing: the bridge writes "channel unknown"."""
    for key in ("channel", "uploader", "uploader_id"):
        name = _short(e.get(key), CHANNEL_MAX)
        if name and (key != "uploader_id" or name.startswith("@")):
            return name
    return ""


def _year(stamp, lo: int = 2005) -> int | None:
    """Year from Unix time: YouTube opened in 2005, there are no future uploads."""
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    try:
        y = time.gmtime(stamp).tm_year if math.isfinite(stamp) and stamp > 0 else None
    except (OverflowError, OSError, ValueError):
        return None
    return y if y is not None and lo <= y <= time.gmtime().tm_year + 1 else None


def parse_entry(e) -> dict | None:
    """A video from the yt-dlp answer in our form, or None. Addresses are built from the id, not taken from the answer.
    year: approximate upload year (from the "N years ago" label, off by up to a year) or None."""
    if not isinstance(e, dict):
        return None
    vid = e.get("id")
    if not isinstance(vid, str) or not ID_RE.fullmatch(vid):
        return None
    live = e.get("live_status") in ("is_live", "is_upcoming")
    return {"id": vid,
            "title": _short(e.get("title"), TITLE_MAX) or "Untitled video",
            "channel": _channel(e),
            "year": _year(e.get("timestamp")),
            "duration": None if live else _seconds(e.get("duration")),
            "live": live,
            "url": f"https://{SITE}/watch?v={vid}",
            "thumb": f"https://{THUMB_HOST}/vi/{vid}/mqdefault.jpg"}


def parse(body: bytes) -> list[dict]:
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):   # RecursionError: nesting too deep
        raise YouTubeError(502, "yt_bad_response") from None
    entries = d.get("entries") if isinstance(d, dict) else None
    if not isinstance(entries, list):
        raise YouTubeError(502, "yt_bad_response")
    out, seen = [], set()
    for e in entries[:MAX_ENTRIES]:
        item = parse_entry(e)
        if item is not None and item["id"] not in seen:
            seen.add(item["id"])
            out.append(item)
    if entries and not out:
        raise YouTubeError(502, "yt_bad_response")
    return out[:RESULTS]


# --- full answer for a video: details, chapters, storyboards (Claude bridge) ---------------------

def _int(x, lo: int, hi: int) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) and lo <= x <= hi else None


def parse_board(f, vid: str, duration: float) -> dict | None:
    """Storyboard from the yt-dlp format list (format_note = storyboard) or None. A YouTube sheet is a
    grid of rows × columns frames of width × height; frame i shows the moment i / fps (board_step)."""
    if not isinstance(f, dict) or f.get("format_note") != "storyboard":
        return None
    w, h = _int(f.get("width"), 16, 1280), _int(f.get("height"), 9, 720)
    rows, cols = _int(f.get("rows"), 1, 30), _int(f.get("columns"), 1, 30)
    fps = f.get("fps")
    frags = f.get("fragments")
    if None in (w, h, rows, cols) or isinstance(fps, bool) or not isinstance(fps, (int, float)) \
            or not isinstance(frags, list) or not 1 <= len(frags) <= BOARD_FRAGMENTS_MAX:
        return None
    try:
        if not (math.isfinite(fps) and FPS_MIN <= fps <= 30):
            return None
    except OverflowError:
        return None
    raw = [x.get("url") if isinstance(x, dict) else None for x in frags]
    if sum(len(u) for u in raw if isinstance(u, str)) > BOARD_URLS_CHARS:
        return None                      # the answer memory counts entries, not bytes: long ones are not kept
    urls = [board_url(u, vid) for u in raw]
    if any(u is None for u in urls):
        # One foreign address: the whole storyboard is not trusted. If the host is the reason, the log gets its name
        # (without path or parameters): it shows later that the video's storyboard is not on i.ytimg.com.
        host = next((h for h in (ytimg.foreign_host(u) for u in raw) if h), None)
        if host:
            log.info("youtube: a storyboard was dropped, its sheets are on %s, not on %s", host, THUMB_HOST)
        return None
    frames = min(max(1, round(fps * duration)), len(urls) * rows * cols)
    step = board_step(round(fps * duration), duration, min(w, h))
    if step is not None:
        fps, frames = 1 / step, min(frames, int(duration / step) + 1)
    return {"width": w, "height": h, "rows": rows, "cols": cols, "fps": float(fps), "frames": frames, "urls": urls}


def board_step(frames: int, duration: float, side: int) -> int | None:
    """The real step of a storyboard in seconds, or None when its frames are spread evenly over the video.
    YouTube takes a frame every 1, 2, 5 or 10 s from the start and adds one or two at the end. yt-dlp gives only
    frames / duration, a slightly shorter step, so the times counted from it drift: by one or two steps at the end
    of the video, up to 20 s. The smallest storyboard (27 px) always has 100 frames spread evenly."""
    if side <= BOARD_EVEN_SIDE:
        return None
    return next((c for c in BOARD_STEPS if 0 < frames - duration / c <= 2.5), None)


def parse_video(body: bytes, vid: str) -> dict:
    """Full request answer in our form. Title, channel and chapters are cleaned as in search; video addresses
    are built from the id. Storyboards by decreasing frame width; there may be none at all."""
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise YouTubeError(502, "yt_bad_response") from None
    if not isinstance(d, dict) or d.get("id") != vid:
        raise YouTubeError(502, "yt_bad_response")
    live = d.get("live_status") in ("is_live", "is_upcoming")
    duration = None if live else _seconds(d.get("duration"))
    chapters = []
    raw = d.get("chapters")
    for c in (raw if isinstance(raw, list) else [])[:CHAPTERS_MAX]:
        start = c.get("start_time") if isinstance(c, dict) else None
        if isinstance(start, bool) or not isinstance(start, (int, float)):
            continue
        try:
            ok = math.isfinite(start) and 0 <= start <= (duration or 0)
        except OverflowError:
            ok = False
        title = _short(c.get("title"), CHAPTER_MAX)
        if ok and title:
            chapters.append({"start": round(float(start), 1), "title": title})
    boards = []
    formats = d.get("formats")
    if duration:
        for f in (formats if isinstance(formats, list) else [])[:400]:
            b = parse_board(f, vid, duration)
            if b is not None:
                boards.append(b)
    boards.sort(key=lambda b: -b["width"])
    # Upload year: exact in the full answer (upload_date "20190312"), otherwise from Unix time
    day = d.get("upload_date")
    year = int(day[:4]) if isinstance(day, str) and re.fullmatch(r"(?:19|20)\d{6}", day) else None
    if year is None or not 2005 <= year <= time.gmtime().tm_year + 1:
        year = _year(d.get("timestamp"))
    # Subtitle track for say: an address from the answer, checked whole (ytcaptions.captions_url), or None
    captions = None if live else ytcaptions.pick_track(d.get("subtitles"), d.get("automatic_captions"), vid)
    return {"id": vid,
            "title": _short(d.get("title"), TITLE_MAX) or "Untitled video",
            "channel": _channel(d), "year": year,
            "duration": duration, "live": live, "url": f"https://{SITE}/watch?v={vid}",
            "chapters": chapters, "boards": boards[:6], "captions": captions}


def plan_frames(boards: list[dict], duration: float, start: float | None, end: float | None,
                n: int = FRAMES_MAX) -> dict | None:
    """Which frames of which storyboard go on the sheet: at most n frames at an even step over
    [start, end] and no denser than one frame per FRAME_STEP_MIN seconds. The largest storyboard that
    fits in SPRITES_MAX YouTube sheets is taken; smaller ones cover a long video with fewer sheets.
    Returns None if there are no storyboards."""
    lo = max(0.0, min(float(start or 0.0), duration))
    hi = duration if end is None else max(lo, min(float(end), duration))
    n = min(n, max(1, int((hi - lo) / FRAME_STEP_MIN) + 1))
    best = None
    for b in boards:
        per = b["rows"] * b["cols"]
        i0 = min(b["frames"] - 1, int(lo * b["fps"]))
        i1 = max(i0, min(b["frames"] - 1, int(math.ceil(hi * b["fps"])) - 1 if hi > lo else i0))
        count = i1 - i0 + 1
        if count <= n:
            picks = list(range(i0, i1 + 1))
        elif n == 1:
            picks = [i0]
        else:
            picks = sorted({i0 + round(k * (count - 1) / (n - 1)) for k in range(n)})
        sprites = sorted({i // per for i in picks})
        plan = {"board": b, "picks": picks, "sprites": sprites, "start": round(lo, 1), "end": round(hi, 1),
                "step": round((picks[1] - picks[0]) / b["fps"], 1) if len(picks) > 1 else None,
                "times": [round(i / b["fps"], 1) for i in picks]}
        if len(sprites) <= SPRITES_MAX:
            return plan
        if best is None or len(sprites) < len(best["sprites"]):
            best = plan
    return best


def plan_places(boards: list[dict], duration: float, times: list[float], per: int = PLACE_FRAMES) -> dict | None:
    """Frames around the places with the say words: per frames per place, consecutive in the storyboard, no
    denser than one frame per FRAME_STEP_MIN seconds; the first frame one step before the place, then the
    place itself and the next ones. Near the end of the video the window shifts back, and in a very short
    storyboard a frame may repeat: a row of per cells is always one place. The storyboard is chosen as in
    plan_frames: the largest that fits in SPRITES_MAX YouTube sheets, otherwise the one that takes fewer
    sheets. None if there are no storyboards."""
    best = None
    for b in boards:
        per_sheet, last = b["rows"] * b["cols"], b["frames"] - 1
        step = max(1, math.ceil(FRAME_STEP_MIN * b["fps"] - 1e-9))
        picks = []
        for t in times:
            base = min(last, int(max(0.0, min(float(t), duration)) * b["fps"]))
            first = max(0, min(base - step, last - (per - 1) * step))
            picks += [min(last, first + k * step) for k in range(per)]
        sprites = sorted({i // per_sheet for i in picks})
        plan = {"board": b, "picks": picks, "sprites": sprites, "start": round(min(times), 1),
                "end": round(max(times), 1), "step": None, "times": [round(i / b["fps"], 1) for i in picks]}
        if len(sprites) <= SPRITES_MAX:
            return plan
        if best is None or len(sprites) < len(best["sprites"]):
            best = plan
    return best


# --- search -----------------------------------------------------------------------------------------

@dataclass
class Settings:
    """The [youtube] section of settings.toml. bridge = false: the Claude bridge does not search YouTube
    and does not fetch covers and storyboards."""
    bridge: bool = True

    @classmethod
    def from_toml(cls, t: dict) -> "Settings":
        unknown = set(t) - {"bridge"}
        if unknown:
            raise ValueError(f"[youtube]: unknown keys {', '.join(sorted(unknown))}; the only key is bridge")
        bridge = t.get("bridge", True)
        if not isinstance(bridge, bool):
            raise ValueError(f"[youtube] bridge: needs true or false, got {bridge!r}")
        return cls(bridge=bridge)


@dataclass
class Stats:
    runs: int = 0            # yt-dlp launches
    cache_hits: int = 0
    seconds: float = 0.0     # total time spent waiting for yt-dlp


class YouTube:
    def __init__(self, settings: Settings | None = None, *, ytdlp: Callable[[], str | None] = lambda: None,
                 version: Callable[[], str | None] = lambda: None, runner: Runner | None = None, glossary=None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 images: "ytimg.Images | None" = None, captions: "ytcaptions.Captions | None" = None):
        self.s = settings or Settings()
        self.bridge = self.s.bridge
        # Pictures from i.ytimg.com and subtitle files from www.youtube.com are fetched by separate modules: this
        # file does not go online itself
        self.images = images or ytimg.Images(clock=clock, sleep=sleep)
        self.captions = captions or ytcaptions.Captions(clock=clock)
        # Videos the server saw itself: from search results and from a full video request. It fetches covers
        # only for these videos and adds only these to a collection (known). Value: title, channel, year and
        # duration, already checked and cleaned when the answer was parsed.
        self.seen: OrderedDict[str, dict | None] = OrderedDict()
        self.videos: OrderedDict[str, tuple[float, dict]] = OrderedDict()   # full request answers

        self.ytdlp, self.version = ytdlp, version
        self.runner = runner or Runner()
        self.glossary = glossary
        self.clock, self.sleep = clock, sleep
        self.run_lock = threading.Lock()       # one yt-dlp at a time
        self.state = threading.Lock()          # counters, memory, pause
        self.last_start = -1e9
        self.window: deque[float] = deque()    # starts of recent launches
        self.paused_until = -1e9
        self.cache: OrderedDict[str, tuple[float, list[dict]]] = OrderedDict()
        self.stats = Stats()
        # When the bridge last called (search, video, covers): collection still frames
        # (server/frames.py) wait while picking is going on (busy_for).
        self.active_at = -1e9

    def touch(self) -> None:
        with self.state:
            self.active_at = self.clock()

    def busy_for(self, quiet: float) -> float:
        """How many more seconds to wait until quiet has passed since the last bridge request; 0 means go."""
        with self.state:
            return max(0.0, self.active_at + quiet - self.clock())

    @classmethod
    def from_settings(cls, downloader, glossary=None) -> "YouTube":
        from .config import load

        return cls(Settings.from_toml(load().get("youtube", {})), ytdlp=downloader.ytdlp,
                   version=downloader.version, glossary=glossary)

    def paused_minutes(self) -> int:
        """Minutes left of the pause after a robot check; 0 without one."""
        with self.state:
            left = self.paused_until - self.clock()
        return math.ceil(left / 60) if left > 0 else 0

    def info(self) -> dict:
        return {"bridge": self.bridge, "results": RESULTS,
                "paused_minutes": self.paused_minutes(),
                "stats": {"runs": self.stats.runs, "cache_hits": self.stats.cache_hits,
                          "seconds": round(self.stats.seconds, 2), "images": self.images.count,
                          "captions": self.captions.count}}

    def search(self, q) -> dict:
        """Videos for a query for the Claude bridge: from memory or with one yt-dlp launch. The text goes as
        given, the order is YouTube's (Claude itself looks for long documentaries), and a new query does not
        cancel the previous one: Claude may send two searches at once."""
        self.touch()
        self._bridge_on()
        t0 = time.perf_counter()
        query = normalize(q, self.glossary)
        if not query:
            raise YouTubeError(400, "bad_param", field="query")
        items, ran = self._one(query)
        return {"query": query, "items": items, "cached": not ran, "took_ms": round(1000 * (time.perf_counter() - t0))}

    def _cached(self, sent: str) -> list[dict] | None:
        now = self.clock()
        for k in [k for k, (t, _) in self.cache.items() if now - t > CACHE_SECONDS]:
            del self.cache[k]
        hit = self.cache.get(sent)
        if hit is None:
            return None
        self.cache.move_to_end(sent)
        self.stats.cache_hits += 1
        return hit[1]

    def _remember(self, items: list[dict], full: bool = False) -> None:
        """Remembers videos (under the state lock). full: an entry from a full video request, with the exact
        year; an entry from search (approximate year, channel sometimes empty) does not overwrite it."""
        for x in items:
            old = self.seen.get(x["id"])
            if full or not (old and old.get("full")):
                self.seen[x["id"]] = {"title": x["title"], "channel": x["channel"], "year": x["year"],
                                      "duration": x["duration"], "live": x["live"], "full": full}
            self.seen.move_to_end(x["id"])
        while len(self.seen) > SEEN_MAX:
            self.seen.popitem(last=False)

    def known(self, vid) -> dict | None:
        """What the server remembers about a video: title, channel, year, duration, live. None if it saw the
        video neither in its own results nor with a full request. A video goes into a collection from this
        entry (server/links.py): the client sends only the id."""
        if not isinstance(vid, str) or not ID_RE.fullmatch(vid):
            return None
        with self.state:
            hit = self.seen.get(vid)
        return {k: hit[k] for k in ("title", "channel", "year", "duration", "live")} if hit else None

    def _one(self, sent: str) -> tuple[list[dict], bool]:
        """One search: from memory or with a yt-dlp launch. Second value: whether there was a launch."""
        with self.state:
            hit = self._cached(sent)
            if hit is not None:
                self._remember(hit)      # results from memory: their videos are fresh again
        if hit is not None:
            return hit, False

        def work(exe: str) -> list[dict]:
            items = parse(self._run(exe, sent))
            with self.state:
                self.cache[sent] = (self.clock(), items)
                self.cache.move_to_end(sent)
                while len(self.cache) > CACHE_KEYS:
                    self.cache.popitem(last=False)
                self._remember(items)
            return items

        return self._launch(lambda: self._cached(sent), work, "search")

    def _launch(self, cached: Callable[[], object], work: Callable[[str], object], what: str,
                reserve: int = 0, quiet: float = 0.0):
        """One yt-dlp launch in the shared queue: search, a full video request and a collection still frame
        (server/frames.py) share the GAP pause, the BUDGET budget and the pause after a robot
        check. cached: the answer from memory if it appeared while waiting for the queue. reserve: how many
        launches of BUDGET this launch leaves to others (still frames do not eat the whole budget of search
        and the bridge). quiet: the launch does not run until this many seconds have passed since the last
        search or bridge request (touch); checked under run_lock before the GAP pause and after it, so that a
        still frame that waited for the queue does not take it when a search has already come (refusal
        yt_quiet with seconds, never shown outside). Second value: whether there was a launch."""
        with self.run_lock:
            with self.state:
                hit = cached()      # while waiting for the queue, another request may have found the same text
                if hit is not None:
                    return hit, False
                now = self.clock()
                if now < self.paused_until:
                    raise YouTubeError(503, "yt_paused", minutes=math.ceil((self.paused_until - now) / 60))
                self._quiet(quiet, now)
                while self.window and now - self.window[0] > BUDGET_WINDOW:
                    self.window.popleft()
                if len(self.window) >= BUDGET - reserve:
                    # seconds: when the nearest launch frees up, for the Retry-After header.
                    # A whole number with up to a second of margin (int(left) + 1): a launch leaves the window
                    # strictly after BUDGET_WINDOW, so a call exactly after seconds already passes. One launch
                    # frees up, not all: otherwise the bridge would answer "About 1 min left" to everything, and a
                    # retry a minute later in a batch would be refused again.
                    left = self.window[len(self.window) - (BUDGET - reserve)] + BUDGET_WINDOW - now
                    raise YouTubeError(503, "yt_busy", minutes=math.ceil(left / 60), seconds=int(left) + 1)
                wait = self.last_start + GAP - now
            if wait > 0:
                self.sleep(wait)
                with self.state:
                    self._quiet(quiet, self.clock())     # a search may have come during the GAP pause
            exe = self.ytdlp()
            if not exe:
                raise YouTubeError(503, "yt_no_ytdlp")
            t0 = self.clock()
            with self.state:
                self.last_start = t0
                self.window.append(t0)
                self.stats.runs += 1
            try:
                value = work(exe)
            except YouTubeError as e:
                if e.code == "yt_robot":
                    self.robot_pause()
                raise
            finally:
                dt = self.clock() - t0
                with self.state:
                    self.stats.seconds += dt
            log.info("youtube: %s -> %s in %.2f s", what,
                     f"{len(value)} videos" if isinstance(value, list) else "ok", dt)
            return value, True

    def robot_pause(self) -> None:
        """YouTube asked to confirm it's not a robot: no launches for ROBOT_PAUSE. Also called by a watch download
        (tools/watch.py, Budget) and by Download (Downloader._met_refusal), which run outside the queue's lock."""
        with self.state:
            self.paused_until = self.clock() + ROBOT_PAUSE
        log.warning("youtube: YouTube asks to confirm it's not a robot, launches are paused for %d min", ROBOT_PAUSE // 60)

    def _quiet(self, quiet: float, now: float) -> None:
        """Under the state lock: yt_quiet if less than quiet has passed since the last search or bridge request."""
        if quiet and now < self.active_at + quiet:
            raise YouTubeError(503, "yt_quiet", seconds=int(self.active_at + quiet - now) + 1)

    def _run(self, exe: str, sent: str) -> bytes:
        """Runs yt-dlp and returns its output. The query is one argument after "--"."""
        # Where yt-dlp repeats the query in its messages (extractor/youtube/_tab.py, _search_results:
        # display_id = 'query "<text>"'; and the search argument itself). Only these places are cut out, not
        # any match of the query text: otherwise a query "o" would spoil the words of the error itself.
        return self._exec([exe, *FLAGS, "--", f"ytsearch{RESULTS}:{sent}"],
                          echoes=(f'query "{sent}"', f"ytsearch{RESULTS}:{sent}"), limit=MAX_JSON, timeout=TIMEOUT)

    def _exec(self, args: list[str], echoes: tuple[str, ...], limit: int, timeout: float) -> bytes:
        try:
            proc = self.runner.popen(args)
        except OSError:
            raise YouTubeError(503, "yt_no_ytdlp") from None
        errors: deque[str] = deque(maxlen=STDERR_LINES)     # last lines: the error comes at the end
        out: dict = {}

        def read_out():
            try:
                out["data"] = _read_stream(proc.stdout, lambda _: None, limit=limit)
            except OverflowError:
                out["big"] = True
                _kill(proc)

        def on_err(line: str):
            # Query words like "captcha" must not pass for a robot check, and the query text does not reach
            # the server log.
            for echo in echoes:
                line = line.replace(echo, "<query>")
            errors.append(line.strip()[:500])

        t1 = threading.Thread(target=read_out, daemon=True)
        t2 = threading.Thread(target=lambda: _read_stream(proc.stderr, on_err), daemon=True)
        t1.start(); t2.start()
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            _kill(proc)
            # Most often a firewall holds the yt-dlp connection until the user answers its prompt
            log.warning("youtube: yt-dlp gave no answer in %d s and was stopped", timeout)
            raise YouTubeError(504, "yt_timeout") from None
        t1.join(5); t2.join(5)
        if out.get("big"):
            raise YouTubeError(502, "yt_bad_response")
        if proc.returncode != 0:
            code = classify(list(errors))
            # A yt-dlp line carries outside text: it goes to the log without control characters and at most 300 long
            log.info("youtube: yt-dlp failed (%s): %s", code, text.clean(errors[-1], 300) if errors else "?")
            status = {"yt_robot": 503, "yt_no_network": 504, "yt_no_video": 404, "yt_not_found": 404}.get(code, 502)
            params = {"version": self.version() or "?"} if code == "yt_outdated" else {}
            raise YouTubeError(status, code, **params)
        return out.get("data") or b""

    # --- Claude bridge ---------------------------------------------------------------------------

    def _bridge_on(self) -> None:
        if not self.bridge:
            raise YouTubeError(404, "yt_bridge_off")

    def _video_cached(self, vid: str) -> dict | None:
        now = self.clock()
        for k in [k for k, (t, _) in self.videos.items() if now - t > CACHE_SECONDS]:
            del self.videos[k]
        hit = self.videos.get(vid)
        if hit is None:
            return None
        self.videos.move_to_end(vid)
        self.stats.cache_hits += 1
        return hit[1]

    def video(self, vid) -> tuple[dict, bool]:
        """Video details, chapters and storyboards: from memory or with one full yt-dlp request.
        The video id is checked against a pattern and goes as one argument after "--" inside an address built
        here. Second value: whether there was a launch."""
        self._bridge_on()
        self.touch()
        if not isinstance(vid, str) or not ID_RE.fullmatch(vid):
            raise YouTubeError(400, "bad_param", field="video")
        with self.state:
            hit = self._video_cached(vid)
            if hit is not None:
                self._remember([hit], full=True)
        if hit is not None:
            return hit, False

        def work(exe: str) -> dict:
            # The video id is cut out of yt-dlp error lines: it does not reach the server log
            info = parse_video(self._exec([exe, *VIDEO_FLAGS, "--", f"https://{SITE}/watch?v={vid}"],
                                          echoes=(vid,), limit=MAX_VIDEO_JSON, timeout=VIDEO_TIMEOUT), vid)
            with self.state:
                self.videos[vid] = (self.clock(), info)
                self.videos.move_to_end(vid)
                while len(self.videos) > CACHE_KEYS:
                    self.videos.popitem(last=False)
                # A video opened by its storyboard was seen by the server itself: it can go into a collection too.
                self._remember([info], full=True)
            return info

        return self._launch(lambda: self._video_cached(vid), work, "video")

    def _frames(self, vid, start, end, n, say=None) -> tuple[dict, bool, dict | None, dict | None]:
        # Range edges and the say words are checked before yt-dlp runs: a bad request does not spend the budget
        if not isinstance(n, int) or not 1 <= n <= FRAMES_MAX or (start is not None and start < 0) \
                or (end is not None and end < 0) or (start is not None and end is not None and end < start):
            raise YouTubeError(400, "bad_param", field="range")
        key = None
        if say is not None:
            key = ytcaptions.query(say)
            if not key:
                raise YouTubeError(400, "bad_param", field="say")
            # say is off after a row of YouTube refusals (ytcaptions.OFF_STREAK), or subtitles for this video
            # failed recently: no yt-dlp launch is spent (the video answer in memory may have expired)
            left = self.captions.off()
            if left > 0:
                raise YouTubeError(503, "yt_captions_off", minutes=math.ceil(left / 60), seconds=int(left) + 1)
            if isinstance(vid, str) and self.captions.failed_recently(vid):
                raise YouTubeError(502, "yt_captions_failed")
        info, ran = self.video(vid)
        if key is None:
            plan = plan_frames(info["boards"], info["duration"], start, end, n) if info["duration"] else None
            return info, ran, plan, None
        said = self._said(info, key, start, end)
        times = [p["t"] for p in said["places"]]
        plan = plan_places(info["boards"], info["duration"], times) if times and info["duration"] else None
        return info, ran, plan, said

    def _said(self, info: dict, key: list[str], start, end) -> dict:
        """Where in the video the words key are spoken: subtitle track from memory or with one request
        (server/ytcaptions.py), search in own memory. {"captions": "manual" | "auto" | None, "found",
        "count", "places", "of"?}. No English track: captions None, no places."""
        track = info.get("captions")
        if not track:
            return {"captions": None, "found": None, "count": 0, "places": []}

        def before() -> None:
            # The pause after a robot check is shared with search and videos; a track from memory does not wait for it
            with self.state:
                now = self.clock()
                if now < self.paused_until:
                    raise YouTubeError(503, "yt_paused", minutes=math.ceil((self.paused_until - now) / 60))

        self.touch()
        try:
            tr, _ = self.captions.track(info["id"], track["url"], before)
        except ytcaptions.CaptionsError as e:
            if e.code == "yt_robot":
                self.robot_pause()
            raise YouTubeError(e.status, e.code, **e.params) from None
        return {"captions": track["kind"], **ytcaptions.find(tr, key, start, end)}

    def frames_info(self, vid, start: float | None = None, end: float | None = None, n: int = FRAMES_MAX,
                    say: str | None = None) -> dict:
        """What the storyboard sheet will hold: video details, chapters and cell moments, without pictures.
        The bridge takes this as text, and the sheet (frames_cells) with the same parameters as a picture; the
        second call takes the yt-dlp answer and the subtitle track from memory. say: spoken words; then the
        answer has said (places with times and the words around them), and the sheet has PLACE_FRAMES frames
        around each place. No places (no track, words not found): frames None."""
        info, ran, plan, said = self._frames(vid, start, end, n, say)
        out = {k: info[k] for k in ("id", "title", "channel", "year", "duration", "live", "url", "chapters")}
        out["cached"] = not ran
        if said is not None:
            out["said"] = said
        if plan is None:
            return {**out, "frames": None}
        b = plan["board"]
        top = info["boards"][0]      # the video's largest storyboard: a shorter range gets it
        frames = {"start": plan["start"], "end": plan["end"], "step": plan["step"], "times": plan["times"],
                  "width": b["width"], "height": b["height"], "every": round(1 / b["fps"], 1),
                  "sheets": len(plan["sprites"]), "largest": [top["width"], top["height"]]}
        if said is not None:
            frames["per"] = PLACE_FRAMES
        return {**out, "frames": frames}

    def frames_cells(self, vid, start: float | None = None, end: float | None = None, n: int = FRAMES_MAX,
                     say: str | None = None) -> list:
        """Storyboard sheet frames in order: (PIL image or None, caption with the time). YouTube sheets are
        fetched from i.ytimg.com into memory, and the needed frames are cut out of each. A sheet that did not
        arrive, is not a picture or is too large leaves its cells grey. With say: PLACE_FRAMES frames per
        place, places by time."""
        _, _, plan, _ = self._frames(vid, start, end, n, say)
        if plan is None:
            raise YouTubeError(404, "yt_no_frames")
        b = plan["board"]
        per = b["rows"] * b["cols"]
        got = self.images.fetch([b["urls"][j] for j in plan["sprites"][:SPRITES_MAX]], ytimg.SPRITE_MAX)
        opened: dict[int, object] = {}
        cells = []
        for i, t in zip(plan["picks"], plan["times"]):
            j, pos = divmod(i, per)
            if j not in opened:
                opened[j] = ytimg.open_sprite(got.get(b["urls"][j]))
            src, im = opened[j], None
            x, y = (pos % b["cols"]) * b["width"], (pos // b["cols"]) * b["height"]
            if src is not None and x + b["width"] <= src.width and y + b["height"] <= src.height:
                im = src.crop((x, y, x + b["width"], y + b["height"]))
            cells.append((im, clock_text(t)))
        return cells

    def covers(self, ids: list[str]) -> list[bytes | None]:
        """Video covers in order: picture bytes or None. Only for videos from results the server saw
        itself; the address is built here from the id."""
        self._bridge_on()
        self.touch()
        if not 1 <= len(ids) <= COVERS_MAX or not all(isinstance(v, str) and ID_RE.fullmatch(v) for v in ids):
            raise YouTubeError(400, "bad_param", field="video")
        with self.state:
            urls = [ytimg.cover_url(v) if v in self.seen else None for v in ids]
        got = self.images.fetch([u for u in urls if u], ytimg.COVER_MAX)
        return [got.get(u) if u else None for u in urls]


def clock_text(sec: float) -> str:
    """754.3 -> "12:34", 3725 -> "1:02:05": a storyboard cell caption."""
    t = int(sec)
    h, m, s = t // 3600, (t % 3600) // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
