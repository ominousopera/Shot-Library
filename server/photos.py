"""Picture for a photo card in a collection.

For a photo card (kind photo, server/links.py: a link to the photo page and a caption) the server fetches the
picture once and keeps a small copy on the Mac next to the video stills: data/board_frames/<collection>/photo-<sha1
of the link>.jpg. The queue, the thread, the storage, removal together with the card and the collection, and the
pause after a failure are shared with the stills (server/frames.py); this module only covers how the picture is fetched.

How (Photos.picture):
- a search page (search_page: Special:MediaSearch, Special:Search, path /search, parameters q=,
  search=, query=) gets no picture and makes no network request: the server does not guess which result was meant;
- a Library of Congress item page (/item/…, /pictures/item/…, /resource/…) or a NASA Images page
  (/details/…): instead of the page, the official JSON of the same site (source_api: loc.gov ?fo=json,
  images-api.nasa.gov/asset/…), which gives the address of a medium-size picture;
- a US National Archives record, catalog.archives.gov/id/<NAID> (its page is scripts only, with no picture):
  with Commons on ([commons] enabled, Photos(nara=True)) the picture of its copy on Wikimedia Commons, if there
  is one (nara_api): one search on commons.wikimedia.org/w/api.php for files whose structured data states this
  National Archives Identifier (haswbstatement:P1225=<NAID>, an exact match of the number, never words of
  the title), and that file's preview from upload.wikimedia.org. Only the NAID goes out. No copy: photo_no_image,
  like a page without a picture. A link whose number is not plain digits gets no search;
- a Wikimedia Commons file page (/wiki/File:<name>, or ?curid=<page number> as the bridge's Commons search gives
  it): the file's own record from the same Commons API instead of the page (commons_api, prop=imageinfo), with its
  preview on upload.wikimedia.org and the size of the original;
- the card link itself points to a picture (a JPEG, PNG, WebP or GIF response): that one is taken;
- otherwise it is a page (text/html): its start up to </head> is read (at most PAGE_READ), and from it
  og:image (og:image:secure_url, og:image:url), with fallbacks twitter:image, <link rel="image_src">,
  JSON-LD (image, thumbnailUrl) and <meta itemprop="image">, and that picture is taken. If <head> has
  nothing, reading goes on, but only for JSON-LD and within the same PAGE_READ limit. The first <img>
  of the page is not used: it is often a logo. An address from a page or from JSON is data: it goes
  through the same checks as the card address;
- no picture, a failed check, no answer from the site: FrameError in frames.py; the card stays
  text-only, the next try comes no sooner than frames.RETRY_AFTER, and the log gets one line with the code
  and the host (plus the response code for photo_http), without the path or the query (PhotoError.detail).

Safeguards:
- address: https only, without port, user name or password; the host is a public name with a dot
  (links._public_url, the same rules as for a photo link), not in BLOCKED (ShotDeck and Flim: never contacted);
- DNS: the address is resolved before the request (resolve); if any IP is private, loopback, link-local,
  multicast, reserved, unspecified or CGNAT (100.64.0.0/10), the request is refused (public_ip). The connection
  goes to one of these same checked IPs instead of resolving the name again (PinnedHTTPS), so a DNS change between
  the check and the request achieves nothing. The name goes into SNI and Host, and the certificate is checked
  against it as usual. After connecting, the peer address is checked once more. System proxies are not used;
- redirects are handled by hand, at most REDIRECTS, and each one goes through the same checks;
- no cookies or Referer, the service User-Agent (archive.USER_AGENT; Wikimedia and NASA hosts, NAMED_HOSTS, get
  archive.NAMED_USER_AGENT with the project's contact address, as Wikimedia asks of programs),
  Accept-Encoding: identity;
- limits: a page is read up to </head> and at most PAGE_READ bytes, a picture at most IMAGE_MAX;
  name resolution takes at most DNS_TIMEOUT (getaddrinfo in a separate thread), a request together with
  connecting and the TLS handshake at most TIMEOUT (a watchdog breaks the socket at any step), the whole
  picture at most JOB_DEADLINE (a name lookup started before the deadline can add DNS_TIMEOUT); one host at
  most once per HOST_GAP seconds (www.loc.gov is in SLOW_HOSTS: the loc.gov JSON allows 20 requests a minute);
  after a 429, and for site JSON also after a 403 or a challenge (a page instead of JSON), no request at all
  to that host, not even DNS, for HOST_REST seconds (a 429 with Retry-After in seconds: that long, at least
  REST_MIN; a 5xx page: SERVER_ERROR_REST), and that host's jobs wait in the queue until the rest is over (photo_rest -> frames.Busy); JSON at most JSON_MAX, parsed with json.loads; one thread fetches
  pictures (frames.py);
- picture: the header must be an image type, the format comes from the file signature (sniff), and Pillow opens
  only that format; the size is checked before decoding (decompression bomb guard: MAX_PIXELS for JPEG, which
  is decoded downscaled, MAX_PIXELS_OTHER for PNG, WebP and GIF); the first frame is taken, RGB on a white
  background, width up to frames.WIDTH, JPEG without metadata. The original file is never written to disk:
  everything stays in memory;
- foreign text (HTML, attributes, JSON, headers) is data: it is parsed with html.parser and json.loads,
  nothing is executed or written to the log.

Source size: the picture notes the size of the site's full-size photo in its JPEG comment ("source 4000x3000",
source_of reads it back for the card) when it is known: from the Commons record, from the loc.gov JSON (the file
Download would take), or, for a picture taken from the link itself or named by a page, that picture's own size.
NASA's asset list gives no sizes: its cards show the size after Download.

Full-size photo (Photos.original): only on a press of Download, AE or PR on the card (server/cardfiles.py),
the largest version the site gives without a login, from the same hosts and by the same request rules as the
picture (address, DNS and redirect checks, pacing, rests, no cookies or Referer, the same User-Agent):
- Commons file page and National Archives record: the original from the Commons record when it is a JPEG or PNG
  within the limits, otherwise the JPEG Commons renders RENDITION_WIDTH wide; a TIFF original within the limits
  only after that;
- loc.gov: the largest JPEG or PNG the JSON names (resources[].files, image_url), TIFF files only after those;
- NASA Images: ~orig, then ~large, then a TIFF original, then ~medium from the asset list;
- a link to a picture: that picture; a page: the picture it names, the same choice as for the card's picture.
When a file does not pass (too large, a WebP or GIF, not a picture, an error answer other than 429, too slow,
broken off, an address that isn't plain https), the next one of the list is tried, at most ORIGINAL_TRIES. Checks without decoding the picture: at most ORIGINAL_MAX bytes (a larger declared length is
refused before reading), the format from the file signature (JPEG, PNG or TIFF: what After Effects and Premiere Pro
import), the size in pixels from the header (ORIGINAL_PIXELS, ORIGINAL_SIDE, MIN_SIDE). The bytes are kept as the
site gave them, so the editor gets the full quality; they are written to the download folder, or by the AE and PR
buttons next to the open project (server/placing.py).
"""

from __future__ import annotations

import codecs
import hashlib
import http.client
import io
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import warnings
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Callable, Iterator
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit

from . import links as lk
from . import nasa
from .archive import NAMED_USER_AGENT, USER_AGENT

# Hosts the server never contacts, subdomains included. ShotDeck: Claude only reads it in the user's browser,
# without downloading; its pictures are behind a login. Flim: only the open part, in the browser.
BLOCKED = ("shotdeck.com", "flim.ai")

