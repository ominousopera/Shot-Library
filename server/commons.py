"""Wikimedia Commons photos for the Claude bridge.

Claude searches Commons files (archive_search with source commons) through the server, looks at a sheet of
their previews and puts a chosen photo into a collection as a photo card, by its page link. The module follows
server/openarchives.py: the request without redirects (archive.urllib_transport), the host check (allowed) and
its own User-Agent with the project's address (USER_AGENT). The web interface does not search Commons.

Search, one request a page:

  GET https://commons.wikimedia.org/w/api.php?action=query&format=json&formatversion=2&generator=search
      &gsrsearch=<words> filetype:bitmap&gsrnamespace=6&gsrlimit=24&gsroffset=<N>&prop=imageinfo
      &iiprop=url|size|mime|extmetadata&iiurlwidth=330&iiextmetadatafilter=…&iiextmetadatalanguage=en
      -> {"continue": {"gsroffset": 24, …}, "query": {"pages": [{"pageid", "ns": 6, "title": "File:…", "index",
          "imageinfo": [{"width", "height", "mime", "thumburl", "url", "descriptionurl",
          "extmetadata": {"LicenseShortName": {"value"}, "Artist": {"value"}, "DateTimeOriginal": {"value"},
          "ImageDescription": {"value"}}}]}, …]}}
      With no match the answer has no "query" at all. An error comes as {"error": {"code", "info"}} with 200.
  preview: the thumburl of the answer, a picture of THUMB_WIDTH pixels (a narrower file gives its own address).
      The site names it on thumb.wikimedia.org or upload.wikimedia.org with tracking parameters; the server asks
      upload.wikimedia.org for the same path, without the parameters (thumb_of).
  A photo of the US National Archives is often uploaded twice, as JPEG and TIFF under the same name: the answer
  keeps the first of the two, the JPEG when there is one.

Rules:
- the server builds the query: query language characters and keywords are removed (words and "phrases" stay),
  and filetype:bitmap is added, so video, audio, drawings and documents are not searched; every record is
  checked again by its mime type (MIMES): pictures only;
- only the query words and the page offset go out; no sign-in, cookies or keys; USER_AGENT;
- the server goes only to commons.wikimedia.org/w/api.php over HTTPS with certificate checks, without
  redirects; a response is data: names, authors, dates and descriptions are stripped of markup and cleaned
  (server/text.py), the preview address is checked against its folder and rebuilt on one host (thumb_of);
- at most BUDGET searches a minute, one at a time, PAUSE between them; 429 and 403 pause the search for
  Retry-After (10-300 s), without it BLOCK_SECONDS; 5xx for DOWN_SECONDS; results live in memory for
  CACHE_SECONDS;
- previews for the bridge sheet: only for files from the server's own recent results, fetched the way a photo
  card's picture is (server/photos.py, Photos.image: public IP, manual redirects, all kept on
  upload.wikimedia.org), THUMB_BURST at once and then THUMB_RATE a second (a sheet waits its turn while it has time)
  and THUMB_PARALLEL at once, kept in memory for
  THUMB_KEEP_SECONDS; nothing is written to disk and nothing is fetched ahead;
- rights, author and date as Commons states them (extmetadata): shown, never a filter;
- [commons] enabled = false in settings.toml turns off the search, the sheet previews and the pictures of US
  National Archives records (their Commons copies). A photo card with a Commons link still gets its picture from
  Commons (server/photos.py).

A file's number for the bridge is its page id. Its card link is the short page address
https://commons.wikimedia.org/?curid=<page id>: it opens the file page and holds no text of the file name.
"""

from __future__ import annotations

import html
import json
import logging
import math
import re
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Callable
from urllib.parse import unquote, urlencode, urlsplit

from . import text
from .archive import NAMED_USER_AGENT, Response, allowed, urllib_transport
from .openarchives import OpenArchiveError
from .photos import PhotoError, Photos

log = logging.getLogger("server.commons")

