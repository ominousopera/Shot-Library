"""Open archives for the Claude bridge: Internet Archive (archive.org).

The module follows server/archive.py (Moving Image Archive) and takes from it the request without redirects
(urllib_transport), the host check (allowed) and the shared User-Agent. Search and frame sheets are for the bridge
only: the web interface does not search here, it shows the pictures of films already in a collection (cover, moment).

Internet Archive serves whole films as people uploaded them, not cut shots: a cover (a thumbnail
the archive picked itself), a description and frames from inside, which are thumbnails the archive made
from the video itself (frames_info, frames_cells). Search:

  GET https://archive.org/advancedsearch.php?q=…&fl[]=…&sort[]=downloads desc&rows=24&page=N&output=json
      -> {"response": {"numFound": N, "docs": [{identifier, title, year, date, creator, collection,
          description, licenseurl, runtime, mediatype}, ...]}}
  A search page is one such request; page 1 adds a second one for films with the words in their title (TITLE_FIRST),
  and a query few films match with all its words is asked again for any two of them, then for any of them
  (BROADEN_BELOW, BROADEN_MAX).
  thumbnail: GET https://archive.org/services/img/<identifier> -> 200, image/jpeg, about 8 KB (usually
          without a redirect). A redirect is accepted only to a storage node
          ia<number>.us.archive.org or dn<number>.<letters>.archive.org, where the archive files are kept
  film page: https://archive.org/details/<identifier>
  file list: GET https://archive.org/metadata/<identifier> -> {"metadata": {mediatype, runtime},
          "files": [{name, format, original, length}, ...]}; thumbnails from the video are files in it:
          <name>.thumbs/<name>_<number>.jpg (format Thumbnail)
  frame: GET https://archive.org/download/<identifier>/<name>.thumbs/<file> -> redirect to a storage node
          (STORE_RE) -> image/jpeg

Rules:
- the server builds the query: the query text without query language characters, films only (mediatype:movies),
  a collection only from collection:<name> words in the text and years only from numbers; every response is
  checked again: only records with mediatype movies go into the results;
- the server goes only to archive.org over HTTPS with certificate checks; for thumbnails and frames also to the
  storage nodes ia<number>.us.archive.org and dn<number>.<letters>.archive.org, and only through a redirect from
  archive.org (services/img/ for a
  thumbnail, download/ for a frame); redirects to other hosts are not followed;
- a response is data: identifiers are checked against the pattern before going into an address, strings are
  cleaned (server/text.py), the description is stripped of markup and kept short; rights only from licenseurl,
  "as stated";
- response size and time are limited, at most MAX_PARALLEL requests at once, a PAUSE between them,
  at most BUDGET search requests (a page of results takes 2, a widened one 3, rarely 4) and THUMB_BUDGET thumbnail requests a minute;
  429 and 5xx set a pause;
- thumbnails for the bridge sheet: in memory only, only for films from the server's own recent results, nothing
  is written to disk; this module does not download film files (a film is downloaded only by the downloader,
  server/downloader.py: the Download tab or video_download in the bridge);
- the picture of a collection card: the film's cover (cover, the same services/img address) or, for a moment in
  the film, the thumbnail from inside it nearest to that second (moment: the file list, then one frame). The same
  redirects, checks and per-minute limit as for the sheets; the server fetches it once and keeps a small copy on
  the Mac, like a photo picture (server/frames.py, kind ia); the collection page gets it only from the service;
- frames from inside a film for the bridge (frames_info and frames_cells): only on
  Claude's request (archive_shot for the film) and only for a film from the server's own recent results. One
  file list request (metadata, no redirects, up to META_MAX bytes) and up to FRAMES thumbnails from the .thumbs
  folder, spread evenly across it. Pictures only: for frames the server fetches no video and starts no yt-dlp or
  ffmpeg. Addresses: archive.org/metadata/<id>, archive.org/download/<id>/… and a redirect only to storage nodes
  (frame_host), at most MAX_REDIRECTS; the same THUMB_BUDGET limit a minute and the same pause after 429 and
  5xx as for thumbnails; a frame up to THUMB_MAX bytes, image magic bytes, pixel size within the photo limits
  (photos.shrink), THUMB_TIMEOUT per request. Frames and the list live in memory for FRAME_KEEP_SECONDS,
  nothing is written to disk. A frame's time is the number of seconds in the file name, only if the numbers
  strictly increase, fit into the film length and reach almost to its end (timed); otherwise frames are
  numbered in order. archive.org makes these thumbnails about every 30 s (some films every 60 s), so a frame's
  time is that close to a moment (every). A part of the film (from and to of archive_shot, window_of) shows the
  thumbnails inside it, with the nearest neighbours when it holds fewer than two;
- [ia] enabled = false in settings.toml turns off the search, the frames, the film card pictures and watching.
  The Download tab still takes archive.org links.

The film id for the bridge and collections (clip_id) has the same form as a Moving Image Archive clip id
(UUID), derived from the sha256 of the identifier: the bridge shows the first 8 characters, and archive_shot
and shots_collection_add work with it without separate tools.
"""

from __future__ import annotations

import hashlib
import html
import io
import itertools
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
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit

from . import text
from .archive import IMAGE_MAGIC, USER_AGENT, UUID_RE, Response, allowed, urllib_transport

log = logging.getLogger("server.openarchives")

SOURCE = "ia"
SOURCE_NAME = "Internet Archive"
SITE = "archive.org"
SEARCH_URL = f"https://{SITE}/advancedsearch.php"
DETAILS_URL = f"https://{SITE}/details/"
IMG_URL = f"https://{SITE}/services/img/"
# Archive file storage nodes: ia<number>.us.archive.org and dn<number>.<letters>.archive.org. Usually a thumbnail
# comes from archive.org without a redirect; if the archive redirects for the picture, only these hosts are accepted.
# [0-9] and [a-z], not \d and \w: in Python those also match non-ASCII digits and letters.
STORE_RE = re.compile(r"ia[0-9]{1,6}\.us\.archive\.org|dn[0-9]{1,8}\.[a-z]{2,8}\.archive\.org")

FIELDS = ("identifier", "title", "year", "date", "creator", "collection", "description", "licenseurl",
          "runtime", "mediatype")
PAGE = 24                   # films per page: one 6 x 4 sheet, one request to the site
MAX_PAGES = 10              # no paging past 240 films
# Results go most downloaded first. archive.org's own order puts mirrored web videos and TV recordings first and
# ignores a weight on the title; the most downloaded films are the classic archival ones (Prelinger and the like).
SORT = "downloads desc"
# Films whose title holds the words open page 1, at most this many (one row of the sheet): a film asked for by
# its title is found by it, and a title is a stronger sign of the subject than a word somewhere in a description.
TITLE_FIRST = 6
# A query of 2 to BROADEN_MAX words that fewer than BROADEN_BELOW films match with all of them is searched again for
# any two of them (3 words or more), then for any of them, the films of the narrower search first: archive.org joins
# words with AND, and three words of one idea often share no description, or only that of an odd recording. Two of
# the words still keep to the idea; any one word alone brings the most downloaded films that merely mention it.
BROADEN_MAX = 6
BROADEN_BELOW = 6
OPERATORS = frozenset({"AND", "OR", "NOT", "TO"})        # query language words, never search terms of their own
# Articles are left out of the title search: a film is often named with "The" that its record's title lacks.
ARTICLES = frozenset({"the", "a", "an"})
TERM_RE = re.compile(r'"[^"]+"|[^\s"]+')                  # a word or a "quoted phrase"
QUERY_MAX = 300             # characters in the query text
COLLECTIONS_MAX = 3         # collection:<name> words per query
YEAR_MIN, YEAR_MAX = 1800, 2100