URL_MAX = 2000                  # characters in a picture address from a page (card link: 500, links.PHOTO_URL_MAX)
PAGE_READ = 512 * 1024          # bytes of the page start: og:image is in <head>, JSON-LD can come later
IMAGE_MAX = 15 * 1024 * 1024    # bytes of a picture
JSON_MAX = 2 * 1024 * 1024      # bytes of a JSON response (loc.gov, images-api.nasa.gov)
LD_MAX = 256 * 1024             # characters in one JSON-LD block: a longer one is not parsed
TIMEOUT = 15.0                  # s per request: connection, TLS handshake, headers and body
DNS_TIMEOUT = 5.0               # s per name lookup
# DNS answer "no such name". Without a network macOS answers with the same EAI_NONAME, so it counts as final
# only if another name resolved within the last DNS_OK_SECONDS (Photos.dns_ok_at): the network was up.
NO_NAME = frozenset(e for e in (getattr(socket, "EAI_NONAME", None), getattr(socket, "EAI_NODATA", None)) if e is not None)
DNS_OK_SECONDS = 600.0
JOB_DEADLINE = 45.0             # s for the whole picture: page, redirects, picture
REDIRECTS = 3
HOST_GAP = 2.0                  # s between requests to one host
# Hosts with their own limit. loc.gov JSON: 20 requests a minute, more means a one-hour block (loc.gov/apis,
# "Working within limits"); 4 s gives 15 a minute, with a margin.
SLOW_HOSTS = {"www.loc.gov": 4.0}
HOST_REST = 3600.0              # s without requests after 429, 403 or a challenge instead of JSON (loc.gov: "pause")
SERVER_ERROR_REST = 600.0       # s without requests after a 5xx page instead of JSON: the site is down for a while
REST_MIN = 10.0                 # s: the shortest rest after a 429 that names its own wait (Retry-After)
# Hosts that get archive.NAMED_USER_AGENT, the User-Agent with a contact: Wikimedia asks programs for it and limits
# those that don't (the Commons search and previews send it too), and NASA gets the same one from server/nasa.py,
# so it sees the service under one name.
NAMED_HOSTS = ("commons.wikimedia.org", "upload.wikimedia.org", nasa.API_HOST, nasa.ASSETS)
MAX_PIXELS = 40_000_000         # pixels in the source JPEG: larger is not decoded (JPEG is decoded downscaled, draft)
MAX_PIXELS_OTHER = 16_000_000   # pixels in PNG, WebP and GIF: decoded whole (a 6300² WebP canvas needs up to 1.4 GB)
MIN_SIDE = 48                   # pixels: a smaller picture is an icon or a counter, not a photo
# Scan starts (SOS marker) in a JPEG: a normal progressive one has about ten, one with an EXIF thumbnail at most
# twenty. Thousands of almost empty scans hold the picture thread for minutes, and Pillow decoding cannot be stopped.
# Only scans up to the end of the main picture count (jpeg_end): Motion Photo video after it is not scans.
MAX_SCANS = 100
QUALITY = 85
# Full-size photo (Photos.original), only on a press of a card's button. Sized for real archive originals: loc.gov and
# Commons scans run to tens of megabytes and 60-100 megapixels; After Effects takes at most 30000 pixels a side.
ORIGINAL_MAX = 100 * 1024 * 1024    # bytes of the file
ORIGINAL_PIXELS = 150_000_000       # pixels
ORIGINAL_SIDE = 30_000              # pixels on the longer side
ORIGINAL_TIMEOUT = 300.0            # s for one file, connecting and the whole body: 100 MB at about 2.7 Mbit/s
ORIGINAL_DEADLINE = 420.0           # s for the whole press: JSON or page, then up to ORIGINAL_TRIES files
ORIGINAL_TRIES = 3                  # files of the list tried when a larger one does not pass
RENDITION_WIDTH = 3840              # px: the JPEG Commons renders for a TIFF or too large original (a standard width)
ORIGINAL_TYPES = ("JPEG", "PNG", "TIFF")
TIFF_MAGIC = (b"II*\x00", b"MM\x00*")
OWN = "own"                         # shrink(source=OWN): the picture's own size is the source's

REDIRECT_CODES = (301, 302, 303, 307, 308)
PAGE_TYPES = ("text/html", "application/xhtml+xml")
IMAGE_TYPES = ("image/jpeg", "image/jpg", "image/pjpeg", "image/png", "image/webp", "image/gif",
               "application/octet-stream", "binary/octet-stream")    # the file signature decides the format (sniff)
PAGE_ACCEPT = "text/html,application/xhtml+xml,image/jpeg,image/png,image/webp,image/gif;q=0.9"
IMAGE_ACCEPT = "image/jpeg,image/png,image/webp,image/gif"
# A full-size photo is asked for as JPEG or PNG, so a site that converts pictures for browsers sends the original.
ORIGINAL_ACCEPT = "image/jpeg,image/png,image/tiff;q=0.5"
ORIGINAL_PAGE_ACCEPT = "text/html,application/xhtml+xml,image/jpeg,image/png,image/tiff;q=0.5"
ORIGINAL_CONTENT = (*IMAGE_TYPES, "image/tiff", "image/x-tiff")    # the file signature decides (inspect)
# Files of a full-size press that may fail while the next, smaller file of the list still passes: too large, not a
# picture, refused (an error answer other than 429, which rests the whole site), too slow or broken off, or an
# address that isn't plain https.
TRY_NEXT = ("photo_too_big", "photo_too_many_pixels", "photo_wrong_type", "photo_not_image", "photo_bad_image",
            "photo_too_small", "photo_http", "photo_timeout", "photo_network", "photo_bad_url")
JSON_ACCEPT = "application/json"
# Tags in <head>, by priority: og:image and its variants, then twitter:image, then image_src; after them
# JSON-LD (in <head>, or further on if <head> has nothing) and last <meta itemprop="image">.
META_KEYS = ("og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src")
# JSON-LD nodes about the site or its publisher rather than the page: their image is usually a logo or a portrait.
LD_OWNERS = ("website", "person", "brand", "corporation", "localbusiness", "museum", "library")
CHARSET_RE = re.compile(r"charset=[\"']?([A-Za-z0-9._:-]{1,40})", re.I)
# Characters kept as is in an address from a page; the rest (spaces, quotes, brackets, Unicode
# in the path) is encoded as %XX. Unicode in the host name then fails the check: such an address is rejected.
URL_SAFE = "!#$%&'()*+,/:;=?@~"

CGNAT = ipaddress.ip_network("100.64.0.0/10")
NAT64 = ipaddress.ip_network("64:ff9b::/96")


@dataclass
class Original:
    """A full-size photo as the site gave it: the bytes, the format (JPEG, PNG or TIFF) and the size in pixels."""
    body: bytes
    fmt: str
    width: int
    height: int


class PhotoError(Exception):
    """No picture: code for the log (without the address). host: where it failed (only the host name from an
    already checked address), status: the response code for photo_http, page: that response was a page (HTML),
    wait: for photo_rest, how many more seconds the host rests (frames.py puts the job back in the queue)."""

    def __init__(self, code: str, host: str | None = None, status: int | None = None, wait: float = 0.0):
        super().__init__(code)
        self.code, self.host, self.status, self.wait = code, host, status, wait
        self.page = False

    @property
    def detail(self) -> str:
        """Line for the log: "photo_http 403 at www.loc.gov". The path and the query never get into it."""
        out = self.code if self.status is None else f"{self.code} {self.status}"
        return f"{out} at {self.host}" if self.host else out


def name_of(url: str) -> str:
    """Picture file name: only the hash of the card link, no foreign text in it (frames.NAME_RE)."""
    return f"photo-{hashlib.sha1(url.encode()).hexdigest()}.jpg"


# --- address and network ------------------------------------------------------------------------

def blocked(host: str | None) -> bool:
    """A host from BLOCKED or its subdomain: the server does not go there."""
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in BLOCKED)


def check(url) -> str:
    """The address for the request in checked form, or PhotoError: https without port, user name or password,
    the host is a public name (links._public_url), not in BLOCKED."""
    u = lk._public_url(url, URL_MAX)
    if u is None:
        raise PhotoError("photo_bad_url")
    if blocked(urlsplit(u).hostname):
        raise PhotoError("photo_blocked")
    return u