SOURCE = "commons"
# Wikimedia's User-Agent rule (archive.NAMED_USER_AGENT): the search and the previews send it.
USER_AGENT = NAMED_USER_AGENT
SITE = "commons.wikimedia.org"
API_URL = f"https://{SITE}/w/api.php"
PAGE_URL = f"https://{SITE}/?curid="
UPLOAD = "upload.wikimedia.org"
THUMB_HOSTS = ("thumb.wikimedia.org", UPLOAD)    # where the answer names previews; the server asks UPLOAD only
UPLOAD_PATH = "/wikipedia/commons/"

PAGE = 24                   # files per page: one 6 x 4 sheet, one request to the site
MAX_PAGES = 10
QUERY_MAX = 280             # characters of words: the site takes 300 with the added filetype keyword
FILETYPE = "filetype:bitmap"
MIMES = frozenset({"image/jpeg", "image/png", "image/tiff", "image/gif", "image/webp"})
META = ("LicenseShortName", "Artist", "DateTimeOriginal", "ImageDescription")

TIMEOUT = 20.0              # s per search
MAX_JSON = 2_000_000        # bytes in a search answer (24 files with descriptions take tens of KB)
MAX_PAGES_IN_ANSWER = 100   # an answer never has more files than asked for: more means a wrong answer
BUDGET = 10                 # searches a minute: the bridge asks at most 6, the site allows a named client more
BUDGET_WINDOW = 60.0
PAUSE = 1.0                 # s between search starts
BLOCK_SECONDS = 60          # pause after 429 or 403 if the site gave no Retry-After
DOWN_SECONDS = 30           # pause after 5xx
CACHE_SECONDS = 15 * 60
CACHE_KEYS = 64
SEEN_MAX = 5000             # files from the results that the server remembers for the sheet

MAX_SHEET = 24
THUMB_WIDTH = 330           # one of the site's standard preview widths
THUMB_MAX = 1_000_000       # bytes per preview (usual ones are 15-40 KB)
THUMB_TIMEOUT = 10.0        # s per preview
SHEET_DEADLINE = 30.0       # s for a sheet: after THUMB_BURST at THUMB_RATE, about 22 new previews fit in it
THUMB_LAST_START = SHEET_DEADLINE - THUMB_TIMEOUT / 2   # s into a sheet after which no preview starts
THUMB_PARALLEL = 3          # the site asks for at most 3 requests at once
THUMB_GAP = 0.2             # s between preview requests
# The picture host serves a named client about 10 previews at once and then fewer than one a second; past that
# it answers 429 with Retry-After 11. The server keeps under it, and after a 429 starts its count again from zero.
THUMB_BURST = 10            # previews at once
THUMB_RATE = 0.5            # previews a second after the burst
THUMB_REST = 12.0           # s without previews after a 429 from the picture host (it asks for 11)
THUMB_KEEP_SECONDS = 10 * 60
THUMB_KEEP_BYTES = 16_000_000

TITLE_MAX = 200
AUTHOR_MAX = 100
DATE_MAX = 40
LICENSE_MAX = 40
ABOUT_MAX = 300
URL_MAX = 1000

SYNTAX_RE = re.compile(r'[+&|!(){}\[\]^~*?:\\/<>=#@$%;]')
NEGATION_RE = re.compile(r"(?<!\S)-+")
# An error in the answer about the query itself (a bad parameter, too long, unparsable). Any other is the site's
# trouble, such as its search being busy or failing for a while: the same query works again later.
QUERY_ERROR_RE = re.compile(r"^(?:badvalue|missingparam|toomanyvalues|invalidparammix)$|query-too-long|parse-error|syntax-error")
TAG_RE = re.compile(r"<[^<>]{0,500}>")
# Commons hides machine data in the date (<div style="display: none;">date QS:P571,…</div>): dropped with its text.
HIDDEN_RE = re.compile(r"<(div|span)\b[^<>]{0,300}display:\s*none[^<>]{0,300}>.{0,2000}?</\1>", re.S | re.I)
YEAR_RE = re.compile(r"(?<![0-9])(1[89][0-9]{2}|20[0-9]{2})(?![0-9])")
EXT_RE = re.compile(r"\.[A-Za-z0-9]{2,5}$")


class CommonsError(OpenArchiveError):
    """User-facing error: a message code from messages.py, the HTTP status and parameters."""


