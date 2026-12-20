"""Archives tab: search Moving Image Archive (movingimagearchive.com) and download its shots.

The site holds films it lists as public domain, cut into shots, and searches by a description of the
frame. The site has no published API; the service asks the same addresses its own pages ask:

  POST https://www.movingimagearchive.com/api/search   {query, color, aspectRatio, yearMin, yearMax, offset}
       -> {clips: [...24], hasMore, method, ranking}
  GET  https://www.movingimagearchive.com/api/clips?color&aspectRatio&yearMin&yearMax&offset
       -> {clips: [...100], hasMore}          feed without a query, 100 shots a page
  GET  https://www.movingimagearchive.com/api/clips/<id>/download
       -> 307 to the shot's MP4 in storage at pub-….r2.dev
  shot page: https://www.movingimagearchive.com/sources/<film>?clip=<id>

Rules:
- the server goes only to SITE and MEDIA_HOSTS, over HTTPS with certificate checks; the address never
  comes from the browser's request, and redirects are accepted only to hosts on the list;
- the archive's response is data: every field is checked, ids are matched against a pattern before they
  go into an address, image and video links must point to MEDIA_HOSTS, strings are cleaned of control
  characters;
- response size and time are limited, at most MAX_PARALLEL requests to the site run at once, with a
  PAUSE between requests;
- search responses are cached in memory for CACHE_SECONDS, so paging back doesn't hit the site;
- [archive] enabled = false in settings.toml turns the tab off: the server doesn't go online at all.

The browser takes previews and hover videos straight from the archive's storage (MEDIA_HOSTS are added to
the Content-Security-Policy only when the tab is on): they are 10 KB images and short MP4s with a long
Cloudflare cache, and passing them through our server would only make them slower.

A downloaded shot is saved as data/exports/moving-image-archive/<name>.mp4, with <name>.json about its
origin next to it: source, shot page link, film, year, rights according to the archive, download date, sha256.

Collection page: an archive clip plays on click right on the page, and the browser takes the file from
storage (media-src). The server gives the file address from its memory of results or, if the clip is no
longer there, asks the site with the same request as for a download (video_of) and remembers it until
restart. For the Figma board the server fetches clip previews from storage into memory (covers), with the
same limits as the bridge sheet.

Contact sheet for the Claude bridge (thumbs, GET /api/archive/sheet): the server fetches previews of the
shown shots from storage only when asked, keeps them in memory while it builds the sheet, and doesn't
write them to disk. The preview address comes from its own memory of results (seen), not from the
request. At most MAX_SHEET images, each no larger than THUMB_MAX bytes and no slower than THUMB_TIMEOUT
seconds, the whole sheet within SHEET_DEADLINE; a preview that didn't arrive or isn't an image is a grey cell.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import math
import os
import re
import shutil
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
import urllib.error
import urllib.request
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode, urlsplit

from . import text
from .export import latin_title

log = logging.getLogger("server.archive")

VERSION = "1.0.0"
USER_AGENT = f"shot-library/{VERSION}"
# The service's public repository: the contact automated clients name in their User-Agent (NAMED_USER_AGENT).
# The one place for the address.
PROJECT_URL = "https://github.com/ominousopera/shot-library"
# Wikimedia's User-Agent rule: a name, a version and a contact. A client without the contact gets few requests a
# minute and no newly made previews. Every request to a Wikimedia host sends it (commons.USER_AGENT,
# photos.NAMED_HOSTS). Moving Image Archive, which has no announced API, and NASA (server/nasa.py and NASA photo
# pictures) get it too, so their authors can reach us; other sites keep USER_AGENT.
NAMED_USER_AGENT = f"ShotLibrary/{VERSION} (+{PROJECT_URL})"
SITE = "www.movingimagearchive.com"
SITE_URL = f"https://{SITE}"
# Storage for previews and videos. If the archive moves to other storage, responses will fail the check
# and the tab will say the archive sent something unexpected: then the host is changed here, after a check.
MEDIA_HOSTS = ("pub-075ff01374c04555b51c9bc50f258b42.r2.dev",)
SOURCE_NAME = "Moving Image Archive"
FOLDER = "moving-image-archive"                 # subfolder of data/exports

YEAR_MIN, YEAR_MAX = 1890, 2021                 # ends of the site's slider: an end means "no limit"
COLORS = {"color": "color", "bw": "black_and_white"}
ASPECTS = ("4:3", "3:2", "16:9")
PAGE = 60                                       # shots on our page: the last row of the grid is full
# The archive block in Search runs on every query, so its page is the size of the site's search page:
# the first view and each "Show more" cost one call to the site, not three.
SMALL_PAGE = 24
PAGE_SIZES = (SMALL_PAGE, PAGE)
MAX_PAGES = 20                                  # no paging past 1,200 shots

TIMEOUT = 30.0          # s per request to the site: the first request after a break can take up to 15 s
VIDEO_TIMEOUT = 300.0   # s to download a whole shot file
MAX_JSON = 2_000_000    # bytes in a search response (real ones are 18–70 KB)
MAX_VIDEO = 500_000_000
MAX_PARALLEL = 2
PAUSE = 0.3             # s between the starts of requests to the site
# The site answers 429 to an address that sends more than about 30 requests a minute and lets it back a
# minute later. Our own limit is lower so we never reach 429: past BUDGET
# requests in BUDGET_WINDOW seconds the tab says "wait" at once and leaves the site alone.
BUDGET = 25
BUDGET_WINDOW = 60.0
BLOCK_SECONDS = 60      # after a 429, if the site sent no Retry-After
CACHE_SECONDS = 15 * 60
# The archive holds some films twice, under two source pages (another upload of the same film), and their clips
# cut the same moments. A clip of the same film whose time window shares this much of the longer clip with a clip
# already in the results is a repeat and is left out. Neighbouring clips of one long shot don't share time and stay.
REPEAT_SHARE = 0.8
CACHE_KEYS = 64
# How many shots from results the server remembers, for downloads and for collections (known). A picking run
# over a whole script sees thousands of shots (60 per results page) before it adds them to a collection, and a
# shot the server no longer remembers cannot be added. 20,000 entries take about 26 MB, up to 32 MB with long
# titles.
SEEN_MAX = 20_000
MAX_REDIRECTS = 3
# Bridge sheet: previews of archive shots on request, in memory only.
MAX_SHEET = 24          # images per sheet
THUMB_MAX = 1_000_000   # bytes per preview (real ones are 9–14 KB)
THUMB_TIMEOUT = 10.0    # s per preview
SHEET_DEADLINE = 20.0   # s for the whole sheet: previews that don't make it become grey cells
THUMB_PARALLEL = 4
# Our own limit on preview requests to storage: the bridge allows at most 6 searches a minute, 24 previews each.
# Past the limit no previews are fetched, the cells are grey (count in X-Sheet-Missing), the site isn't touched.
THUMB_BUDGET = 150
THUMB_WINDOW = 60.0
# Previews just fetched stay in memory for a few minutes, so a second sheet of the same shots
# (archive_shot after archive_search) doesn't go to storage again. They aren't written to disk and are
# gone after a restart; nothing is fetched in advance.
THUMB_KEEP_SECONDS = 10 * 60
THUMB_KEEP_BYTES = 16_000_000
# File addresses of clips the collection page has already played (video_of): a second click on the same
# clip doesn't ask the site. Addresses only, in memory, until restart.
VIDEOS_KEPT = 2000
# JPEG and PNG by their first bytes (WebP is checked by its RIFF....WEBP header where this is used): nothing
# else goes into the sheet.
IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,199}")
MEDIA_PATH_RE = re.compile(r"/[A-Za-z0-9._/-]{1,400}\.(jpg|jpeg|png|webp|mp4)")
ASPECT_RE = re.compile(r"\d{1,2}(\.\d{1,3})?:\d{1,2}")
FILE_RE = re.compile(r"[A-Za-z0-9_-]{1,120}\.mp4")
# Control and text-direction characters: a film title has no reason to contain them. All are written as \u
# escapes so the string looks in the editor the way it works.
CONTROL_RE = re.compile(r"[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


class ArchiveError(Exception):
    """User-facing error: a message code from messages.py, the HTTP status and parameters."""

    def __init__(self, status: int, code: str, **params):
        super().__init__(code)
        self.status, self.code, self.params = status, code, params


@dataclass
class Settings:
    """The [archive] section of settings.toml. enabled = false: no tab, and the server doesn't go online."""
    enabled: bool = True

    @classmethod
    def from_toml(cls, t: dict) -> "Settings":
        unknown = set(t) - {"enabled"}
        if unknown:
            raise ValueError(f"[archive]: unknown keys {', '.join(sorted(unknown))}; the only key is enabled")
        enabled = t.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"[archive] enabled: needs true or false, got {enabled!r}")
        return cls(enabled=enabled)


