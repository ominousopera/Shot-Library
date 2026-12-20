"""NASA Image and Video Library for the Claude bridge (images.nasa.gov).

Claude searches NASA's videos and photos (archive_search with source nasa or nasa_photos) through the server, looks
at a sheet of their previews and at frames from inside a video, and puts picks into a collection: a video as its own
kind (nasa: the whole video or a moment in it), a photo as a photo card by its page link. The module follows
server/openarchives.py and server/commons.py: the request without redirects (archive.urllib_transport), the host
check (allowed), the same shape of answers. The web interface does not search here.

  search: GET https://images-api.nasa.gov/search?q=<words>&media_type=<video|image>&page_size=24&page=<N>
      -> {"collection": {"items": [{"data": [{nasa_id, title, description, date_created, center, photographer,
          secondary_creator}], "links": [{href, width, height}, …]}, …], "metadata": {"total_hits": N}}}
      Every word must be in the record: there is no "any of them", so a long query often finds nothing.
  files: GET https://images-api.nasa.gov/asset/<nasa_id> -> {"collection": {"items": [{"href"}, …]}}
      A video has ~orig (the file as NASA keeps it), ~large (up to 1080p), ~medium, ~small (640 x 360),
      ~preview and ~mobile, all MP4 as a rule, and metadata.json with its length, frame size and rate.
  pictures, metadata.json and video files: https://images-assets.nasa.gov/<video|image>/<nasa_id>/…

Rules:
- only the query words, the page number and the number of an item go out; no key, sign-in or cookies;
- the server goes only to API_HOST and ASSETS over HTTPS with certificate checks, without redirects; a response is
  data: numbers are checked against the pattern, texts are cleaned (server/text.py), file addresses must lie under
  the item's own folder (asset_url);
- a frame from inside a video: ffmpeg reads the moment straight from the small copy of the video, a part of the file
  and not the whole of it. It connects only through the server's own proxy (server/publicproxy.py), which lets it
  reach ASSETS and nothing else. Frames stay in memory for KEEP_SECONDS, nothing is written to disk;
- at most BUDGET requests to the API a minute, one at a time, PAUSE between them; 429, 403 and 5xx from the API, and the
  same answers to ffmpeg's frame reads, pause the client for Retry-After (10-300 s) or BLOCK_SECONDS and DOWN_SECONDS;
  other answers fail only their own request; results live in memory for CACHE_SECONDS;
- a video is downloaded only by the downloader (server/downloader.py), at the user's request: answer() gives it the
  file addresses in yt-dlp's form, since yt-dlp does not know this site;
- [nasa] enabled = false in settings.toml turns the search, the frames and the video card pictures off. A photo card
  with a NASA link still gets its picture (server/photos.py), and the Download tab still takes links from
  images.nasa.gov.

The id of a video for the bridge and collections (clip_id) has the form of a Moving Image Archive clip id (a UUID),
derived from the sha256 of its NASA number, as for an Internet Archive film.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import re
import subprocess
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Callable
from urllib.parse import quote, unquote, urlencode, urlsplit

from . import text
from .archive import IMAGE_MAGIC, NAMED_USER_AGENT, UUID_RE, Response, allowed, urllib_transport
from .openarchives import OpenArchiveError

log = logging.getLogger("server.nasa")

SOURCE = "nasa"
SOURCE_NAME = "NASA"
SITE = "images.nasa.gov"
API_HOST = "images-api.nasa.gov"
ASSETS = "images-assets.nasa.gov"
SEARCH_URL = f"https://{API_HOST}/search"
ASSET_URL = f"https://{API_HOST}/asset/"
DETAILS_URL = f"https://{SITE}/details/"
MEDIA = ("video", "image")
PREVIEWS = {"video": ("medium", "small", "thumb", "large"), "image": ("small", "thumb", "medium", "large")}

PAGE = 24                   # items per page: one 6 x 4 sheet, one request to the site
MAX_PAGES = 10
QUERY_MAX = 200
TIMEOUT = 20.0              # s per search or file list
MAX_JSON = 2_000_000        # bytes in an answer (24 records take about 60 KB)
MAX_ITEMS = 100             # an answer never has more records than asked for: more means a wrong answer
FILES_MAX = 500             # file list records the server parses
BUDGET = 20                 # requests to the API a minute; the site names no limit, the bridge asks at most 6 searches
WINDOW = 60.0
PAUSE = 0.5                 # s between API requests
BLOCK_SECONDS = 60          # pause after 429 or 403 without Retry-After
DOWN_SECONDS = 30           # pause after 5xx
CACHE_SECONDS = 15 * 60
CACHE_KEYS = 64
SEEN_MAX = 5000             # items from the results that the server remembers: for the sheet and for collections

MAX_SHEET = 24
THUMB_MAX = 1_000_000       # bytes per preview (usual ones are 10-50 KB)
THUMB_TIMEOUT = 10.0
SHEET_DEADLINE = 20.0
PARALLEL = 4                # previews or frames at once
KEEP_SECONDS = 15 * 60      # previews, frames and file lists in memory
KEEP_BYTES = 24_000_000
FILMS_KEEP = 64             # videos whose file list the server keeps

FRAMES = 12                 # frames per sheet of a video or of its part
FRAME_WIDTH = 640           # pixels: the width of the small copy and of a card picture
FRAME_SIZES = ("small", "preview", "mobile", "medium", "large", "orig")   # which copy frames come from
FRAME_TIMEOUT = 20.0        # s for one frame (usually about 2)
FRAMES_DEADLINE = 45.0      # s for a sheet: frames that miss it stay grey
FRAME_MAX = 2_000_000
JPEG_MAGIC = b"\xff\xd8\xff"
# How ffmpeg says that the site refuses (403, 429) or is down: "Server returned 403 Forbidden (access denied)".
# Its "4XX" stands for other client errors (410, 416: this file), which don't pause the client.
FFMPEG_REFUSED = re.compile(rb"Server returned (403|429|5XX)")

ID_MAX = 200                # characters in an item's number: many are whole titles with spaces and quotes
ID_BAD = frozenset('/\\?#%<>"')
# An item's page: /details/<number> and the older form /details-<number>(.html).
PAGE_RE = re.compile(r"/details[-/]([^/]+?)(?:\.html)?/?")
SIZE_RE = re.compile(r"~(orig|large|medium|small|thumb|preview|mobile)\.([A-Za-z0-9]{2,4})$", re.I)
VIDEO_EXTS = ("mp4", "mov", "m4v")
COPIES = {"large": 1080, "medium": 720, "small": 360}     # NASA's H.264 copies: the most lines each has
# Heights given to files NASA names no size for, so the downloader takes them: an original of unknown height gets
# the lowest choice of the Download tab (downloader.HEIGHTS), the ~preview and ~mobile copies the size of ~small.
UNKNOWN_HEIGHT = 720
SMALL_COPY_HEIGHT = 360
DURATION_RE = re.compile(r"(?:([0-9]{1,3}):)?([0-9]{1,2}):([0-9]{2}(?:\.[0-9]+)?)")
SECONDS_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?) s")
FRAME_SIZE_RE = re.compile(r"([1-9][0-9]{1,4})x([1-9][0-9]{1,4})")
DURATION_MAX = 48 * 3600
DATE_RE = re.compile(r"((?:18|19|20)[0-9]{2})-[0-9]{2}-[0-9]{2}")
# The codec name a MOV or MP4 file states for its picture, in yt-dlp's terms; any other is left unnamed.
CODECS = {"avc1": "avc1", "hvc1": "hvc1", "hev1": "hev1", "apcn": "prores", "apch": "prores", "apcs": "prores",
          "apco": "prores", "ap4h": "prores"}
NOT_WORD_RE = re.compile(r'["&|!(){}\[\]^~*?:\\/<>=#@$%;+,]')

TITLE_MAX = 200
ABOUT_MAX = 400
BY_MAX = 100
URL_MAX = 1200


class NasaError(OpenArchiveError):
    """User-facing error: a message code from messages.py, the HTTP status and parameters."""


@dataclass
class Settings:
    """The [nasa] section of settings.toml. enabled = false: the bridge does not search NASA's library and the server
    does not go there for frames and video card pictures. A photo card with a NASA link still gets its picture."""
    enabled: bool = True

    @classmethod
    def from_toml(cls, t: dict) -> "Settings":
        unknown = set(t) - {"enabled"}
        if unknown:
            raise ValueError(f"[nasa]: unknown keys {', '.join(sorted(unknown))}; the only key is enabled")
        enabled = t.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"[nasa] enabled: needs true or false, got {enabled!r}")
        return cls(enabled=enabled)


# --- numbers and addresses ---------------------------------------------------------------------------

def ident(x) -> str | None:
    """An item's number (nasa_id) in checked form, or None. Numbers are codes ("as11-40-5874") or whole titles, with
    spaces, curly quotes and long dashes; characters that would end or split a path are not accepted."""
    if not isinstance(x, str) or not 1 <= len(x) <= ID_MAX or not x[0].isalnum() or x[-1].isspace() or ".." in x \
            or any(ch in ID_BAD or not (ch.isprintable() or ch == "\xa0") for ch in x):
        return None
    return x


def id_of(url) -> str | None:
    """The number from the address of an item's page on images.nasa.gov, or None for any other address."""
    try:
        u = urlsplit(url)
    except (ValueError, TypeError, AttributeError):
        return None
    m = PAGE_RE.fullmatch(u.path) if u.scheme == "https" and (u.hostname or "").lower() == SITE else None
    return ident(unquote(m.group(1))) if m else None