def absolute(base: str, ref) -> str:
    """An address from a page or from Location, relative to base, with Unicode and spaces encoded, then check."""
    if not isinstance(ref, str):
        raise PhotoError("photo_bad_url")
    ref = ref.strip()
    if not ref or len(ref) > URL_MAX:
        raise PhotoError("photo_bad_url")
    try:
        u = quote(urljoin(base, ref), safe=URL_SAFE)
    except ValueError:
        raise PhotoError("photo_bad_url") from None
    return check(u)


# --- what the link is: a search page, an item with its own JSON -----------------------------------

SEARCH_KEYS = ("q", "search", "query")
SEARCH_TITLE = re.compile(r"special(?::|%3a)(?:media)?search", re.I)
# Library of Congress: the item page, the older Prints & Photographs page (its number is the same as in
# /item/) and the resource page; the number is letters, digits, dot, hyphen, underscore, up to five path parts.
LOC_HOSTS = ("www.loc.gov", "loc.gov")
LOC_PATH = re.compile(r"/(pictures/item|item|resource)/([A-Za-z0-9][A-Za-z0-9._-]{0,79}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,79}){0,4})/?")
# Sizes in NASA's asset list (server/nasa.py): what a card's picture is made from.
NASA_SIZE = re.compile(r"~(medium|small)\.(?:jpe?g|png)$", re.I)
# US National Archives catalog record: /id/<NAID>, the number in digits without a leading zero. Its picture comes
# from the record's copy on Commons, found by the Wikidata property "National Archives Identifier" (P1225) that
# copies of NARA records state in their structured data.
NARA_HOST = "catalog.archives.gov"
NARA_PATH = re.compile(r"/id/([1-9][0-9]{0,11})/?")
NARA_SEARCH = ("https://commons.wikimedia.org/w/api.php?action=query&format=json&formatversion=2&generator=search"
               "&gsrsearch=haswbstatement%3AP1225%3D{naid}&gsrnamespace=6&gsrlimit=10&prop=imageinfo"
               "&iiprop=url%7Csize%7Cmime&iiurlwidth={width}")
NARA_PAGES = 10                  # files of one answer looked at
# Wikimedia Commons file page: /wiki/File:<name>, or a page number (?curid=<n>, the address the bridge's Commons
# search gives). Its record comes from the Commons API: the preview, and the original with its size and type.
COMMONS_HOST = "commons.wikimedia.org"
COMMONS_FILE = re.compile(r"/wiki/(?:File|Image):([^/]{1,240})")
COMMONS_ID = re.compile(r"[1-9][0-9]{0,11}")
COMMONS_INFO = ("https://commons.wikimedia.org/w/api.php?action=query&format=json&formatversion=2&prop=imageinfo"
                "&iiprop=url%7Csize%7Cmime&iiurlwidth={width}&{which}")
# NASA asset list files by size, for the full-size photo.
NASA_FILE = re.compile(r"~(orig|large|medium|small)\.(jpe?g|png|tiff?)$", re.I)
# Commons answers a busy or failing search with 200 and {"error": {"code"}}: these codes are passing, the host rests
# NARA_BUSY_REST and the card waits in the queue; any other error code is a failure of this card.
NARA_BUSY = ("cirrussearch-too-busy-error", "cirrussearch-backend-error", "ratelimited", "maxlag", "readonly")
NARA_BUSY_REST = 60.0


def search_page(url: str) -> bool:
    """The link is a search page, not a single photo: Special:MediaSearch or Special:Search, the last
    non-empty path part is "search" (or "search/node/…", Drupal search, as on Shorpy), or a q, search
    or query parameter. "search" in the middle of the path is not a search yet: item pages of The Met
    (/art/collection/search/436535), the Smithsonian (/search/detail/…) and Digital Commonwealth look like that.
    Decided from the link itself, without a request."""
    u = urlsplit(url)
    if SEARCH_TITLE.search(u.path) or SEARCH_TITLE.search(u.query):
        return True
    segs = [s.lower() for s in u.path.split("/") if s]
    if segs and segs[-1] == "search":
        return True
    if any(a == "search" and b == "node" for a, b in zip(segs, segs[1:])):
        return True
    return any(k.lower() in SEARCH_KEYS for k, _ in parse_qsl(u.query, keep_blank_values=True))


def source_api(url: str) -> tuple[str, Callable[[object, int], str | None]] | None:
    """The site's official JSON for an item page: (JSON address, how to get the picture address from it) or
    None. loc.gov: the same page with ?fo=json (loc.gov/apis); NASA Images: images-api.nasa.gov/asset/<id>."""
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if host in LOC_HOSTS:
        m = LOC_PATH.fullmatch(u.path)
        if m:
            kind = "resource" if m.group(1) == "resource" else "item"
            return f"https://www.loc.gov/{kind}/{m.group(2)}/?fo=json", loc_image
    nid = nasa.id_of(url)
    if nid:
        return nasa.ASSET_URL + quote(nid, safe=""), nasa_image
    return None


def _size(ref: str) -> int | None:
    """Width of a loc.gov picture from its address: "…jpg#h=150&w=113" (that is how image_url writes them)."""
    m = re.search(r"[#&]w=(\d{1,6})(?:&|$)", ref)
    return int(m.group(1)) if m else None


def loc_image(data, width: int) -> str | None:
    """Address of a medium-size picture from loc.gov JSON. By priority: from item.image_url (or image_url)
    the narrowest one not narrower than width, by the width in the address; otherwise resources[].image or
    resource.image; otherwise the widest from image_url, and without sizes the last one. Not checked yet."""
    if not isinstance(data, dict):
        return None
    item = data.get("item") if isinstance(data.get("item"), dict) else {}
    urls = [x for x in [*_list(item.get("image_url")), *_list(data.get("image_url"))][:40]
            if isinstance(x, str) and x.strip()]
    sized = [(w, x) for x in urls if (w := _size(x)) is not None]
    wide = [(w, x) for w, x in sized if w >= width]
    if wide:
        return min(wide, key=lambda s: s[0])[1]
    for res in [*_list(data.get("resources"))[:10], data.get("resource")]:
        if isinstance(res, dict) and isinstance(res.get("image"), str) and res["image"].strip():
            return res["image"]
    if sized:
        return max(sized, key=lambda s: s[0])[1]
    return urls[-1] if urls else None


def nasa_image(data, width: int) -> str | None:
    """Address of a medium picture from the images-api.nasa.gov/asset response: ~medium, otherwise ~small (JPEG
    or PNG; the site picks the width, width is not needed)."""
    hrefs = nasa.hrefs(data)
    for size in ("medium", "small"):
        for href in hrefs:
            m = NASA_SIZE.search(href)
            if m and m.group(1).lower() == size:
                return href
    return None


def nasa_originals(data) -> list[str]:
    """Full-size files from the asset list, best first: ~orig and ~large as JPEG or PNG, a TIFF ~orig, ~medium."""
    hrefs = nasa.hrefs(data)
    out = []
    for size, tiff in (("orig", False), ("large", False), ("orig", True), ("medium", False)):
        for href in hrefs:
            m = NASA_FILE.search(href)
            if m and m.group(1).lower() == size and m.group(2).lower().startswith("tif") == tiff and href not in out:
                out.append(href)
    return out


def nara_api(url: str, width: int) -> tuple[str, Callable[[object, int], str | None]] | None:
    """For a US National Archives record (catalog.archives.gov/id/<NAID>): the Commons search for its copy and how
    to get the picture address from the answer; None for any other link. Only the NAID and the width go out."""
    u = urlsplit(url)
    if (u.hostname or "").lower() != NARA_HOST:
        return None
    m = NARA_PATH.fullmatch(u.path)
    if not m:
        return None
    return NARA_SEARCH.format(naid=m.group(1), width=int(width)), nara_image