# --- network requests ----------------------------------------------------------------------------

@dataclass
class Response:
    status: int
    headers: dict[str, str]     # names in lower case
    body: bytes = b""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):   # redirects are handled by our code, by the host list
        return None


def allowed(url: str, hosts: tuple[str, ...]) -> bool:
    try:
        u = urlsplit(url)
        port = u.port          # a port like ":abc" or ":99999" raises ValueError when read, not when parsed
    except ValueError:
        return False
    return (u.scheme == "https" and u.hostname in hosts and port in (None, 443)
            and not u.username and not u.password)


def _socket_of(resp):
    """The response's socket, so that no read waits past the overall deadline. Relies on http.client
    internals: if it isn't found, None, and a read then waits no longer than the socket timeout."""
    try:
        fp = getattr(resp, "fp", None)
        fp = getattr(fp, "fp", fp)            # HTTPError and the urllib response wrap HTTPResponse
        if isinstance(fp, http.client.HTTPResponse):
            fp = fp.fp
        sock = fp.raw._sock
        return sock if hasattr(sock, "settimeout") else None
    except AttributeError:
        return None


def urllib_transport(method: str, url: str, body: bytes | None, headers: dict[str, str], timeout: float,
                     limit: int, sink=None) -> Response:
    """One request without redirects. sink: where to write the body in chunks (a file); body is then empty.
    A body longer than limit raises OverflowError (here: mia_too_big). The whole request with its body fits
    in timeout: the body is read in chunks as they arrive (read1), the deadline is checked after each chunk,
    and no read waits longer than the time left, so a server that sends one byte at a time can't hold the
    request. A body shorter than Content-Length (a dropped connection) and a response that breaks the
    protocol give ConnectionError (here: "the archive is not responding"). Other modules that go online
    use this function too."""
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ctx))
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    deadline = time.monotonic() + timeout
    try:
        resp = opener.open(req, timeout=min(timeout, TIMEOUT))
    except urllib.error.HTTPError as e:
        resp = e
    except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError, http.client.HTTPException) as e:
        raise ConnectionError(str(getattr(e, "reason", e)) or type(e).__name__) from None
    with resp:
        status = resp.status if hasattr(resp, "status") else resp.code
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
        try:
            declared = int(hdrs["content-length"]) if method != "HEAD" and status not in (204, 304) else None
        except (KeyError, ValueError):
            declared = None
        read = getattr(resp, "read1", None) or resp.read
        sock = _socket_of(resp)
        total, chunks = 0, []
        while declared is None or total < declared:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("timed out")
            if sock is not None:
                try:
                    sock.settimeout(min(left, TIMEOUT))
                except OSError:            # http.client has already closed the connection: nothing left to read
                    sock = None
            try:
                chunk = read(64 * 1024)
            except (TimeoutError, OSError, http.client.HTTPException) as e:
                raise ConnectionError(str(e) or type(e).__name__) from None
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise OverflowError(total)
            if sink is not None:
                sink(chunk)
            else:
                chunks.append(chunk)
        if declared is not None and total != declared:
            raise ConnectionError(f"the body ended at {total} of {declared} bytes")
    return Response(status, hdrs, b"".join(chunks))