def hrefs(data) -> list[str]:
    """File addresses of an asset answer. They use http on ASSETS: for this host and only for it http becomes
    https."""
    try:
        items = data["collection"]["items"]
    except (KeyError, TypeError):
        return []
    out = []
    for x in (items if isinstance(items, list) else [])[:FILES_MAX]:
        href = x.get("href") if isinstance(x, dict) else None
        if isinstance(href, str):
            out.append("https://" + href[len("http://"):] if href.lower().startswith(f"http://{ASSETS}/") else href)
    return out


def clip_id(nasa_id: str) -> str:
    """Video id for the bridge and collections: a UUID from the sha256 of its NASA number."""
    h = hashlib.sha256(b"nasa-images:" + nasa_id.encode("utf-8")).hexdigest()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def details_url(nasa_id: str) -> str:
    """The item's page, the number percent-encoded. nasa_id is already checked (ident)."""
    return DETAILS_URL + quote(nasa_id, safe="")


def picture_name(nasa_id: str, tenths: int | None = None) -> str:
    """File name of a video's picture for a collection card: only the hash of its number (frames.NAME_RE). tenths: the
    card's start in tenths of a second for a moment; None: the video's preview."""
    tail = f"-{tenths}" if tenths else ""
    return f"nasa-{hashlib.sha1(nasa_id.encode('utf-8')).hexdigest()}{tail}.jpg"


