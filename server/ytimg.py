"""YouTube images for the Claude bridge and the Figma board: video covers and storyboard sheets from i.ytimg.com.

The bridge shows Claude YouTube covers and storyboards through the server. This is the only place where
the server itself fetches images from i.ytimg.com. Otherwise the server itself goes to YouTube only for
captions (www.youtube.com/api/timedtext, server/ytcaptions.py); search and video details come through
yt-dlp (server/youtube.py). Rules:
- one host, HOST, fixed in the code; https only, default port, certificate check;
- the cover address is built here from the video id (cover_url). The storyboard sheet address comes from
  the yt-dlp answer, so it is checked whole (board_url): host, path /sb/<id of this same video>/…,
  query characters;
- redirects are not followed: a 3xx answer is not an image;
- an image is someone else's data: only JPEG and WebP, limited size (COVER_MAX, SPRITE_MAX), a timeout of
  IMAGE_TIMEOUT per image and SHEET_DEADLINE for all images of a sheet; what does not arrive leaves a grey
  cell, and the sheet is still built;
- at most IMAGE_BUDGET images per IMAGE_WINDOW, at most IMAGE_PARALLEL at once;
- nothing is written to disk; images of the last minutes are kept in memory (IMAGE_KEEP_SECONDS).

A batch of searches. Eight youtube_search calls in one batch mean 160 covers against a limit of 150 a minute.
If each sheet had its own threads, they would all wait for the same connections in turn:
sheets would arrive interleaved, and none would be complete by SHEET_DEADLINE. So the images of
all sheets go through one queue of IMAGE_PARALLEL connections in order of arrival, so an early
sheet is built whole rather than all of them a little; what arrives after the deadline goes into memory
(a repeat of the same search takes it from there); beyond the limit a sheet waits for room up to ROOM_WAIT
seconds and only then leaves cells grey. The limits for a batch are the same as for one sheet: host, size,
no redirects, IMAGE_BUDGET a minute, IMAGE_PARALLEL at once.
"""

from __future__ import annotations

import io
import logging
import re
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Callable
from urllib.parse import urlsplit

from .archive import USER_AGENT, allowed, urllib_transport

log = logging.getLogger("server.ytimg")

HOST = "i.ytimg.com"
ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
COVER_MAX = 1_000_000               # bytes per cover (real ones are 5–25 KB)
SPRITE_MAX = 3_000_000              # bytes per YouTube storyboard sheet (real ones are 20–150 KB)
IMAGE_TIMEOUT = 10.0                # s per image
SHEET_DEADLINE = 20.0               # s for all images of a sheet: those not in time become grey cells
IMAGE_PARALLEL = 4
IMAGE_BUDGET = 150                  # images per IMAGE_WINDOW
IMAGE_WINDOW = 60.0
ROOM_WAIT = 15.0                    # s a sheet over IMAGE_BUDGET waits for room to free up in the window
IMAGE_KEEP_SECONDS = 10 * 60        # a second sheet of the same video and a zoom into a piece don't fetch sheets again
IMAGE_KEEP_BYTES = 24_000_000
SPRITE_PIXELS = 2_000_000           # pixels in a storyboard sheet: real ones are up to 960×540, larger is not decoded
IMAGE_MAGIC = (b"\xff\xd8\xff",)    # JPEG; WebP is checked separately (RIFF....WEBP)
# Storyboard sheet address as yt-dlp builds it (extractor/youtube/_video.py, _extract_storyboard):
# https://i.ytimg.com/sb/<id>/storyboard3_L<level>/M<n>.jpg?sqp=…&sigh=… (default.jpg for level 0).
# ASCII digits only: "\d" without re.ASCII would let Unicode digits through, and http.client fails on such an address.
BOARD_PATH_RE = re.compile(r"/sb/([A-Za-z0-9_-]{11})/storyboard[0-9]{0,2}_L[0-9]/(?:M[0-9]{1,4}|default)\.jpg")
HOST_RE = re.compile(r"[a-z0-9.-]{1,80}")
# The signature has a literal "$" ("sigh=rs$AOn4…"), the rest is letters, digits and "-_=&%.".
BOARD_QUERY_RE = re.compile(r"[A-Za-z0-9_=&%.$\-]{0,600}")


def cover_url(vid: str) -> str | None:
    """Address of the 320×180 cover by video id; None if the id does not match the pattern."""
    return f"https://{HOST}/vi/{vid}/mqdefault.jpg" if isinstance(vid, str) and ID_RE.fullmatch(vid) else None


def board_url(url, vid: str) -> str | None:
    """Storyboard sheet address from the yt-dlp answer, or None. This is the only image address the server
    takes from someone else's answer, so it is checked whole: https, host exactly HOST, default port,
    no user name or password, path /sb/<id of this same video>/storyboard…, only letters, digits
    and signature characters in the query."""
    if not isinstance(url, str) or len(url) > 1000 or not allowed(url, (HOST,)):
        return None
    u = urlsplit(url)
    m = BOARD_PATH_RE.fullmatch(u.path)
    if m is None or m.group(1) != vid or u.fragment or not BOARD_QUERY_RE.fullmatch(u.query):
        return None
    return url


def foreign_host(url) -> str | None:
    """Host name of the address if it is not ours: for the log line when a storyboard is dropped because of
    its host (for example i9.ytimg.com). Only the name, without path and query, and only of plain characters."""
    try:
        host = urlsplit(url).hostname if isinstance(url, str) else None
    except ValueError:
        return None
    if not host or host == HOST:
        return None
    return host if HOST_RE.fullmatch(host) else "an odd host"