# --- parsing the response -----------------------------------------------------------------------

def _num(x, lo: float, hi: float) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or not lo <= x <= hi:
        return None
    return float(x)


def media_url(x) -> str | None:
    if not isinstance(x, str) or len(x) > 500 or not allowed(x, MEDIA_HOSTS):
        return None
    u = urlsplit(x)
    if u.query or u.fragment or ".." in u.path or "//" in u.path or not MEDIA_PATH_RE.fullmatch(u.path):
        return None
    return f"https://{u.hostname}{u.path}"


def page_url(slug: str, clip_id: str) -> str:
    """Shot page on the archive site. slug and clip_id are already checked against their patterns."""
    return f"{SITE_URL}/sources/{slug}?{urlencode({'clip': clip_id})}"


def clip_page(x, clip_id: str) -> str | None:
    """Shot page address stored in the collections database (server/links.py): checked again and
    rebuilt from checked parts. Not this shot's page on the archive site: None."""
    if not isinstance(x, str) or len(x) > 500 or not allowed(x, (SITE,)) or not UUID_RE.fullmatch(clip_id or ""):
        return None
    u = urlsplit(x)
    slug = u.path.removeprefix("/sources/")
    if u.fragment or u.path != f"/sources/{slug}" or not SLUG_RE.fullmatch(slug) or u.query != urlencode({"clip": clip_id}):
        return None
    return page_url(slug, clip_id)


def parse_clip(c) -> dict | None:
    """A shot from the archive's response in our form, or None if anything doesn't match what we expect."""
    if not isinstance(c, dict):
        return None
    cid, slug = c.get("id"), c.get("sourceSlug")
    if not isinstance(cid, str) or not UUID_RE.fullmatch(cid):
        return None
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        return None
    start = _num(c.get("startSeconds"), 0, 10 * 3600)
    end = _num(c.get("endSeconds"), 0, 10 * 3600)
    if start is None or end is None or end <= start:
        return None
    dur = _num(c.get("durationSeconds"), 0.01, 3600) or (end - start)
    thumb, video = media_url(c.get("thumbnailUrl")), media_url(c.get("videoUrl"))
    if thumb is None:
        return None
    year = c.get("sourceYear")
    year = int(year) if isinstance(year, int) and not isinstance(year, bool) and 1800 <= year <= 2100 else None
    color = {"color": "color", "black_and_white": "bw"}.get(c.get("colorMode"))
    aspect = c.get("aspectRatio") if isinstance(c.get("aspectRatio"), str) and ASPECT_RE.fullmatch(c["aspectRatio"]) else None
    title = text.clean(c.get("sourceTitle"), 300) or slug
    # Where in the film the site's search matched the query (matchTimestampSeconds, film seconds): the archive keeps
    # one preview per clip, and a long clip's preview may show another moment. Only inside the clip; the feed has none.
    match = _num(c.get("matchTimestampSeconds"), start, end)
    return {"id": cid, "title": title, "slug": slug, "year": year,
            "start": round(start, 3), "end": round(end, 3), "duration": round(dur, 3),
            "match": round(match, 1) if match is not None else None,
            "thumb": thumb, "video": video, "color": color, "aspect": aspect,
            "page": page_url(slug, cid), "rights": "public_domain"}


def parse_page(body: bytes) -> tuple[list[dict], int, bool]:
    """Search or feed response: the valid shots, how many shots the response had in all, hasMore."""
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):      # RecursionError: thousands of nested brackets
        raise ArchiveError(502, "mia_bad_response") from None
    if not isinstance(d, dict) or not isinstance(d.get("clips"), list) or len(d["clips"]) > 1000:
        raise ArchiveError(502, "mia_bad_response")
    raw = d["clips"]
    clips = [x for x in (parse_clip(c) for c in raw) if x is not None]
    if raw and not clips:
        raise ArchiveError(502, "mia_bad_response")
    if len(clips) < len(raw):
        log.warning("archive: %d of %d shots in the response failed the check", len(raw) - len(clips), len(raw))
    return clips, len(raw), bool(d.get("hasMore")) and bool(raw)


# --- file name and provenance -------------------------------------------------------------------

def hms(sec: float) -> str:
    s = max(0, int(sec))
    return f"{s // 3600:02d}-{s % 3600 // 60:02d}-{s % 60:02d}"


def file_name(clip: dict) -> str:
    """Film-Title_1950_00-00-00_00-00-28_1a2b3c4d.mp4: film title in Latin letters, year, start and end
    of the shot in the film, start of the archive's shot id."""
    parts = [latin_title(clip["title"])]
    if clip.get("year"):
        parts.append(str(clip["year"]))
    parts += [hms(clip["start"]), hms(clip["end"]), clip["id"][:8]]
    name = "_".join(parts) + ".mp4"
    return name if FILE_RE.fullmatch(name) else f"archive_{clip['id'][:8]}.mp4"