def asset_url(href, nasa_id: str) -> str | None:
    """A file address from an answer in checked form, or None: only a file in the item's own folder on ASSETS, over
    https, percent-encoded, without a port, user name, query or fragment."""
    if not isinstance(href, str) or len(href) > URL_MAX:
        return None
    m = re.match(rf"https?://{re.escape(ASSETS)}/({'|'.join(MEDIA)})/([^/?#]+)/([^/?#]+)$", href)
    if not m:
        return None
    folder, name = unquote(m.group(2)), unquote(m.group(3))
    if ident(folder) is None or ident(name) is None \
            or unicodedata.normalize("NFC", folder) != unicodedata.normalize("NFC", nasa_id):
        return None
    return f"https://{ASSETS}/{m.group(1)}/{quote(folder, safe='')}/{quote(name, safe='~')}"


def preview_url(nasa_id: str) -> str:
    """NASA's own preview of a video, for an item the server has no search record of."""
    name = quote(nasa_id, safe="")
    return f"https://{ASSETS}/video/{name}/{name}~medium.jpg"


def words_of(q: str) -> str:
    """The query words: quotes and query characters removed (the site looks for a quoted phrase with its quotes and
    finds nothing). Empty: NasaError query_empty."""
    s = " ".join(NOT_WORD_RE.sub(" ", text.clean(q, QUERY_MAX)).split())
    if not s:
        raise NasaError(400, "query_empty")
    return s


def search_url(words: str, media: str, page: int, ymin: int | None = None, ymax: int | None = None) -> str:
    params = [("q", words), ("media_type", media), ("page_size", PAGE), ("page", page)]
    params += [(k, v) for k, v in (("year_start", ymin), ("year_end", ymax)) if v is not None]
    return f"{SEARCH_URL}?{urlencode(params)}"


# --- parsing -----------------------------------------------------------------------------------------

def _int(x, hi: int = 10**9) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= hi else None


def _collection(body: bytes) -> dict:
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise NasaError(502, "nasa_bad_response") from None
    c = d.get("collection") if isinstance(d, dict) else None
    if not isinstance(c, dict) or not isinstance(c.get("items"), list):
        raise NasaError(502, "nasa_bad_response")
    return c


def parse_item(x, media: str) -> tuple[dict, str | None] | None:
    """A record of the answer in our form and its checked preview address, or None: another kind of media or no
    usable number. date is the record's own: for archive film it is often the day it was digitised."""
    data = x.get("data") if isinstance(x, dict) else None
    d = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else None
    if d is None or d.get("media_type") != media:
        return None
    nid = ident(d.get("nasa_id"))
    if nid is None:
        return None
    pics: dict[str, tuple[str, int | None, int | None]] = {}
    for link in (x["links"] if isinstance(x.get("links"), list) else [])[:40]:
        url = asset_url(link.get("href"), nid) if isinstance(link, dict) else None
        m = SIZE_RE.search(unquote(url)) if url else None
        if m and m.group(2).lower() in ("jpg", "jpeg", "png"):
            pics.setdefault(m.group(1).lower(), (url, _int(link.get("width")), _int(link.get("height"))))
    # A video's medium preview is as wide as a photo's small one; a few photos have only a thumb.
    thumb = next((pics[k][0] for k in PREVIEWS[media] if k in pics), None)
    wide = max((p for p in pics.values() if p[1] and p[2]), key=lambda p: p[1], default=None)
    m = DATE_RE.match(d["date_created"]) if isinstance(d.get("date_created"), str) else None
    by = text.clean(d.get("photographer"), BY_MAX) or text.clean(d.get("secondary_creator"), BY_MAX)
    item = {"id": clip_id(nid), "source": SOURCE, "media": media, "nasa_id": nid, "page": details_url(nid),
            "title": text.clean(d.get("title"), TITLE_MAX) or nid, "date": m.group(0) if m else "",
            "center": text.clean(d.get("center"), 20), "by": by,
            "description": text.clean(d.get("description"), ABOUT_MAX)}
    if media == "image":
        item |= {"width": wide[1] if wide else None, "height": wide[2] if wide else None}
    return item, thumb


