"""Vimeo videos in a collection, with covers.

Claude finds ads and directors' own videos with its own web search on vimeo.com and adds them to a collection
next to the shots (server/links.py, kind vimeo). The service has no Vimeo search. This module asks vimeo.com one
thing only: an oEmbed request for a video's title, author, length and cover address, when the video is added to a
collection or Claude asks for its frames (server/frames.py). Rules:
- the video address from the client is parsed here (parse): only a public video vimeo.com/<id>
  (and www.vimeo.com, player.vimeo.com/video/<id>); unlisted videos with a code after the id, showcases,
  channels and groups are rejected. The time comes from "#t=754s" or "#t=12m34s";
- the request is built from the checked id: the OEMBED host is fixed in the code, nothing is taken from
  the request; https only, certificate check, no cookies and no redirects (archive.urllib_transport),
  a generic User-Agent with nothing about the user; TIMEOUT seconds, at most MAX_BYTES bytes of answer;
- at most BUDGET requests per WINDOW seconds; answers are kept in memory for KEEP_SECONDS (a repeat or
  a new time for the same video does not go to Vimeo again), nothing is written to disk;
- the answer is data: title and author are cleaned (server/text.py) and cut, the length is checked
  as a number, the cover address is taken only if it is on THUMB_HOST and under THUMB_PREFIX (thumb_url),
  otherwise there is no cover;
- 404 and 401: the video does not exist or is not public; 403: Vimeo does not share details (private video
  or embedding forbidden), with its own text; network and timeout: "Vimeo did not answer". In all these cases
  nothing is added to the collection;
- for a public video with embedding forbidden Vimeo returns 200 without title, author, length and
  cover, with the field domain_status_code: 403. Such a video is added as a card "Vimeo <id>" without
  a cover; its time is checked only against the one-week limit.
The browser fetches the cover on the collection page. The server itself goes to i.vimeocdn.com when it
builds a Figma board, for the covers of videos from the database (covers):
only an address that passed thumb_url, no cookies and no redirects, COVER_TIMEOUT per image,
COVER_DEADLINE for all, at most COVER_MAX bytes, only JPEG, PNG and WebP, at most COVER_BUDGET per
COVER_WINDOW; into memory, nothing is written to disk. The Vimeo player on the collection page (on a click)
is loaded by the browser from PLAYER_PREFIX; the server does not go there.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Callable
from urllib.parse import parse_qs, urlencode, urlsplit

from . import text
from .archive import USER_AGENT, allowed, urllib_transport

log = logging.getLogger("server.vimeo")

SITE = "vimeo.com"
OEMBED = "https://vimeo.com/api/oembed.json"
THUMB_HOST = "i.vimeocdn.com"
THUMB_PREFIX = f"https://{THUMB_HOST}/video/"    # video covers; the page policy and the collection page use it too
# Video id: digits only, no leading zero, up to 12 digits (Vimeo ids are 8–10 digits now).
ID_RE = re.compile(r"[1-9][0-9]{0,11}", re.ASCII)
TIME_MAX = 7 * 24 * 3600     # seconds: the same as the t field accepts (server/app.py, LinkBody)
HOSTS = ("vimeo.com", "www.vimeo.com")
PLAYER = "player.vimeo.com"
# Time in the address: #t=754s, #t=12m34s, #t=1h2m3s or just #t=754.
TIME_RE = re.compile(r"(?:(\d{1,3})h)?(?:(\d{1,4})m)?(?:(\d{1,6})s?)?", re.ASCII)
THUMB_PATH_RE = re.compile(r"/video/[A-Za-z0-9._/-]{1,300}", re.ASCII)
THUMB_QUERY_RE = re.compile(r"[A-Za-z0-9=&_.%-]{0,200}", re.ASCII)
URL_MAX = 300
TIMEOUT = 10.0
MAX_BYTES = 64 * 1024        # a real oEmbed answer is about 1–2 KB
BUDGET = 30                  # oEmbed requests per WINDOW
WINDOW = 60.0
KEEP_SECONDS = 60 * 60
KEEP_MAX = 2000
TITLE_MAX = 200
AUTHOR_MAX = 100
DURATION_MAX = 7 * 24 * 3600
# Player on the collection page (on a click): the page builds the address from this prefix and the video id.
PLAYER_PREFIX = f"https://{PLAYER}/video/"
# Covers for a Figma board: the server fetches them itself, into memory.
COVER_MAX = 1_000_000        # bytes per cover (real ones are 10–30 KB)
COVER_TIMEOUT = 10.0         # s per cover
COVER_DEADLINE = 20.0        # s for all covers of a board: those not in time stay without an image
COVER_PARALLEL = 4
COVER_BUDGET = 150           # covers per COVER_WINDOW
COVER_WINDOW = 60.0
IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")   # JPEG, PNG; WebP is checked separately


class VimeoError(Exception):
    """Refusal for the user: message code from messages.py, HTTP status and parameters."""

    def __init__(self, status: int, code: str, **params):
        super().__init__(code)
        self.status, self.code, self.params = status, code, params


def is_vimeo(x) -> bool:
    """The address leads to Vimeo (vimeo.com or a subdomain), with or without a scheme: then it is a Vimeo video
    even if it cannot be parsed, and the refusal must talk about Vimeo, not YouTube."""
    if not isinstance(x, str) or len(x) > 4000:
        return False
    x = x.strip()
    try:
        host = (urlsplit(x if "://" in x else f"https://{x}").hostname or "").lower()
    except ValueError:
        return False
    return host == SITE or host.endswith("." + SITE)


def parse(x) -> tuple[str, float | None]:
    """Address of a public Vimeo video -> (id, start second or None). A wrong address gives
    VimeoError 400 link_vimeo_url. The id is taken only from the path; the query (?share=copy) is not needed
    and is dropped, except the unlisted video code (h=), which gives a refusal."""
    bad = VimeoError(400, "link_vimeo_url")
    if not isinstance(x, str) or not 0 < len(x) <= URL_MAX or any(not "!" <= ch <= "~" for ch in x):
        raise bad
    try:
        u = urlsplit(x)
        port = u.port
    except ValueError:
        raise bad from None
    host = (u.hostname or "").lower()
    if u.scheme.lower() != "https" or port not in (None, 443) or u.username or u.password:
        raise bad
    path = u.path.rstrip("/") if u.path not in ("", "/") else ""
    if host in HOSTS:
        m = re.fullmatch(r"/([0-9]{1,12})", path)
    elif host == PLAYER:
        m = re.fullmatch(r"/video/([0-9]{1,12})", path)
    else:
        raise bad
    if m is None or not ID_RE.fullmatch(m.group(1)):
        raise bad
    query = parse_qs(u.query, keep_blank_values=True)
    if "h" in query:
        raise bad
    return m.group(1), _fragment_time(u.fragment)


def _fragment_time(fragment: str) -> float | None:
    """"t=754s", "t=12m34s", "t=1h2m3s", "t=754" -> seconds; another fragment gives None. Beyond a week
    (TIME_MAX, as for the t field): refusal link_bad_time."""
    if not fragment.startswith("t="):
        return None
    m = TIME_RE.fullmatch(fragment[2:])
    if m is None or not any(m.groups()):
        raise VimeoError(400, "link_vimeo_url")
    h, mi, s = (int(g or 0) for g in m.groups())
    sec = h * 3600 + mi * 60 + s
    if sec > TIME_MAX:
        raise VimeoError(400, "link_bad_time")
    return float(sec) if sec else None


def video_url(vid: str, start: float | None = None) -> str:
    """Video address starting at the given second. Built from the id."""
    url = f"https://{SITE}/{vid}"
    return f"{url}#t={int(start)}s" if start and start >= 1 else url


def thumb_url(x) -> str | None:
    """Cover address from an oEmbed answer or from the database, if it is under THUMB_PREFIX: https, host exactly
    THUMB_HOST, default port, no user name or password, path /video/… of plain characters, no fragment."""
    if not isinstance(x, str) or len(x) > 500 or not allowed(x, (THUMB_HOST,)):
        return None
    try:
        u = urlsplit(x)
    except ValueError:
        return None
    if u.netloc.lower() != THUMB_HOST or not THUMB_PATH_RE.fullmatch(u.path) or u.fragment or "#" in x \
            or not THUMB_QUERY_RE.fullmatch(u.query) or not x.startswith(THUMB_PREFIX):
        return None
    if any(seg in ("", ".", "..") for seg in u.path.split("/")[1:]):   # "..", "." and "//" in the path
        return None
    return x


def _duration(x) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or not 0 < x <= DURATION_MAX:
        return None
    return float(x)


def read_answer(body: bytes, vid: str) -> dict:
    """oEmbed answer -> {title, author, duration, thumb, shared}. Not JSON, not an object, not a video, or a
    video with another id: VimeoError 502 vimeo_bad_answer. An answer without a title or with domain_status_code
    other than 200 (Vimeo does not share details: embedding forbidden): shared: False, title "Vimeo <id>",
    no author, length or cover: nothing but the id is taken from such an answer."""
    bad = VimeoError(502, "vimeo_bad_answer")
    try:
        j = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise bad from None
    if not isinstance(j, dict):
        raise bad
    if j.get("type", "video") != "video":
        raise bad
    got = j.get("video_id")
    if got is not None and (isinstance(got, bool) or str(got) != vid):
        raise bad
    title = text.clean(j.get("title"), TITLE_MAX)
    status = j.get("domain_status_code")
    if not title or (status is not None and (isinstance(status, bool) or status != 200)):
        return {"title": f"Vimeo {vid}", "author": "", "duration": None, "thumb": None, "shared": False}
    return {"title": title, "author": text.clean(j.get("author_name"), AUTHOR_MAX),
            "duration": _duration(j.get("duration")), "thumb": thumb_url(j.get("thumbnail_url")), "shared": True}


class Vimeo:
    """One oEmbed request per video, with a per-minute limit and a memory of answers."""

    def __init__(self, transport=None, clock: Callable[[], float] = time.monotonic):
        # Can be replaced by the caller. By default the name urllib_transport is looked up in this module on
        # every request, so replacing it there also covers an object built without its own transport.
        self.transport = transport or (lambda *a: urllib_transport(*a))
        self.clock = clock
        self.lock = threading.Lock()
        self.window: deque[float] = deque()
        self.kept: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self.cover_window: deque[float] = deque()

    def covers(self, urls: list[str]) -> dict[str, bytes | None]:
        """Video covers for a Figma board: address -> image bytes or None. An address is used
        only if it passed thumb_url (host THUMB_HOST, path /video/…); those beyond COVER_BUDGET per
        COVER_WINDOW and those not in time for COVER_DEADLINE stay without an image. The request never fails."""
        need = [u for u in dict.fromkeys(urls) if thumb_url(u) == u]
        out: dict[str, bytes | None] = {u: None for u in urls}
        with self.lock:
            now = self.clock()
            while self.cover_window and now - self.cover_window[0] > COVER_WINDOW:
                self.cover_window.popleft()
            room = max(0, COVER_BUDGET - len(self.cover_window))
            if len(need) > room:
                log.warning("vimeo: %d covers over the limit of %d a minute, left without a picture",
                            len(need) - room, COVER_BUDGET)
                need = need[:room]
            self.cover_window.extend([now] * len(need))
        if not need:
            return out
        pool = ThreadPoolExecutor(max_workers=min(COVER_PARALLEL, len(need)), thread_name_prefix="vimeo-cover")
        try:
            futures = {pool.submit(self._cover, u): u for u in need}
            done, _ = wait(futures, timeout=COVER_DEADLINE)
            for fu in done:
                try:
                    out[futures[fu]] = fu.result()
                except Exception:      # noqa: BLE001 - one unexpected cover error does not break the others
                    log.warning("vimeo: a cover failed unexpectedly", exc_info=True)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return out

    def _cover(self, url: str) -> bytes | None:
        """One cover without redirects and cookies (urllib_transport); the address is checked again."""
        if thumb_url(url) != url or not allowed(url, (THUMB_HOST,)):
            return None
        try:
            r = self.transport("GET", url, None, {"User-Agent": USER_AGENT, "Accept": "image/*"},
                               COVER_TIMEOUT, COVER_MAX, None)
        except (OverflowError, ConnectionError, TimeoutError, OSError, ValueError):
            log.info("vimeo: a cover did not arrive")
            return None
        body = r.body or b""
        ok = (r.status == 200 and r.headers.get("content-type", "").startswith("image/")
              and (body.startswith(IMAGE_MAGIC) or (body[:4] == b"RIFF" and body[8:12] == b"WEBP")))
        return body if ok else None

    def known(self, vid: str) -> dict | None:
        """Answer about the video from the memory of the last hour, or None."""
        with self.lock:
            got = self.kept.get(vid)
            if got is None or self.clock() - got[0] > KEEP_SECONDS:
                return None
            return dict(got[1])

    def info(self, vid: str) -> dict:
        """Title, author, length and cover of a video: from memory or with one oEmbed request."""
        if not isinstance(vid, str) or not ID_RE.fullmatch(vid):
            raise VimeoError(400, "link_vimeo_url")
        have = self.known(vid)
        if have is not None:
            return have
        with self.lock:
            now = self.clock()
            while self.window and now - self.window[0] > WINDOW:
                self.window.popleft()
            if len(self.window) >= BUDGET:
                wait = max(1, math.ceil(self.window[0] + WINDOW - now))
                raise VimeoError(503, "vimeo_busy", seconds=wait)
            self.window.append(now)
        url = f"{OEMBED}?{urlencode({'url': video_url(vid)})}"
        started = time.monotonic()
        try:
            r = self.transport("GET", url, None, {"User-Agent": USER_AGENT, "Accept": "application/json"},
                               TIMEOUT, MAX_BYTES, None)
        except OverflowError:
            log.info("vimeo: oEmbed answer over %d bytes, dropped", MAX_BYTES)
            raise VimeoError(502, "vimeo_bad_answer") from None
        except (ConnectionError, TimeoutError, OSError, ValueError):
            log.info("vimeo: oEmbed did not answer")
            raise VimeoError(503, "vimeo_no_answer") from None
        if r.status in (401, 404):
            log.info("vimeo: oEmbed answered %d", r.status)
            raise VimeoError(404, "vimeo_not_found")
        if r.status == 403:
            log.info("vimeo: oEmbed answered 403")
            raise VimeoError(404, "vimeo_not_shared")
        if r.status != 200:
            log.info("vimeo: oEmbed answered %d", r.status)
            # answered: Vimeo did answer (429, 5xx, a redirect), so it is not the network; the frame sheet says so
            # in its own words (server/frames.py), adding to a collection uses the general vimeo_no_answer.
            raise VimeoError(503, "vimeo_no_answer", answered=int(r.status))
        out = read_answer(r.body or b"", vid)
        log.info("vimeo: oEmbed answered in %.1f s%s", time.monotonic() - started,
                 "" if out["shared"] else ", without the video's details")
        with self.lock:
            self.kept[vid] = (self.clock(), out)
            self.kept.move_to_end(vid)
            while len(self.kept) > KEEP_MAX:
                self.kept.popitem(last=False)
        return dict(out)
