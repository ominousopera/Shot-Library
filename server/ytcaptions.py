"""YouTube captions for the Claude bridge: where in a video the wanted words are said (youtube_frames with say).

A script line can be a quote or a specific phrase from a recording: Claude gives the words (say), the server
finds the second of the video where they are said and shows frames around that point. In a documentary or a news
story the narrator names what is on screen, so the words of a line's theme lead to its pictures too: say
"rent|rents|landlord" finds every passage where any of them is said, one place a passage.

Where the text comes from. The full yt-dlp request for the video, already made for the frames (server/youtube.py,
VIDEO_FLAGS, no extra flags), returns the addresses of the caption tracks. The server takes one track (pick_track):
the author's English track or, if there is none, the automatic English one (recognized speech, with a time for
each word). Machine translation from another language (tlang in the address) isn't taken: those aren't the words
that were said.

Rules:
- the track address comes from the yt-dlp response, so it is checked in full (captions_url): https, host exactly
  www.youtube.com, default port, no user name or password, path exactly /api/timedtext, the id of the same video
  (one v=), no translation, only letters, digits and signature characters in the parameters. The server adds
  only fmt=json3 (the format with word times) to the address and puts nothing else in;
- redirects aren't followed (urllib_transport doesn't follow them): a 3xx response isn't captions. The track
  is served straight from its address, and a 3xx on this path can be a consent or robot-check page; there
  is no reason to go there even on the same host, and this way no foreign address gets into a request;
- no cookies or Referer, and the service's plain User-Agent (archive.USER_AGENT);
- the file, up to MAX_BYTES, is read as a stream and cut off past the limit, with TIMEOUT for the whole request;
- one request at a time, at most BUDGET per WINDOW; a parsed track stays in memory for KEEP_SECONDS;
- 429, a 3xx to /sorry and a robot-check page give yt_robot: server/youtube.py sets the shared
  YouTube pause;
- 403 and an empty file don't set the pause: if YouTube gives captions only to clients that look like a
  browser (yt-dlp marks such addresses impersonate and sometimes requires a PO token), every say would
  stop all search for half an hour. Instead it is a yt_captions_failed refusal for one video; a video refused
  this way is remembered for KEEP_SECONDS, and a repeat doesn't go to YouTube. If OFF_STREAK videos in a row
  within WINDOW are refused this way, only say is turned off, for OFF_SECONDS (yt_captions_off); search and
  frames keep working;
- nothing is written to disk. The log gets word counts, time and the response code, without the address or words.

The words Claude searches for (say) don't leave the Mac: the search (find) runs over text in the server's memory.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sys
import threading
import time
import unicodedata
from array import array
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import parse_qsl, unquote_plus, urlsplit

from . import text
from .archive import USER_AGENT, allowed, urllib_transport

log = logging.getLogger("server.ytcaptions")

SITE = "www.youtube.com"
PATH = "/api/timedtext"
URL_MAX = 4000                      # characters in a track address (real ones are 600–1,200 with signature and token)
# Address parameters: letters, digits, "_-.~+", signature characters and sparams list commas ("%2C" or ",").
QUERY_RE = re.compile(r"[A-Za-z0-9_=&%.,~+\-]{1,4000}")       # "+" in parameters is a space (name=English+CC)
MANUAL_RE = re.compile(r"en(?:-[A-Za-z0-9_-]{1,40})?")   # author tracks: en, en-US, en-GB, en-<track name>
AUTO_KEYS = ("en-orig", "en")       # automatic: the original English speech (the same thing for an English video)

MAX_BYTES = 5_000_000               # bytes in a track file (an hour of automatic track in json3 is about 0.6 MB)
TIMEOUT = 15.0                      # s for the whole request including the body
BUDGET = 30                         # track requests per WINDOW
WINDOW = 600.0
KEEP_SECONDS = 15 * 60              # as long as the response to the full video request is kept
KEEP_TRACKS = 16
# Track memory is counted in bytes (Track.size: strings by sys.getsizeof plus list cells). A word and a shown word
# are no longer than TOKEN_CHARS characters, and MAX_WORDS caps the words, so these limits bound the worst track.
# The JSON itself is parsed one track at a time.
TRACK_BYTES = 32_000_000            # a single track isn't read past this (cut)
KEEP_BYTES = 64_000_000             # all tracks in memory together; the latest one is always kept
KEEP_FAILED = 256                   # videos whose captions can't be fetched, kept for as many minutes as tracks
OFF_STREAK = 3                      # this many videos in a row with a 403 or an empty file within WINDOW...
OFF_SECONDS = 30 * 60               # ...turn say off for this long; search and frames stay on
MAX_EVENTS = 200_000                # at most this many json3 events are parsed
MAX_SEGS = 200                      # pieces in one event
SEG_CHARS = 2_000                   # characters in one piece
TOKEN_CHARS = 40                    # a longer "word" isn't a word: it is cut for display
MAX_WORDS = 200_000                 # words in one track (about 20 hours of speech); nothing past that is read
HOUR_MS = 3_600_000

SAY_MAX = 200                       # characters of say on the server (the bridge allows up to 120)
SAY_WORDS = 30
PLACES_MAX = 12                     # places in the response: 4 frames each on a sheet of 48
CONTEXT_WORDS = 25                  # words around a place
CONTEXT_CHARS = 240
ANY = "|"                           # say "a|b|c": any of them; norm() never gives this token
PASSAGE_MS = 15_000                 # with ANY, words said within this of a place belong to it

# [Music], [Applause], [Laughter]: track notes, not the speaker's words
BRACKET_RE = re.compile(r"\[[^\[\]]{0,60}\]")
# Spaces, hyphens, dashes and slashes split words: "well-known" is searched as "well known".
SPLIT_RE = re.compile(r"[\s\-\u2010-\u2015/\\_]+")
# Signs of a robot-check page in the response body (as Google serves it on www.youtube.com and /sorry/).
# They are looked for only in an HTML page: the response starts with <!doctype html or <html. Captions in XML
# (srv3, ttml) also start with "<", and the word captcha in speech must not pause all of YouTube.
HTML_RE = re.compile(rb"\s*<(?:!doctype\s+html|html)[\s>]", re.I)
ROBOT_BODY_RE = re.compile(rb"unusual traffic|/sorry/|captcha|not a robot|not a bot", re.I)
# Stop words don't count when the phrase isn't found whole and places are searched by separate words.
STOP = frozenset("a an and are as at be but by for from had has have he her his i in is it its me my no not of on "
                 "or our she so that the their them they this to us was we were what with you your".split())


class CaptionsError(Exception):
    """Refusal with a message code from messages.py; server/youtube.py turns it into YouTubeError.
    refused: YouTube refused this video's file (403 or an empty file); such refusals in a row
    turn say off (OFF_STREAK)."""

    def __init__(self, status: int, code: str, refused: bool = False, **params):
        super().__init__(code)
        self.status, self.code, self.params, self.refused = status, code, params, refused


# --- address and track choice ---------------------------------------------------------------------

def captions_url(url, vid: str) -> str | None:
    """Track address from the yt-dlp response, ready for the request, or None. Checked in full: https, host
    exactly SITE, default port, no user name or password, path exactly PATH, no "#", one v= equal to vid,
    no translation (tlang), only allowed characters in the parameters. Only fmt=json3 is added to the
    address, and any earlier fmt is removed."""
    if not isinstance(url, str) or len(url) > URL_MAX or not allowed(url, (SITE,)):
        return None
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    if u.path != PATH or u.fragment or not QUERY_RE.fullmatch(u.query):
        return None
    pairs = parse_qsl(u.query, keep_blank_values=True)
    if [v for k, v in pairs if k == "v"] != [vid] or any(k == "tlang" for k, _ in pairs):
        return None
    # Each parameter keeps its own spelling (the signature covers it); one written as %66mt is still fmt.
    parts = [p for p in u.query.split("&") if p and unquote_plus(p.partition("=")[0]) != "fmt"]
    return f"https://{SITE}{PATH}?{'&'.join([*parts, 'fmt=json3'])}"


def _from_list(entries, vid: str) -> str | None:
    """Address from the format list of one track: json3 first, then any other, to which the server adds
    fmt=json3 itself. The list comes from outside, so at most 20 entries are taken."""
    if not isinstance(entries, list):
        return None
    good = [e for e in entries[:20] if isinstance(e, dict)]
    for e in sorted(good, key=lambda e: e.get("ext") != "json3"):
        url = captions_url(e.get("url"), vid)
        if url:
            return url
    return None


def pick_track(subtitles, automatic, vid: str) -> dict | None:
    """One track of the video: {"kind": "manual" | "auto", "url"} or None. The author's English track
    (en, then en-US, en-GB and other en-…), then the automatic one (en-orig, then en without translation).
    A track none of whose addresses passes the check is skipped."""
    manual = subtitles if isinstance(subtitles, dict) else {}
    keys = sorted((k for k in list(manual)[:200] if isinstance(k, str) and MANUAL_RE.fullmatch(k)),
                  key=lambda k: (k != "en", k not in ("en-US", "en-GB"), k))
    for k in keys:
        url = _from_list(manual[k], vid)
        if url:
            return {"kind": "manual", "url": url}
    auto = automatic if isinstance(automatic, dict) else {}
    for k in AUTO_KEYS:
        url = _from_list(auto.get(k), vid)
        if url:
            return {"kind": "auto", "url": url}
    return None


# --- parsing json3 ---------------------------------------------------------------------------------

def norm(s: str) -> list[str]:
    """Words for comparison: no case or punctuation. "Don't" -> dont, "well-known" -> well known,
    "1,000" -> 1000. Captions and Claude's words are split the same way. A word is cut to TOKEN_CHARS
    characters: NFKC expands some characters into dozens (U+FDFA into 18), and a "word" from a 2,000-character
    piece would otherwise take tens of kilobytes of memory."""
    s = unicodedata.normalize("NFKC", s).casefold()
    out = []
    for part in SPLIT_RE.split(s):
        w = "".join(ch for ch in part if ch.isalnum())
        if w:
            out.append(w[:TOKEN_CHARS])
    return out


def query(say) -> list[str]:
    """The words of say for the search; empty means there is nothing to search for. Words or phrases split by
    "|" are alternatives: ANY stands between them, and an alternative past SAY_WORDS words is left out whole."""
    if not isinstance(say, str):
        return []
    parts = [w for w in (norm(s) for s in say[:SAY_MAX].split(ANY)) if w]
    if len(parts) < 2:
        return parts[0][:SAY_WORDS] if parts else []
    out: list[str] = []
    for w in parts:
        if len(out) + bool(out) + len(w) <= SAY_WORDS:
            out += [ANY, *w] if out else w
    return out


@dataclass
class Track:
    """A track in memory: search words with times, and words as in the captions for the text around a place."""
    words: list[str] = field(default_factory=list)          # search words in order
    at: array = field(default_factory=lambda: array("q"))  # ms of each word
    src: array = field(default_factory=lambda: array("l"))  # index of the word in shown
    shown: list[str] = field(default_factory=list)          # words as in the track
    cut: bool = False                                       # track over MAX_WORDS or TRACK_BYTES: the rest isn't read
    size: int = 0                                           # bytes in memory (sys.getsizeof of strings, list cells)

    def add(self, ms: int, token: str) -> None:
        parts = norm(token)
        if not parts:
            return
        shown = token[:TOKEN_CHARS]
        self.shown.append(shown)
        self.size += sys.getsizeof(shown) + 8
        for w in parts:
            self.words.append(w)
            self.at.append(ms)
            self.src.append(len(self.shown) - 1)
            self.size += sys.getsizeof(w) + 24


def _ms(x) -> int | None:
    """Time in ms from json3: an integer from 0 to a week; otherwise None."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        return int(x) if math.isfinite(x) and 0 <= x <= 168 * HOUR_MS else None
    except OverflowError:
        return None