class Images:
    """Image requests to i.ytimg.com with their own limit and a memory of the last minutes."""

    def __init__(self, transport=None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        # Can be replaced by the caller; by default the name urllib_transport is looked up in the module on every
        # request, so replacing it there also covers an object built earlier.
        self.transport = transport or (lambda *a: urllib_transport(*a))
        self.clock = clock
        self.sleep = sleep
        self.lock = threading.Lock()
        self.window: deque[float] = deque()
        self.kept: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        # One queue for the whole service: sheets built at the same time hold at most IMAGE_PARALLEL
        # requests together, not that many per sheet, and images go in the order the sheets arrive. Threads
        # appear on the first request.
        self.pool = ThreadPoolExecutor(max_workers=IMAGE_PARALLEL, thread_name_prefix="ytimg")
        self.count = 0                         # how many images were requested

    def fetch(self, urls: list[str], limit: int) -> dict[str, bytes | None]:
        """Images by address: from the memory of the last minutes or by a request. What is over the limit
        IMAGE_BUDGET per IMAGE_WINDOW and finds no room within ROOM_WAIT stays without an image; so does what
        misses SHEET_DEADLINE, but when it arrives later it goes into memory. The request never fails."""
        out: dict[str, bytes | None] = {}
        need: list[str] = []
        with self.lock:
            now = self.clock()
            for k in [k for k, (t, _) in self.kept.items() if now - t > IMAGE_KEEP_SECONDS]:
                del self.kept[k]
            for u in dict.fromkeys(urls):
                if u in self.kept:
                    out[u] = self.kept[u][1]
                else:
                    need.append(u)
        if len(need) > IMAGE_BUDGET:
            # More than the whole window holds can never find room (and _room counts on that): the rest stay grey.
            log.warning("ytimg: %d images asked at once, over the limit of %d a minute, the rest stay grey",
                        len(need), IMAGE_BUDGET)
            need = need[:IMAGE_BUDGET]
        need = self._room(need)
        if not need:
            return out
        futures = {self.pool.submit(self._image, u, limit): u for u in need}
        for fu, u in futures.items():
            fu.add_done_callback(lambda f, u=u: self._keep(u, f))
        done, late = wait(futures, timeout=SHEET_DEADLINE)
        for fu in late:
            fu.cancel()          # one not started is not requested; one started will arrive and go into memory
        for fu in done:
            try:
                out[futures[fu]] = fu.result()
            except Exception:      # noqa: BLE001 - an unexpected image error does not break the sheet: the cell is grey
                log.warning("ytimg: an image failed unexpectedly", exc_info=True)
        return out

    def _room(self, need: list[str]) -> list[str]:
        """How many images can be requested under the limit IMAGE_BUDGET per IMAGE_WINDOW. If there is no
        room, the sheet waits until old requests leave the window, but no longer than ROOM_WAIT. Returns
        the addresses counted against the limit; the others stay grey."""
        waited = 0.0
        while True:
            with self.lock:
                now = self.clock()
                while self.window and now - self.window[0] > IMAGE_WINDOW:
                    self.window.popleft()
                room = max(0, IMAGE_BUDGET - len(self.window))
                if len(need) <= room or waited >= ROOM_WAIT:
                    if len(need) > room:
                        log.warning("ytimg: %d images over the limit of %d a minute, their cells stay grey",
                                    len(need) - room, IMAGE_BUDGET)
                    take = need[:room]
                    self.window.extend([now] * len(take))
                    self.count += len(take)
                    return take
                # Room for the missing ones frees up when the k-th oldest request leaves the window.
                k = len(need) - room
                pause = min(max(0.0, self.window[k - 1] + IMAGE_WINDOW - now) + 0.05, ROOM_WAIT - waited)
            self.sleep(pause)
            waited += pause

    def _keep(self, url: str, fu) -> None:
        """Puts an image that arrived into the memory of the last minutes: both one in time for the sheet deadline
        and one that was late. A repeat of the same search takes it from here without asking i.ytimg.com again."""
        if fu.cancelled() or fu.exception() is not None:
            return
        body = fu.result()
        if body is None:
            return
        with self.lock:
            self.kept[url] = (self.clock(), body)
            self.kept.move_to_end(url)
            size = sum(len(b) for _, b in self.kept.values())
            while self.kept and size > IMAGE_KEEP_BYTES:
                size -= len(self.kept.popitem(last=False)[1][1])

    def _image(self, url: str, limit: int) -> bytes | None:
        """One image without redirects (urllib_transport does not follow them: a 3xx answer is not 200).
        The address is checked against the host list again: addresses from the yt-dlp answer get here too."""
        if not allowed(url, (HOST,)):
            return None
        try:
            r = self.transport("GET", url, None, {"User-Agent": USER_AGENT, "Accept": "image/*"},
                               IMAGE_TIMEOUT, limit, None)
        except (OverflowError, ConnectionError, TimeoutError, OSError, ValueError):
            # ValueError: an address that cannot be encoded into a request (UnicodeEncodeError in http.client)
            log.info("ytimg: an image did not arrive")
            return None
        body = r.body or b""
        ok = (r.status == 200 and r.headers.get("content-type", "").startswith("image/")
              and (body.startswith(IMAGE_MAGIC) or (body[:4] == b"RIFF" and body[8:12] == b"WEBP")))
        return body if ok else None


def open_sprite(body: bytes | None):
    """YouTube storyboard sheet as a PIL image, or None: it did not arrive, is not JPEG or WebP, is broken or
    is a decompression bomb. Someone else's image is untrusted data, like an archive preview (server/sheet.py)."""
    from PIL import Image

    if body is None:
        return None
    try:
        im = Image.open(io.BytesIO(body), formats=("JPEG", "WEBP"))
        if im.width * im.height > SPRITE_PIXELS:
            return None
        im.load()
        return im
    except Exception:      # noqa: BLE001 - any decoding error (EOFError of a bad WebP too) means a broken sheet
        return None