def commons_api(url: str, width: int) -> tuple[str, Callable[[object, int], str | None]] | None:
    """For a Wikimedia Commons file page (/wiki/File:<name> or ?curid=<page number>): the Commons API record of that
    file and how to get the picture address from it; None for any other link, a gallery or a category included."""
    u = urlsplit(url)
    if (u.hostname or "").lower() != COMMONS_HOST:
        return None
    ids = [v for k, v in parse_qsl(u.query) if k == "curid"]
    if u.path in ("", "/", "/w/index.php") and len(ids) == 1 and COMMONS_ID.fullmatch(ids[0]):
        which = f"pageids={ids[0]}"
    else:
        m = COMMONS_FILE.fullmatch(unquote(u.path))
        name = " ".join(m.group(1).replace("_", " ").split()) if m else ""
        if not name:
            return None
        which = "titles=" + quote(f"File:{name}", safe="")
    return COMMONS_INFO.format(width=int(width), which=which), commons_image


def _count(x) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) and x > 0 else None


def commons_files(data) -> list[dict]:
    """Files of a Commons API answer (prop=imageinfo) with a picture type (commons.MIMES): preview (thumb) and
    original (url) on Commons' own picture host (commons.thumb_of, None otherwise), mime, width, height and size in
    bytes when given. JPEG, PNG, WebP or GIF before TIFF (a record is often uploaded twice, as JPEG and TIFF), then in
    answer order. No query in the answer: no such file. An error answer: photo_busy for a busy or failing search
    (NARA_BUSY), photo_api_error for any other."""
    from .commons import MIMES, thumb_of        # commons imports this module

    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        code = error.get("code")
        if isinstance(code, str) and (code in NARA_BUSY or code.startswith("internal_api_error")):
            raise PhotoError("photo_busy")
        raise PhotoError("photo_api_error")
    query = data.get("query") if isinstance(data, dict) else None
    pages = _list(query.get("pages"))[:NARA_PAGES] if isinstance(query, dict) else []
    found = []
    for n, p in enumerate(pages):
        if not isinstance(p, dict) or p.get("ns") != 6:
            continue
        info = _list(p.get("imageinfo"))
        info = info[0] if info and isinstance(info[0], dict) else {}
        if info.get("mime") not in MIMES:
            continue
        index = p.get("index") if isinstance(p.get("index"), int) and not isinstance(p.get("index"), bool) else n
        found.append({"index": index, "mime": info["mime"], "thumb": thumb_of(info.get("thumburl")),
                      "url": thumb_of(info.get("url")), "width": _count(info.get("width")),
                      "height": _count(info.get("height")), "size": _count(info.get("size"))})
    return sorted(found, key=lambda f: (f["mime"] == "image/tiff", f["index"]))


def commons_image(data, width: int) -> str | None:
    """The preview address from a Commons answer: of the files with a preview, the first (commons_files). For a
    National Archives record these are its copies on Commons; no copy is photo_no_image."""
    return next((f["thumb"] for f in commons_files(data) if f["thumb"]), None)


nara_image = commons_image


def commons_size(data) -> tuple[int, int] | None:
    """The original's size of the file the picture takes (commons_image)."""
    f = next((f for f in commons_files(data) if f["thumb"]), None)
    return (f["width"], f["height"]) if f and f["width"] and f["height"] else None


def fits(width: int | None, height: int | None, size: int | None = None) -> bool:
    """Within the limits of a full-size photo, as far as the site says: what it does not say is checked later."""
    if width and height and (width * height > ORIGINAL_PIXELS or max(width, height) > ORIGINAL_SIDE):
        return False
    return not (size and size > ORIGINAL_MAX)


def commons_originals(data) -> list[str]:
    """Full-size files of the file the picture takes, best first: its original when it is a JPEG or PNG within the
    limits, the JPEG Commons renders RENDITION_WIDTH wide (the preview address of an answer asked with that width),
    a TIFF original within the limits."""
    f = next((f for f in commons_files(data) if f["thumb"] or f["url"]), None)
    if f is None:
        return []
    ok = fits(f["width"], f["height"], f["size"])
    out = [f["url"]] if f["url"] and ok and f["mime"] in ("image/jpeg", "image/png") else []
    if f["thumb"] and f["thumb"] not in out:
        out.append(f["thumb"])
    if f["url"] and ok and f["mime"] == "image/tiff":
        out.append(f["url"])
    return out


def _format(mime, url: str) -> str | None:
    """JPEG, PNG or TIFF from a loc.gov file's mimetype, otherwise from its address' extension."""
    m = {"image/jpeg": "JPEG", "image/png": "PNG", "image/tiff": "TIFF"}.get(mime if isinstance(mime, str) else "")
    if m:
        return m
    ext = urlsplit(url).path.lower().rsplit(".", 1)[-1]
    return {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "tif": "TIFF", "tiff": "TIFF"}.get(ext)


def loc_files(data) -> list[tuple[str, int | None, int | None]]:
    """Full-size candidates from loc.gov JSON, best first, as (address, width, height): the JPEG and PNG files of
    resources[].files and image_url (sizes from the file record or from "#h=…&w=…" in the address), the largest
    first, those without a size after them; then TIFF the same way. Files over the limits (fits) are left out."""
    if not isinstance(data, dict):
        return []
    item = data.get("item") if isinstance(data.get("item"), dict) else {}
    found: list[tuple[str, str, int | None, int | None, int | None]] = []
    for x in [*_list(item.get("image_url")), *_list(data.get("image_url"))][:40]:
        if isinstance(x, str) and x.strip():
            w, h = re.search(r"[#&]w=(\d{1,6})(?:&|$)", x), re.search(r"[#&]h=(\d{1,6})(?:&|$)", x)
            found.append((x, _format(None, x), int(w.group(1)) if w else None, int(h.group(1)) if h else None, None))
    for res in _list(data.get("resources"))[:10]:
        groups = _list(res.get("files")) if isinstance(res, dict) else []
        for group in groups[:20]:
            for f in (group if isinstance(group, list) else [group])[:20]:
                if isinstance(f, dict) and isinstance(f.get("url"), str) and f["url"].strip():
                    found.append((f["url"], _format(f.get("mimetype"), f["url"]), _count(f.get("width")),
                                  _count(f.get("height")), _count(f.get("size"))))
    out, seen = [], set()
    for tiff in (False, True):
        group = [x for x in found if x[1] in (("TIFF",) if tiff else ("JPEG", "PNG")) and fits(x[2], x[3], x[4])]
        group.sort(key=lambda x: -(x[2] * x[3]) if x[2] and x[3] else 1)
        for url, _, w, h, _ in group:
            key = url.split("#", 1)[0]
            if key not in seen:
                seen.add(key)
                out.append((url, w, h))
    return out


def loc_originals(data) -> list[str]:
    return [u for u, _, _ in loc_files(data)]


def loc_size(data) -> tuple[int, int] | None:
    """The size of the file a full-size press would take first (loc_files), when the JSON gives it."""
    files = loc_files(data)
    return (files[0][1], files[0][2]) if files and files[0][1] and files[0][2] else None


# Per picture source (the picker source_api, nara_api or commons_api names): the original's size, for the card,
# and the full-size files, for Photos.original.
SOURCE_SIZES: dict[Callable, Callable[[object], tuple[int, int] | None]] = {loc_image: loc_size,
                                                                           commons_image: commons_size}
ORIGINALS: dict[Callable, Callable[[object], list[str]]] = {loc_image: loc_originals, nasa_image: nasa_originals,
                                                           commons_image: commons_originals}


def _list(x) -> list:
    return x if isinstance(x, list) else []


def public_ip(addr: str) -> bool:
    """An IP on the internet, not on this computer or the network around it. IPv6 with IPv4 inside (::ffff:…,
    NAT64 64:ff9b::/96) is checked by its IPv4; 6to4, Teredo and the deprecated site-local fec0::/10 are rejected
    outright."""
    try:
        ip = ipaddress.ip_address(str(addr).split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip.sixtofour is not None or ip.teredo is not None:
            return False
    if ip.version == 4 and ip in CGNAT:
        return False
    return ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                                 or ip.is_reserved or ip.is_unspecified or (ip.version == 6 and ip.is_site_local))