def parse_search(body: bytes, media: str) -> tuple[list[tuple[dict, str | None]], int]:
    """A search answer: items in the site's order with their preview addresses, and how many it found in all."""
    c = _collection(body)
    if len(c["items"]) > MAX_ITEMS:
        raise NasaError(502, "nasa_bad_response")
    out, ids = [], set()
    for x in c["items"]:
        got = parse_item(x, media)
        if got is not None and got[0]["id"] not in ids:
            ids.add(got[0]["id"])
            out.append(got)
    if len(out) < len(c["items"]):
        log.info("nasa: %d of %d records left out", len(c["items"]) - len(out), len(c["items"]))
    meta = c.get("metadata")
    total = _int(meta.get("total_hits")) if isinstance(meta, dict) else None
    return out, total if total is not None else len(out)


def seconds_of(x) -> float | None:
    """Video length from metadata.json: "0:05:29", "12.35 s" or {"Value", "Scale"}; otherwise None."""
    v = None
    if isinstance(x, str):
        if m := DURATION_RE.fullmatch(x.strip()):
            v = int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        elif m := SECONDS_RE.fullmatch(x.strip()):
            v = float(m.group(1))
    elif isinstance(x, dict) and all(isinstance(x.get(k), (int, float)) and not isinstance(x[k], bool)
                                     for k in ("Value", "Scale")):
        try:
            v = float(x["Value"]) * float(x["Scale"])
        except OverflowError:
            v = None
    return v if v is not None and math.isfinite(v) and 0 < v <= DURATION_MAX else None


def about_video(m) -> dict:
    """What metadata.json says about the video: title, length, frame size, frame rate, codecs; None where it is
    silent. The XMP length is a fraction of a second finer than the QuickTime one, which is in whole seconds."""
    m = m if isinstance(m, dict) else {}
    size = FRAME_SIZE_RE.fullmatch(m["Composite:ImageSize"]) if isinstance(m.get("Composite:ImageSize"), str) else None
    w, h = (int(size.group(1)), int(size.group(2))) if size else (None, None)
    if m.get("Composite:Rotation") in (90, 270) and w:
        w, h = h, w
    fps, codec, audio = (m.get(f"QuickTime:{k}") for k in ("VideoFrameRate", "CompressorID", "AudioFormat"))
    title = m.get("AVAIL:Title")
    known_fps = isinstance(fps, (int, float)) and not isinstance(fps, bool) and 1 <= fps <= 240
    return {"title": (text.clean(title, TITLE_MAX) or None) if isinstance(title, str) else None,
            "length": seconds_of(m.get("XMP:Duration")) or seconds_of(m.get("QuickTime:Duration")),
            "width": w, "height": h,
            "fps": float(fps) if known_fps else None,
            "vcodec": CODECS.get(codec) if isinstance(codec, str) else None,
            "acodec": "mp4a" if audio == "mp4a" else None}


def files_of(addresses: list[str], nasa_id: str) -> dict:
    """The video files of an item by size and its metadata.json: {"orig": address, …, "metadata": address}."""
    out: dict[str, str] = {}
    for href in addresses:
        url = asset_url(href, nasa_id)
        if url is None:
            continue
        if url.endswith("/metadata.json"):
            out.setdefault("metadata", url)
        elif (m := SIZE_RE.search(unquote(url))) and m.group(2).lower() in VIDEO_EXTS:
            out.setdefault(m.group(1).lower(), url)
    return out


def times_of(length: float, start: float | None, end: float | None, n: int = FRAMES) -> list[int]:
    """Whole seconds of the sheet's frames: the middles of n equal parts of [start, end], at most one a second. Whole:
    Claude gives such a second to a collection as t, and the card's picture is the same frame."""
    last = max(0, math.ceil(length) - 1)
    lo = min(max(0.0, float(start or 0)), float(last))
    hi = max(lo, min(length, float(end)) if end is not None else length)
    k = max(1, min(n, int(hi - lo)))
    return sorted({min(last, int(lo + (i + 0.5) * (hi - lo) / k)) for i in range(k)})