@dataclass
class Settings:
    """The [commons] section of settings.toml. enabled = false: the bridge does not search Commons and gets no
    previews from it, and a US National Archives record gets no picture of its Commons copy. A photo card with a
    Commons link still gets its picture from Commons."""
    enabled: bool = True

    @classmethod
    def from_toml(cls, t: dict) -> "Settings":
        unknown = set(t) - {"enabled"}
        if unknown:
            raise ValueError(f"[commons]: unknown keys {', '.join(sorted(unknown))}; the only key is enabled")
        enabled = t.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"[commons] enabled: needs true or false, got {enabled!r}")
        return cls(enabled=enabled)


# --- query and answer ------------------------------------------------------------------------------

def words_of(q: str) -> str:
    """The query words: query language characters and keywords (insource:, -word) removed, quotes only in pairs.
    Empty: CommonsError query_empty."""
    s = text.clean(q, QUERY_MAX)
    s = NEGATION_RE.sub(" ", SYNTAX_RE.sub(" ", s))
    if s.count('"') % 2:
        s = s.replace('"', " ")
    s = " ".join(s.replace('""', " ").split())
    if not s.replace('"', "").strip():
        raise CommonsError(400, "query_empty")
    return s


def search_url(words: str, page: int) -> str:
    params = [("action", "query"), ("format", "json"), ("formatversion", "2"), ("generator", "search"),
              ("gsrsearch", f"{words} {FILETYPE}"), ("gsrnamespace", "6"), ("gsrlimit", str(PAGE)),
              ("gsroffset", str((page - 1) * PAGE)), ("prop", "imageinfo"),
              ("iiprop", "url|size|mime|extmetadata"), ("iiurlwidth", str(THUMB_WIDTH)),
              ("iiextmetadatafilter", "|".join(META)), ("iiextmetadatalanguage", "en")]
    return f"{API_URL}?{urlencode(params)}"


def page_url(pageid: int) -> str:
    return f"{PAGE_URL}{pageid}"


def thumb_ok(url) -> bool:
    """A preview address the server asks for: https://upload.wikimedia.org/wikipedia/commons/…, default port, no
    user name, password, query, fragment, or a "." or ".." path part (a name may hold dots: "TENNESSEE..._-_NARA")."""
    if not isinstance(url, str) or len(url) > URL_MAX:
        return False
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    return (u.scheme == "https" and u.hostname == UPLOAD and port in (None, 443) and not u.username
            and not u.password and not u.query and not u.fragment and u.path.startswith(UPLOAD_PATH)
            and not any(unquote(part) in (".", "..") for part in u.path.split("/")))


def thumb_of(url) -> str | None:
    """The preview address to ask for, from the thumburl of the answer: the same path on upload.wikimedia.org,
    without parameters; None if the answer names another host, port or folder."""
    if not isinstance(url, str) or len(url) > URL_MAX:
        return None
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return None
    if u.scheme != "https" or u.hostname not in THUMB_HOSTS or port not in (None, 443) or u.username or u.password:
        return None
    out = f"https://{UPLOAD}{u.path}"
    return out if thumb_ok(out) else None


def plain(x, limit: int) -> str:
    """extmetadata value without markup, on one line: Commons writes author, date and description in HTML."""
    if isinstance(x, dict):
        x = x.get("value")
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        x = str(x)
    if not isinstance(x, str):
        return ""
    s = TAG_RE.sub(" ", HIDDEN_RE.sub(" ", x[:20_000]))
    return text.clean(html.unescape(s).replace("<", " ").replace(">", " "), limit)


def year_of(date: str) -> int | None:
    m = YEAR_RE.search(date)
    return int(m.group(1)) if m else None


def _int(x) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) and 0 < x < 10**9 else None