TIMEOUT = 20.0              # s per search
MAX_JSON = 2_000_000        # bytes in a search response (24 records with descriptions take tens of KB)
MAX_DOCS = 100              # a response never has more records than asked for: more means a wrong response
MAX_PARALLEL = 2
PAUSE = 0.5                 # s between search starts
# Our own limit, to stay clear of 429: archive.org publishes no limit, so it is set lower than for
# Moving Image Archive (25 a minute). On top of that the bridge allows at most 6 searches a minute.
BUDGET = 20
BUDGET_WINDOW = 60.0
BLOCK_SECONDS = 60          # pause after 429 if the site gave no Retry-After
DOWN_SECONDS = 30           # pause after 5xx: the site is overloaded, do not ask again right away
CACHE_SECONDS = 15 * 60
CACHE_KEYS = 64
SEEN_MAX = 5000             # films from the results that the server remembers: for the sheet and for collections
MAX_REDIRECTS = 3

# Thumbnails for the bridge sheet.
MAX_SHEET = 24
THUMB_MAX = 500_000         # bytes per thumbnail (usual ones are 5–30 KB)
THUMB_TIMEOUT = 10.0
SHEET_DEADLINE = 20.0
THUMB_PARALLEL = 4
THUMB_BUDGET = 120          # thumbnail requests a minute (a thumbnail with a redirect costs two)
THUMB_WINDOW = 60.0
THUMB_KEEP_SECONDS = 10 * 60
THUMB_KEEP_BYTES = 16_000_000
# Covers of collection cards (cover) are fetched by the single stills thread, one at a time; out of THUMB_BUDGET
# they leave this many requests a minute to the bridge sheets, so they do not slow down picking through the bridge.
COVER_RESERVE = 60

# Frames from inside a film for the bridge: thumbnails the archive made from the video itself. The file list and
# the frames use the same THUMB_BUDGET limit and pause as sheet thumbnails (_room, _pause).
META_URL = f"https://{SITE}/metadata/"
DOWNLOAD_URL = f"https://{SITE}/download/"
META_MAX = 2_000_000        # bytes in a file list (a film has tens of KB; more means no frames)
FILES_MAX = 20_000          # file list records the server parses
FRAMES = 12                 # frames per sheet: spread evenly across the thumbnail folder
FRAME_WIDTH = 480           # pixels: a frame is shrunk to this width and saved again as JPEG (photos.shrink)
FRAME_URL_MAX = 1200
FRAME_KEEP_SECONDS = 15 * 60
FRAME_KEEP_BYTES = 16_000_000
PLAN_KEEP = 64              # films whose frame plan the server keeps for FRAME_KEEP_SECONDS
TIME_SLACK = 60             # s: a number in a file name this far past the film length is no longer a time
# The last number must reach the end of the film: at least TIME_REACH of its length or the length minus TIME_TAIL
# seconds (whichever is smaller; the second is for short films with sparse thumbnails). Otherwise the numbers are
# indexes, not seconds: thumbnails 1…60 of a 1000 s film go in order, and their position is given only roughly.
TIME_REACH = 0.8
TIME_TAIL = 60
# Thumbnails from the video: <folder>.thumbs/<name>_<number>.jpg. No control characters, no "/" inside parts and
# no lone surrogates (they cannot be encoded into an address); ".." is filtered separately. The extension is
# matched without IGNORECASE (it would let in the Kelvin sign K and ſ).
THUMB_FILE_RE = re.compile(r"([^/\x00-\x1f\x7f\ud800-\udfff]{1,200})\.thumbs/[^/\x00-\x1f\x7f\ud800-\udfff]{1,200}?(?:_([0-9]{1,8}))?\.(?:jpg|JPG|jpeg|JPEG)")
LENGTH_RE = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6})?")

TITLE_MAX = 300
CREATOR_MAX = 100
ABOUT_MAX = 600             # characters of the description: the bridge shows fewer

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
# No IGNORECASE in COLLECTION_TOKEN: it would let in ı, K (Kelvin sign) and ſ.
COLLECTION_TOKEN = re.compile(r"(?<!\S)[Cc]ollection:([A-Za-z0-9][A-Za-z0-9._-]{0,99})(?!\S)")
# archive.org query language (Lucene) characters. They are removed from the query text: the server sets its bounds.
SYNTAX_RE = re.compile(r'[+\-&|!(){}\[\]^~*?:\\/<>=]')
TAG_RE = re.compile(r"<[^<>]{0,500}>")
CLOCK_RE = re.compile(r"(?:(\d{1,2}):)?(\d{1,3}):(\d{2})(?:[.,]\d+)?")
WORDS_RE = re.compile(r"(?:(\d{1,2})\s*(?:h|hr|hrs|hour|hours)\b\.?)?\s*(?:(\d{1,3})\s*(?:m|min|mins|minute|minutes)\b\.?)?"
                      r"\s*(?:(\d{1,2})\s*(?:s|sec|secs|second|seconds)\b\.?)?", re.IGNORECASE)
RUNTIME_MAX = 48 * 3600
# License link in a record: creativecommons.org/licenses/<kind>/<version>/ or /publicdomain/<kind>/<version>/.
LICENSE_RE = re.compile(r"https?://(?:www\.)?creativecommons\.org/(licenses|publicdomain)/([a-z+-]{2,20})"
                        r"(?:/(\d\.\d))?(?:/[a-z]{2,3})?(?:/legalcode(?:\.[a-z-]{2,10})?)?/?", re.IGNORECASE)
CC_KINDS = ("by", "by-sa", "by-nd", "by-nc", "by-nc-sa", "by-nc-nd")


class OpenArchiveError(Exception):
    """User-facing error: a message code from messages.py, the HTTP status and parameters."""

    def __init__(self, status: int, code: str, **params):
        super().__init__(code)
        self.status, self.code, self.params = status, code, params


@dataclass
class Settings:
    """The [ia] section of settings.toml. enabled = false turns off the search, the frames, the film card pictures
    and watching. The Download tab still takes archive.org links."""
    enabled: bool = True

    @classmethod
    def from_toml(cls, t: dict) -> "Settings":
        unknown = set(t) - {"enabled"}
        if unknown:
            raise ValueError(f"[ia]: unknown keys {', '.join(sorted(unknown))}; the only key is enabled")
        enabled = t.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"[ia] enabled: needs true or false, got {enabled!r}")
        return cls(enabled=enabled)


# --- id, addresses, rights ----------------------------------------------------------------------

def clip_id(identifier: str) -> str:
    """Film id for the bridge and collections: a UUID from the sha256 of the identifier, like a Moving Image
    Archive clip."""
    h = hashlib.sha256(b"internet-archive:" + identifier.encode("ascii")).hexdigest()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def ident(x) -> str | None:
    return x if isinstance(x, str) and ID_RE.fullmatch(x) else None


def details_url(identifier: str) -> str:
    """Film page. identifier is already checked against the pattern."""
    return DETAILS_URL + identifier


def thumb_url(identifier: str) -> str:
    return IMG_URL + identifier