# --- client ------------------------------------------------------------------------------------------

class Nasa:
    """Search, previews, frames and file addresses. transport: a request without redirects (urllib_transport), can be
    replaced by the caller. ffmpeg: path to the program or None; runner: what runs it (downloader.Runner);
    addresses(host): the checked public IPs of a host for the proxy (Downloader.addresses)."""

    def __init__(self, settings: Settings | None = None, transport: Callable[..., Response] | None = None,
                 ffmpeg: Callable[[], str | None] = lambda: None, runner=None,
                 addresses: Callable[[str], list[str] | None] | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.s = settings or Settings()
        self.enabled = self.s.enabled
        self.transport = transport
        self.ffmpeg, self.runner, self.addresses = ffmpeg, runner, addresses
        self.clock, self.sleep = clock, sleep
        self.pace = threading.Lock()
        self.last = -1e9
        self.window: deque[float] = deque()
        self.blocked_until = -1e9
        self.lock = threading.Lock()                       # cache, seen, films and kept
        self.cache: OrderedDict[tuple, tuple[float, list, int]] = OrderedDict()
        self.seen: OrderedDict[str, tuple[dict, str | None]] = OrderedDict()      # id -> item, preview address
        self.films: OrderedDict[str, tuple[float, dict]] = OrderedDict()          # NASA number -> files and details
        self.kept: OrderedDict[tuple, tuple[float, bytes]] = OrderedDict()        # previews and frames

    @classmethod
    def from_settings(cls, downloader=None) -> "Nasa":
        from .config import load

        s = Settings.from_toml(load().get("nasa", {}))
        if downloader is None:
            return cls(s)
        return cls(s, ffmpeg=downloader.ffmpeg, runner=downloader.runner, addresses=downloader.addresses)

    def _check(self) -> None:
        if not self.enabled:
            raise NasaError(404, "nasa_off")

    # --- requests ------------------------------------------------------------------------------------

    def _send(self, url: str, accept: str, timeout: float, limit: int, method: str = "GET") -> Response:
        """One request to API_HOST or ASSETS. 429, 403 of the API and 5xx pause the whole client."""
        if not allowed(url, (API_HOST, ASSETS)):
            raise NasaError(502, "nasa_bad_response")
        self._rested()
        send = self.transport or urllib_transport
        try:
            r = send(method, url, None, {"User-Agent": NAMED_USER_AGENT, "Accept": accept}, timeout, limit, None)
        except OverflowError:
            raise NasaError(502, "nasa_too_big") from None
        except (ConnectionError, TimeoutError, OSError):
            log.warning("nasa: %s did not respond", urlsplit(url).hostname)
            raise NasaError(504, "nasa_unreachable") from None
        if r.status == 429 or r.status >= 500 or (r.status == 403 and urlsplit(url).hostname == API_HOST):
            retry = self._pause(r)
            raise NasaError(503, {429: "nasa_busy", 403: "nasa_refused"}.get(r.status, "nasa_down"), retry=retry,
                            paused=True)
        return r

    def _rested(self) -> None:
        """Raises while the pause after a refusal lasts: nothing is asked then."""
        now = self.clock()
        if now < self.blocked_until:
            raise NasaError(503, "nasa_busy", retry=math.ceil(self.blocked_until - now), paused=True)

    def _pause(self, r: Response) -> int:
        retry = DOWN_SECONDS if r.status >= 500 else BLOCK_SECONDS
        try:
            retry = min(300, max(10, int(r.headers.get("retry-after", ""))))
        except ValueError:
            pass
        self.blocked_until = max(self.blocked_until, self.clock() + retry)
        log.warning("nasa: answered %d, pausing %d s", r.status, retry)
        return retry

    def _api(self, url: str) -> Response:
        """A request to the API within the limit a minute, one start at a time."""
        with self.pace:
            now = self.clock()
            while self.window and now - self.window[0] > WINDOW:
                self.window.popleft()
            if len(self.window) >= BUDGET:
                raise NasaError(503, "nasa_busy", retry=max(1, math.ceil(self.window[0] + WINDOW - now)))
            if (pause := self.last + PAUSE - now) > 0:
                self.sleep(pause)
            self.last = self.clock()
            self.window.append(self.last)
        return self._send(url, "application/json", TIMEOUT, MAX_JSON)

    # --- search --------------------------------------------------------------------------------------

    def search(self, q: str, media: str = "video", page: int = 1, ymin: int | None = None,
               ymax: int | None = None) -> dict:
        """A page of videos or photos with all the words, in the site's order: {items, page, has_more, total, words,
        cached, took_ms}. ymin and ymax: years of the records (parse_item, date)."""
        self._check()
        t0 = time.perf_counter()
        if media not in MEDIA:
            raise NasaError(400, "bad_param", field="media")
        if not 1 <= page <= MAX_PAGES:
            raise NasaError(400, "page_too_far", max=MAX_PAGES * PAGE)
        words = words_of(q)
        if ymin is not None and ymax is not None and ymin > ymax:     # as the other archives take them
            ymin, ymax = ymax, ymin
        key = (words.casefold(), media, page, ymin, ymax)
        with self.lock:
            hit = self.cache.get(key)
            cached = hit is not None and self.clock() - hit[0] <= CACHE_SECONDS
        if cached:
            found, total = hit[1], hit[2]
        else:
            r = self._api(search_url(words, media, page, ymin, ymax))
            if r.status == 400:
                raise NasaError(400, "nasa_bad_query")
            if r.status != 200:
                raise NasaError(502, "nasa_bad_response")
            found, total = parse_search(r.body, media)
            log.info("nasa: search -> %d of %d", len(found), total)
        with self.lock:
            if not cached:
                self.cache[key] = (self.clock(), found, total)
                while len(self.cache) > CACHE_KEYS:
                    self.cache.popitem(last=False)
            for item, thumb in found:
                self.seen[item["id"]] = (item, thumb)
                self.seen.move_to_end(item["id"])
            while len(self.seen) > SEEN_MAX:
                self.seen.popitem(last=False)
        return {"items": [dict(item) for item, _ in found], "page": page, "total": total, "words": words,
                "has_more": page * PAGE < total and page < MAX_PAGES, "cached": cached,
                "took_ms": round(1000 * (time.perf_counter() - t0))}

    def known(self, item_id) -> dict | None:
        """A video from recent results, as the server parsed it, or None. A video goes into a collection from this
        record (server/links.py): the client sends only the id. runtime is there once its frames were looked at."""
        if not isinstance(item_id, str) or not UUID_RE.fullmatch(item_id):
            return None
        with self.lock:
            got = self.seen.get(item_id)
            if got is None or got[0]["media"] != "video":
                return None
            film = self.films.get(got[0]["nasa_id"])
        return {**got[0], "runtime": film[1]["length"] if film else None}

    # --- pictures ------------------------------------------------------------------------------------

    def _kept(self, key: tuple) -> bytes | None:
        with self.lock:
            got = self.kept.get(key)
            return got[1] if got is not None and self.clock() - got[0] <= KEEP_SECONDS else None

    def _keep(self, key: tuple, body: bytes) -> None:
        with self.lock:
            self.kept[key] = (self.clock(), body)
            self.kept.move_to_end(key)
            size = sum(len(b) for _, b in self.kept.values())
            while size > KEEP_BYTES:
                size -= len(self.kept.popitem(last=False)[1][1])

    def _together(self, work: Callable, keys: list, deadline: float) -> dict:
        """work(key) for every key, PARALLEL at once, for at most deadline seconds: {key: bytes or None}."""
        out: dict = {}
        if not keys:
            return out
        pool = ThreadPoolExecutor(max_workers=min(PARALLEL, len(keys)), thread_name_prefix="nasa")
        try:
            futures = {pool.submit(work, k): k for k in keys}
            for fu in wait(futures, timeout=deadline).done:
                try:
                    out[futures[fu]] = fu.result()
                except OpenArchiveError as e:
                    log.info("nasa: a picture did not arrive (%s)", e.code)
                except Exception:      # noqa: BLE001 — one unexpected cell error does not break the sheet
                    log.warning("nasa: a picture failed unexpectedly", exc_info=True)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return out

    def _preview(self, url: str) -> bytes:
        body = self._kept(("preview", url))
        if body is not None:
            return body
        r = self._send(url, "image/*", THUMB_TIMEOUT, THUMB_MAX)
        if r.status != 200:
            raise NasaError(502, "nasa_picture_http", http=r.status, host=ASSETS)
        if not r.body or not r.body.startswith(IMAGE_MAGIC):
            raise NasaError(502, "nasa_picture_not_image", host=ASSETS)
        self._keep(("preview", url), r.body)
        return r.body

    def thumbs(self, ids: list[str]) -> list[bytes | None]:
        """Previews for the bridge sheet, in order: picture bytes or None (not from recent results, did not arrive)."""
        self._check()
        if not 1 <= len(ids) <= MAX_SHEET or not all(isinstance(i, str) and UUID_RE.fullmatch(i) for i in ids):
            raise NasaError(400, "bad_param", field="NASA item")
        with self.lock:
            urls = [self.seen[i][1] if i in self.seen else None for i in ids]
        got = self._together(self._preview, list(dict.fromkeys(u for u in urls if u)), SHEET_DEADLINE)
        return [got.get(u) for u in urls]

    # --- one video -----------------------------------------------------------------------------------

    def film(self, nasa_id: str) -> dict:
        """The files of a video and what is known about it: {files: {size: address}, title, length, width, height,
        fps, vcodec, acodec}. Two requests, kept for KEEP_SECONDS."""
        with self.lock:
            got = self.films.get(nasa_id)
            if got is not None and self.clock() - got[0] <= KEEP_SECONDS:
                return got[1]
        r = self._api(ASSET_URL + quote(nasa_id, safe=""))
        if r.status in (400, 404):
            raise NasaError(404, "nasa_video_gone")
        if r.status != 200:
            raise NasaError(502, "nasa_bad_response")
        files = files_of(hrefs({"collection": _collection(r.body)}), nasa_id)
        if not any(s in files for s in FRAME_SIZES):
            raise NasaError(404, "nasa_video_gone")
        meta = None
        if "metadata" in files:
            m = self._send(files["metadata"], "application/json", TIMEOUT, MAX_JSON)
            if m.status == 200:
                try:
                    meta = json.loads(m.body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    log.info("nasa: a video's metadata could not be read")
        out = {"files": files, **about_video(meta)}
        with self.lock:
            self.films[nasa_id] = (self.clock(), out)
            while len(self.films) > FILMS_KEEP:
                self.films.popitem(last=False)
        return out

    def _of(self, item_id) -> str:
        item = self.known(item_id)
        if item is None:
            raise NasaError(404, "nasa_video_unknown")
        return item["nasa_id"]

    def _times(self, film: dict, start: float | None, end: float | None) -> list[int]:
        if not film["length"]:
            return []
        if start is not None and end is not None and end <= start:
            raise NasaError(400, "bad_param", field="from and to")
        if start is not None and start >= film["length"]:
            raise NasaError(400, "nasa_window", length=_clock(film["length"]))
        return times_of(film["length"], start, end)

    def frames_info(self, item_id, start: float | None = None, end: float | None = None) -> dict:
        """Plan of the frames of a video or of its part for archive_shot, in the form of
        InternetArchive.frames_info: the times are exact. No frames when the site does not tell the length."""
        self._check()
        film = self.film(self._of(item_id))
        times = self._times(film, start, end)
        return {"id": item_id, "frames": [{"n": i + 1, "t": t} for i, t in enumerate(times)], "timed": bool(times),
                "count": len(times), "length": round(film["length"], 1) if film["length"] else None,
                "window": [start or 0, end] if (start is not None or end is not None) and times else None,
                "width": film["width"], "height": film["height"], "fps": film["fps"]}

    def frames_cells(self, item_id, start: float | None = None, end: float | None = None) -> list[tuple[object, str]]:
        """Cells of the sheet of those frames, in order: (picture or None, "m:ss"). Without ffmpeg NasaError
        nasa_no_ffmpeg: a sheet of grey cells would not say why."""
        self._check()
        nid = self._of(item_id)
        self._program()
        times = self._times(self.film(nid), start, end)
        got = self._together(lambda t: self._frame(nid, t), times, FRAMES_DEADLINE)
        return [(_picture(got.get(t)), _clock(t)) for t in times]

    def cover(self, nasa_id) -> bytes:
        """Picture of a card of the whole video: NASA's own preview of it."""
        self._check()
        nid = self._number(nasa_id)
        with self.lock:
            got = self.seen.get(clip_id(nid))
        return self._preview(got[1] if got is not None and got[1] else preview_url(nid))

    def moment(self, nasa_id, t: float) -> bytes:
        """Picture of a card of a moment: the frame at t seconds."""
        self._check()
        return self._frame(self._number(nasa_id), t)

    @staticmethod
    def _number(nasa_id) -> str:
        nid = ident(nasa_id)
        if nid is None:
            raise NasaError(400, "bad_param", field="NASA video")
        return nid

    def _program(self) -> str:
        """Path to ffmpeg, or NasaError nasa_no_ffmpeg when frames cannot be taken here."""
        exe = self.ffmpeg()
        if not exe or self.runner is None or self.addresses is None:
            raise NasaError(503, "nasa_no_ffmpeg")
        return exe

    def _frame(self, nasa_id: str, t: float) -> bytes:
        """The frame at t seconds as JPEG bytes. ffmpeg reads only that place of the small copy, through a proxy that
        connects it to ASSETS and nowhere else."""
        key = ("frame", nasa_id, round(t, 1))
        body = self._kept(key)
        if body is not None:
            return body
        exe = self._program()
        files = self.film(nasa_id)["files"]
        url = next(files[s] for s in FRAME_SIZES if s in files)
        self._rested()
        from .publicproxy import PublicProxy

        with PublicProxy(lambda host: self.addresses(host) if host == ASSETS else None) as px:
            args = [exe, "-hide_banner", "-nostdin", "-loglevel", "error",
                    "-protocol_whitelist", "https,tls,tcp,httpproxy", "-format_whitelist", "mov",
                    "-http_proxy", px.url, "-rw_timeout", str(int(FRAME_TIMEOUT * 1e6)),
                    "-ss", f"{t:.1f}", "-i", url, "-map", "0:v:0", "-frames:v", "1",
                    "-vf", f"scale='min({FRAME_WIDTH},iw)':-2", "-q:v", "3",
                    "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"]
            try:
                r = self.runner.run(args, timeout=FRAME_TIMEOUT, env={"no_proxy": None, "NO_PROXY": None})
            except subprocess.TimeoutExpired:
                raise NasaError(504, "nasa_frame_timeout") from None
            except OSError:
                raise NasaError(503, "nasa_no_ffmpeg") from None
        body = r.stdout if isinstance(r.stdout, bytes) else b""
        err = r.stderr if isinstance(r.stderr, bytes) else b""
        if r.returncode != 0 and (m := FFMPEG_REFUSED.search(err)):
            refused = Response(503 if m.group(1) == b"5XX" else int(m.group(1)), {}, b"")
            raise NasaError(503, "nasa_busy", retry=self._pause(refused), paused=True)
        if r.returncode != 0 or not body.startswith(JPEG_MAGIC) or len(body) > FRAME_MAX:
            raise NasaError(502, "nasa_frame_failed")
        self._keep(key, body)
        return body

    # --- the downloader --------------------------------------------------------------------------------

    def answer(self, nasa_id: str) -> dict:
        """The video for the downloader in the form of a yt-dlp answer: the original file and, when Premiere would not
        take the original as it is or it is larger than 1080p, NASA's H.264 copy up to 1080p. Works with the search
        turned off: the user pasted the link. The title comes from the results the server remembers, then from
        metadata.json, then it is the number."""
        nid = self._number(nasa_id)
        film = self.film(nid)
        files, h, formats = film["files"], film["height"], []
        sizes = [s for s in COPIES if s in files][:1]
        if "orig" in files and h:
            sizes = ["orig"] if film["vcodec"] == "avc1" and h <= 1080 else [*sizes, "orig"]
        if not sizes:
            # No named copy and no original of known height: the original as it is, else a small copy. The
            # downloaded file itself decides the conversion.
            sizes = [s for s in ("orig", "preview", "mobile") if s in files][:1]
        for size in sizes:
            url = files[size]
            f = {"format_id": size, "url": url, "ext": unquote(url).rsplit(".", 1)[-1].lower(), "protocol": "https",
                 "acodec": film["acodec"], "fps": film["fps"], "filesize": self._size(url)}
            if size == "orig":
                # The downloader drops a video without a height: an original whose height metadata.json doesn't
                # give gets the lowest height the Download tab offers, so every choice takes it.
                f |= {"width": film["width"] if h else None, "height": h or UNKNOWN_HEIGHT, "vcodec": film["vcodec"]}
            elif size not in COPIES:        # ~preview, ~mobile: small H.264 MP4 copies, NASA names no size
                f |= {"width": None, "height": SMALL_COPY_HEIGHT, "vcodec": "avc1"}
            else:
                top = min(COPIES[size], h) if h else COPIES[size]
                f |= {"width": round(film["width"] * top / h) if h else None, "height": top, "vcodec": "avc1"}
            formats.append(f)
        with self.lock:
            got = self.seen.get(clip_id(nid))
        title = (got[0]["title"] if got else film["title"]) or text.clean(nid.replace("_", " "), TITLE_MAX)
        return {"id": clip_id(nid), "title": title,
                "channel": SOURCE_NAME, "extractor": SOURCE_NAME, "extractor_key": SOURCE_NAME,
                "webpage_url": details_url(nid), "duration": film["length"], "formats": formats,
                "thumbnail": got[1] if got and got[1] else preview_url(nid)}

    def _size(self, url: str) -> int | None:
        try:
            r = self._send(url, "*/*", THUMB_TIMEOUT, 0, method="HEAD")
            return int(r.headers.get("content-length", "")) if r.status == 200 else None
        except (NasaError, ValueError):
            return None


def _clock(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def _picture(body: bytes | None):
    """Frame bytes as an opened picture for the sheet, or None: the cell stays grey."""
    if not body:
        return None
    from PIL import Image

    try:
        im = Image.open(io.BytesIO(body))
        im.load()
        return im.convert("RGB")
    except Exception:      # noqa: BLE001 — a damaged frame is one grey cell
        return None