def lookup(host: str) -> list[str]:
    """All IPs of the host from the system DNS, without repeats, within DNS_TIMEOUT. getaddrinfo has no timeout
    of its own, so it runs in a separate thread; if it does not answer in time, TimeoutError, and the thread
    finishes on its own (it is a daemon thread, held only by the system resolver, which has its own timeout)."""
    box: dict = {}

    def run() -> None:
        try:
            box["infos"] = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        except BaseException as e:      # noqa: BLE001 — the code below hands the error to the calling thread
            box["error"] = e

    t = threading.Thread(target=run, name="photo-dns", daemon=True)
    t.start()
    t.join(DNS_TIMEOUT)
    if t.is_alive():
        raise TimeoutError("dns timed out")
    if "error" in box:
        raise box["error"]
    return list(dict.fromkeys(info[4][0] for info in box["infos"]))


def resolve(host: str, dns: Callable[[str], list[str]] = lookup) -> list[str]:
    """IPs of the host for the request. If any is not public, PhotoError photo_private: a name that leads both
    outside and inside is not used at all. dns can be replaced by the caller; the check stays the same.
    photo_dns: a "no such name" answer (EAI_NONAME, EAI_NODATA, an empty answer, the name cannot be encoded);
    photo_dns_down: DNS gave no proper answer: timeout, "try again later", no network (a network drop during
    picking must not mark photo cards as "no such site" for good)."""
    try:
        ips = [str(ip) for ip in dns(host)]
    except socket.gaierror as e:
        raise PhotoError("photo_dns" if e.errno in NO_NAME else "photo_dns_down") from None
    except UnicodeError:
        raise PhotoError("photo_dns") from None
    except OSError:                       # TimeoutError after DNS_TIMEOUT and other network errors
        raise PhotoError("photo_dns_down") from None
    if not ips:
        raise PhotoError("photo_dns")
    if not all(public_ip(ip) for ip in ips):
        raise PhotoError("photo_private")
    return ips


@dataclass
class Reply:
    """A response without the body: the body is read in pieces (chunks) within the request time limit."""
    status: int
    headers: dict[str, str]                 # names in lower case
    chunks: Iterator[bytes]
    close: Callable[[], None] = lambda: None


class PinnedHTTPS(http.client.HTTPSConnection):
    """An HTTPS connection to an already checked IP: the host name is not resolved a second time. The name goes
    into SNI, Host and the certificate check (ssl.create_default_context: certificate and name are checked).
    Connecting and the TLS handshake fit into the overall request time limit (deadline). wire is the socket of
    this connection: http.client sets sock to None when a response has Connection: close, but the body is still
    read through it, so the watchdog breaks wire and the timeout is set on wire."""

    def __init__(self, host: str, ips: list[str], timeout: float, context: ssl.SSLContext | None = None,
                 deadline: float | None = None):
        super().__init__(host, 443, timeout=timeout, context=context or ssl.create_default_context())
        self.ips = list(ips)
        self.deadline = deadline if deadline is not None else time.monotonic() + timeout
        self.expired = False
        self.wire = None

    def _left(self) -> float:
        left = self.deadline - time.monotonic()
        if self.expired or left <= 0:
            raise TimeoutError("timed out")
        return left

    def connect(self) -> None:
        err: OSError | None = None
        for ip in self.ips:
            if not public_ip(ip):           # the list was already checked in resolve; again here, it is cheap
                raise PhotoError("photo_private")
            try:
                sock = socket.create_connection((ip, 443), self._left())
            except TimeoutError:
                raise
            except OSError as e:
                err = e
                continue
            self.wire = sock
            try:
                peer = sock.getpeername()
                if not public_ip(peer[0] if isinstance(peer, tuple) and peer else ""):
                    raise PhotoError("photo_private")
                self._left()                # the watchdog fired while connecting: wire did not exist yet
                tls = self._context.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False)
                self.wire = tls             # sock handed its connection over to tls (detach)
                tls.settimeout(self._left())
                tls.do_handshake()
                tls.settimeout(min(self.timeout, self._left()))
                self.sock = tls
            except BaseException:
                self.wire.close()
                raise
            return
        raise err or OSError("no address")

    def expire(self) -> None:
        """The request time is up (the watchdog in pinned_open): the connection is broken at any step (connecting,
        handshake, headers, body), even if the site sends one byte at a time and each read on its own
        fits into the socket timeout."""
        self.expired = True
        wire = self.wire
        if wire is not None:
            try:
                wire.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def pinned_open(url: str, ips: list[str], headers: dict[str, str], timeout: float) -> Reply:
    """One GET without redirects to a checked IP. The whole request fits into timeout: connecting and the
    TLS handshake use what is left of it, the body is read in pieces, no read waits longer than the remaining
    time, and the watchdog (Timer) breaks the connection on time at whatever step it is (connecting,
    handshake, headers, body, including chunked with Connection: close)."""
    u = urlsplit(url)
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    deadline = time.monotonic() + timeout
    conn = PinnedHTTPS(u.hostname, ips, timeout, deadline=deadline)
    watchdog = threading.Timer(timeout, conn.expire)
    watchdog.daemon = True
    watchdog.start()
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        if conn.expired:            # the watchdog cut the headers short: http.client took the break for their end
            raise TimeoutError("timed out")
    except BaseException as e:
        watchdog.cancel()
        conn.close()
        if conn.expired and not isinstance(e, PhotoError):
            raise TimeoutError("timed out") from None
        raise
    hdrs = {k.lower(): v for k, v in resp.getheaders()}

    def chunks() -> Iterator[bytes]:
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or conn.expired:
                raise TimeoutError("timed out")
            if conn.wire is not None:          # not conn.sock: http.client sets it to None on Connection: close
                try:
                    conn.wire.settimeout(min(left, timeout))
                except OSError:
                    pass
            try:
                chunk = resp.read1(64 * 1024)
            except (OSError, http.client.HTTPException):
                if conn.expired:
                    raise TimeoutError("timed out") from None
                raise
            if conn.expired:
                raise TimeoutError("timed out")
            if not chunk:
                return
            yield chunk

    def close() -> None:
        watchdog.cancel()
        resp.close()
        conn.close()

    return Reply(resp.status, hdrs, chunks(), close)


# --- page and picture ---------------------------------------------------------------------------