def provenance(clip: dict, sha256: str, size: int, probe: dict | None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    return {
        "source": SOURCE_NAME,
        "source_url": SITE_URL,
        "shot_page": clip["page"],
        "shot_id": clip["id"],
        "film": clip["title"],
        "film_year": clip.get("year"),
        "in_film": {"start_seconds": clip["start"], "end_seconds": clip["end"]},
        "duration_seconds": clip["duration"],
        "rights": "public domain according to the archive",
        "downloaded_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "file": {"sha256": sha256, "bytes": size, **(probe or {})},
    }


def saved_record(path: Path, meta: Path) -> dict | None:
    """Provenance record of an already downloaded shot, if the file is in place and matches it in size;
    otherwise None, and the shot is downloaded again, so an unreadable record or an empty file doesn't give
    an endless 500 or a broken "ready" shot."""
    try:
        info = json.loads(meta.read_text(encoding="utf-8"))
        size = path.stat().st_size
    except (OSError, ValueError):
        return None
    f = info.get("file") if isinstance(info, dict) else None
    if not isinstance(f, dict) or isinstance(f.get("bytes"), bool) or not isinstance(f.get("bytes"), int) \
            or not isinstance(f.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", f["sha256"]):
        return None
    return info if f["bytes"] == size > 0 and path.is_file() else None


# ffprobe reads the downloaded shot only as a file and only as MP4 (the mov demuxer): a shot file is accepted
# only if it is MP4 (ftyp), so no other format is needed here (server/downloader.py guards its files the same
# way, with a longer list of formats).
PROBE_GUARD = ("-protocol_whitelist", "file", "-format_whitelist", "mov")


def brew_program(name: str) -> str:
    """The full path of a Homebrew program (ffmpeg, ffprobe): Homebrew's folders first, then PATH, so a service
    started without Homebrew in PATH still finds it. The bare name if it is nowhere: running it then fails with
    OSError."""
    for folder in ("/opt/homebrew/bin", "/usr/local/bin"):
        path = f"{folder}/{name}"
        if os.access(path, os.X_OK):
            return path
    return shutil.which(name) or name


def ffprobe(path: Path) -> dict | None:
    """Codec, resolution and length of the downloaded file for the provenance record; without ffprobe, None."""
    try:
        res = subprocess.run([brew_program("ffprobe"), "-v", "error", *PROBE_GUARD, "-show_entries",
                              "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate",
                              "-of", "json", str(path)], capture_output=True, text=True, timeout=30)
        d = json.loads(res.stdout) if res.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if not d:
        return None
    out: dict = {}
    for s in d.get("streams", []):
        if s.get("codec_type") == "video" and "video_codec" not in out:
            out.update(video_codec=s.get("codec_name"), width=s.get("width"), height=s.get("height"),
                       fps=s.get("avg_frame_rate"))
        elif s.get("codec_type") == "audio" and "audio_codec" not in out:
            out["audio_codec"] = s.get("codec_name")
    try:
        out["duration_probed"] = round(float(d.get("format", {}).get("duration")), 3)
    except (TypeError, ValueError):
        pass
    return out


# --- client ----------------------------------------------------------------------------------------

def film_key(title: str) -> str:
    """The film a clip comes from, for spotting repeats: its title without case, punctuation and extra spaces."""
    return " ".join(re.sub(r"[\W_]+", " ", title.casefold()).split())


def repeats(clip: dict, spans: list[tuple[float, float]]) -> bool:
    """The clip shows what a kept clip of the same film already shows (REPEAT_SHARE of the longer one)."""
    for start, end in spans:
        shared = min(end, clip["end"]) - max(start, clip["start"])
        if shared > 0 and shared >= REPEAT_SHARE * max(end - start, clip["end"] - clip["start"]):
            return True
    return False


@dataclass
class _Entry:
    items: list = field(default_factory=list)
    ids: set = field(default_factory=set)       # ids of the clips in items
    spans: dict = field(default_factory=dict)   # film_key -> time windows of its clips in items
    offset: int = 0              # where the next page from the site starts
    step: int = 0                # how many shots the site gives per page (known after the first response)
    more: bool = True
    t: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class Stats:
    requests: int = 0            # requests to the archive site (search, feed, download)
    media: int = 0               # requests to storage (shot files and previews)
    cache_hits: int = 0
    seconds: float = 0.0         # total time spent waiting for the site


class Archive:
    def __init__(self, data_dir: Path, settings: Settings | None = None,
                 transport: Callable[..., Response] | None = None, glossary=None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.s = settings or Settings()
        self.enabled = self.s.enabled
        self.dir = data_dir / "exports" / FOLDER
        self.transport = transport or urllib_transport
        self.glossary = glossary
        self.clock, self.sleep = clock, sleep
        self.slots = threading.BoundedSemaphore(MAX_PARALLEL)          # requests to the site
        self.media_slots = threading.BoundedSemaphore(MAX_PARALLEL)    # shot files from storage
        self.pace = threading.Lock()
        self.last = -1e9
        self.window: deque[float] = deque()   # starts of recent requests to the site
        self.blocked_until = -1e9
        self.cache: OrderedDict[tuple, _Entry] = OrderedDict()
        self.cache_lock = threading.Lock()
        self.seen: OrderedDict[str, dict] = OrderedDict()
        self.seen_lock = threading.Lock()
        self.videos: OrderedDict[str, str] = OrderedDict()   # clip -> file address (video_of), under seen_lock
        self.files: dict[str, threading.Lock] = {}
        self.files_lock = threading.Lock()
        self.stopping = threading.Event()
        self.stats = Stats()
        self.stats_lock = threading.Lock()
        self.thumb_lock = threading.Lock()
        self.thumb_window: deque[float] = deque()          # when previews were fetched from storage
        self.thumb_kept: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        if self.enabled:
            self.sweep()

    @classmethod
    def from_settings(cls, data_dir: Path, glossary=None) -> "Archive":
        from .config import load

        return cls(data_dir, Settings.from_toml(load().get("archive", {})), glossary=glossary)

    def sweep(self) -> None:
        """Partly downloaded files (the server was stopped mid-download) are deleted at startup."""
        if self.dir.is_dir():
            for p in self.dir.glob("*.part"):
                try:
                    p.unlink()
                except OSError:
                    pass

    def info(self) -> dict:
        return {"enabled": self.enabled, "source": SOURCE_NAME, "site": SITE_URL + "/",
                "years": [YEAR_MIN, YEAR_MAX], "colors": list(COLORS),
                "stats": {"requests": self.stats.requests, "media": self.stats.media,
                          "cache_hits": self.stats.cache_hits, "seconds": round(self.stats.seconds, 2)}}

    def _check(self) -> None:
        if not self.enabled:
            raise ArchiveError(404, "mia_off")

    # --- requests to the site --------------------------------------------------------------------

    def _call(self, method: str, url: str, body: dict | None = None, *, hosts=(SITE,), limit: int = MAX_JSON,
              timeout: float = TIMEOUT, sink=None) -> Response:
        """Request to the archive site or storage. Our code builds the address and checks it against the hosts."""
        if not allowed(url, hosts):
            raise ArchiveError(502, "mia_bad_response")
        headers = {"User-Agent": NAMED_USER_AGENT, "Accept": "application/json" if sink is None else "*/*"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        site = hosts == (SITE,)
        # Storage has its own two slots, so two slow shot downloads don't hold site search for up to 300 s
        with self.slots if site else self.media_slots:
            if site:
                with self.pace:     # pause between requests to the site, counted from the request start
                    now = self.clock()
                    while self.window and now - self.window[0] > BUDGET_WINDOW:
                        self.window.popleft()
                    if now < self.blocked_until:
                        raise ArchiveError(503, "mia_busy", retry=math.ceil(self.blocked_until - now))
                    if len(self.window) >= BUDGET:
                        raise ArchiveError(503, "mia_busy",
                                           retry=math.ceil(self.window[0] + BUDGET_WINDOW - now))
                    wait = self.last + PAUSE - now
                    if wait > 0:
                        self.sleep(wait)
                    self.last = self.clock()
                    self.window.append(self.last)
            t0 = self.clock()
            try:
                r = self.transport(method, url, data, headers, timeout, limit, sink)
            except OverflowError:
                raise ArchiveError(502, "mia_too_big") from None
            except (ConnectionError, TimeoutError, OSError):
                log.warning("archive: %s %s did not respond", method, urlsplit(url).path[:80])
                raise ArchiveError(504, "mia_unreachable") from None
            finally:
                dt = self.clock() - t0
                with self.stats_lock:
                    if site:
                        self.stats.requests += 1
                        self.stats.seconds += dt
                    else:
                        self.stats.media += 1
        log.info("archive: %s %s -> %s in %.2f s", method, urlsplit(url).path[:80], r.status, dt)
        if r.status == 429:
            try:
                retry = min(300, max(10, int(r.headers.get("retry-after", ""))))
            except ValueError:
                retry = BLOCK_SECONDS
            with self.pace:
                self.blocked_until = max(self.blocked_until, self.clock() + retry)
            limits = {k: v[:40] for k, v in r.headers.items() if "ratelimit" in k or k == "retry-after"}
            log.warning("archive: the site asks to slow down (429), pausing %d s; headers: %s", retry, limits or "none")
            raise ArchiveError(503, "mia_busy", retry=retry)
        if r.status >= 500:
            raise ArchiveError(504, "mia_unreachable")
        if r.status in (401, 403):      # the site or its storage refused this computer: a refusal, not a new format
            log.warning("archive: %s %s refused (%s)", method, urlsplit(url).path[:80], r.status)
            raise ArchiveError(502, "mia_bad_response", case="refused")
        return r

    def _fetch(self, q: str, color: str | None, aspect: str | None, ymin: int | None, ymax: int | None,
               offset: int) -> tuple[list[dict], int, bool]:
        years = {}
        if ymin is not None:
            years["yearMin"] = ymin
        if ymax is not None:
            years["yearMax"] = ymax
        if q:
            body = {"query": q, "color": COLORS.get(color, "all"), "aspectRatio": aspect or "all", **years,
                    "offset": offset}
            r = self._call("POST", f"{SITE_URL}/api/search", body)
        else:
            p = {"color": COLORS[color]} if color else {}
            if aspect:
                p["aspectRatio"] = aspect
            p.update(years)
            p["offset"] = offset
            r = self._call("GET", f"{SITE_URL}/api/clips?{urlencode(p)}")
        if r.status != 200 or "json" not in r.headers.get("content-type", ""):
            raise ArchiveError(502, "mia_bad_response")
        return parse_page(r.body)

    def _fetch_many(self, calls: list[tuple]) -> list[tuple[list[dict], int, bool]]:
        """Several site pages at once (at most MAX_PARALLEL), responses in the order of calls."""
        if len(calls) == 1:
            return [self._fetch(*calls[0])]
        out: list = [None] * len(calls)

        def run(i: int) -> None:
            try:
                out[i] = self._fetch(*calls[i])
            except ArchiveError as e:
                out[i] = e

        threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(1, len(calls))]
        for th in threads:
            th.start()
        run(0)
        for th in threads:
            th.join()
        for r in out:   # the first error in order; pages after it aren't needed
            if isinstance(r, ArchiveError):
                if r is out[0]:
                    raise r
                return [x for x in out[:out.index(r)]]
        return out

    # --- results ---------------------------------------------------------------------------------

    def shots(self, q: str = "", color: str | None = None, aspect: str | None = None,
              ymin: int | None = None, ymax: int | None = None, page: int = 1, size: int = PAGE) -> dict:
        """A results page: search for q, or the archive feed without a query. Years at the ends of the
        slider (YEAR_MIN, YEAR_MAX) mean "no limit" and aren't sent to the site: with them the site
        drops shots without a year. size: shots per page, PAGE or SMALL_PAGE (the block in Search)."""
        self._check()
        t0 = time.perf_counter()
        q = " ".join((q or "").split())
        if color is not None and color not in COLORS:
            raise ArchiveError(400, "bad_param", field="color")
        if aspect is not None and aspect not in ASPECTS:
            raise ArchiveError(400, "bad_param", field="aspect ratio")
        for y in (ymin, ymax):
            if y is not None and not YEAR_MIN <= y <= YEAR_MAX:
                raise ArchiveError(400, "bad_param", field="years")
        if ymin is not None and ymax is not None and ymin > ymax:
            ymin, ymax = ymax, ymin
        ymin = None if ymin == YEAR_MIN else ymin
        ymax = None if ymax == YEAR_MAX else ymax
        if size not in PAGE_SIZES:
            raise ArchiveError(400, "bad_param", field="page size")
        if not 1 <= page <= MAX_PAGES:
            raise ArchiveError(400, "page_too_far", max=MAX_PAGES * size)
        sent, extra = q, {}
        if q and self.glossary is not None:
            g = self.glossary.translate(q)
            if g.changed:
                sent = g.text
                extra["searched_as"] = sent
        key = (sent, color, aspect, ymin, ymax)
        entry = self._entry(key)
        need = page * size
        fresh = False
        with entry.lock:
            while len(entry.items) < need and entry.more:
                # The site's page size is known after the first response (24 for search, 100 for the feed):
                # then missing pages are requested two at a time, the MAX_PARALLEL limit.
                step = entry.step
                count = 1 if not step else max(1, min(MAX_PARALLEL, math.ceil((need - len(entry.items)) / step)))
                offsets = [entry.offset + i * (step or 0) for i in range(count)]
                pages = self._fetch_many([(sent, color, aspect, ymin, ymax, o) for o in offsets])
                fresh = True
                before = len(entry.items)
                for clips, n, more in pages:
                    for c in clips:
                        film = entry.spans.setdefault(film_key(c["title"]), [])
                        if c["id"] in entry.ids or repeats(c, film):
                            continue
                        entry.items.append(c)
                        entry.ids.add(c["id"])
                        film.append((c["start"], c["end"]))
                    entry.offset += n
                    entry.step = entry.step or n
                    entry.more = more
                    if not more or (step and n < step):
                        break
                if len(entry.items) == before:
                    # For the new offset the site gave only shots already shown or their repeats: there are no
                    # more, and otherwise one search would use up the whole request budget for the minute
                    entry.more = False
            items = entry.items[need - size:need]
            has_more = len(entry.items) > need or entry.more
        if not fresh:
            with self.stats_lock:
                self.stats.cache_hits += 1
        self._remember(items)
        return {"items": items, "page": page, "has_more": has_more and page < MAX_PAGES,
                "took_ms": round(1000 * (time.perf_counter() - t0)), "cached": not fresh, **extra}

    def _entry(self, key: tuple) -> _Entry:
        now = self.clock()
        with self.cache_lock:
            for k in [k for k, e in self.cache.items() if now - e.t > CACHE_SECONDS and not e.lock.locked()]:
                del self.cache[k]
            e = self.cache.get(key)
            if e is None:
                e = self.cache[key] = _Entry(t=now)
                while len(self.cache) > CACHE_KEYS:
                    self.cache.popitem(last=False)
            self.cache.move_to_end(key)
            return e

    def _remember(self, items: list[dict]) -> None:
        with self.seen_lock:
            for c in items:
                self.seen[c["id"]] = c
                self.seen.move_to_end(c["id"])
            while len(self.seen) > SEEN_MAX:
                self.seen.popitem(last=False)

    def known(self, clip_id) -> dict | None:
        """A shot from recent results, as the server parsed and checked it, or None. The shot goes into a
        collection from this record (server/links.py): the client sends only the id."""
        if not isinstance(clip_id, str) or not UUID_RE.fullmatch(clip_id):
            return None
        with self.seen_lock:
            clip = self.seen.get(clip_id)
        return dict(clip) if clip is not None else None

    # --- download --------------------------------------------------------------------------------

    def download(self, clip_id: str, kept: dict | None = None) -> dict:
        """The shot file in data/exports/moving-image-archive with its provenance record next to it. The
        title, year and times for the file name come from recent results, or from kept: the shot as a collection
        keeps it (server/links.py, link_json), for a collection card after a restart."""
        self._check()
        if not UUID_RE.fullmatch(clip_id or ""):
            raise ArchiveError(404, "mia_clip_unknown")
        with self.seen_lock:
            clip = self.seen.get(clip_id)
        if clip is None and kept is not None and kept.get("ref") == clip_id:
            start = kept.get("start") or 0.0
            end = max(kept.get("end") or start, start)
            clip = {"id": clip_id, "page": kept.get("url") or SITE_URL, "title": kept.get("title") or "",
                    "year": kept.get("year"), "start": start, "end": end, "duration": round(end - start, 3)}
        if clip is None:
            raise ArchiveError(404, "mia_clip_unknown")
        name = file_name(clip)
        with self.files_lock:
            lock = self.files.setdefault(name, threading.Lock())
        with lock:
            path = self.dir / name
            meta = path.with_suffix(".json")
            try:
                info = saved_record(path, meta)
                if info is None:
                    self._get_file(clip, path, meta)
                    info = saved_record(path, meta)
                if info is None:
                    raise OSError("the saved shot doesn't match its record")
            except OSError as e:   # network errors have already become ArchiveError by this point
                log.warning("archive: shot file not saved: %s", e.strerror or e)
                raise ArchiveError(507, "mia_write_failed") from None
        f = info["file"]
        probed = {k: f[k] for k in ("width", "height") if isinstance(f.get(k), int) and not isinstance(f.get(k), bool)}
        if isinstance(f.get("fps"), str) and re.fullmatch(r"\d{1,6}/\d{1,6}", f["fps"]):
            probed["fps"] = f["fps"]
        if isinstance(f.get("video_codec"), str) and re.fullmatch(r"[a-z0-9_]{1,20}", f["video_codec"]):
            probed["video_codec"] = f["video_codec"]
        if isinstance(f.get("duration_probed"), (int, float)):
            probed["duration"] = f["duration_probed"]
        # Clip sound for the bridge, from the ffprobe record made at download: the codec; null means the file
        # was read and has no sound; no field means ffprobe couldn't read the file and nothing is known.
        audio = f.get("audio_codec")
        if isinstance(audio, str) and re.fullmatch(r"[a-z0-9_]{1,20}", audio):
            probed["audio_codec"] = audio
        elif "audio_codec" not in f and ("video_codec" in f or "duration_probed" in f):
            probed["audio_codec"] = None
        return {"filename": name, "url": f"/media/archive/{name}", "bytes": f["bytes"],
                "sha256": f["sha256"], "folder": str(self.dir), **probed}

    def _media_location(self, clip_id: str) -> str:
        url = f"{SITE_URL}/api/clips/{clip_id}/download"
        for _ in range(MAX_REDIRECTS):
            r = self._call("GET", url)
            loc = r.headers.get("location")
            if r.status in (301, 302, 303, 307, 308) and loc:
                if allowed(loc, MEDIA_HOSTS) and media_url(loc):
                    return media_url(loc)
                if allowed(loc, (SITE,)):
                    url = loc
                    continue
                try:
                    host = (urlsplit(loc).hostname or "?")[:80]
                except ValueError:          # an address that doesn't parse: logged without it, same refusal
                    host = "?"
                log.warning("archive: redirect to another host %s rejected", host)
                raise ArchiveError(502, "mia_bad_response")
            if r.status == 404:
                raise ArchiveError(404, "mia_clip_gone")
            raise ArchiveError(502, "mia_bad_response")
        raise ArchiveError(502, "mia_bad_response")

    def _get_file(self, clip: dict, path: Path, meta: Path) -> None:
        url = self._media_location(clip["id"])
        self.dir.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.part")
        h, size, head = hashlib.sha256(), 0, bytearray()
        try:
            with open(part, "wb") as f:
                def sink(chunk: bytes) -> None:
                    nonlocal size
                    if self.stopping.is_set():
                        raise ArchiveError(503, "dl_stopping")
                    if len(head) < 16:
                        head.extend(chunk[:16 - len(head)])
                    h.update(chunk)
                    size += len(chunk)
                    try:
                        f.write(chunk)
                    except OSError as e:       # a full disk: in _call it would look like a silent archive
                        log.warning("archive: shot file not saved: %s", e.strerror or type(e).__name__)
                        raise ArchiveError(507, "mia_write_failed") from None

                for _ in range(MAX_REDIRECTS):
                    r = self._call("GET", url, hosts=MEDIA_HOSTS, limit=MAX_VIDEO, timeout=VIDEO_TIMEOUT, sink=sink)
                    loc = r.headers.get("location")
                    if r.status in (301, 302, 303, 307, 308) and loc and media_url(loc) and size == 0:
                        url = media_url(loc)
                        continue
                    break
            ctype = r.headers.get("content-type", "")
            if r.status != 200 or size == 0 or bytes(head[4:8]) != b"ftyp" or not (
                    ctype.startswith("video/") or ctype == "application/octet-stream"):
                raise ArchiveError(502, "mia_bad_response")
            probe = ffprobe(part)
            meta_tmp = meta.with_name(f"{meta.name}.{os.getpid()}.part")
            meta_tmp.write_text(json.dumps(provenance(clip, h.hexdigest(), size, probe), ensure_ascii=False,
                                           indent=2) + "\n", encoding="utf-8")
            os.replace(part, path)
            os.replace(meta_tmp, meta)
        finally:
            for p in (part, meta.with_name(f"{meta.name}.{os.getpid()}.part")):
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass

    def stop(self) -> None:
        """The service is stopping: a shot file being downloaded ends at its next chunk, its unfinished file removed."""
        self.stopping.set()

    # --- previews for the bridge sheet -------------------------------------------------------

    def thumbs(self, clip_ids: list[str]) -> list[bytes | None]:
        """Shot previews in order: image bytes or None (shot not in recent results, preview didn't
        arrive, not an image, too large, the THUMB_BUDGET per minute used up). The address comes from
        results the server saw itself and is checked once more against the storage host list.
        Nothing is written to disk; previews from the last few minutes come from memory (THUMB_KEEP_SECONDS)."""
        self._check()
        if not 1 <= len(clip_ids) <= MAX_SHEET or not all(UUID_RE.fullmatch(c or "") for c in clip_ids):
            raise ArchiveError(400, "bad_param", field="archive shot")
        with self.seen_lock:
            urls = [media_url((self.seen.get(c) or {}).get("thumb")) for c in clip_ids]
        return self._thumbs_at(urls)

    def covers(self, urls: list[str]) -> dict[str, bytes | None]:
        """Clip previews for the Figma board: address -> image bytes or None. The addresses come from the
        collections database, and each passes media_url again (archive storage only). Same limits as the
        bridge sheet (THUMB_BUDGET per minute, THUMB_PARALLEL, SHEET_DEADLINE, memory of the last minutes).
        With the Archives tab off it doesn't go online, and every address gets no picture."""
        out: dict[str, bytes | None] = {u: None for u in urls}
        if not self.enabled:
            return out
        checked = [u if media_url(u) == u else None for u in urls]
        for u, b in zip(checked, self._thumbs_at(checked)):
            if u is not None:
                out[u] = b
        return out

    def video_of(self, clip_id: str) -> str:
        """Clip file address in archive storage, so the collection page can play it on click: from the
        memory of results (seen), from the memory of earlier clicks, or with one request to the site (the
        same /api/clips/<id>/download address as a download uses: a redirect to the file in storage). The
        server doesn't fetch the file, the browser does. The answer is checked against storage hosts (media_url)."""
        self._check()
        if not UUID_RE.fullmatch(clip_id or ""):
            raise ArchiveError(404, "mia_clip_unknown")
        with self.seen_lock:
            url = media_url((self.seen.get(clip_id) or {}).get("video")) or self.videos.get(clip_id)
        if url:
            return url
        url = self._media_location(clip_id)
        with self.seen_lock:
            self.videos[clip_id] = url
            self.videos.move_to_end(clip_id)
            while len(self.videos) > VIDEOS_KEPT:
                self.videos.popitem(last=False)
        return url

    def _thumbs_at(self, urls: list[str | None]) -> list[bytes | None]:
        """Previews at checked addresses (None means skip), in order: from memory of the last minutes or
        with a request to storage, within THUMB_BUDGET per minute and the SHEET_DEADLINE."""
        out: list[bytes | None] = [None] * len(urls)
        need: list[str] = []
        with self.thumb_lock:
            now = self.clock()
            for k in [k for k, (t, _) in self.thumb_kept.items() if now - t > THUMB_KEEP_SECONDS]:
                del self.thumb_kept[k]
            while self.thumb_window and now - self.thumb_window[0] > THUMB_WINDOW:
                self.thumb_window.popleft()
            for i, u in enumerate(urls):
                if u and u in self.thumb_kept:
                    out[i] = self.thumb_kept[u][1]
                elif u and u not in need:
                    need.append(u)
            room = max(0, THUMB_BUDGET - len(self.thumb_window))
            if len(need) > room:
                log.warning("archive: %d previews over the limit of %d a minute, their cells stay grey",
                            len(need) - room, THUMB_BUDGET)
                need = need[:room]
            self.thumb_window.extend([now] * len(need))
        if not need:
            return out
        got: dict[str, bytes | None] = {}
        pool = ThreadPoolExecutor(max_workers=min(THUMB_PARALLEL, len(need)))
        try:
            futures = {pool.submit(self._thumb, u): u for u in need}
            done, _ = wait(futures, timeout=SHEET_DEADLINE)
            for fu in done:
                try:
                    got[futures[fu]] = fu.result()
                except Exception:      # noqa: BLE001 — one unexpected cell error doesn't bring down the sheet
                    log.warning("archive: a preview failed unexpectedly", exc_info=True)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        with self.thumb_lock:
            now = self.clock()
            for u, b in got.items():
                if b is not None:
                    self.thumb_kept[u] = (now, b)
                    self.thumb_kept.move_to_end(u)
            size = sum(len(b) for _, b in self.thumb_kept.values())
            while self.thumb_kept and size > THUMB_KEEP_BYTES:
                size -= len(self.thumb_kept.popitem(last=False)[1][1])
        for i, u in enumerate(urls):
            if out[i] is None and u in got:
                out[i] = got[u]
        return out

    def _thumb(self, url: str) -> bytes | None:
        if not allowed(url, MEDIA_HOSTS):
            return None
        headers = {"User-Agent": NAMED_USER_AGENT, "Accept": "image/*"}
        try:
            r = self.transport("GET", url, None, headers, THUMB_TIMEOUT, THUMB_MAX, None)
        except (OverflowError, ConnectionError, TimeoutError, OSError, ValueError):
            # ValueError: an address that can't be encoded into a request (UnicodeEncodeError in http.client)
            log.info("archive: a preview did not arrive")
            return None
        finally:
            with self.stats_lock:
                self.stats.media += 1
        body = r.body or b""
        ok = (r.status == 200 and r.headers.get("content-type", "").startswith("image/")
              and (body.startswith(IMAGE_MAGIC) or (body[:4] == b"RIFF" and body[8:12] == b"WEBP")))
        return body if ok else None

    def file(self, name: str) -> Path:
        """A downloaded file by the name from download()'s response: only from its own folder and only .mp4."""
        self._check()
        if not FILE_RE.fullmatch(name or ""):
            raise ArchiveError(404, "mia_file_gone")
        path = self.dir / name
        if not path.is_file():
            raise ArchiveError(404, "mia_file_gone")
        return path