def cover_name(identifier: str, tenths: int | None = None) -> str:
    """File name of a film picture for a collection card: only the hash of the identifier, no foreign text in it
    (frames.NAME_RE), like a photo picture (photos.name_of). tenths: the card's start in tenths of a second, for
    a card of a moment (its picture is the thumbnail nearest to it, InternetArchive.moment); None: the cover."""
    tail = f"-{tenths}" if tenths else ""
    return f"ia-{hashlib.sha1(identifier.encode('ascii')).hexdigest()}{tail}.jpg"


def thumb_host(url: str) -> bool:
    """Thumbnail address: archive.org/services/img/<identifier> or a file on a storage node (STORE_RE). https
    only, default port, no user name or password, no ".." in the path even encoded. On archive.org no query either;
    a storage node may have one (archive.org's own redirect there can carry one)."""
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    host = u.hostname or ""
    if (u.scheme != "https" or port not in (None, 443) or u.username or u.password or u.fragment
            or ".." in unquote(u.path)):
        return False
    if host == SITE:
        return (u.path.startswith("/services/img/") and bool(ident(u.path.removeprefix("/services/img/")))
                and not u.query)
    return bool(STORE_RE.fullmatch(host)) and len(url) <= 600


def frame_url(identifier: str, name: str) -> str:
    """Frame address: archive.org/download/<identifier>/<file from the .thumbs folder>. identifier is checked
    against the pattern, name against THUMB_FILE_RE; the name is encoded whole, except the "/" between folder
    and file."""
    return f"{DOWNLOAD_URL}{identifier}/{quote(name, safe='/')}"


def frame_host(url: str) -> bool:
    """A frame address or a step of its redirect: archive.org/download/<identifier>/… or a storage node
    (STORE_RE). https only, default port, no user name or password, no ".." in the path; an IP
    address, another host or another port is refused."""
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    host = u.hostname or ""
    if (u.scheme != "https" or port not in (None, 443) or u.username or u.password or u.fragment
            or len(url) > FRAME_URL_MAX or ".." in unquote(u.path)):
        return False
    if host == SITE:
        parts = u.path.split("/")
        return len(parts) >= 4 and parts[1] == "download" and bool(ident(parts[2])) and not u.query
    return bool(STORE_RE.fullmatch(host))


def length_of(x) -> float | None:
    """Video length from the length field of the file list: "1723.45" (seconds) or "28:43"; otherwise None."""
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        try:
            v = float(x)
        except OverflowError:              # an integer too long for a float
            return None
    elif isinstance(x, str) and LENGTH_RE.fullmatch(x.strip()):
        v = float(x)
    else:
        return runtime_of(x)
    return v if 0 < v <= RUNTIME_MAX else None