class _Page(HTMLParser):
    """Picture tags of a page: the first value of each. In <head>: og:image and its variants,
    twitter:image, <link rel="image_src">, <meta itemprop="image"> and JSON-LD; after </head> or <body>,
    only JSON-LD. Only attributes and JSON-LD text (json.loads) are read; nothing is executed.
    Parsing goes in pieces (feed) as the page is read."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found: dict[str, str] = {}
        self.head_done = False
        self.ld: list[str] | None = None        # text of the open JSON-LD block
        self.ld_size = 0

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.head_done = True
        a = {k.lower(): (v or "") for k, v in attrs if k}
        if tag == "script":
            if a.get("type", "").split(";", 1)[0].strip().lower() == "application/ld+json" and "ld" not in self.found:
                self.ld, self.ld_size = [], 0
            return
        if self.head_done:
            return
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").strip().lower()
            if key in META_KEYS and a.get("content", "").strip():
                self.found.setdefault(key, a["content"])
            elif "image" in a.get("itemprop", "").lower().split() and a.get("content", "").strip():
                self.found.setdefault("itemprop", a["content"])
        elif tag == "link" and "image_src" in (a.get("rel") or "").lower().split() and a.get("href", "").strip():
            self.found.setdefault("image_src", a["href"])

    def handle_startendtag(self, tag, attrs):
        if tag != "script":                     # an empty <script … />: no JSON-LD block opens
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "head":
            self.head_done = True
        elif tag == "script" and self.ld is not None:
            text = "".join(self.ld) if self.ld_size <= LD_MAX else ""
            self.ld = None
            ref = ld_image(text) if text else None
            if ref is not None:
                self.found.setdefault("ld", ref)

    def handle_data(self, data):
        if self.ld is not None:
            self.ld_size += len(data)
            if self.ld_size <= LD_MAX:
                self.ld.append(data)

    def best(self) -> str | None:
        """The picture address by tag priority (not checked yet) or None."""
        for key in (*META_KEYS, "image_src", "ld", "itemprop"):
            if key in self.found:
                return self.found[key]
        return None


def _usable(ref) -> bool:
    """A usable address from JSON-LD: a non-empty string, https or relative (http and data: are not usable)."""
    if not isinstance(ref, str) or not ref.strip() or len(ref) > URL_MAX:
        return False
    try:
        return urlsplit(ref.strip()).scheme.lower() in ("", "https")
    except ValueError:
        return False


def _ld_ref(value) -> str | None:
    """image or thumbnailUrl of a JSON-LD node: a string, an object with url (or contentUrl), or a list of these;
    the first usable one."""
    for v in (value if isinstance(value, list) else [value])[:10]:
        if isinstance(v, dict):
            v = v.get("url") if _usable(v.get("url")) else v.get("contentUrl")
        if _usable(v):
            return v.strip()
    return None


def _ld_owner(node: dict) -> bool:
    """A node about the site or its publisher (organization, website, person): its image is a logo or a portrait."""
    t = node.get("@type")
    types = [t] if isinstance(t, str) else [x for x in _list(t) if isinstance(x, str)]
    return any(x.lower().endswith("organization") or x.lower() in LD_OWNERS for x in types)


def ld_image(text: str) -> str | None:
    """The page picture address from one JSON-LD block, or None. Top-level nodes are checked (object, list,
    @graph), except nodes about the site or its publisher; for each, image, then thumbnailUrl; the first usable one."""
    if len(text) > LD_MAX:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    nodes = []
    for node in (data if isinstance(data, list) else [data])[:50]:
        if isinstance(node, dict):
            nodes.append(node)
            nodes.extend(n for n in _list(node.get("@graph"))[:50] if isinstance(n, dict))
    for node in nodes:
        if _ld_owner(node):
            continue
        for key in ("image", "thumbnailUrl"):
            ref = _ld_ref(node.get(key))
            if ref is not None:
                return ref
    return None


def charset_of(content_type: str) -> str:
    """The page encoding from the header if it is a text encoding; otherwise (missing, unknown, or one of
    zlib, base64, hex, bz2, uu, quopri, rot13 and other byte transforms) utf-8."""
    m = CHARSET_RE.search(content_type or "")
    if m:
        try:
            info = codecs.lookup(m.group(1))
            if getattr(info, "_is_text_encoding", True):
                b"".decode(info.name)                     # a bytes-to-text codec, not a transform
                return info.name
        except (LookupError, ValueError, TypeError):
            pass
    return "utf-8"


def _feed(p: _Page, text: str, final: bool = False) -> bool:
    """A piece of the page into the parser. False: parsing the foreign markup broke; what was not parsed is lost."""
    try:
        p.feed(text)
        if final:
            p.close()
    except Exception:      # noqa: BLE001 — parsing foreign markup
        return False
    return True


def sniff(body: bytes) -> str | None:
    """Picture format by the file signature: JPEG, PNG, WEBP, GIF or None."""
    if body.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "WEBP"
    if body[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    return None


def jpeg_end(body: bytes) -> int:
    """Where the main JPEG picture ends: right after its EOI marker. Segments are skipped by their lengths,
    scan data up to the next marker, so the EOI of an EXIF thumbnail and FF D9 pairs inside segments
    do not mislead it. Something else may follow the end: Motion Photo video, MPF second pictures. A file
    without a clear end gives its whole length."""
    n, i = len(body), 2
    while i + 1 < n:
        if body[i] != 0xFF:
            return n
        m = body[i + 1]
        if m == 0xFF:                     # fill byte before a marker
            i += 1
            continue
        if m == 0xD9:
            return i + 2
        if 0xD0 <= m <= 0xD7 or m in (0x01, 0xD8):
            i += 2
            continue
        if i + 4 > n:
            return n
        i += 2 + int.from_bytes(body[i + 2:i + 4], "big")
        if m != 0xDA:
            continue
        while True:                       # scan data: FF 00 and RSTn inside, any other marker ends it
            i = body.find(b"\xff", i)
            if i < 0 or i + 1 >= n:
                return n
            nxt = body[i + 1]
            if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:
                i += 2
                continue
            break
    return n


def shrink(body: bytes, width: int, source: tuple[int, int] | str | None = None) -> bytes:
    """Picture -> JPEG up to width wide (up to 2·width high), RGB, no metadata. The size in pixels
    is checked from the file header before decoding (MAX_PIXELS); the first frame is taken. source: the size of
    the site's full-size photo, noted in the JPEG comment for the card (source_of); OWN notes this picture's own
    size; None notes nothing."""
    from PIL import Image, ImageOps

    fmt = sniff(body)
    if fmt is None:
        raise PhotoError("photo_not_image")
    if fmt == "JPEG" and body.count(b"\xff\xda", 0, jpeg_end(body)) > MAX_SCANS:
        raise PhotoError("photo_bad_image")
    try:
        with Image.open(io.BytesIO(body), formats=(fmt,)) as src:
            w, h = src.size
            if w * h > (MAX_PIXELS if fmt == "JPEG" else MAX_PIXELS_OTHER):
                raise PhotoError("photo_too_many_pixels")
            if min(w, h) < MIN_SIDE:
                raise PhotoError("photo_too_small")
            if fmt == "JPEG":
                src.draft("RGB", (width, width))     # JPEG is decoded already downscaled, but not narrower than width
            src.seek(0)
            src.load()
            orientation = src.getexif().get(ORIENTATION)
            im = ImageOps.exif_transpose(src)
            if orientation in QUARTER_TURNS:           # the source size is noted as the picture is shown
                w, h = h, w
            if im.mode in GREY_16:
                # 16-bit grey (archive scans): RGB would clip every value above 255 to white
                im = im.convert("I").point(lambda v: v / 256).convert("L")
            if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
                im = im.convert("RGBA")
                bg = Image.new("RGB", im.size, (255, 255, 255))
                bg.paste(im, mask=im.getchannel("A"))
                im = bg
            else:
                im = im.convert("RGB")
            im.thumbnail((width, 2 * width), Image.Resampling.LANCZOS)
            # Metadata is not carried over: Pillow writes exif, icc and xmp only if they are passed, but it takes
            # the JPEG comment (COM marker) from im.info on its own (Pillow 13), so info is cleared. The only
            # comment is this service's own note of the source size.
            im.info.clear()
            note = (w, h) if source == OWN else source
            extra = {"comment": b"%s%dx%d" % (SOURCE_NOTE, *note)} if isinstance(note, tuple) else {}
            out = io.BytesIO()
            im.save(out, "JPEG", quality=QUALITY, optimize=True, **extra)
            return out.getvalue()
    except PhotoError:
        raise
    except Image.DecompressionBombError:          # Pillow itself refused while reading the header
        raise PhotoError("photo_too_many_pixels") from None
    except Exception:      # noqa: BLE001 — foreign file: bad EXIF gives struct.error, TypeError; bad WebP EOFError
        raise PhotoError("photo_bad_image") from None


ORIENTATION = 0x0112                # EXIF tag of the camera's turn
QUARTER_TURNS = (5, 6, 7, 8)        # Orientation values that turn the picture by 90 degrees
GREY_16 = ("I;16", "I;16B", "I;16L", "I")
SOURCE_NOTE = b"source "
SOURCE_RE = re.compile(rb"source ([1-9][0-9]{0,5})x([1-9][0-9]{0,5})")


def source_of(path) -> tuple[int, int] | None:
    """The source size a picture notes (shrink, source), or None: the JPEG comment among the first markers."""
    try:
        with open(path, "rb") as f:
            head = f.read(512)
    except (OSError, TypeError):
        return None
    if not head.startswith(b"\xff\xd8"):
        return None
    i = 2
    while i + 4 <= len(head) and head[i] == 0xFF and head[i + 1] not in (0xDA, 0xD9):
        n = int.from_bytes(head[i + 2:i + 4], "big")
        if head[i + 1] == 0xFE:
            m = SOURCE_RE.fullmatch(head[i + 4:i + 2 + n])
            return (int(m.group(1)), int(m.group(2))) if m else None
        i += 2 + n
    return None


def inspect(body: bytes) -> tuple[str, int, int]:
    """Format and size of a full-size photo without decoding it: the format from the file signature (JPEG, PNG or
    TIFF; a WebP or GIF is photo_wrong_type), the size from the header (ORIGINAL_PIXELS, ORIGINAL_SIDE, MIN_SIDE)."""
    from PIL import Image

    fmt = sniff(body) or ("TIFF" if body[:4] in TIFF_MAGIC else None)
    if fmt is None:
        raise PhotoError("photo_not_image")
    if fmt not in ORIGINAL_TYPES:
        raise PhotoError("photo_wrong_type")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(body), formats=(fmt,)) as im:
                w, h = im.size
    except Image.DecompressionBombError:          # Pillow itself refused while reading the header
        raise PhotoError("photo_too_many_pixels") from None
    except Exception:      # noqa: BLE001 — foreign file: a broken header gives various errors
        raise PhotoError("photo_bad_image") from None
    if w * h > ORIGINAL_PIXELS or max(w, h) > ORIGINAL_SIDE:
        raise PhotoError("photo_too_many_pixels")
    if min(w, h) < MIN_SIDE:
        raise PhotoError("photo_too_small")
    return fmt, w, h


# --- requests -----------------------------------------------------------------------------------

class Photos:
    """Fetches the photo picture from the card link, and a video cover for the downloader or a Commons preview for
    the bridge sheet (image). transport (a request to a checked IP) and dns (the DNS query only; the IP check stays
    in resolve) can be replaced by the caller. gaps: own seconds between requests for some hosts (over SLOW_HOSTS
    and HOST_GAP); rest: seconds a host rests after a 429; user_agent: the User-Agent of every request."""

    def __init__(self, transport: Callable[..., Reply] | None = None, dns: Callable[[str], list[str]] | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 gaps: dict[str, float] | None = None, rest: float = HOST_REST, user_agent: str = USER_AGENT,
                 nara: bool = False):
        """nara: a US National Archives record gets the picture of its Commons copy (nara_api); only with Commons
        on ([commons] enabled), otherwise the server does not go to Commons for it."""
        self.transport = transport or pinned_open
        self.nara = nara
        self.dns = dns or lookup
        self.clock, self.sleep = clock, sleep
        self.gaps = {**SLOW_HOSTS, **(gaps or {})}
        self.rest_seconds = rest
        self.user_agent = user_agent
        self.lock = threading.Lock()
        self.last: dict[str, float] = {}          # host -> when it was last requested (clock)
        self.rest: dict[str, float] = {}          # host -> until when it is not requested (clock)
        self.dns_ok_at = -1e18                    # when DNS last gave an address (clock): the network is up

    def picture(self, url: str, width: int) -> bytes:
        """JPEG of the photo picture. PhotoError: no picture; code and host of the step that failed (for the log)."""
        deadline = self.clock() + JOB_DEADLINE
        where = None                              # checked address of the current step: its host goes to the log
        try:
            where = url = check(url)
            api = (nara_api(url, width) if self.nara else None) or commons_api(url, width) or source_api(url)
            if api is None and search_page(url):
                raise PhotoError("photo_search_page")
            source = OWN                          # a picture from the link or a page: its own size is the source's
            if api is not None:
                ref, where, data = self._api(*api, width, deadline)
                size = SOURCE_SIZES.get(api[1])
                source = size(data) if size else None
            else:
                reply, where = self._get(url, PAGE_ACCEPT, deadline)
                kind = self._type(reply)
                if kind not in PAGE_TYPES:
                    return self._image(reply, kind, width, source=source)
                ref = self._page(reply)
                if ref is None:
                    raise PhotoError("photo_no_image")
            reply, where = self._get(absolute(where, ref), IMAGE_ACCEPT, deadline)
            return self._image(reply, self._type(reply), width, source=source)
        except PhotoError as e:
            if e.host is None and where is not None:
                e.host = urlsplit(where).hostname
            raise

    def original(self, url: str) -> Original:
        """The largest version of the photo the site gives without a login (the module's "Full-size photo"), as
        the site gave it. PhotoError: none passes; code and host of the step that failed."""
        deadline = self.clock() + ORIGINAL_DEADLINE
        where = None
        try:
            where = url = check(url)
            api = (nara_api(url, RENDITION_WIDTH) if self.nara else None) or commons_api(url, RENDITION_WIDTH) \
                or source_api(url)
            if api is None and search_page(url):
                raise PhotoError("photo_search_page")
            if api is not None:
                files = ORIGINALS[api[1]]
                refs, where, _ = self._api(api[0], lambda data, _: files(data), RENDITION_WIDTH, deadline)
            else:
                reply, where = self._get(url, ORIGINAL_PAGE_ACCEPT, deadline, ORIGINAL_TIMEOUT)
                kind = self._type(reply)
                if kind not in PAGE_TYPES:
                    return self._original(reply, kind)
                ref = self._page(reply)
                if ref is None:
                    raise PhotoError("photo_no_image")
                refs = [ref]
            base, failed = where, None
            for ref in refs[:ORIGINAL_TRIES]:
                where = base
                try:
                    reply, where = self._get(absolute(base, ref), ORIGINAL_ACCEPT, deadline, ORIGINAL_TIMEOUT)
                    return self._original(reply, self._type(reply))
                except PhotoError as e:
                    if e.code not in TRY_NEXT or (e.code == "photo_http" and e.status == 429):
                        raise
                    if e.host is None:
                        e.host = urlsplit(where).hostname
                    failed = e
            raise failed
        except PhotoError as e:
            if e.host is None and where is not None:
                e.host = urlsplit(where).hostname
            raise

    def _original(self, reply: Reply, kind: str) -> Original:
        if kind not in ORIGINAL_CONTENT:
            reply.close()
            raise PhotoError("photo_not_image")
        body = self._read(reply, ORIGINAL_MAX)
        return Original(body, *inspect(body))

    def image(self, url: str, width: int, limit: int = IMAGE_MAX, seconds: float = JOB_DEADLINE,
              hosts: tuple[str, ...] | None = None) -> bytes:
        """JPEG of a picture by its own address, such as a video cover from a yt-dlp answer: the same address,
        DNS and redirect checks as picture(), but a page is not searched for a picture. At most limit bytes,
        within seconds. hosts: every address, redirects included, must be on one of them (photo_bad_url otherwise).
        PhotoError: no picture."""
        reply, _ = self._get(url, IMAGE_ACCEPT, self.clock() + seconds, hosts=hosts)
        return self._image(reply, self._type(reply), width, limit)

    def _image(self, reply: Reply, kind: str, width: int, limit: int = IMAGE_MAX, *,
               source: tuple[int, int] | str | None = None) -> bytes:
        if kind not in IMAGE_TYPES:
            reply.close()
            raise PhotoError("photo_not_image")
        return shrink(self._read(reply, limit), width, source)

    def _api(self, url: str, pick: Callable[[object, int], object], width: int, deadline: float) -> tuple[object, str, object]:
        """What pick finds in the site's official JSON (the picture address; for a full-size press the list of
        files), the address of that JSON and the JSON itself. An HTML
        response instead of JSON (that is how loc.gov asks for a challenge under load), a 403 or a non-200 page
        response other than 404 and 410: no requests to this host for HOST_REST (a 5xx page: SERVER_ERROR_REST); the
        next cards of the same site wait instead of failing. A 404 or 410 page is one missing item: the other cards of
        the site go on."""
        try:
            reply, where = self._get(url, JSON_ACCEPT, deadline)
        except PhotoError as e:
            if e.code == "photo_http" and e.host and (e.status == 403 or (e.page and e.status not in (404, 410))):
                self._rest(e.host, SERVER_ERROR_REST if e.page and (e.status or 0) >= 500 else None)
            raise
        host = urlsplit(where).hostname
        try:
            kind = self._type(reply)
            if kind != "application/json" and not kind.endswith("+json"):
                reply.close()
                if kind in PAGE_TYPES:
                    self._rest(host)
                raise PhotoError("photo_not_json")
            body = self._read(reply, JSON_MAX)
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):
                raise PhotoError("photo_bad_json") from None
            try:
                ref = pick(data, width)
            except PhotoError as e:
                if e.code != "photo_busy":
                    raise
                # The site's search is busy: the host rests, this card and the next ones wait in the queue.
                self._rest(host, NARA_BUSY_REST)
                raise PhotoError("photo_rest", host, wait=NARA_BUSY_REST) from None
            if not ref:
                raise PhotoError("photo_no_image")
        except PhotoError as e:
            if e.host is None:
                e.host = host
            raise
        return ref, where, data

    def _asked(self, reply: Reply) -> float | None:
        """How long a 429 asks to wait (Retry-After in seconds), within REST_MIN and this client's rest; None (the
        whole rest) without a number. Wikimedia asks for seconds: an hour would leave every card of its photos
        waiting after one busy minute."""
        try:
            wait = float(reply.headers.get("retry-after", "").strip())
        except ValueError:
            return None
        return min(max(wait, REST_MIN), self.rest_seconds) if wait == wait else None

    @staticmethod
    def _type(reply: Reply) -> str:
        enc = reply.headers.get("content-encoding", "").strip().lower()
        if enc not in ("", "identity"):
            reply.close()
            raise PhotoError("photo_encoded")
        return Photos._kind(reply)

    @staticmethod
    def _kind(reply: Reply) -> str:
        return reply.headers.get("content-type", "").split(";", 1)[0].strip().lower()

    def _rest(self, host: str, seconds: float | None = None) -> None:
        with self.lock:
            self.rest[host] = self.clock() + (self.rest_seconds if seconds is None else seconds)

    def _resting(self, host: str) -> None:
        """The host is resting (after a 429, or a 403 or a challenge from site JSON): photo_rest with the time left,
        without DNS or a request."""
        with self.lock:
            now = self.clock()
            for h in [h for h, t in self.rest.items() if t <= now]:
                del self.rest[h]
            if host in self.rest:
                raise PhotoError("photo_rest", host, wait=self.rest[host] - now)

    def _pace(self, host: str) -> None:
        """At most once per HOST_GAP seconds to one host (SLOW_HOSTS and gaps have their own)."""
        with self.lock:
            now = self.clock()
            longest = max(HOST_GAP, *self.gaps.values())
            for h in [h for h, t in self.last.items() if now - t > longest]:
                del self.last[h]
            wait = self.last.get(host, -1e18) + self.gaps.get(host, HOST_GAP) - now
        if wait > 0:
            self.sleep(wait)
        with self.lock:
            self.last[host] = self.clock()

    def _resolve(self, host: str) -> list[str]:
        """resolve, remembering that the network is up. "No such name" (photo_dns, final) only if another name
        resolved within DNS_OK_SECONDS; otherwise photo_dns_down (try later): without a network macOS answers
        with the same EAI_NONAME, and working links must not turn into "no such site"."""
        try:
            ips = resolve(host, self.dns)
        except PhotoError as e:
            if e.code == "photo_dns" and self.clock() - self.dns_ok_at > DNS_OK_SECONDS:
                raise PhotoError("photo_dns_down") from None
            raise
        with self.lock:
            self.dns_ok_at = self.clock()
        return ips

    def _get(self, url: str, accept: str, deadline: float, timeout: float = TIMEOUT,
             hosts: tuple[str, ...] | None = None) -> tuple[Reply, str]:
        """GET with manual redirects: every address goes through check and resolve. Returns the 200 response
        and its address. Every failure carries the host of its step; photo_http also has the response code and
        whether it was a page; after a 429 the host rests for rest seconds, a resting host gives photo_rest before DNS.
        timeout: for one request with its body. hosts: when given, an address on another host is refused before any
        request (photo_bad_url)."""
        url = check(url)
        for hop in range(REDIRECTS + 1):
            host = urlsplit(url).hostname
            try:
                if hosts is not None and host not in hosts:
                    raise PhotoError("photo_bad_url")
                if deadline - self.clock() <= 0:
                    raise PhotoError("photo_timeout")
                self._resting(host)                   # before DNS: a resting host does not even get a DNS query
                ips = self._resolve(host)
                self._pace(host)
                left = deadline - self.clock()
                if left <= 0:
                    raise PhotoError("photo_timeout")
                agent = NAMED_USER_AGENT if host in NAMED_HOSTS else self.user_agent
                headers = {"User-Agent": agent, "Accept": accept, "Connection": "close"}
                try:
                    reply = self.transport(url, ips, headers, min(timeout, left))
                except PhotoError:
                    raise
                except TimeoutError:
                    raise PhotoError("photo_timeout") from None
                except (OSError, http.client.HTTPException, ValueError):
                    raise PhotoError("photo_network") from None
                if reply.status in REDIRECT_CODES:
                    loc = reply.headers.get("location")
                    reply.close()
                    if hop == REDIRECTS:
                        raise PhotoError("photo_redirects")
                    if not loc:
                        raise PhotoError("photo_http", status=reply.status)
                    url = absolute(url, loc)
                    continue
                if reply.status != 200:
                    reply.close()
                    if reply.status == 429:
                        self._rest(host, self._asked(reply))
                    e = PhotoError("photo_http", status=reply.status)
                    e.page = self._kind(reply) in PAGE_TYPES
                    raise e
            except PhotoError as e:
                if e.host is None:
                    e.host = host
                raise
            return reply, url
        raise PhotoError("photo_redirects")          # never reached: the loop ends with return or raise

    def _page(self, reply: Reply) -> str | None:
        """The picture address from the page (not checked yet) or None. The page is parsed as it is read:
        up to </head> or <body>; once a tag is found in <head>, reading stops. If not, reading goes on until
        a JSON-LD block with a picture turns up, but no more than PAGE_READ bytes in total."""
        p = _Page()
        dec = codecs.getincrementaldecoder(charset_of(reply.headers.get("content-type", "")))(errors="replace")
        total = 0
        try:
            for chunk in reply.chunks:
                chunk = chunk[:PAGE_READ - total]
                total += len(chunk)
                if not _feed(p, dec.decode(chunk)) or (p.head_done and p.best() is not None) or total >= PAGE_READ:
                    break
        except PhotoError:
            raise
        except TimeoutError:
            raise PhotoError("photo_timeout") from None
        except UnicodeError:            # a text codec that does not support errors="replace" (idna)
            raise PhotoError("photo_no_image") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise PhotoError("photo_network") from None
        finally:
            _close(reply)
        try:
            _feed(p, dec.decode(b"", final=True), final=True)
        except UnicodeError:
            raise PhotoError("photo_no_image") from None
        return p.best()

    @staticmethod
    def _read(reply: Reply, limit: int) -> bytes:
        """The whole response body (picture, JSON): more than limit gives photo_too_big (a larger declared length
        gives it without reading), shorter than the declared length gives photo_network."""
        try:
            declared = int(reply.headers["content-length"])
        except (KeyError, ValueError):
            declared = None
        if declared is not None and declared > limit:
            reply.close()
            raise PhotoError("photo_too_big")
        parts: list[bytes] = []
        total = 0
        try:
            for chunk in reply.chunks:
                if total + len(chunk) > limit:
                    raise PhotoError("photo_too_big")
                parts.append(chunk)
                total += len(chunk)
        except PhotoError:
            raise
        except TimeoutError:
            raise PhotoError("photo_timeout") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise PhotoError("photo_network") from None
        finally:
            _close(reply)
        if declared is not None and total != declared:
            raise PhotoError("photo_network")
        return b"".join(parts)


def _close(reply: Reply) -> None:
    try:
        reply.close()
    except Exception:      # noqa: BLE001 — closing a foreign connection does not matter for the result
        pass