def parse_json3(body: bytes) -> Track:
    """A json3 track as words with times. An event (events) is a track line with the start tStartMs and
    the length dDurationMs; the line's pieces (segs) carry utf8 text and an offset tOffsetMs. In an automatic
    track a piece is one word with its own time. In an author track a piece is usually the whole line: its words
    share the time up to the next piece or the end of the line equally, with an error within the line (1–3 s).
    Not JSON or no events list: yt_captions_failed."""
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise CaptionsError(502, "yt_captions_failed") from None
    events = d.get("events") if isinstance(d, dict) else None
    if not isinstance(events, list):
        raise CaptionsError(502, "yt_captions_failed")
    tr = Track()
    for ev in events[:MAX_EVENTS]:
        t0 = _ms(ev.get("tStartMs")) if isinstance(ev, dict) else None
        segs = ev.get("segs") if t0 is not None else None
        if not isinstance(segs, list):
            continue
        end = t0 + (_ms(ev.get("dDurationMs")) or 0)
        parts = []
        for s in segs[:MAX_SEGS]:
            if isinstance(s, dict) and isinstance(s.get("utf8"), str):
                parts.append((t0 + (_ms(s.get("tOffsetMs")) or 0), s["utf8"][:SEG_CHARS]))
        for j, (t, txt) in enumerate(parts):
            nxt = max(t, parts[j + 1][0] if j + 1 < len(parts) else end)
            tokens = BRACKET_RE.sub(" ", txt).split()
            for m, tok in enumerate(tokens):
                tr.add(t + (nxt - t) * m // len(tokens), tok)
                if len(tr.words) >= MAX_WORDS or tr.size >= TRACK_BYTES:
                    tr.cut = True
                    return tr
    return tr


# --- word search -------------------------------------------------------------------------------------

def _place(tr: Track, i: int, j: int, matched: int | None = None) -> dict:
    """A place: the time of the first word and up to CONTEXT_WORDS track words around words i..j."""
    a, b, n = tr.src[i], tr.src[j], len(tr.shown)
    a0 = max(0, a - max(0, CONTEXT_WORDS - (b - a + 1)) // 2)
    b0 = min(n, a0 + CONTEXT_WORDS)
    a0 = max(0, min(a0, b0 - CONTEXT_WORDS))
    said = ("… " if a0 > 0 else "") + " ".join(tr.shown[a0:b0]) + (" …" if b0 < n else "")
    out = {"t": round(tr.at[i] / 1000, 1), "text": text.clean(said, CONTEXT_CHARS)}
    if matched is not None:
        out["matched"] = matched
    return out


def find(tr: Track, key: list[str], lo: float | None = None, hi: float | None = None) -> dict:
    """Where in the track the words key (already from query) are said. First the whole phrase, word for word
    in a row: all its places, by time. If there is none and there is more than one word, places by separate
    words: a window of max(2k, k + 6) words where at least half of the meaningful words are said (stop words
    from STOP don't count; of one or two meaningful words, all are needed), the best places by word count, no
    overlaps. lo, hi: only places inside this span, s. A place's time is the time of its first word.
    Alternatives (ANY in key): any of them, a place a passage (_any).
    {"found": "phrase" | "words" | None, "count", "places": [{"t", "text", "matched"?}], "of"?}."""
    n, k = len(tr.words), len(key)
    lo_ms = -1 if lo is None else int(lo * 1000)
    hi_ms = math.inf if hi is None else hi * 1000

    def inside(i: int) -> bool:
        return lo_ms <= tr.at[i] <= hi_ms

    if k == 0:
        return {"found": None, "count": 0, "places": []}
    if ANY in key:
        return _any(tr, key, inside)
    first = key[0]
    hits = [i for i in range(n - k + 1) if tr.words[i] == first and tr.words[i:i + k] == key and inside(i)]
    if hits:
        return {"found": "phrase", "count": len(hits), "places": [_place(tr, i, i + k - 1) for i in hits[:PLACES_MAX]]}
    keys = {w for w in key if w not in STOP} or set(key)
    if k == 1:
        return {"found": None, "count": 0, "places": [], "of": len(keys)}
    need = len(keys) if len(keys) <= 2 else math.ceil(len(keys) / 2)
    span = max(2 * k, k + 6)
    # A window from each meaningful word: two pointers over the list of meaningful words and a word count in
    # the window, so the whole pass is linear; trying a window from each word and checking overlaps against
    # all taken places would take seconds on a 200,000-word track.
    pos = [i for i, w in enumerate(tr.words) if w in keys and (lo is None and hi is None or inside(i))]
    cands = []
    count: dict[str, int] = {}
    q = 0
    for i in pos:
        while q < len(pos) and pos[q] < i + span:
            w = tr.words[pos[q]]
            count[w] = count.get(w, 0) + 1
            q += 1
        if len(count) >= need:
            cands.append((len(count), i, pos[q - 1]))
        w = tr.words[i]
        count[w] -= 1
        if not count[w]:
            del count[w]
    cands.sort(key=lambda c: (-c[0], c[1]))
    # Places without overlaps: taken words are marked in an array, and checking and marking run in chunks in C
    busy = bytearray(n)
    taken: list[tuple[int, int, int]] = []
    for c in cands:
        if busy.find(1, c[1], c[2] + 1) < 0:
            busy[c[1]:c[2] + 1] = b"\x01" * (c[2] - c[1] + 1)
            taken.append(c)
    best = sorted(taken[:PLACES_MAX], key=lambda c: c[1])
    return {"found": "words" if best else None, "count": len(taken), "of": len(keys),
            "places": [_place(tr, i, last, got) for got, i, last in best]}


def _any(tr: Track, key: list[str], inside: Callable[[int], bool]) -> dict:
    """Places where any alternative of key (split by ANY) is said word for word, by time. A theme word comes
    back again and again in one passage: words said within PASSAGE_MS of a place are part of it, so 12
    places are 12 passages. Found counts as "phrase": every place has one of the alternatives whole."""
    alts: dict[str, list[list[str]]] = {}
    groups = [g.split() for g in " ".join(key).split(f" {ANY} ")]
    for g in groups:
        alts.setdefault(g[0], []).append(g)
    taken: list[tuple[int, int]] = []
    for i, w in enumerate(tr.words):
        for g in alts.get(w, ()):
            if tr.words[i:i + len(g)] == g and inside(i):
                if not taken or tr.at[i] - tr.at[taken[-1][0]] >= PASSAGE_MS:
                    taken.append((i, len(g)))
                break
    if not taken:
        return {"found": None, "count": 0, "places": [], "of": len(groups)}
    return {"found": "phrase", "count": len(taken), "places": [_place(tr, i, i + g - 1) for i, g in taken[:PLACES_MAX]]}


# --- track request -----------------------------------------------------------------------------------

class Captions:
    """Track requests to www.youtube.com: one at a time, our own limit per WINDOW, memory of the last minutes."""

    def __init__(self, transport=None, clock: Callable[[], float] = time.monotonic):
        # Can be replaced by the caller; by default the name urllib_transport is looked up in the module on every
        # request, so replacing it there also covers an object built earlier.
        self.transport = transport or (lambda *a: urllib_transport(*a))
        self.clock = clock
        self.run = threading.Lock()          # one request at a time
        self.state = threading.Lock()        # the limit window and memory
        self.window: deque[float] = deque()
        self.kept: OrderedDict[str, tuple[float, Track]] = OrderedDict()
        self.failed: OrderedDict[str, float] = OrderedDict()    # videos whose captions can't be fetched
        self.streak: deque[tuple[float, bool]] = deque(maxlen=OFF_STREAK)   # recent requests: (when, refused)
        self.off_until = -1e9                # say is off until this time
        self.count = 0                       # how many tracks were requested

    def off(self) -> float:
        """How many more seconds say stays off after refusals in a row; 0 means it is on."""
        with self.state:
            return max(0.0, self.off_until - self.clock())

    def _off_error(self, left: float) -> CaptionsError:
        return CaptionsError(503, "yt_captions_off", minutes=math.ceil(left / 60), seconds=int(left) + 1)

    def failed_recently(self, vid: str) -> bool:
        """The video's captions failed recently: server/youtube.py checks this before starting yt-dlp."""
        with self.state:
            return self._known_failure(vid)

    def _known_failure(self, vid: str) -> bool:
        """Under the state lock: the video's captions failed recently (KEEP_SECONDS)."""
        now = self.clock()
        for k in [k for k, t in self.failed.items() if now - t > KEEP_SECONDS]:
            del self.failed[k]
        return vid in self.failed

    def _after(self, vid: str, err: CaptionsError | None) -> None:
        """Request outcome: a refused video is remembered, and refusals in a row on OFF_STREAK videos within
        WINDOW turn say off for OFF_SECONDS. An arrived track, a network failure and a robot check break the streak."""
        with self.state:
            now = self.clock()
            if err is not None and err.code == "yt_captions_failed":
                self.failed[vid] = now
                self.failed.move_to_end(vid)
                while len(self.failed) > KEEP_FAILED:
                    self.failed.popitem(last=False)
            self.streak.append((now, bool(err is not None and err.refused)))
            if len(self.streak) == OFF_STREAK and all(r for _, r in self.streak) and now - self.streak[0][0] <= WINDOW:
                self.off_until = now + OFF_SECONDS
                self.streak.clear()
                log.warning("youtube: YouTube refused the captions of %d videos in a row, say is off for %d min; "
                            "search and frames go on", OFF_STREAK, OFF_SECONDS // 60)

    def cached(self, vid: str) -> Track | None:
        with self.state:
            now = self.clock()
            for k in [k for k, (t, _) in self.kept.items() if now - t > KEEP_SECONDS]:
                del self.kept[k]
            hit = self.kept.get(vid)
            if hit is None:
                return None
            self.kept.move_to_end(vid)
            return hit[1]

    def track(self, vid: str, url: str, before: Callable[[], None] = lambda: None) -> tuple[Track, bool]:
        """The video's track: from memory or with one request to an already checked address (captions_url).
        before: called under the lock right before the request (the YouTube pause after a robot check).
        A video whose captions failed recently, or say being off, gives a refusal without a request.
        The second value: whether a request was made."""
        hit = self.cached(vid)
        if hit is not None:
            return hit, False
        with self.run:
            hit = self.cached(vid)          # while we waited in line, another request may have fetched the track
            if hit is not None:
                return hit, False
            with self.state:
                if self._known_failure(vid):
                    raise CaptionsError(502, "yt_captions_failed")
                left = self.off_until - self.clock()
            if left > 0:
                raise self._off_error(left)
            before()
            with self.state:
                now = self.clock()
                while self.window and now - self.window[0] > WINDOW:
                    self.window.popleft()
                if len(self.window) >= BUDGET:
                    left = self.window[0] + WINDOW - now
                    raise CaptionsError(503, "yt_captions_busy", minutes=math.ceil(left / 60), seconds=int(left) + 1)
                self.window.append(now)
                self.count += 1
            t0 = time.perf_counter()
            try:
                tr = parse_json3(self._get(url))
            except CaptionsError as e:
                self._after(vid, e)
                raise
            self._after(vid, None)
            log.info("youtube: captions -> %d words%s in %.2f s", len(tr.words), " (cut)" if tr.cut else "",
                     time.perf_counter() - t0)
            with self.state:
                self.kept[vid] = (self.clock(), tr)
                self.kept.move_to_end(vid)
                while len(self.kept) > KEEP_TRACKS or \
                        (len(self.kept) > 1 and sum(x.size for _, x in self.kept.values()) > KEEP_BYTES):
                    self.kept.popitem(last=False)
            return tr, True

    def _get(self, url: str) -> bytes:
        """Track body. The address is checked against the host once more; no redirects, cookies or Referer."""
        if not allowed(url, (SITE,)) or urlsplit(url).path != PATH:
            raise CaptionsError(502, "yt_captions_failed")
        try:
            r = self.transport("GET", url, None, {"User-Agent": USER_AGENT, "Accept": "application/json"},
                               TIMEOUT, MAX_BYTES, None)
        except OverflowError:
            log.info("youtube: a captions file is over %d MB, not read", MAX_BYTES // 1_000_000)
            raise CaptionsError(502, "yt_captions_failed") from None
        except TimeoutError:
            raise CaptionsError(504, "yt_captions_timeout") from None
        except (ConnectionError, OSError, ValueError) as e:
            # Separate codes, not yt_no_network and yt_timeout: here the service's Python goes to www.youtube.com,
            # not yt-dlp, and a firewall may be holding only it while search and frames keep working.
            # urllib_transport says "timed out" when the connection didn't open in time.
            raise CaptionsError(504, "yt_captions_timeout" if "timed out" in str(e) else "yt_captions_no_network") from None
        body = r.body or b""
        where = r.headers.get("location", "")
        if r.status == 429 or (300 <= r.status < 400 and "/sorry" in where) or \
                (r.status == 200 and HTML_RE.match(body[:200]) and ROBOT_BODY_RE.search(body[:20_000])):
            log.warning("youtube: captions answered HTTP %d, a robot check", r.status)
            raise CaptionsError(503, "yt_robot")
        if r.status != 200 or not body.strip():
            # 403 and an empty file: YouTube won't give captions to this client. A refusal for one video, no pause
            log.info("youtube: captions answered HTTP %d with %d bytes", r.status, len(body))
            raise CaptionsError(502, "yt_captions_failed", refused=r.status == 403 or (r.status == 200 and not body.strip()))
        return body