def parse_page(p) -> tuple[dict, str | None] | None:
    """A file of the answer in our form and its checked preview address, or None: not a file, not a picture
    (MIMES), or no usable page id or name."""
    if not isinstance(p, dict) or p.get("ns") != 6:
        return None
    pageid = _int(p.get("pageid"))
    name = p.get("title")
    info = p.get("imageinfo")
    info = info[0] if isinstance(info, list) and info and isinstance(info[0], dict) else None
    if pageid is None or not isinstance(name, str) or not name.startswith("File:") or info is None:
        return None
    mime = info.get("mime")
    if mime not in MIMES:
        return None
    meta = info.get("extmetadata") if isinstance(info.get("extmetadata"), dict) else {}
    date = plain(meta.get("DateTimeOriginal"), DATE_MAX)
    title = text.clean(EXT_RE.sub("", name.removeprefix("File:")), TITLE_MAX)
    thumb = thumb_of(info.get("thumburl"))
    return ({"id": pageid, "source": SOURCE, "title": title, "page": page_url(pageid), "year": year_of(date),
             "date": date, "width": _int(info.get("width")), "height": _int(info.get("height")), "mime": mime,
             "license": plain(meta.get("LicenseShortName"), LICENSE_MAX),
             "author": plain(meta.get("Artist"), AUTHOR_MAX),
             "description": plain(meta.get("ImageDescription"), ABOUT_MAX)}, thumb)


def parse_search(body: bytes) -> tuple[list[tuple[dict, str | None]], bool, int | None]:
    """A search answer: files in search order with their preview addresses, whether there is a next page, and
    the total when the answer gives it."""
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise CommonsError(502, "commons_bad_response") from None
    if not isinstance(d, dict):
        raise CommonsError(502, "commons_bad_response")
    err = d.get("error")
    if err is not None:
        if not isinstance(err, dict):
            raise CommonsError(502, "commons_bad_response")
        code = err.get("code") if isinstance(err.get("code"), str) else ""
        log.warning("commons: the answer is an error (%s)", text.clean(code, 60) or "no code")
        if code in ("ratelimited", "maxlag"):
            raise CommonsError(503, "commons_busy", retry=BLOCK_SECONDS)
        if QUERY_ERROR_RE.search(code):
            raise CommonsError(400, "commons_bad_query")
        raise CommonsError(503, "commons_down", retry=DOWN_SECONDS)
    q = d.get("query")
    if q is not None and not isinstance(q, dict):
        raise CommonsError(502, "commons_bad_response")
    pages = q.get("pages", []) if q else []
    if not isinstance(pages, list) or len(pages) > MAX_PAGES_IN_ANSWER:
        raise CommonsError(502, "commons_bad_response")
    ranked = sorted((p for p in pages if isinstance(p, dict)),
                    key=lambda p: _int(p.get("index")) or MAX_PAGES_IN_ANSWER + 1)
    out, ids, names = [], set(), {}
    for p in ranked:
        got = parse_page(p)
        if got is None or got[0]["id"] in ids:
            continue
        ids.add(got[0]["id"])
        name = got[0]["title"].casefold()
        if name in names:
            k = names[name]
            if out[k][0]["mime"] == "image/tiff" and got[0]["mime"] != "image/tiff":
                out[k] = got
            continue
        names[name] = len(out)
        out.append(got)
    if len(out) < len(pages):
        log.info("commons: %d of %d records left out (not a picture, a second copy or a bad record)",
                 len(pages) - len(out), len(pages))
    cont = d.get("continue")
    more = isinstance(cont, dict) and _int(cont.get("gsroffset")) is not None
    info = q.get("searchinfo") if isinstance(q, dict) else None
    total = info.get("totalhits") if isinstance(info, dict) else None
    return out, more, (total if isinstance(total, int) and not isinstance(total, bool) and total >= 0 else None)


# --- client -----------------------------------------------------------------------------------------