def plan_of(d, runtime: float | None = None) -> dict:
    """Frame plan from the record's file list (archive.org/metadata response): {names, times, timed, count,
    parts, length, reason, all, nums, every}. The .thumbs folder with the most thumbnails is used (for a record
    of several videos, the longest one), and from it FRAMES files from the middles of equal parts. times: the
    number in the file name as seconds, only if every thumbnail of the folder has a number, the numbers strictly
    increase, and the last one is no more than TIME_SLACK past the film length, not below half of it and not below
    min(TIME_REACH × length, length − TIME_TAIL) (timed); otherwise each time is None. reason: None, not_film
    (the record is not a film) or no_thumbs (no thumbnails). runtime: the length from the search results, used
    if the list has none. all and nums: every thumbnail of the folder in order and its time (None when not
    timed), for a part of the film (window_of). every: seconds between thumbnails, the median gap of the times,
    or the length over the count when they are not timed; None when unknown."""
    empty = {"names": [], "times": [], "timed": False, "count": 0, "parts": 0, "length": None, "reason": "no_thumbs",
             "all": [], "nums": [], "every": None}
    if not isinstance(d, dict):
        return empty
    meta = d.get("metadata") if isinstance(d.get("metadata"), dict) else {}
    kind = meta.get("mediatype")
    if isinstance(kind, str) and kind != "movies":
        return {**empty, "reason": "not_film"}
    files = d.get("files") if isinstance(d.get("files"), list) else []
    folders: dict[str, list[tuple[int | None, str]]] = {}
    originals: dict[str, str] = {}
    lengths: dict[str, float] = {}
    for f in files[:FILES_MAX]:
        if not isinstance(f, dict) or not isinstance(f.get("name"), str) or len(f["name"]) > 400:
            continue
        name = f["name"]
        size = length_of(f.get("length"))
        if size:
            lengths[name] = size
        m = THUMB_FILE_RE.fullmatch(name)
        if not m or ".." in name:
            continue
        folders.setdefault(m.group(1), []).append((int(m.group(2)) if m.group(2) else None, name))
        if isinstance(f.get("original"), str):
            originals.setdefault(m.group(1), f["original"])
    if not folders:
        return empty
    folder = max(sorted(folders), key=lambda k: len(folders[k]))
    thumbs = folders[folder]
    numbered = all(n is not None for n, _ in thumbs)
    thumbs.sort(key=(lambda x: (x[0], x[1])) if numbered else (lambda x: x[1]))
    # Video length of this folder: the file from the original field, otherwise files with the same name without
    # the extension, otherwise the record runtime, otherwise the length from the search results.
    length = lengths.get(originals.get(folder, ""))
    if length is None:
        same = [v for k, v in lengths.items() if k == folder or k.rsplit(".", 1)[0] == folder]
        length = max(same) if same else (runtime_of(meta.get("runtime")) or runtime)
    nums = [n for n, _ in thumbs]
    timed = (numbered and len(thumbs) >= 2 and length is not None and all(a < b for a, b in zip(nums, nums[1:]))
             and max(length / 2, min(TIME_REACH * length, length - TIME_TAIL)) <= nums[-1] <= length + TIME_SLACK)
    count = len(thumbs)
    pick = _spread(range(count))
    if timed:
        gaps = sorted(b - a for a, b in zip(nums, nums[1:]))
        every = float(gaps[len(gaps) // 2])
    else:
        every = round(length / count, 1) if length and count else None
    return {"names": [thumbs[i][1] for i in pick], "times": [thumbs[i][0] if timed else None for i in pick],
            "timed": timed, "count": count, "parts": len(folders), "length": length, "reason": None,
            "all": [name for _, name in thumbs], "nums": nums if timed else [None] * count, "every": every}


def _spread(indexes) -> list:
    """At most FRAMES of the indexes, from the middles of equal parts; all of them when there are no more."""
    xs = list(indexes)
    n = len(xs)
    return xs if n <= FRAMES else [xs[min(n - 1, int((k + 0.5) * n / FRAMES))] for k in range(FRAMES)]


def _positions(plan: dict) -> tuple[list[float] | None, bool]:
    """Seconds of each thumbnail of the plan (all) and whether they are estimated: from the file names when the
    plan is timed, otherwise the middle of each thumbnail's share of the film length; (None, False) when neither."""
    names, nums, length = plan.get("all") or [], plan.get("nums") or [], plan.get("length")
    if plan.get("timed"):
        return [float(n) for n in nums], False
    if length and names:
        return [(i + 0.5) * length / len(names) for i in range(len(names))], True
    return None, False


def nearest_of(plan: dict, t: float) -> str | None:
    """The thumbnail of the plan nearest to t seconds (its name in the record), or None: no thumbnails, or
    neither times nor a length."""
    pos, _ = _positions(plan)
    if not pos:
        return None
    return plan["all"][min(range(len(pos)), key=lambda i: abs(pos[i] - t))]


def window_of(plan: dict, start: float | None, end: float | None) -> dict:
    """Frames for a part of the film, start to end seconds (end None: to the film's end): {names, times, estimated,
    inside}. Thumbnails whose time falls in the part, spread to FRAMES. The nearest one before the part joins them
    when fewer than 2 lie inside or the first one inside is more than half a step (plan every) after the start, and
    the nearest one after likewise at the end: each thumbnail stands for about half a step around its time, so a
    part's edges stay in view and a short part still shows where it sits (FRAMES at most, unless the part is short).
    times: whole seconds, from the file names when the plan is timed, otherwise estimated: the middle of each
    thumbnail's equal share of the film length (estimated: true). inside: how many of the shown frames lie in the part.
    OpenArchiveError ia_no_times: neither times nor a length; ia_window: the part starts past the film's end."""
    names, length = plan.get("all") or [], plan.get("length")
    pos, estimated = _positions(plan)
    if pos is None:
        raise OpenArchiveError(400, "ia_no_times")
    lo = float(start or 0)
    hi = float(end) if end is not None else math.inf
    if length and lo >= length:
        raise OpenArchiveError(400, "ia_window", length=_clock(length))
    inside = [i for i, p in enumerate(pos) if lo <= p <= hi]
    picked = _spread(inside)
    short = len(inside) < 2
    half = plan["every"] / 2 if plan.get("every") else math.inf
    before = [i for i, p in enumerate(pos) if p < lo][-1:]
    after = [i for i, p in enumerate(pos) if p > hi][:1]
    head = before if short or pos[inside[0]] - lo > half else []
    tail = after if short or hi - pos[inside[-1]] > half else []
    if short or len(picked) + len(head) + len(tail) <= FRAMES:
        picked = head + picked + tail
    return {"names": [names[i] for i in picked], "times": [int(pos[i]) for i in picked], "estimated": estimated,
            "inside": sum(1 for i in picked if lo <= pos[i] <= hi)}


def rights_of(x) -> tuple[str, str]:
    """Rights from the licenseurl link, as stated by the uploader: (kind, label). public_domain:
    a public domain mark or CC0, cc: a Creative Commons license, unknown: no link or
    another one."""
    if isinstance(x, list):
        x = next((v for v in x if isinstance(v, str)), None)
    if not isinstance(x, str) or len(x) > 200:
        return "unknown", "unknown"
    m = LICENSE_RE.fullmatch(x.strip())
    if not m:
        return "unknown", "unknown"
    part, kind, ver = m.group(1).lower(), m.group(2).lower(), m.group(3)
    if part == "publicdomain" and kind == "zero":
        return "public_domain", "CC0"
    if (part == "publicdomain" and kind == "mark") or (part == "licenses" and kind == "publicdomain"):
        return "public_domain", "public domain"
    if part == "licenses" and kind in CC_KINDS:
        return "cc", f"CC {kind.upper()}" + (f" {ver}" if ver else "")
    return "unknown", "unknown"


def runtime_of(x) -> float | None:
    """Film length in seconds from the runtime field: "00:28:43", "28:43", "28 min", "1 hr 2 min"; otherwise None."""
    if isinstance(x, list):
        x = next((v for v in x if isinstance(v, str)), None)
    if not isinstance(x, str) or len(x) > 40:
        return None
    s = x.strip()
    m = CLOCK_RE.fullmatch(s)
    if m:
        sec = int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    else:
        m = WORDS_RE.fullmatch(s)
        if not m or not any(m.groups()):
            return None
        sec = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)
    return float(sec) if 0 < sec <= RUNTIME_MAX else None


def _first(x):
    if isinstance(x, list):
        return next((v for v in x if isinstance(v, (str, int)) and not isinstance(v, bool)), None)
    return x


def _year(x) -> int | None:
    x = _first(x)
    if isinstance(x, str) and re.fullmatch(r"\d{4}", x.strip()):
        x = int(x.strip())
    elif isinstance(x, str) and re.match(r"\d{4}-\d\d", x.strip()):     # date: 1955-01-01T00:00:00Z
        x = int(x.strip()[:4])
    return x if isinstance(x, int) and not isinstance(x, bool) and YEAR_MIN <= x <= YEAR_MAX else None


def about(x, limit: int = ABOUT_MAX) -> str:
    """Description without markup, on one line. Uploaders write it in HTML; a long one is cut."""
    if isinstance(x, list):
        x = " ".join(v for v in x[:5] if isinstance(v, str))
    if not isinstance(x, str):
        return ""
    s = TAG_RE.sub(" ", x[:20_000])
    return text.clean(html.unescape(s).replace("<", " ").replace(">", " "), limit)


# --- query ----------------------------------------------------------------------------------------

def terms_of(words: str) -> list[str]:
    """The words and "quoted phrases" of query_of's words, without the query language's own words (OPERATORS)."""
    return [t for t in TERM_RE.findall(words) if t not in OPERATORS][:40]


def query_of(q: str, ymin: int | None = None, ymax: int | None = None, mode: str = "all") -> tuple[str, str, list[str]]:
    """An advancedsearch query from the query text and years: (full query, words, collections).
    collection:<name> in the text narrows the search to these collections (up to COLLECTIONS_MAX). The rest is
    words: query language characters are removed, quotes stay only if there is an even number of them (a phrase).
    Empty and without a collection: OpenArchiveError query_empty. mode: all (every word, archive.org's own
    AND), two (any two of the words), any (any of the words, terms_of), title (every word but articles in the
    title); the last three need words."""
    q = text.clean(q, QUERY_MAX)
    cols: list[str] = []
    for m in COLLECTION_TOKEN.finditer(q):
        if m.group(1) not in cols:
            cols.append(m.group(1))
    if len(cols) > COLLECTIONS_MAX:
        raise OpenArchiveError(400, "ia_collections", max=COLLECTIONS_MAX)
    words = COLLECTION_TOKEN.sub(" ", q)
    words = SYNTAX_RE.sub(" ", words)
    if words.count('"') % 2:
        words = words.replace('"', " ")
    words = " ".join(words.replace('""', " ").split())
    if not words.replace('"', "").strip() and not cols:
        raise OpenArchiveError(400, "query_empty")
    terms = terms_of(words)
    if mode != "all" and not terms:
        raise OpenArchiveError(400, "query_empty")
    named = [t for t in terms if t.lower() not in ARTICLES] or terms
    if mode == "two":
        body = "(" + (" OR ".join(f"({a} AND {b})" for a, b in itertools.combinations(terms, 2)) or terms[0]) + ")"
    else:
        body = {"all": f"({words})", "any": f"({' OR '.join(terms)})", "title": f"title:({' '.join(named)})"}[mode]
    parts = [body] if words.replace('"', "").strip() else []
    parts.append("mediatype:(movies)")
    if cols:
        parts.append("collection:(" + " OR ".join(cols) + ")")
    if ymin is not None or ymax is not None:
        parts.append(f"year:[{ymin if ymin is not None else '*'} TO {ymax if ymax is not None else '*'}]")
    return " AND ".join(parts), words, cols


def search_url(query: str, page: int) -> str:
    params = [("q", query), *[("fl[]", f) for f in FIELDS], ("sort[]", SORT), ("rows", str(PAGE)),
              ("page", str(page)), ("output", "json")]
    return f"{SEARCH_URL}?{urlencode(params)}"


# --- parsing the response ---------------------------------------------------------------------------

def parse_doc(d) -> dict | None:
    """A film from the search response in our form, or None: not a film, or no usable identifier."""
    if not isinstance(d, dict):
        return None
    identifier = ident(d.get("identifier"))
    if identifier is None or d.get("mediatype") != "movies":
        return None
    title = text.clean(_first(d.get("title")) if isinstance(_first(d.get("title")), str) else "", TITLE_MAX)
    creator = _first(d.get("creator"))
    # "fav-<name>" collections are someone's favourites on the site; they say nothing about the film.
    cols = d.get("collection")
    cols = [c for c in (cols if isinstance(cols, list) else [cols])[:50] if ident(c) and not c.lower().startswith("fav-")][:4]
    kind, label = rights_of(d.get("licenseurl"))
    return {"id": clip_id(identifier), "source": SOURCE, "identifier": identifier, "title": title or identifier,
            "year": _year(d.get("year")) or _year(d.get("date")),
            "creator": text.clean(creator, CREATOR_MAX) if isinstance(creator, str) else "",
            "collections": cols, "description": about(d.get("description")), "rights": kind, "license": label,
            "runtime": runtime_of(d.get("runtime")), "page": details_url(identifier)}


def parse_search(body: bytes) -> tuple[list[dict], int]:
    """advancedsearch response: usable films and how many were found in total (numFound)."""
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise OpenArchiveError(502, "ia_bad_response") from None
    if isinstance(d, dict) and d.get("error") is not None:
        raise OpenArchiveError(400, "ia_bad_query")
    r = d.get("response") if isinstance(d, dict) else None
    docs = r.get("docs") if isinstance(r, dict) else None
    total = r.get("numFound") if isinstance(r, dict) else None
    if not isinstance(docs, list) or len(docs) > MAX_DOCS:
        raise OpenArchiveError(502, "ia_bad_response")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        total = len(docs)
    items, ids = [], set()
    for x in docs:
        it = parse_doc(x)
        if it is not None and it["id"] not in ids:
            ids.add(it["id"])
            items.append(it)
    if len(items) < len(docs):
        log.info("internet archive: %d of %d records left out (not a film or a bad id)", len(docs) - len(items), len(docs))
    return items, total


# --- client -----------------------------------------------------------------------------------------

class InternetArchive:
    """Internet Archive film search and thumbnails for the bridge sheet. transport: a request without redirects
    (server/archive.py, urllib_transport), can be replaced by the caller; None means the real one, taken at call
    time."""

    def __init__(self, settings: Settings | None = None, transport: Callable[..., Response] | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.s = settings or Settings()
        self.enabled = self.s.enabled
        self.transport = transport
        self.clock, self.sleep = clock, sleep
        self.slots = threading.BoundedSemaphore(MAX_PARALLEL)
        self.pace = threading.Lock()
        self.last = -1e9
        self.window: deque[float] = deque()
        self.blocked_until = -1e9
        self.cache: OrderedDict[tuple, tuple[float, list[dict], int]] = OrderedDict()
        self.seen: OrderedDict[str, dict] = OrderedDict()
        self.lock = threading.Lock()                       # cache and seen
        self.thumb_lock = threading.Lock()
        self.thumb_window: deque[float] = deque()
        self.thumb_kept: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self.plans: OrderedDict[str, tuple[float, dict]] = OrderedDict()      # frames from inside: plan per film
        self.frame_kept: OrderedDict[str, tuple[float, bytes]] = OrderedDict()  # frames by address, already JPEG

    @classmethod
    def from_settings(cls) -> "InternetArchive":
        from .config import load

        return cls(Settings.from_toml(load().get("ia", {})))

    def _check(self) -> None:
        if not self.enabled:
            raise OpenArchiveError(404, "ia_off")

    def _send(self, method: str, url: str, accept: str, timeout: float, limit: int) -> Response:
        send = self.transport or urllib_transport
        return send(method, url, None, {"User-Agent": USER_AGENT, "Accept": accept}, timeout, limit, None)

    # --- search --------------------------------------------------------------------------------------

    def _call(self, url: str) -> Response:
        """One search: the address is built by our code. Per-minute limits and pause; 429 and 5xx give a pause
        and a refusal."""
        if not allowed(url, (SITE,)) or not url.startswith(SEARCH_URL + "?"):
            raise OpenArchiveError(502, "ia_bad_response")
        with self.slots:
            with self.pace:
                now = self.clock()
                while self.window and now - self.window[0] > BUDGET_WINDOW:
                    self.window.popleft()
                if now < self.blocked_until:
                    raise OpenArchiveError(503, "ia_busy", retry=math.ceil(self.blocked_until - now))
                if len(self.window) >= BUDGET:
                    raise OpenArchiveError(503, "ia_busy", retry=max(1, math.ceil(self.window[0] + BUDGET_WINDOW - now)))
                pause = self.last + PAUSE - now
                if pause > 0:
                    self.sleep(pause)
                self.last = self.clock()
                self.window.append(self.last)
            t0 = self.clock()
            try:
                r = self._send("GET", url, "application/json", TIMEOUT, MAX_JSON)
            except OverflowError:
                raise OpenArchiveError(502, "ia_too_big") from None
            except (ConnectionError, TimeoutError, OSError):
                log.warning("internet archive: the search did not respond")
                raise OpenArchiveError(504, "ia_unreachable") from None
        log.info("internet archive: search -> %s in %.2f s", r.status, self.clock() - t0)
        if r.status == 429 or r.status >= 500:
            retry = self._pause(r)
            raise OpenArchiveError(503, "ia_busy" if r.status == 429 else "ia_down", retry=retry)
        if r.status != 200 or "json" not in r.headers.get("content-type", ""):
            raise OpenArchiveError(502, "ia_bad_response")
        return r

    def _pause(self, r: Response) -> int:
        """A 429 or 5xx response: pause the whole client (search, sheet thumbnails, card covers) for Retry-After
        seconds (10–300), without it BLOCK_SECONDS after 429 and DOWN_SECONDS after 5xx. Returns the seconds."""
        retry = BLOCK_SECONDS if r.status == 429 else DOWN_SECONDS
        try:
            retry = min(300, max(10, int(r.headers.get("retry-after", ""))))
        except ValueError:
            pass
        with self.pace:
            self.blocked_until = max(self.blocked_until, self.clock() + retry)
        log.warning("internet archive: answered %d, pausing %d s", r.status, retry)
        return retry

    def search(self, q: str, ymin: int | None = None, ymax: int | None = None, page: int = 1) -> dict:
        """A page of films for the query, most downloaded first (SORT): {items, page, has_more, total, words,
        collections, broadened, exact, by_title, cached, took_ms}. Years are the film year from the archive record;
        films without a year are not found when years are given.
        broadened: None, or how the search was widened when fewer than BROADEN_BELOW films have all of the 2 to
        BROADEN_MAX words: "two" (films with any two of 3 or more words) or "any" (films with any of them, when the
        narrower steps also found fewer than BROADEN_BELOW). The films of the narrower steps open page 1, then come
        the films of the wider search; total and later pages are those of the wider search. Each step is one more
        request. exact: how many films have all the words (None when not broadened). by_title: how many films open
        page 1 because their title holds all the words (TITLE_FIRST at most, one more request on page 1, from memory
        on later pages, which leave them out); the films they push off the end of page 1 are not shown. A failed
        title request leaves page 1 as the search gave it. A later page asks page 1 of each step again first (from
        memory as a rule): their totals tell how far the search is widened."""
        self._check()
        t0 = time.perf_counter()
        for y in (ymin, ymax):
            if y is not None and not YEAR_MIN <= y <= YEAR_MAX:
                raise OpenArchiveError(400, "bad_param", field="years")
        if ymin is not None and ymax is not None and ymin > ymax:
            ymin, ymax = ymax, ymin
        if not 1 <= page <= MAX_PAGES:
            raise OpenArchiveError(400, "page_too_far", max=MAX_PAGES * PAGE)
        query, words, cols = query_of(q, ymin, ymax)
        terms = terms_of(words)
        items, total, cached = self._page(query, 1)
        exact, broadened = total, None
        if 2 <= len(terms) <= BROADEN_MAX and total < BROADEN_BELOW:
            lead = list(items)
            steps = (["two"] if len(terms) >= 3 else []) + ["any"]
            for mode in steps:
                wide_query = query_of(q, ymin, ymax, mode)[0]
                try:
                    top, total, again = self._page(wide_query, 1)
                except OpenArchiveError as e:
                    if e.code != "ia_busy" or page > 1:
                        raise
                    # The per-minute limit ran out on a wider step: page 1 goes with what the narrower ones
                    # found, as it goes without a failed title search.
                    log.info("internet archive: the limit ran out while widening the search, the page goes without it")
                    top = []
                    break
                cached, broadened = cached and again, mode
                if total >= BROADEN_BELOW or mode == steps[-1]:
                    break
                have = {x["id"] for x in lead}
                lead += [x for x in top if x["id"] not in have]
            if page > 1:
                top, total, again = self._page(wide_query, page)
                cached = cached and again
            have = {x["id"] for x in lead}
            items = (lead if page == 1 else []) + [x for x in top if x["id"] not in have]
            total = max(total, len(lead))
        elif page > 1:
            items, total, again = self._page(query, page)
            cached = cached and again
        top = []
        if terms and total:
            try:
                top, _, again = self._page(query_of(q, ymin, ymax, "title")[0], 1)
                top, cached = top[:TITLE_FIRST], cached and again
            except OpenArchiveError as e:
                log.info("internet archive: the title search failed (%s), the page goes without it", e.code)
        firsts = {x["id"] for x in top}
        rest = [x for x in items if x["id"] not in firsts]
        shown = (top + rest)[:PAGE] if page == 1 else rest
        self._remember(shown)
        return {"items": [dict(x) for x in shown], "page": page, "total": total,
                "has_more": page * PAGE < total and page < MAX_PAGES and len(items) > 0,
                "words": words, "collections": cols, "broadened": broadened, "exact": exact if broadened else None,
                "by_title": len(top) if page == 1 else 0, "cached": cached,
                "took_ms": round(1000 * (time.perf_counter() - t0))}

    def _page(self, query: str, page: int) -> tuple[list[dict], int, bool]:
        """One results page of a built query: (films, how many found, whether from memory). Pages live in
        memory for CACHE_SECONDS."""
        key = (query, page)
        now = self.clock()
        with self.lock:
            for k in [k for k, (t, _, _) in self.cache.items() if now - t > CACHE_SECONDS]:
                del self.cache[k]
            hit = self.cache.get(key)
        if hit is not None:
            return hit[1], hit[2], True
        r = self._call(search_url(query, page))
        items, total = parse_search(r.body)
        with self.lock:
            self.cache[key] = (self.clock(), items, total)
            while len(self.cache) > CACHE_KEYS:
                self.cache.popitem(last=False)
        return items, total, False

    def _remember(self, items: list[dict]) -> None:
        with self.lock:
            for x in items:
                self.seen[x["id"]] = x
                self.seen.move_to_end(x["id"])
            while len(self.seen) > SEEN_MAX:
                self.seen.popitem(last=False)

    def known(self, item_id) -> dict | None:
        """A film from recent results, as the server parsed and checked it, or None. A film goes into a
        collection from this record (server/links.py): the client sends only the id."""
        if not isinstance(item_id, str) or not UUID_RE.fullmatch(item_id):
            return None
        with self.lock:
            x = self.seen.get(item_id)
        return dict(x) if x is not None else None

    # --- thumbnails for the bridge sheet ---------------------------------------------------------------

    def thumbs(self, item_ids: list[str]) -> list[bytes | None]:
        """Film thumbnails in order: picture bytes or None (not from recent results, did not arrive, not a
        picture, too big, THUMB_BUDGET used up). The address is built from the identifier of a film
        the server saw in its own results; nothing is written to disk."""
        self._check()
        if not 1 <= len(item_ids) <= MAX_SHEET or not all(isinstance(c, str) and UUID_RE.fullmatch(c) for c in item_ids):
            raise OpenArchiveError(400, "bad_param", field="Internet Archive film")
        with self.lock:
            urls = [thumb_url(self.seen[c]["identifier"]) if c in self.seen else None for c in item_ids]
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
        pool = ThreadPoolExecutor(max_workers=min(THUMB_PARALLEL, len(need)), thread_name_prefix="ia-thumbs")
        try:
            futures = {pool.submit(self._thumb, u): u for u in need}
            done, _ = wait(futures, timeout=SHEET_DEADLINE)
            for fu in done:
                try:
                    got[futures[fu]] = fu.result()
                except Exception:      # noqa: BLE001 — one unexpected cell error does not break the sheet
                    log.warning("internet archive: a cover failed unexpectedly", exc_info=True)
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

    def _room(self, reserve: int = 0) -> float:
        """Room for one more thumbnail request this minute: 0 means the slot is now taken by this request;
        otherwise in how many seconds to try again (the THUMB_BUDGET limit minus reserve requests left for others,
        or the pause after 429 or 5xx)."""
        with self.thumb_lock:
            now = self.clock()
            while self.thumb_window and now - self.thumb_window[0] > THUMB_WINDOW:
                self.thumb_window.popleft()
            if now < self.blocked_until:
                return self.blocked_until - now
            room = max(1, THUMB_BUDGET - reserve)
            if len(self.thumb_window) >= room:
                return max(0.1, self.thumb_window[len(self.thumb_window) - room] + THUMB_WINDOW - now)
            self.thumb_window.append(now)
            return 0.0

    def _thumb(self, url: str) -> bytes | None:
        """One thumbnail for the bridge sheet (_fetch): on failure None, and the cell stays grey."""
        try:
            return self._fetch(url)
        except OpenArchiveError as e:
            if e.code == "ia_cover_rest":
                log.info("internet archive: preview over the limit of %d a minute or in a pause, the cell stays grey",
                         THUMB_BUDGET)
            elif e.code in ("ia_cover_unreachable", "ia_cover_too_big"):
                log.info("internet archive: a preview did not arrive")
            return None

    def _fetch(self, url: str, reserve: int = 0, ok: Callable[[str], bool] = thumb_host) -> bytes:
        """One thumbnail: archive.org/services/img/<id> and at most MAX_REDIRECTS redirects, only to storage
        nodes (thumb_host; for a frame from inside a film, frame_host). Returns picture bytes (JPEG, PNG, WebP by
        magic bytes) or OpenArchiveError: ia_cover_rest with retry for the per-minute limit, a pause or a 429
        response (Retry-After, 10–300 s, a pause of the whole client; for a pause and 429 params has paused=True);
        anything else is a failure, and 5xx also pauses the whole client (_pause). params has host, the host of
        the step that failed (host name only), and for a non-200 response also http, its code: for the log line,
        without the path."""
        host = SITE
        for _ in range(MAX_REDIRECTS + 1):
            if not ok(url):
                try:
                    bad = (urlsplit(url).hostname or "?")[:80]
                except ValueError:
                    bad = "?"
                log.warning("internet archive: preview redirect to %s rejected", bad)
                raise OpenArchiveError(502, "ia_cover_redirect", host=host)
            host = urlsplit(url).hostname or SITE
            wait = self._room(reserve)
            if wait > 0:
                # paused: the site holds a pause (429 or 5xx), not our per-minute limit; frames counts such
                # refusals and after IA_PAUSES marks the cover as failed.
                raise OpenArchiveError(503, "ia_cover_rest", retry=math.ceil(wait), host=host,
                                       paused=self.clock() < self.blocked_until)
            try:
                r = self._send("GET", url, "image/*", THUMB_TIMEOUT, THUMB_MAX)
            except OverflowError:
                raise OpenArchiveError(502, "ia_cover_too_big", host=host) from None
            except (ConnectionError, TimeoutError, OSError, ValueError):
                # ValueError: a redirect address that cannot be encoded into a request (UnicodeEncodeError)
                raise OpenArchiveError(504, "ia_cover_unreachable", host=host) from None
            loc = r.headers.get("location")
            if r.status in (301, 302, 303, 307, 308) and loc:
                try:
                    url = urljoin(url, loc)
                except ValueError:
                    raise OpenArchiveError(502, "ia_cover_redirect", host=host) from None
                continue
            if r.status == 429:
                # Pause the whole client by Retry-After; the thumbnail failed through no fault of its own:
                # the cover waits in the queue.
                raise OpenArchiveError(503, "ia_cover_rest", retry=self._pause(r), host=host, paused=True)
            if r.status >= 500:
                # The site is down: pause the whole client; this film goes to the failed ones for the usual time
                # (frames.RETRY_AFTER).
                self._pause(r)
                raise OpenArchiveError(502, "ia_cover_http", http=r.status, host=host)
            if r.status != 200:
                raise OpenArchiveError(502, "ia_cover_http", http=r.status, host=host)
            body = r.body or b""
            if not (r.headers.get("content-type", "").startswith("image/")
                    and (body.startswith(IMAGE_MAGIC) or (body[:4] == b"RIFF" and body[8:12] == b"WEBP"))):
                raise OpenArchiveError(502, "ia_cover_not_image", host=host)
            return body
        raise OpenArchiveError(502, "ia_cover_redirects", host=host)

    # --- collection card cover --------------------------------------------------------------------------

    def cover(self, identifier) -> bytes:
        """Film cover for a collection card (server/frames.py fetches it, kind ia, and keeps a small copy
        on the Mac): picture bytes. The same address, redirects, checks and
        per-minute limit as thumbnails for the sheet (_fetch), but out of THUMB_BUDGET covers leave
        COVER_RESERVE requests to the bridge sheets. The film comes from the collection, not only from recent
        results: the identifier from its row, checked against the pattern once more. A thumbnail the bridge sheet
        put in memory in the last minutes is taken from there, without a request. OpenArchiveError: ia_off (switched
        off), ia_cover_rest with retry (limit or pause: wait), anything else is a failure (code and host in params)."""
        self._check()
        identifier = ident(identifier)
        if identifier is None:
            raise OpenArchiveError(400, "bad_param", field="Internet Archive film")
        url = thumb_url(identifier)
        with self.thumb_lock:
            kept = self.thumb_kept.get(url)
            if kept is not None and self.clock() - kept[0] <= THUMB_KEEP_SECONDS:
                return kept[1]
        return self._fetch(url, COVER_RESERVE)

    def moment(self, identifier, t: float) -> bytes:
        """Picture for a collection card of a moment in the film (server/frames.py, kind ia with a start): the
        archive thumbnail (.thumbs) nearest to t seconds, from the film's frame plan (the file list, kept like the
        plans of archive_shot) and the same storage address and checks as a frame of the bridge sheet. A frame the
        sheet put in memory is taken from there. Both requests leave COVER_RESERVE to the bridge sheets. A film
        without such thumbnails, or without their times and length, gets its cover. Errors as cover: a limit or
        pause gives ia_cover_rest with retry (paused: the site asked for it), the rest ia_cover_* failures."""
        self._check()
        identifier = ident(identifier)
        if identifier is None:
            raise OpenArchiveError(400, "bad_param", field="Internet Archive film")
        try:
            plan, _ = self._plan(identifier, self._runtime(identifier), COVER_RESERVE)
        except OpenArchiveError as e:
            if e.code in ("ia_frames_busy", "ia_down"):
                raise OpenArchiveError(503, "ia_cover_rest", retry=e.params.get("retry", 60), host=SITE,
                                       paused=self.clock() < self.blocked_until) from None
            raise OpenArchiveError(e.status, "ia_cover_" + e.code.removeprefix("ia_"), host=SITE) from None
        name = nearest_of(plan, t)
        if name is None:
            return self.cover(identifier)
        url = frame_url(identifier, name)
        with self.thumb_lock:
            kept = self.frame_kept.get(url)
            if kept is not None and self.clock() - kept[0] <= FRAME_KEEP_SECONDS:
                return kept[1]
        return self._fetch(url, COVER_RESERVE, ok=frame_host)

    # --- frames from inside a film for the bridge ----------------------------------------------------------

    def frames_info(self, item_id, start: float | None = None, end: float | None = None) -> dict:
        """Plan of frames from inside the film for archive_shot: {id, frames: [{n, t}], timed, count, parts, length,
        every, window, estimated, inside, reason, cached}. t: seconds from the file name (timed) or None. every:
        seconds between the archive's thumbnails (plan_of), so how close a frame's time is to a moment. start or
        end given: frames of that part (window_of), window [start, end], estimated when the times come from the
        order, inside how many lie in the part. File names are not passed on."""
        identifier, runtime = self._film(item_id)
        plan, cached = self._plan(identifier, runtime)
        part = self._part(plan, start, end)
        times = part["times"] if part else plan["times"]
        return {"id": item_id, "frames": [{"n": i + 1, "t": t} for i, t in enumerate(times)],
                "timed": plan["timed"], "count": plan["count"], "parts": plan["parts"],
                "length": round(plan["length"], 1) if plan["length"] else None, "every": plan["every"],
                "window": [start or 0, end] if part else None, "estimated": bool(part and part["estimated"]),
                "inside": part["inside"] if part else None, "reason": plan["reason"], "cached": cached}

    @staticmethod
    def _part(plan: dict, start: float | None, end: float | None) -> dict | None:
        """window_of for a part, None for the whole film (no start or end, or a film without thumbnails)."""
        if (start is None and end is None) or not plan["all"]:
            return None
        if start is not None and end is not None and end <= start:
            raise OpenArchiveError(400, "bad_param", field="from and to")
        return window_of(plan, start, end)

    def frames_cells(self, item_id, start: float | None = None, end: float | None = None) -> list[tuple[object, str]]:
        """Cells of the sheet of frames from inside the film (or of its part, frames_info), in order: (picture or
        None, label "~m:ss" when there is a time, otherwise empty). Frames are fetched from archive.org now or taken
        from memory (FRAME_KEEP_SECONDS); nothing is written to disk. No frames: ia_no_frames."""
        identifier, runtime = self._film(item_id)
        plan, _ = self._plan(identifier, runtime)
        if not plan["names"]:
            raise OpenArchiveError(404, "ia_no_frames")
        part = self._part(plan, start, end)
        names, times = (part["names"], part["times"]) if part else (plan["names"], plan["times"])
        urls = [frame_url(identifier, n) for n in names]
        out: list[bytes | None] = [None] * len(urls)
        need: list[str] = []
        with self.thumb_lock:
            now = self.clock()
            for k in [k for k, (t, _) in self.frame_kept.items() if now - t > FRAME_KEEP_SECONDS]:
                del self.frame_kept[k]
            for i, u in enumerate(urls):
                if u in self.frame_kept:
                    out[i] = self.frame_kept[u][1]
                elif u not in need:
                    need.append(u)
        if need:
            got: dict[str, bytes | None] = {}
            pool = ThreadPoolExecutor(max_workers=min(THUMB_PARALLEL, len(need)), thread_name_prefix="ia-frames")
            try:
                futures = {pool.submit(self._frame, u): u for u in need}
                done, _ = wait(futures, timeout=SHEET_DEADLINE)
                for fu in done:
                    try:
                        got[futures[fu]] = fu.result()
                    except Exception:      # noqa: BLE001 — one unexpected frame error does not break the sheet
                        log.warning("internet archive: a frame failed unexpectedly", exc_info=True)
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            with self.thumb_lock:
                now = self.clock()
                for u, b in got.items():
                    if b is not None:
                        self.frame_kept[u] = (now, b)
                        self.frame_kept.move_to_end(u)
                size = sum(len(b) for _, b in self.frame_kept.values())
                while self.frame_kept and size > FRAME_KEEP_BYTES:
                    size -= len(self.frame_kept.popitem(last=False)[1][1])
            for i, u in enumerate(urls):
                if out[i] is None:
                    out[i] = got.get(u)
        return [(_picture(b), f"~{_clock(t)}" if t is not None else "") for b, t in zip(out, times)]

    def _film(self, item_id) -> tuple[str, float | None]:
        """A film from the server's own recent results: the identifier (checked against the pattern once more) and
        the length from the results. An id not from the results gives ia_film_unknown: frames are fetched only for
        films the server found itself."""
        self._check()
        if not isinstance(item_id, str) or not UUID_RE.fullmatch(item_id):
            raise OpenArchiveError(400, "bad_param", field="Internet Archive film")
        with self.lock:
            x = self.seen.get(item_id)
        identifier = ident(x.get("identifier")) if x else None
        if identifier is None:
            raise OpenArchiveError(404, "ia_film_unknown")
        rt = x.get("runtime")
        return identifier, float(rt) if isinstance(rt, (int, float)) and not isinstance(rt, bool) and rt > 0 else None

    def _runtime(self, identifier: str) -> float | None:
        """The film's length from recent results, found by its identifier: the plan is kept for minutes, so one
        made without the length would stay without times even when the results know it."""
        with self.lock:
            rts = [x.get("runtime") for x in self.seen.values() if x.get("identifier") == identifier]
        for rt in rts:
            if isinstance(rt, (int, float)) and not isinstance(rt, bool) and rt > 0:
                return float(rt)
        return None

    def length(self, item_id) -> tuple[str, str | None, float | None]:
        """A film from recent results for watching it on this Mac (server/watch.py): identifier, title and length
        in seconds, from the results or else from the film's file list; None when neither gives it."""
        identifier, runtime = self._film(item_id)
        title = (self.known(item_id) or {}).get("title")
        if runtime is None:
            try:
                runtime = self._plan(identifier, None)[0].get("length") or None
            except OpenArchiveError:
                runtime = None
        return identifier, title, runtime

    def _plan(self, identifier: str, runtime: float | None, reserve: int = 0) -> tuple[dict, bool]:
        """The film's frame plan (plan_of) from memory or from one file list request (_meta with reserve); (plan,
        whether from memory). A list larger than META_MAX gives a plan without frames (reason too_big). Request
        errors are not remembered."""
        with self.thumb_lock:
            now = self.clock()
            for k in [k for k, (t, _) in self.plans.items() if now - t > FRAME_KEEP_SECONDS]:
                del self.plans[k]
            kept = self.plans.get(identifier)
        if kept is not None:
            return kept[1], True
        try:
            plan = plan_of(self._meta(identifier, reserve), runtime)
        except OpenArchiveError as e:
            if e.code != "ia_too_big":
                raise
            plan = {**plan_of(None), "reason": "too_big"}
        with self.thumb_lock:
            self.plans[identifier] = (self.clock(), plan)
            self.plans.move_to_end(identifier)
            while len(self.plans) > PLAN_KEEP:
                self.plans.popitem(last=False)
        log.info("internet archive: frames plan: %d thumbnails in %d folders, %d frames, timed %s, reason %s",
                 plan["count"], plan["parts"], len(plan["names"]), plan["timed"], plan["reason"])
        return plan, False

    def _meta(self, identifier: str, reserve: int = 0) -> dict:
        """The record's file list: GET archive.org/metadata/<identifier>, no redirects, up to META_MAX
        bytes, THUMB_TIMEOUT. The same per-minute limit (reserve requests left to others) and the same pause after
        429 and 5xx as thumbnails (_room, _pause): limit or pause gives ia_frames_busy with retry, 5xx gives
        ia_down."""
        if ident(identifier) is None:
            raise OpenArchiveError(400, "bad_param", field="Internet Archive film")
        url = META_URL + identifier
        if not allowed(url, (SITE,)):
            raise OpenArchiveError(502, "ia_bad_response")
        room = self._room(reserve)
        if room > 0:
            raise OpenArchiveError(503, "ia_frames_busy", retry=math.ceil(room))
        try:
            r = self._send("GET", url, "application/json", THUMB_TIMEOUT, META_MAX)
        except OverflowError:
            raise OpenArchiveError(502, "ia_too_big") from None
        except (ConnectionError, TimeoutError, OSError):
            log.warning("internet archive: the file list did not respond")
            raise OpenArchiveError(504, "ia_unreachable") from None
        if r.status == 429:
            raise OpenArchiveError(503, "ia_frames_busy", retry=self._pause(r))
        if r.status >= 500:
            raise OpenArchiveError(503, "ia_down", retry=self._pause(r))
        if r.status != 200 or "json" not in r.headers.get("content-type", ""):
            raise OpenArchiveError(502, "ia_bad_response")
        try:
            d = json.loads(r.body)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise OpenArchiveError(502, "ia_bad_response") from None
        if not isinstance(d, dict):
            raise OpenArchiveError(502, "ia_bad_response")
        return d

    def _frame(self, url: str) -> bytes | None:
        """One frame from inside the film (_fetch with frame_host: up to THUMB_MAX bytes, image magic bytes), shrunk
        and saved again as JPEG within the photo limits (photos.shrink: pixel size checked before decoding). On
        failure None, and the cell stays grey."""
        from . import photos as ph

        try:
            return ph.shrink(self._fetch(url, ok=frame_host), FRAME_WIDTH)
        except OpenArchiveError as e:
            log.info("internet archive: a frame did not arrive (%s)", e.code)
        except ph.PhotoError as e:
            log.info("internet archive: a frame is not a usable picture (%s)", e.code)
        return None


def _clock(t: int) -> str:
    h, rest = divmod(int(t), 3600)
    return f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"


def _picture(b: bytes | None):
    """A frame for a sheet cell as a decoded picture: the sheet stretches it to the cell (archive thumbnails are
    small). b is already our own JPEG after photos.shrink."""
    if b is None:
        return None
    from PIL import Image

    try:
        with Image.open(io.BytesIO(b), formats=("JPEG",)) as im:
            im.load()
            return im.copy()
    except Exception:      # noqa: BLE001 — any parsing error: the cell stays grey, the sheet is still built
        return None