class Commons:
    """Commons file search and previews for the bridge sheet. transport: a request without redirects
    (server/archive.py, urllib_transport), can be replaced by the caller; None means the real one, taken at call
    time. photos: the picture fetcher for previews (server/photos.py), its own one by default."""

    def __init__(self, settings: Settings | None = None, transport: Callable[..., Response] | None = None,
                 photos: Photos | None = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.s = settings or Settings()
        self.enabled = self.s.enabled
        self.transport = transport
        self.photos = photos
        self.clock, self.sleep = clock, sleep
        self.slots = threading.BoundedSemaphore(1)
        self.pace = threading.Lock()
        self.last = -1e9
        self.window: deque[float] = deque()
        self.blocked_until = -1e9
        self.cache: OrderedDict[tuple, tuple[float, list, bool, int | None]] = OrderedDict()
        self.seen: OrderedDict[int, str | None] = OrderedDict()      # page id -> preview address
        self.lock = threading.Lock()
        self.thumb_lock = threading.Lock()
        self.thumb_tokens = float(THUMB_BURST)   # previews that may go now; THUMB_RATE a second come back
        self.thumb_at = clock()
        self.thumb_kept: OrderedDict[str, tuple[float, bytes]] = OrderedDict()

    @classmethod
    def from_settings(cls) -> "Commons":
        from .config import load

        return cls(Settings.from_toml(load().get("commons", {})))

    def _check(self) -> None:
        if not self.enabled:
            raise CommonsError(404, "commons_off")

    def _picture(self) -> Photos:
        if self.photos is None:
            self.photos = Photos(gaps={UPLOAD: THUMB_GAP}, rest=THUMB_REST, user_agent=USER_AGENT)
        return self.photos

    # --- search --------------------------------------------------------------------------------------

    def _call(self, url: str) -> Response:
        """One search: the address is built by our code. Per-minute limit and pause; 429, 403 and 5xx give a
        pause and a refusal."""
        if not allowed(url, (SITE,)) or not url.startswith(API_URL + "?"):
            raise CommonsError(502, "commons_bad_response")
        with self.slots:
            with self.pace:
                now = self.clock()
                while self.window and now - self.window[0] > BUDGET_WINDOW:
                    self.window.popleft()
                if now < self.blocked_until:
                    raise CommonsError(503, "commons_busy", retry=math.ceil(self.blocked_until - now))
                if len(self.window) >= BUDGET:
                    raise CommonsError(503, "commons_busy", retry=max(1, math.ceil(self.window[0] + BUDGET_WINDOW - now)))
                pause = self.last + PAUSE - now
                if pause > 0:
                    self.sleep(pause)
                self.last = self.clock()
                self.window.append(self.last)
            t0 = self.clock()
            send = self.transport or urllib_transport
            try:
                r = send("GET", url, None, {"User-Agent": USER_AGENT, "Accept": "application/json"}, TIMEOUT, MAX_JSON, None)
            except OverflowError:
                raise CommonsError(502, "commons_too_big") from None
            except (ConnectionError, TimeoutError, OSError):
                log.warning("commons: the search did not respond")
                raise CommonsError(504, "commons_unreachable") from None
        log.info("commons: search -> %s in %.2f s", r.status, self.clock() - t0)
        if r.status in (403, 429) or r.status >= 500:
            retry = self._pause(r)
            code = {403: "commons_refused", 429: "commons_busy"}.get(r.status, "commons_down")
            raise CommonsError(503, code, retry=retry)
        if r.status != 200 or "json" not in r.headers.get("content-type", ""):
            raise CommonsError(502, "commons_bad_response")
        return r

    def _pause(self, r: Response) -> int:
        """Pause the search for Retry-After seconds (10-300); without it BLOCK_SECONDS after 429 and 403,
        DOWN_SECONDS after 5xx. Returns the seconds."""
        retry = DOWN_SECONDS if r.status >= 500 else BLOCK_SECONDS
        try:
            retry = min(300, max(10, int(r.headers.get("retry-after", ""))))
        except ValueError:
            pass
        with self.pace:
            self.blocked_until = max(self.blocked_until, self.clock() + retry)
        log.warning("commons: answered %d, pausing %d s", r.status, retry)
        return retry

    def search(self, q: str, page: int = 1) -> dict:
        """A page of picture files for the query, in the site's search order: {items, page, has_more, total, words,
        cached, took_ms}. total is None when the site does not say."""
        self._check()
        t0 = time.perf_counter()
        if not 1 <= page <= MAX_PAGES:
            raise CommonsError(400, "page_too_far", max=MAX_PAGES * PAGE)
        words = words_of(q)
        key = (words, page)
        now = self.clock()
        with self.lock:
            for k in [k for k, v in self.cache.items() if now - v[0] > CACHE_SECONDS]:
                del self.cache[k]
            hit = self.cache.get(key)
        if hit is not None:
            found, more, total, cached = hit[1], hit[2], hit[3], True
        else:
            body = self._call(search_url(words, page)).body
            try:
                found, more, total = parse_search(body)
            except CommonsError as e:
                if "retry" in e.params:     # the site's trouble in the answer: the same pause as after a 429 or 5xx
                    with self.pace:
                        self.blocked_until = max(self.blocked_until, self.clock() + e.params["retry"])
                raise
            cached = False
            with self.lock:
                self.cache[key] = (self.clock(), found, more, total)
                while len(self.cache) > CACHE_KEYS:
                    self.cache.popitem(last=False)
        with self.lock:
            for item, thumb in found:
                self.seen[item["id"]] = thumb
                self.seen.move_to_end(item["id"])
            while len(self.seen) > SEEN_MAX:
                self.seen.popitem(last=False)
        return {"items": [dict(item) for item, _ in found], "page": page, "has_more": more and page < MAX_PAGES,
                "total": total, "words": words, "cached": cached, "took_ms": round(1000 * (time.perf_counter() - t0))}

    # --- previews for the bridge sheet ---------------------------------------------------------------

    def thumbs(self, ids: list) -> list[bytes | None]:
        """Previews in order: JPEG bytes or None (not from recent results, no preview address, did not arrive,
        no turn within the sheet's time). Nothing is written to disk."""
        self._check()
        if not 1 <= len(ids) <= MAX_SHEET or not all(_int(i) is not None for i in ids):
            raise CommonsError(400, "bad_param", field="Commons file")
        with self.lock:
            urls = [self.seen.get(i) for i in ids]
        out: list[bytes | None] = [None] * len(urls)
        need: list[str] = []
        with self.thumb_lock:
            now = self.clock()
            for k in [k for k, (t, _) in self.thumb_kept.items() if now - t > THUMB_KEEP_SECONDS]:
                del self.thumb_kept[k]
            for i, u in enumerate(urls):
                if u and u in self.thumb_kept:
                    out[i] = self.thumb_kept[u][1]
                elif u and u not in need:
                    need.append(u)
        if not need:
            return out
        got: dict[str, bytes | None] = {}
        last = self.clock() + THUMB_LAST_START
        pool = ThreadPoolExecutor(max_workers=min(THUMB_PARALLEL, len(need)), thread_name_prefix="commons-thumbs")
        try:
            futures = {pool.submit(self._thumb, u, last): u for u in need}
            done, _ = wait(futures, timeout=SHEET_DEADLINE)
            for fu in done:
                try:
                    got[futures[fu]] = fu.result()
                except Exception:      # noqa: BLE001 — one unexpected cell error does not break the sheet
                    log.warning("commons: a preview failed unexpectedly", exc_info=True)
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

    def _room(self, last: float) -> bool:
        """A turn for one preview: THUMB_BURST at once, then THUMB_RATE a second. Waits for it if it comes before
        last (clock); False if it does not."""
        while True:
            with self.thumb_lock:
                now = self.clock()
                self.thumb_tokens = min(float(THUMB_BURST), self.thumb_tokens + (now - self.thumb_at) * THUMB_RATE)
                self.thumb_at = now
                if self.thumb_tokens >= 1:
                    self.thumb_tokens -= 1
                    return True
                turn = now + (1 - self.thumb_tokens) / THUMB_RATE
            if turn > last:
                return False
            self.sleep(turn - now)

    def _thumb(self, url: str, last: float) -> bytes | None:
        """One preview, or None: the cell stays grey. It starts no later than last (clock)."""
        if not thumb_ok(url):
            return None
        if not self._room(last):
            log.info("commons: no turn for a preview within the sheet's time, the cell stays grey")
            return None
        for again in (True, False):
            try:
                return self._picture().image(url, THUMB_WIDTH, THUMB_MAX, THUMB_TIMEOUT, hosts=(UPLOAD,))
            except PhotoError as e:
                pause = e.wait if e.code == "photo_rest" else THUMB_REST if e.status == 429 else None
                if e.status == 429:
                    with self.thumb_lock:          # the host is out of turns: ours start again from zero
                        self.thumb_tokens, self.thumb_at = 0.0, self.clock()
                if pause is None or not again or self.clock() + pause > last:
                    log.info("commons: a preview did not arrive (%s)", e.detail)
                    return None
                self.sleep(pause)                 # the host asked for a pause: this preview waits it out once
        return None
