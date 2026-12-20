"""Download tab: a downloader of videos by link on top of the installed yt-dlp.

The user pastes a link, picks a preset, a height, a segment and a folder, and the server downloads in the background.
No cutting and nothing is added to the library. yt-dlp, ffmpeg and ffprobe come from Homebrew; the project has no
copies of its own.

How it works:
- Link details (probe): yt-dlp -J in a separate process. The answer is kept in memory for PROBE_SECONDS; the
  download uses the same answer (--load-info-json), so yt-dlp does not parse the page a second time and downloads
  from the addresses the server has already checked. The saved answer leaves out the page address (webpage_url,
  original_url): when a download from it fails, yt-dlp would read the page again and use an answer nobody checked,
  so the download fails instead (download_answer). The video's thumbnail is fetched by the server itself once the
  answer has passed the checks (fetch_thumb).
- Presets (PRESETS): edit is H.264 and AAC in MP4: the site's H.264 as is, any other codec converted to H.264
  (ProRes for a frame larger than 4K); best is the best the site gives: H.264 or HEVC is kept as is, while VP9, AV1
  and anything else Premiere will not open is converted by ffmpeg into what the user picked (CONVERT_TARGETS): h264
  is H.264 in MP4 with AAC sound, a small file; prores is ProRes 422 in MOV with PCM sound, a file several times
  larger; audio is WAV or M4A. The best tile is shown only when the best is above H.264 (a larger frame or a higher
  frame rate).
- Conversion target (convert_to). H.264: the hardware h264_videotoolbox first, libx264 if it fails; the bitrate
  follows the frame size and frame rate (h264_bitrate), High profile, 8 bit 4:2:0. For a frame larger than 4K the
  H.264 target is not offered. A request or history record without convert_to is read as prores (DEFAULT_TARGET).
- HDR is not kept: of two streams with the same height and frame rate the SDR one is taken, and a downloaded file
  that is HDR all the same (PQ or HLG, in any preset) is converted to ordinary BT.709 by the conversion the cuts use
  (server/hdr.py): into convert_to for best, into H.264 for edit.
- A batch of links: split_links() splits the pasted text into links (up to MAX_LINKS, repeats are merged), details
  are fetched for each link separately, with a PROBE_GAP pause between probes of the same site.
- Queue: no more than [downloader] max_jobs downloads at once, the rest wait. Each download goes into a temporary
  hidden folder .shotlib-<number> inside the chosen folder; the finished file is moved next to it under a free name
  (an existing file is never overwritten), and the temporary folder is removed. Cancel, the time limit, the size
  limit and a stall (no output for stall_seconds) stop the process together with its children (ffmpeg) and remove
  the temporary folder.
- Next to the file, <name>.json records the origin: link, title, author, site, date, preset, format, sha256. The
  download history and the recent folders: data/downloads/history.json and state.json.
- A history file moved after the download (into a subfolder of the films folder, say) is found again by its name and
  size (find_moved) and the record keeps the new path, so Finder and the AE and PR buttons go on working.
- The yt-dlp version is shown in the Settings tab; once a day when the Download tab opens, and on a button press in
  the Settings tab, the server asks Homebrew for the latest version (formulae.brew.sh, one request). Update on a
  button press: brew upgrade yt-dlp, with its output shown in the Settings tab. Without the button it updates only
  with [downloader] auto_update = true.

Security:
- yt-dlp, ffmpeg, ffprobe, brew and osascript are called with an argument list, without a shell; the link comes
  after "--"; the browser sends only the probe number, preset, conversion target, height, audio format, segment
  and folder, no yt-dlp options;
- the link is http(s) only, with no login in the address, up to MAX_URL characters, without spaces or control
  characters;
- addresses of this computer and the local network are refused (host_addresses: local names such as localhost and
  .local, loopback, private and CGNAT networks, link-local, multicast, reserved and unspecified addresses, IPv6 ULA,
  IPv4 inside IPv6), and a name counts as local if any of its IPs is:
  - in the link itself (check_link);
  - in every address of the yt-dlp answer: formats, manifests, fragments, thumbnails and the formats yt-dlp picked
    (answer_hosts); such an answer is rejected as a whole;
  - in every connection yt-dlp makes while it reads the page and downloads, redirects and names resolved again
    included: each yt-dlp run goes through its own proxy (server/publicproxy.py), which resolves the name itself,
    refuses non-public IPs and connects only to an IP it has checked. When yt-dlp hands the download to ffmpeg, it
    passes the proxy on (http_proxy); no_proxy is removed from their environment. yt-dlp cannot open websocket
    connections through such a proxy, so they fail instead of going around it;
  - formats with protocols that connect around the proxy (rtmp, rtsp, mms, websocket) are dropped from the answer
    (HTTP_PROTOCOLS), so yt-dlp cannot pick them;
  - the download reads only that checked answer: it has no page address, so a failed download does not make yt-dlp
    read the page again and pick from an answer nobody checked (download_answer);
  - the thumbnail goes through the photo fetcher (server/photos.py, Photos.image): https only, every redirect and
    every IP checked, the connection made to the checked IP;
- --ignore-config and --no-plugin-dirs: the user's yt-dlp settings and plugins are not read; no browser cookies are
  read; the one cookie used is the user's Vimeo cookie, for a Vimeo video that asked for a sign-in, as a copy in a
  0700 folder in data/downloads (COOKIE_PREFIX); the yt-dlp cache is in data/downloads/cache;
- destination folder: only from the list that the system folder picker fills; not the films folder and not the
  service data folder; the file path is built by the server.

The Claude bridge:
- downloads a YouTube or Vimeo video or an Internet Archive film by its number or identifier (probe_video): the
  address is built here from a fixed host (bridge_url), never taken from the request; then the download goes
  through the same probe, queue and history as a link pasted into the Download tab;
- puts a link to any other site only into a list (add_pending), with the checks of the Download tab's box and no DNS
  request; the server opens such a link (probe) only after the Download tab takes the list when it opens
  (take_pending), and only the user's Download button downloads it.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
import weakref
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urljoin, urlsplit

from . import hdr
from . import nasa
from . import vimeocookie as vc
from .config import drive_offline
from .export import EVEN_FRAME
from .text import clean
from .archive import CONTROL_RE, SITE, USER_AGENT, brew_program, urllib_transport
from .messages import message
from .publicproxy import PublicProxy

log = logging.getLogger("server.downloader")

PRESETS = ("edit", "best", "audio")
CONVERT_TARGETS = ("h264", "prores")    # what best converts into what Premiere will not open
DEFAULT_TARGET = "prores"               # a request or history record without convert_to
TARGET_FILES = {"h264": "h264.mp4", "prores": "prores.mov"}     # result file name in the temporary folder
HEIGHTS = (2160, 1440, 1080, 720)          # 0 means the best there is
AUDIO_FORMATS = ("wav", "m4a")
# Files downloaded from any site are read by ffmpeg and ffprobe only as files (no network) and only in the formats
# yt-dlp gives them in. The names are ffmpeg demuxers: mov (MP4, MOV, M4V, M4A, 3GP), matroska and webm (MKV, WebM),
# ogg (OGV and OGG from archive.org, Opus), flv, avi, mpegts (TS), mpeg (MPG, VOB), asf (WMV), dv and mxf (archive
# sources), and for sound wav, aiff, mp3, aac and flac. No hls, dash or concat: a file that pretends to be a video
# but is really a playlist cannot make ffmpeg splice other files of this Mac into the result (server/music.py does
# the same). ffmpeg and ffprobe will not open a file in another format: the download ends with its own error
# (dl_convert_format, with advice to take For editing), not with someone else's content.
DEMUXERS = "mov,matroska,webm,ogg,flv,avi,mpegts,mpeg,asf,dv,mxf,wav,aiff,mp3,aac,flac"
INPUT_GUARD = ("-protocol_whitelist", "file", "-format_whitelist", DEMUXERS)
NOT_LISTED = "not on whitelist"     # this is how ffmpeg refuses a file in a format outside the list
FF_TAIL = 5                         # lines of the ffmpeg error written to the log when a conversion fails
MAX_URL = 2000
PROBE_SECONDS = 30 * 60      # how long link details live
PROBE_TIMEOUT = 90           # seconds for yt-dlp -J
MAX_PROBES = 2               # link probes at once
MAX_INFO_JSON = 40_000_000   # bytes in the yt-dlp -J answer
MAX_THUMB = 3_000_000        # bytes of the thumbnail as the site gives it
THUMB_WIDTH = 1280           # pixels: the thumbnail is kept as a JPEG up to this wide
THUMB_TRIES = 3              # thumbnails tried in order of preference: the largest one is often missing
THUMB_SECONDS = 15.0         # for the thumbnail, all tries together
# Format protocols whose requests go through yt-dlp's own HTTP code or ffmpeg's http and https, and so through the
# proxy. Formats with other protocols (rtmp, rtsp, mms, websocket_frag) are dropped from the answer.
HTTP_PROTOCOLS = ("https", "http", "m3u8_native", "m3u8", "http_dash_segments", "http_dash_segments_generator",
                  "f4m", "ism", "mhtml")
# Removed from the environment of yt-dlp: ffmpeg would connect directly to the hosts listed there.
NO_PROXY_ENV = {"no_proxy": None, "NO_PROXY": None}
MAX_QUEUE = 20               # downloads queued and running
MAX_HISTORY = 200
LIST_HISTORY = 60            # history records the Download tab shows
MAX_FOLDERS = 8
# Moved history files are looked for at most this often (seconds): the Download tab asks every second while
# something downloads, and a walk of the films folder each time would be wasted.
MOVED_EVERY = 60.0
MAX_LINKS = 30               # links per paste
# Link details kept in memory: two full pastes. A yt-dlp answer can be up to MAX_INFO_JSON, so without a count limit
# thirty links to a site with huge answers would take gigabytes; the oldest go first.
PROBES_KEPT = 2 * MAX_LINKS
PROBE_GAP = 1.5              # seconds between probes of the same site, so that the site does not limit the rate
MAX_CHAPTERS = 100
FORMAT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
UPDATE_HOST = "formulae.brew.sh"
UPDATE_URL = f"https://{UPDATE_HOST}/api/formula/yt-dlp.json"
UPDATE_EVERY = 24 * 3600
BREW_TIMEOUT = 15 * 60
DIALOG_TIMEOUT = 10 * 60
WORK_PREFIX = ".shotlib-"
# A run with the Vimeo cookie gets its own 0700 folder in data/downloads for the cookie copy, never one inside
# the user's download folder, which may be synced to a cloud
COOKIE_PREFIX = "cookie-"
JOB_RE = re.compile(r"[0-9a-f]{12}")
# A stream of a video and sound pair as yt-dlp names it before merging: media.f<format id>.<ext>.
PAIR_PART_RE = re.compile(r"media\.f[A-Za-z0-9][A-Za-z0-9_.-]*\.[A-Za-z0-9]+")
ID_RE = re.compile(r"[0-9a-f]{16}")
THUMB_RE = re.compile(r"[0-9a-f]{12,16}\.jpg")
# yt-dlp prints the month and day of its version with leading zeros, Homebrew names the same release without them:
# both forms are accepted, and newer compares them as numbers.
VERSION_RE = re.compile(r"\d{4}\.\d{1,2}\.\d{1,2}(\.\d+)?")
# ProRes 422 takes about 2.3 bits per frame pixel. The conversion time shown before a download assumes this many
# pixels per second for the VideoToolbox encoder on an Apple silicon Mac, set a little below its usual speed.
PRORES_BITS_PER_PIXEL = 2.3
PRORES_PIXELS_PER_SEC = 1.0e9
# H.264 as the conversion target. Bitrate for editing: 50 Mbit/s for 2160p30, then scaled by the frame size to
# the power of 0.75 and by the frame rate to the power of 0.5: 2160p60 gets 71, 1440p30 27, 1080p30 18, 1080p60 25,
# 720p30 10 Mbit/s. This is above what sites give (YouTube 4K: 15-25 Mbit/s in VP9 and AV1), so the second
# compression does not break up the picture in motion.
H264_BPS_2160P30 = 50e6
H264_MIN_BPS, H264_MAX_BPS = 2e6, 100e6
# A keyframe every 60 frames (1-2 s): without this h264_videotoolbox puts one every 12 frames and spends bitrate
# on them, while libx264 puts one every 250, and Premiere moves through the clip more slowly.
H264_GOP = 60
# A frame larger than 4096x2304 does not fit the H.264 levels up to 5.2: h264_videotoolbox refuses 7680x4320.
H264_MAX_PIXELS = 4096 * 2304
# The same for h264_videotoolbox, decoding of a VP9 or AV1 source included: set below its usual speed to leave
# a margin.
H264_PIXELS_PER_SEC = 0.6e9
# The HDR conversion (server/hdr.py, a 3D LUT on 16-bit RGB) slows either encoder down: the estimate uses this
# lower speed for an HDR source.
HDR_PIXELS_PER_SEC = 0.45e9
# For editing converts what is not H.264 (archive.org MPEG-4 Part 2, a codec the site did not name) only for Premiere:
# extra bits cannot add detail the source does not have, so its H.264 bitrate is at most EDIT_SOURCE_FACTOR times the
# source's (never under H264_MIN_BPS). Best quality keeps the full H264_BPS_2160P30 scale.
EDIT_SOURCE_FACTOR = 4
# The file's picture shape differs from the frame size the site names by more than this share: see shown_frame().
SHAPE_TOLERANCE = 0.1
# archive.org names the codec of its files only in the format name: "h.264", "h.264 HD", "h.264 IA".
IA_H264_RE = re.compile(r"h\.?264(?:\s.*)?", re.I)
# Sound for H.264: AAC from the site is copied as is; other sound (Opus, Vorbis) is encoded to AAC 256 kbit/s,
# where the second compression cannot be heard.
AAC_BPS = 256_000
WAV_BYTES_PER_SEC = 48000 * 2 * 2
# Zones of this computer and the home network: our own and those the photo link check refuses (links.LOCAL_ZONES).
LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".arpa", ".intranet", ".corp", ".home", ".test",
                  ".invalid")


class DownloadError(Exception):
    """An error shown to the user: a message code from messages.py, an HTTP status and parameters."""

    def __init__(self, status: int, code: str, **params):
        super().__init__(code)
        self.status, self.code, self.params = status, code, params


@dataclass
class Settings:
    """The [downloader] section of settings.toml."""
    enabled: bool = True
    ytdlp: str = ""               # path to yt-dlp; empty means Homebrew, then PATH
    max_jobs: int = 2
    max_minutes: int = 120        # one download including re-encoding
    max_gb: float = 50.0          # size limit of one download
    stall_seconds: int = 300      # after this long without output the process is stopped
    check_updates: bool = True    # once a day ask Homebrew for the latest yt-dlp version
    auto_update: bool = False     # install a new version without a button press

    KEYS = ("enabled", "ytdlp", "max_jobs", "max_minutes", "max_gb", "stall_seconds", "check_updates", "auto_update")

    @classmethod
    def from_toml(cls, t: dict) -> "Settings":
        unknown = set(t) - set(cls.KEYS)
        if unknown:
            raise ValueError(f"[downloader]: unknown keys {', '.join(sorted(unknown))}")
        s = cls()
        for k in ("enabled", "check_updates", "auto_update"):
            if k in t:
                if not isinstance(t[k], bool):
                    raise ValueError(f"[downloader] {k}: needs true or false, got {t[k]!r}")
                setattr(s, k, t[k])
        if "ytdlp" in t:
            if not isinstance(t["ytdlp"], str) or (t["ytdlp"] and not Path(t["ytdlp"]).expanduser().is_absolute()):
                raise ValueError("[downloader] ytdlp: needs the full path to yt-dlp or an empty string")
            s.ytdlp = str(Path(t["ytdlp"]).expanduser()) if t["ytdlp"] else ""
        for k, lo, hi in (("max_jobs", 1, 4), ("max_minutes", 1, 24 * 60), ("stall_seconds", 30, 3600)):
            if k in t:
                v = t[k]
                if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                    raise ValueError(f"[downloader] {k}: needs a whole number from {lo} to {hi}, got {v!r}")
                setattr(s, k, v)
        if "max_gb" in t:
            v = t["max_gb"]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.1 <= v <= 2000:
                raise ValueError(f"[downloader] max_gb: needs a number from 0.1 to 2000, got {v!r}")
            s.max_gb = float(v)
        return s


# --- link ------------------------------------------------------------------------------------------

def _local_ip(ip: str) -> bool:
    """An address of this computer, the local network or a special-purpose one. Uses the photo image rule, which
    is the stricter one (multicast addresses, NAT64 and 6to4 with a local IPv4 inside, CGNAT, site-local, reserved)."""
    from .photos import public_ip   # not at the top: photos imports the downloader itself, through links and youtube

    return not public_ip(ip)


def default_resolver(host: str) -> list[str]:
    try:
        return [x[4][0] for x in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]
    except (socket.gaierror, UnicodeError, OSError):
        raise DownloadError(502, "dl_no_network") from None


def host_addresses(host: str, resolve: Callable[[str], list[str]]) -> list[str] | None:
    """The IPs host leads to, all of them public, or None for this computer or the local network: by name, by IP
    notation and by where the name leads (a name with even one local IP, or with none, is local). resolve may raise
    for a name that does not resolve."""
    h = (host or "").strip(".").lower()
    if not h or h == "localhost" or h.endswith(LOCAL_SUFFIXES) or "." not in h and ":" not in h:
        return None
    try:
        ipaddress.ip_address(h.split("%")[0])
        return None if _local_ip(h) else [h.split("%")[0]]
    except ValueError:
        pass
    if re.fullmatch(r"(0x[0-9a-f]+|\d+)(\.(0x[0-9a-f]+|\d+)){0,3}", h):
        # 127.1, 0x7f.1, 2130706433: these also write the computer's address, and the system understands them
        try:
            ip = socket.inet_ntoa(socket.inet_aton(h))
        except OSError:
            return None
        return None if _local_ip(ip) else [ip]
    addrs = list(dict.fromkeys(str(a) for a in resolve(h)))
    return None if not addrs or any(_local_ip(a) for a in addrs) else addrs


def host_is_local(host: str, resolve: Callable[[str], list[str]]) -> bool:
    """An address of this computer or the local network (host_addresses)."""
    return host_addresses(host, resolve) is None


MIA_HOST = SITE.removeprefix("www.")


def mia_link(url: str) -> bool:
    """A movingimagearchive.com link: yt-dlp does not know this site; an archive clip is downloaded by its own
    button on the card in Archives."""
    try:
        host = (urlsplit(url).hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    return host == MIA_HOST or host.endswith("." + MIA_HOST)


def check_link(url, resolve: Callable[[str], list[str]] | None = default_resolver) -> str:
    """A link that can be given to yt-dlp, or DownloadError. resolve=None means no DNS request: only the link
    notation and addresses that are local by name or by IP notation."""
    if not isinstance(url, str):
        raise DownloadError(400, "dl_bad_link")
    url = url.strip()
    if not url or len(url) > MAX_URL or CONTROL_RE.search(url) or re.search(r"\s", url):
        raise DownloadError(400, "dl_bad_link")
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        raise DownloadError(400, "dl_bad_link") from None
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or "@" in u.netloc:
        raise DownloadError(400, "dl_bad_link")
    if port is not None and not 0 < port < 65536:
        raise DownloadError(400, "dl_bad_link")
    if host_is_local(u.hostname, resolve or (lambda h: ["93.184.216.34"])):
        raise DownloadError(400, "dl_local_link")
    return url


YT_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
TRAIL = ".,;:!?)]}>»\"'"
LEAD = "<([{«\"'"
# An address without http(s):// is taken only if it starts with "www." or leads to one of these sites:
# otherwise "file.mp4", "v2.0" and "Mr.Smith" from the pasted text would become links
BARE_SITES = ("youtube.com", "youtu.be", "vimeo.com", "archive.org", "dailymotion.com", "twitch.tv",
              "x.com", "twitter.com", "instagram.com", "tiktok.com", "facebook.com", "fb.watch", "images.nasa.gov")


def _trim(tok: str) -> str:
    """Characters around a link in text: quotes, brackets, a full stop at the end of a sentence. A closing bracket
    that has a pair inside the link (.../wiki/Foo_(film)) stays."""
    tok = tok.strip(LEAD)
    while tok and tok[-1] in TRAIL:
        pair = {")": "(", "]": "["}.get(tok[-1])
        if pair and tok.count(pair) >= tok.count(tok[-1]):
            break
        tok = tok[:-1]
    return tok


def _bare_link(low: str) -> bool:
    m = re.match(r"(www\.)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)(:\d+)?(/\S*)?$", low)
    if not m or re.fullmatch(r"[\d.]+", low):
        return False
    host = m.group(2)
    return bool(m.group(1)) or any(host == s or host.endswith("." + s) for s in BARE_SITES)


def link_key(url: str) -> str:
    """One key for different spellings of one link: youtu.be/ID, youtube.com/watch?v=ID&t=1, m.youtube.com,
    /shorts/ID; vimeo.com/ID and player.vimeo.com/video/ID; for other sites the address without "www.", the anchor
    and the trailing slash."""
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    for pre in ("www.", "m.", "music."):
        if host.startswith(pre):
            host = host[len(pre):]
    path = u.path or "/"
    if host in ("youtube.com", "youtube-nocookie.com", "youtu.be"):
        vid = None
        if host == "youtu.be":
            vid = path.strip("/").split("/")[0]
        elif path == "/watch":
            q = dict(x.split("=", 1) for x in u.query.split("&") if "=" in x)
            vid = q.get("v")
        else:
            m = re.match(r"/(?:shorts|embed|live|v)/([^/?#]+)", path)
            vid = m.group(1) if m else None
        if vid and YT_ID_RE.fullmatch(vid):
            return f"youtube:{vid}"
    if host in ("vimeo.com", "player.vimeo.com"):
        m = re.fullmatch(r"/(?:video/)?(\d{4,12})(?:/.*)?", path)
        if m:
            return f"vimeo:{m.group(1)}"
    path = path.rstrip("/") or "/"
    return f"{host}{':' + str(u.port) if u.port else ''}{path}{'?' + u.query if u.query else ''}"


def split_links(text) -> dict:
    """Pasted text -> links in order: {"items": [{"url", "key"} | {"text", "error"}], "dups", "over", "ignored"}.
    Splits on spaces and line breaks; words that do not look like an address are skipped (ignored); an address
    without http(s):// gets https:// if it starts with "www." or leads to a site from BARE_SITES; repeats are merged
    (dups); no more than MAX_LINKS are taken (over). A bad link becomes an entry with an error and does not get in
    the way of the others. DNS is not asked here."""
    if not isinstance(text, str):
        raise DownloadError(400, "dl_bad_link")
    items, seen = [], set()
    dups = over = ignored = 0
    for tok in text[:200_000].split():
        tok = _trim(tok)
        if not tok:
            continue
        low = tok.lower()
        if "://" in low:
            cand = tok
        elif _bare_link(low):
            cand = "https://" + tok
        elif low.startswith(("javascript:", "data:", "file:", "mailto:")):
            cand = tok
        else:
            ignored += 1
            continue
        try:
            url = check_link(cand, None)
            key = link_key(url)
            entry = {"url": url, "key": key}
        except DownloadError as e:
            key, entry = "bad:" + cand, {"text": clean(cand, 120), "error": e.code}
        if key in seen:
            dups += 1
            continue
        seen.add(key)
        if len(items) >= MAX_LINKS:
            over += 1
            continue
        items.append(entry)
    return {"items": items, "dups": dups, "over": over, "ignored": ignored}


# The bridge names a video by its number and an Internet Archive film by its identifier: the address is built
# from these fixed hosts. A vimeo.com address goes through the player and, if Vimeo asks for a sign-in, through the
# user's Vimeo cookie, as a pasted link does (probe).
BRIDGE_SOURCES = {
    "youtube": (YT_ID_RE, "https://www.youtube.com/watch?v={}"),
    "vimeo": (re.compile(r"[1-9][0-9]{0,11}"), "https://vimeo.com/{}"),
    "ia": (re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"), "https://archive.org/details/{}"),
}                            # and nasa, by its NASA number (nasa.ident)
MAX_PENDING = MAX_LINKS      # links the bridge put into the Download tab's list and the tab has not taken yet


def _listed_link(u) -> bool:
    """A link of the list read back from state.json passes the box's checks again: the file is not trusted."""
    try:
        return isinstance(u, str) and check_link(u, None) == u
    except DownloadError:
        return False


def bridge_url(source, video) -> str:
    if source == nasa.SOURCE:
        if nasa.ident(video) is None:
            raise DownloadError(400, "bad_param", field="video")
        return nasa.details_url(video)
    rule = BRIDGE_SOURCES.get(source) if isinstance(source, str) else None
    if rule is None:
        raise DownloadError(400, "bad_param", field="source")
    if not isinstance(video, str) or not rule[0].fullmatch(video):
        raise DownloadError(400, "bad_param", field="video")
    return rule[1].format(video)


def site_of(url: str) -> str:
    """The site for the pause between probes: youtu.be and youtube.com are one site."""
    host = (urlsplit(url).hostname or "").lower()
    if host == "youtu.be" or host.endswith("youtube.com"):
        return "youtube.com"
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


# Video links of vimeo.com: the video itself (a private link's code after it), and a video in a channel, group,
# showcase or album
VIMEO_PATHS = (
    re.compile(r"/([1-9][0-9]{0,11})(?:/([0-9a-f]{6,20}))?/?"),
    re.compile(r"/channels/[A-Za-z0-9_-]{1,64}/([1-9][0-9]{0,11})/?"),
    re.compile(r"/groups/[A-Za-z0-9_-]{1,64}/videos/([1-9][0-9]{0,11})/?"),
    re.compile(r"/(?:album|showcase)/[0-9]{1,12}/video/([1-9][0-9]{0,11})/?"),
)


def vimeo_video(url: str) -> tuple[str, str | None] | None:
    """The number and the private link's code (or None) of a Vimeo video link: vimeo.com/<number>[/<code>], a video
    in a channel, group, showcase or album (VIMEO_PATHS), or player.vimeo.com/video/<number>[?h=<code>]."""
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if host in ("vimeo.com", "www.vimeo.com"):
        for rule in VIMEO_PATHS:
            m = rule.fullmatch(u.path)
            if m:
                return m.group(1), (m.group(2) if m.lastindex and m.lastindex > 1 else None)
    elif host == "player.vimeo.com":
        m = re.fullmatch(r"/video/([1-9][0-9]{0,11})/?", u.path)
        q = re.fullmatch(r"h=([0-9a-f]{6,20})", u.query or "")
        if m:
            return m.group(1), (q.group(1) if q else None)
    return None


def vimeo_player(url: str) -> str | None:
    """The player address of a vimeo.com video link (a private link's code goes as ?h=), or None. The probe goes
    there at once, as frames do (frames.page_url): yt-dlp reads the vimeo.com page only with an account (its web
    client, "only works when logged-in"), while the player serves a video that is open to it without one."""
    if (urlsplit(url).hostname or "").lower() not in ("vimeo.com", "www.vimeo.com"):
        return None
    v = vimeo_video(url)
    return f"https://player.vimeo.com/video/{v[0]}" + (f"?h={v[1]}" if v[1] else "") if v else None


def vimeo_page(url: str) -> str | None:
    """The vimeo.com page of a Vimeo video link (vimeo_video, a private link's code kept), or None. Signed in with the
    user's Vimeo cookie, yt-dlp reads a video through this page."""
    v = vimeo_video(url)
    return f"https://vimeo.com/{v[0]}" + (f"/{v[1]}" if v[1] else "") if v else None


# --- parsing the yt-dlp answer ---------------------------------------------------------------------

# Vimeo serves some videos only under DRM: every HLS playlist the player gives lies under /playlist/drm/ (cbcs
# encryption). yt-dlp does not set has_drm for them (in a playlist it recognises only FairPlay, PlayReady and Flash
# Access), and ffmpeg then fails on the encrypted segments with "Invalid data found when processing input".
VIMEO_DRM_RE = re.compile(r"https://[^/?#\s]*\.vimeocdn\.com/[^?#\s]*/playlist/drm/", re.I)


def drm_format(f: dict) -> bool:
    """A format of the yt-dlp answer that cannot be downloaded because of DRM: marked by yt-dlp or a Vimeo DRM playlist."""
    return bool(f.get("has_drm")) or any(isinstance(f.get(k), str) and VIMEO_DRM_RE.match(f[k])
                                         for k in ("url", "manifest_url"))


def _num(x, lo=0.0, hi=1e15) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or x != x or not lo <= x <= hi:
        return None
    return float(x)


def family(vcodec) -> str | None:
    """Video codec family: h264, hevc, vp9, av1, other; '' means the site did not say; None means no video."""
    v = (vcodec or "").lower() if isinstance(vcodec, str) else ""
    if v == "none":
        return None
    if not v:
        return ""
    for prefix, name in (("avc", "h264"), ("h264", "h264"), ("hev", "hevc"), ("hvc", "hevc"), ("h265", "hevc"),
                         ("vp09", "vp9"), ("vp9", "vp9"), ("av01", "av1"), ("av1", "av1")):
        if v.startswith(prefix):
            return name
    return "other"


def _author(d: dict) -> str:
    for k in ("channel", "uploader", "creator", "artist"):
        v = clean(d.get(k), 120)
        if v and "@" not in v:          # archive.org puts the uploader's email in uploader
            return v
    for k in ("creators", "artists"):
        v = d.get(k)
        if isinstance(v, list) and v and isinstance(v[0], str):
            return clean(v[0], 120)
    return ""


def parse_formats(d: dict) -> tuple[list[dict], list[dict]]:
    """Video and audio from the yt-dlp answer: height, width, codec, frame rate, approximate size."""
    dur = _num(d.get("duration"), 0, 1e7)
    ia = d.get("extractor_key") == "ArchiveOrg"
    video, audio = [], []
    for f in d.get("formats") or []:
        if not isinstance(f, dict) or drm_format(f):
            continue
        size = _num(f.get("filesize")) or _num(f.get("filesize_approx"))
        tbr = _num(f.get("tbr"), 0, 1e7)
        if not size and tbr and dur:
            size = tbr * 1000 / 8 * dur
        fam = family(f.get("vcodec"))
        acodec = f.get("acodec") if isinstance(f.get("acodec"), str) else ""
        ext = clean(f.get("ext"), 10)
        if fam is None:
            named = bool(acodec) and acodec != "none"
            # Vimeo HLS audio streams come with acodec null: no video and no height is still sound, its codec unnamed
            # (""). Without this "best" would pick a video stream alone and the file would have no sound.
            if named or (f.get("acodec") is None and _num(f.get("height"), 1, 10000) is None):
                fid = f.get("format_id") if isinstance(f.get("format_id"), str) else ""
                audio.append({"id": fid if FORMAT_ID_RE.fullmatch(fid) else "", "codec": acodec.split(".")[0][:10],
                              "size": size, "abr": _num(f.get("abr"), 0, 1e5), "ext": ext,
                              "drc": fid.endswith("-drc"), "quality": _num(f.get("quality"), -1e3, 1e3)})
            continue
        h = _num(f.get("height"), 1, 10000)
        if not h:
            continue
        fid = f.get("format_id") if isinstance(f.get("format_id"), str) else ""
        # yt-dlp does not know the codec of an archive.org file: the format name archive.org gives it may say H.264.
        # named: yt-dlp knows the codec itself and can pick by it (build_args).
        named = fam != ""
        if not named and ia and isinstance(f.get("format"), str) and IA_H264_RE.fullmatch(f["format"].strip()):
            fam = "h264"
        video.append({"id": fid if FORMAT_ID_RE.fullmatch(fid) else "", "named": named,
                      "h": int(h), "w": int(_num(f.get("width"), 1, 20000) or round(h * 16 / 9)), "codec": fam,
                      "fps": _num(f.get("fps"), 1, 1000), "size": size, "ext": ext,
                      "has_audio": bool(acodec and acodec != "none"),
                      "direct": not str(f.get("protocol") or "").startswith(("m3u8", "http_dash_segments")),
                      "hdr": (f.get("dynamic_range") or "SDR") not in ("SDR", None)})
    return video, audio


def _pick_video(video: list[dict], height: int, codecs: tuple[str, ...] | None) -> dict | None:
    rank = {"av1": 3, "vp9": 2, "hevc": 1, "h264": 0, "": -1, "other": -2}
    cand = [v for v in video if (not height or v["h"] <= height) and (codecs is None or v["codec"] in codecs)]
    if not cand:
        return None
    # like yt-dlp: higher, more frames, newer codec; among equal ones a direct file rather than HLS segments
    return max(cand, key=lambda v: (v["h"], v["fps"] or 0, rank.get(v["codec"], -3), v.get("direct", True),
                                    v["size"] or 0))


def _best_audio(audio: list[dict], prefer: tuple[str, ...] | None = None) -> dict | None:
    if not audio:
        return None
    # YouTube "-drc" is sound with a compressed loudness range: the normal one is taken for editing. Without a
    # bitrate (Vimeo HLS: "low" and "high") the extractor's own quality rank decides, as it does for yt-dlp.
    return max(audio, key=lambda a: (prefer is not None and a["codec"] in prefer, not a.get("drc"), a["abr"] or 0,
                                     a.get("quality") or 0, a["size"] or 0))


def opens_in_premiere(v: dict) -> bool:
    """A video stream that Premiere opens without conversion (by the site's details; premiere_ok knows for sure)."""
    return v["codec"] in ("h264", "hevc") or (v["codec"] == "" and v.get("ext") in ("mp4", "mov", "m4v"))


def _pick_best(video: list[dict], height: int) -> dict | None:
    """The best: higher, more frames; among equal ones SDR (HDR would be converted to SDR anyway, and the site's own
    SDR version needs no conversion), what Premiere opens without conversion (H.264 before HEVC), then a newer
    codec, a direct file and a larger size."""
    rank = {"av1": 3, "vp9": 2, "hevc": 1, "h264": 0, "": -1, "other": -2}
    cand = [v for v in video if not height or v["h"] <= height]
    if not cand:
        return None
    return max(cand, key=lambda v: (v["h"], round(v["fps"] or 0), not v["hdr"], opens_in_premiere(v),
                                    v["codec"] == "h264", rank.get(v["codec"], -3), v.get("direct", True),
                                    v["size"] or 0))


def higher(best: dict | None, edit: dict | None) -> bool:
    """The best quality is above "For editing": a larger frame or a higher frame rate. HDR is not: it comes out
    as SDR."""
    if best is None:
        return False
    if edit is None:
        return True
    return best["h"] > edit["h"] or round(best["fps"] or 0) > round(edit["fps"] or 0)


def h264_bitrate(w: int, h: int, fps: float | None) -> int:
    """H.264 bitrate for the conversion target, bit/s: see H264_BPS_2160P30."""
    bps = H264_BPS_2160P30 * (w * h / (3840 * 2160)) ** 0.75 * ((fps or 30) / 30) ** 0.5
    return int(min(H264_MAX_BPS, max(H264_MIN_BPS, bps)))


def edit_bitrate(bps: int, source_bps: float | None) -> int:
    """H.264 bitrate when For editing converts: at most EDIT_SOURCE_FACTOR times the source's, see there."""
    if not source_bps:
        return bps
    return int(min(bps, max(H264_MIN_BPS, EDIT_SOURCE_FACTOR * source_bps)))


def _edit_video(video: list[dict], height: int) -> dict | None:
    """The stream of the edit preset: H.264, or MP4 if the site did not name the codec."""
    v = _pick_video(video, height, ("h264",))
    if v is None:
        unknown = [x for x in video if x["codec"] == "" and x["ext"] == "mp4"]
        v = _pick_video(unknown, height, None)
    return v


def _speed(encoder: float, v: dict) -> float:
    """Conversion speed for the estimate, pixels per second: the encoder's, or the HDR conversion's if slower."""
    return min(encoder, HDR_PIXELS_PER_SEC) if v["hdr"] else encoder


def plan(probe: dict, preset: str, height: int, audio_format: str = "wav", seconds: float | None = None,
         target: str = DEFAULT_TARGET) -> dict | None:
    """What will roughly come out: frame size, codec, frame rate, file size, whether conversion is needed. None
    means there is no such preset. edit repeats the yt-dlp format rules from build_args(); best picks the streams
    itself, and build_args() downloads exactly those (format). target is what best converts into when Premiere will
    not open the file or the stream is HDR (CONVERT_TARGETS); None also when conversion to h264 is needed but the
    frame is larger than H264_MAX_PIXELS. edit gives H.264: it expects a conversion when the stream is not named
    H.264 or is HDR, into ProRes only for a frame larger than H264_MAX_PIXELS. ffprobe gives the exact answer after
    the download."""
    video, audio = probe["video"], probe["audio"]
    dur = seconds or probe.get("duration") or 0
    share = (seconds / probe["duration"]) if seconds and probe.get("duration") else 1.0

    def sized(x):
        return x * share if x else None

    if preset == "audio":
        a = _best_audio(audio, ("mp4a",) if audio_format == "m4a" else None)
        if a is None and not video:
            return None
        if audio_format == "wav":
            size = WAV_BYTES_PER_SEC * dur if dur else None
            return {"kind": "audio", "codec": "pcm", "container": "wav", "size": size}
        size = sized(a["size"]) if a and a["codec"] == "mp4a" else (128000 / 8 * dur if dur else None)
        return {"kind": "audio", "codec": "aac", "container": "m4a", "size": size}
    if preset == "edit":
        v = _edit_video(video, height)
        if v is None:
            return None
        a = None if v["has_audio"] else _best_audio(audio, ("mp4a",))
        convert = v["codec"] != "h264" or v["hdr"]
        target = "h264" if v["w"] * v["h"] <= H264_MAX_PIXELS else "prores"
    elif preset == "best":
        v = _pick_best(video, height)
        if v is None:
            return None
        convert = not opens_in_premiere(v) or v["hdr"]          # HDR goes to ordinary BT.709
        if convert and target == "h264" and v["w"] * v["h"] > H264_MAX_PIXELS:
            return None
        # ProRes gets PCM sound, so the best (Opus) is taken; H.264 gets AAC from the site, without a second compression
        a = None if v["has_audio"] else _best_audio(audio, ("opus",) if convert and target != "h264" else ("mp4a",))
    else:
        return None
    size = sized((v["size"] or 0) + ((a or {}).get("size") or 0)) or None
    out = {"kind": "video", "w": v["w"], "h": v["h"], "codec": v["codec"], "fps": v["fps"], "hdr": v["hdr"],
           "container": "mp4", "ext": v["ext"], "size": size, "convert": convert, "merge": a is not None}
    if preset == "best" or not v.get("named", True):
        # edit picks by codec with the yt-dlp rule; a stream whose codec yt-dlp does not know goes by its id
        ids = [x["id"] for x in (v, a) if x]
        out["format"] = "+".join(ids) if all(ids) else None
    if convert and target == "h264":
        fps = v["fps"] or 30
        sound = sized(a["size"]) if a and a["codec"] == "mp4a" and a["size"] else AAC_BPS / 8 * dur
        bps = h264_bitrate(v["w"], v["h"], fps)
        if preset == "edit" and v["size"] and probe.get("duration"):
            bps = edit_bitrate(bps, (v["size"] + ((a or {}).get("size") or 0)) * 8 / probe["duration"])
        out.update(source_codec=v["codec"], codec="h264", container="mp4", target="h264", source_size=size,
                   size=bps / 8 * dur + sound if dur else None,
                   convert_seconds=v["w"] * v["h"] * fps * dur / _speed(H264_PIXELS_PER_SEC, v) if dur else None)
    elif convert:
        fps = v["fps"] or 30
        out.update(source_codec=v["codec"], codec="prores", container="mov", target="prores",
                   source_size=size,
                   size=PRORES_BITS_PER_PIXEL * v["w"] * v["h"] * fps * dur / 8 + 48000 * 4 * dur if dur else None,
                   convert_seconds=v["w"] * v["h"] * fps * dur / _speed(PRORES_PIXELS_PER_SEC, v) if dur else None)
    return out


def best_plan(probe: dict, height: int, seconds: float | None = None) -> dict | None:
    """The "Best quality" tile: only when it gives more than "For editing", otherwise the file would be the same.
    When conversion is needed, the plan itself is ProRes 422, and the h264 key holds the plan for the H.264 target,
    or None if this video has none."""
    b = plan(probe, "best", height, seconds=seconds)
    if not higher(b, plan(probe, "edit", height, seconds=seconds)):
        return None
    if b["convert"]:
        b["h264"] = plan(probe, "best", height, seconds=seconds, target="h264")
    return b


def chapters_of(d: dict, duration: float | None) -> list[dict]:
    """Chapters from the yt-dlp answer: title (foreign text, used only as text), start and end in seconds."""
    out = []
    for c in d.get("chapters") or []:
        if not isinstance(c, dict):
            continue
        a, b = _num(c.get("start_time"), 0, 1e7), _num(c.get("end_time"), 0, 1e7)
        if a is None:
            continue
        if b is None or b <= a:
            b = duration
        if b is None or b - a < 1:
            continue
        title = clean(c.get("title"), 120)
        if re.fullmatch(r"<Untitled Chapter \d+>", title):      # this is how yt-dlp names a chapter without a title
            title = ""
        out.append({"title": title, "start": round(a, 3), "end": round(b, 3)})
        if len(out) >= MAX_CHAPTERS:
            break
    return out if len(out) > 1 or (out and duration and out[0]["end"] - out[0]["start"] < duration - 1) else []


SITE_NAMES = {"Youtube": "YouTube", "YoutubeTab": "YouTube", "ArchiveOrg": "archive.org", "Vimeo": "Vimeo",
              "Generic": "", "TwitchVod": "Twitch", "Twitter": "X"}


def summarize(d: dict, url: str) -> dict:
    """Details for the Download tab from the yt-dlp -J answer (one video)."""
    video, audio = parse_formats(d)
    dur = _num(d.get("duration"), 0, 1e7)
    page = d.get("webpage_url") if _listed_link(d.get("webpage_url")) else url
    return {
        "title": clean(d.get("title"), 200) or clean(d.get("id"), 60) or "video",
        "author": _author(d),
        "site": SITE_NAMES.get(str(d.get("extractor_key")), clean(d.get("extractor_key") or d.get("extractor"), 40)),
        "vid": clean(d.get("id"), 80),
        "duration": round(dur, 3) if dur else None,
        "page": page,
        "upload_date": clean(d.get("upload_date"), 8),
        "chapters": chapters_of(d, round(dur, 3) if dur else None),
        "live": bool(d.get("is_live")),
        "video": video, "audio": audio,
        "drm": not video and not audio and any(isinstance(f, dict) and drm_format(f) for f in d.get("formats") or []),
    }


def heights_of(probe: dict) -> dict:
    """Heights for the switch: which exist at all and which exist in H.264."""
    hs = sorted({v["h"] for v in probe["video"]})
    h264 = sorted({v["h"] for v in probe["video"] if v["codec"] in ("h264", "")})
    return {"max": hs[-1] if hs else None, "h264_max": h264[-1] if h264 else None}


def _format_dicts(d: dict):
    """The answer itself and every format-like part of it: formats, the formats yt-dlp picked (requested_formats)
    and the downloads it planned (requested_downloads, with their own requested_formats)."""
    yield d
    for key in ("formats", "requested_formats", "requested_downloads"):
        for f in d.get(key) or []:
            if isinstance(f, dict):
                yield f
                if key == "requested_downloads":
                    yield from (x for x in f.get("requested_formats") or [] if isinstance(x, dict))


def answer_hosts(d: dict) -> set[str]:
    """Hosts of every http(s) address in the yt-dlp answer that yt-dlp or the server may fetch: format, manifest and
    fragment addresses (a fragment path joined to fragment_base_url the way yt-dlp joins it) and thumbnails. An
    address that does not parse gives the host "", which counts as local."""
    urls: list[str] = []
    for f in _format_dicts(d):
        for k in ("url", "manifest_url", "fragment_base_url"):
            urls.append(f.get(k))
        base = f.get("fragment_base_url")
        for fr in f.get("fragments") or []:
            if not isinstance(fr, dict):
                continue
            urls.append(fr.get("url"))
            if isinstance(fr.get("path"), str) and isinstance(base, str):
                try:
                    urls.append(urljoin(base, fr["path"]))
                except ValueError:
                    urls.append("http://")
    urls.append(d.get("thumbnail"))
    urls += [t.get("url") for t in d.get("thumbnails") or [] if isinstance(t, dict)]
    hosts = set()
    for u in urls:
        if isinstance(u, str) and u[:8].lower().startswith(("http://", "https://")):
            try:
                hosts.add(urlsplit(u).hostname or "")
            except ValueError:
                hosts.add("")
    return hosts


def http_formats(d: dict) -> dict:
    """The answer with only the formats yt-dlp downloads over http(s) (HTTP_PROTOCOLS and an http(s) address):
    the others would connect around the proxy."""
    if not isinstance(d.get("formats"), list):
        return d

    def ok(f) -> bool:
        if not isinstance(f, dict) or not isinstance(f.get("url"), str):
            return False
        scheme = f["url"].split(":", 1)[0].lower()
        return scheme in ("http", "https") and str(f.get("protocol") or scheme) in HTTP_PROTOCOLS

    return {**d, "formats": [f for f in d["formats"] if ok(f)]}


# The page address in the answer: with it, yt-dlp reads the page again when a download from the saved answer fails.
PAGE_KEYS = ("webpage_url", "original_url")


def download_answer(d: dict) -> dict:
    """The checked answer as the download gets it, without the page address."""
    return {k: v for k, v in d.items() if k not in PAGE_KEYS}


def thumb_urls(d: dict) -> list[str]:
    """Thumbnail addresses of the answer, the preferred first: yt-dlp lists thumbnails from the worst to the best,
    and the best is also in thumbnail. Spaces, quotes and Unicode are percent-encoded, as in a picture address from
    a page (photos.absolute): yt-dlp builds archive.org thumbnail addresses from the file names as they are, and
    "Old Film.thumbs/…" would fail the address check."""
    from .photos import URL_SAFE

    out: list[str] = []
    for t in [d.get("thumbnail"), *(t.get("url") for t in reversed(d.get("thumbnails") or []) if isinstance(t, dict))]:
        if not isinstance(t, str) or not t.startswith("https://"):
            continue
        t = quote(t, safe=URL_SAFE)
        if len(t) <= MAX_URL and t not in out:
            out.append(t)
    return out


# --- download progress -----------------------------------------------------------------------------

DL_TEMPLATE = ('download:DL {"d":%(progress.downloaded_bytes)j,"t":%(progress.total_bytes)j,'
               '"e":%(progress.total_bytes_estimate)j,"s":%(progress.speed)j,"eta":%(progress.eta)j,'
               '"st":%(progress.status)j,"fn":%(progress.filename)j}')
PP_TEMPLATE = 'postprocess:PP {"pp":%(progress.postprocessor)j,"st":%(progress.status)j}'
# The frame size the site names for the format yt-dlp downloaded: shown_frame() compares the file with it
FRAME_TEMPLATE = 'after_move:FRAME {"w":%(width)j,"h":%(height)j}'
NA_RE = re.compile(r'(?<=[:,\[])NA(?=[,}\]])')
FFMPEG_TIME_RE = re.compile(r"\btime=(\d+):(\d\d):(\d\d(?:\.\d+)?)")
FFMPEG_SPEED_RE = re.compile(r"\bspeed=\s*([\d.]+)x")


def parse_line(line: str) -> tuple[str, object] | None:
    """A yt-dlp output line: ("dl", progress), ("pp", processing step), ("file", path), ("frame", the site's frame
    size {"w", "h"}), ("time", seconds from ffmpeg), ("error", text) or None."""
    line = line.strip()
    try:
        if line.startswith("DL {"):
            return "dl", json.loads(NA_RE.sub("null", line[3:]))
        if line.startswith("PP {"):
            return "pp", json.loads(NA_RE.sub("null", line[3:]))
        if line.startswith("FILE "):
            v = json.loads(line[5:])
            return ("file", v) if isinstance(v, str) else None
        if line.startswith("FRAME {"):
            v = json.loads(NA_RE.sub("null", line[6:]))
            return ("frame", v) if isinstance(v, dict) else None
    except ValueError:
        return None
    if line.startswith("ERROR:"):
        return "error", line[6:].strip()[:500]
    m = FFMPEG_TIME_RE.search(line)
    if m and line.startswith(("frame=", "size=")):
        sp = FFMPEG_SPEED_RE.search(line)
        return "time", (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)),
                        float(sp.group(1)) if sp else None)
    return None


class Progress:
    """Overall progress from yt-dlp lines: the parts (video, sound) are added up by their files."""

    def __init__(self, expected: float | None = None, section: float | None = None):
        self.parts: dict[str, list[float]] = {}
        self.expected = expected
        self.section = section
        self.speed: float | None = None
        self.realtime: float | None = None
        self.phase = "download"
        self.fraction = 0.0

    def feed(self, kind: str, v) -> None:
        if kind == "dl" and isinstance(v, dict):
            fn = str(v.get("fn") or "")
            d = _num(v.get("d")) or 0.0
            t = _num(v.get("t")) or _num(v.get("e"))
            if v.get("st") == "finished":
                t = t or d
            self.parts[fn] = [d, t or 0.0]
            self.speed = _num(v.get("s")) if v.get("st") == "downloading" else self.speed
            done = sum(p[0] for p in self.parts.values())
            known = sum(max(p[0], p[1]) for p in self.parts.values())
            total = max(known, self.expected or 0)
            if total:
                self.fraction = max(self.fraction, min(0.99, done / total))
        elif kind == "time" and self.section:
            sec, rt = v
            self.realtime = rt
            self.fraction = max(self.fraction, min(0.99, sec / self.section))
        elif kind == "pp" and isinstance(v, dict) and v.get("st") == "started":
            if v.get("pp") in ("Merger", "VideoRemuxer", "FFmpegExtractAudio", "VideoConvertor"):
                self.phase = "merge"


# --- yt-dlp errors ---------------------------------------------------------------------------------

ERRORS = [
    (r"Unsupported URL|no suitable InfoExtractor", "dl_unsupported"),
    # A site gave a guest a post without video: on X both a post that plays only for logged-in users and a post with
    # no video (it is in another post of the thread) look like this. The texts come from yt-dlp extractor/twitter.py
    # and instagram.py. This is not an outdated yt-dlp, so the rule comes before the general ones: otherwise such a
    # link gives dl_failed.
    (r"No video could be found in this tweet|Video #\d+ is unavailable|Media #\d+ is not a video|"
     r"There is no video in this post", "dl_no_video_in_post"),
    # Vimeo gives this video to yt-dlp only after a sign-in: the player answers 401 for a video it does not serve
    # without an account, and the vimeo.com page needs yt-dlp's web client, which runs only with an account ("The web
    # client only works when logged-in"). A public video the downloader does not sign in for, not a closed one, and
    # no advice to update yt-dlp. Only lines of yt-dlp's Vimeo extractor ([vimeo], [vimeo:<kind>]): a 401 of another
    # site is a video that needs a sign-in (dl_unavailable, below). The rule comes before the general sign-in rule,
    # which the same text would match through --cookies.
    (r"\[vimeo(?::[a-z]+)?\][^\n]*(?:HTTP Error 401|401: Unauthorized|only works when logged-in)", "dl_vimeo_signin"),
    # A robot check and YouTube's limit for an address. yt-dlp's text about it advises --cookies, or starts like an
    # unavailable video, so the rule comes before both.
    (r"not a bot|captcha|unusual traffic|rate-limited by YouTube", "dl_robot"),
    # "Login needed": yt-dlp appends to every such error a hint about --cookies and "--username and --password ... to
    # provide account credentials" (common.py, _login_hint). The rule comes before the password rule: otherwise the
    # word --password from the hint would give "password-protected video" on X, Instagram and Facebook.
    (r"--cookies|to provide account credentials|requires authentication|registered users|requiring login",
     "dl_unavailable"),
    # "protected by a password" on Vimeo is a password, not DRM; "DRM" only as a whole word: a YouTube video id
    # can contain the same letters
    (r"password", "dl_password"),
    (r"\bDRM\b|protected by", "dl_drm"),
    (r"is a live|live event|is live|premieres in|Premiere will begin", "dl_live"),
    (r"No space left|Errno 28|ENOSPC", "dl_no_space"),
    (r"Errno 13\b|Permission denied|Errno 30\b|Read-only file system", "dl_write_failed"),
    (r"HTTP Error 429|Too Many Requests", "dl_rate_limited"),
    (r"HTTP Error 5\d\d\b", "dl_site_down"),
    (r"Requested format is not available|requested format not available", "dl_format"),
    (r"CERTIFICATE_VERIFY_FAILED|certificate verify failed|SSL certificate problem", "dl_certificate"),
    (r"nodename nor servname|Name or service not known|getaddrinfo failed|Failed to resolve|"
     r"Network is unreachable|No route to host|Connection refused|timed out|Temporary failure in name resolution|"
     r"Connection reset|Remote end closed|EOF occurred|Unable to connect|"
     # curl texts: yt-dlp uses curl for sites that need a "browser-like" request (Vimeo). Without them a network
     # drop would fall into the "Unable to download webpage" rule with advice to update yt-dlp.
     r"Could(?:n't| not) resolve (?:host|proxy)|Failed to connect to|Could(?:n't| not) connect to server|"
     r"Empty reply from server|Recv failure|Send failure|curl: \((?:6|7|28|52|55|56)\)|"
     # The ffmpeg of a segment exits with code 196 (error 60, ETIMEDOUT) when the site does not answer in time: YouTube
     # segments started at the same time fail this way, and pressing Download again works
     r"ffmpeg exited with code (196|-60)\b", "dl_no_network"),
    (r"confirm your age|age-restricted|inappropriate for some users|"
     r"only works when logged-in|login required|log in|logged in|members-only|Join this channel|"
     r"Private video|private|embed-only|Video unavailable|not available|has been removed|been terminated|"
     r"copyright|blocked it in your country|geo.?restrict|HTTP Error 404|HTTP Error 410|does not exist|"
     r"This video is unavailable", "dl_unavailable"),
    # A 403 to yt-dlp's browser-like request is the site's protection against programs refusing this address (Vimeo
    # does this after a robot check). The text ends with "please report this issue", so the rule comes before the
    # outdated one: a newer yt-dlp would not help.
    (r"when using impersonate target|your IP may be blocked", "dl_forbidden"),
    # Clear signs of an outdated yt-dlp matter more than a site refusal: with them a 403 follows a parsing failure.
    (r"Unable to extract|nsig|n challenge|signature|Please report this issue", "dl_outdated"),
    # A site refusal (Cloudflare and other protections against programs) is called a refusal, not an outdated yt-dlp.
    (r"HTTP Error 403|403: Forbidden", "dl_forbidden"),
    # A sign-in (401) or a block for legal reasons (451) is an unavailable video, not an outdated yt-dlp.
    (r"HTTP Error (?:401|451)\b|401: Unauthorized", "dl_unavailable"),
    # A page that did not download is a sign of an outdated yt-dlp only without a site's HTTP 4xx answer: another 4xx
    # (400, 416) gives the general dl_failed.
    (r"Unable to download (?:API|webpage)(?![^\n]*HTTP Error 4\d\d)|KeyError|TypeError", "dl_outdated"),
]


def classify(errors: list[str]) -> str:
    text = "\n".join(errors[-5:])
    for pattern, code in ERRORS:
        if re.search(pattern, text, re.I):
            return code
    return "dl_failed"


# A link inside a yt-dlp line: "Unsupported URL: https://...", the address of a failed request, an address without
# a scheme (dropbox.com/s/..., drive.google.com?id=..., a host in any letters), an IP address with or without a path.
LINK_IN_TEXT_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+|\bwww\.\S+|\b(?:[\w-]+\.)+[^\W\d_]{2,}(?::\d+)?[/?]\S*"
                             r"|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?(?:[/?]\S*)?")
# Messages that follow the site's name without a video id: "[generic] Unsupported URL: ...", "[download] Got
# error: ...".
NO_ID_MESSAGE = r"(?:Unsupported URL|Extracting URL|Got error|Destination|Requested format|Unable to|Downloading|Sign in)\b"
# The start of a yt-dlp error: "ERROR: [vimeo] 123456789: ". The id after the site's name is part of a private
# link (a Dropbox or Google Drive file id is its key; for a plain file link it is the file's name, spaces and all),
# so everything up to the first ": " after the name goes, and only the words after it are kept.
# A system error ("[Errno 2] No such file or directory: ...") has no site and no id.
ERROR_PREFIX_RE = re.compile(r"^\s*(?:ERROR:\s*)?(?:\[Errno \d+\]\s*|\[[^\]\n]*\]\s*(?:(?!" + NO_ID_MESSAGE
                             + r")[^\n]*?:\s+)?)?")
# How much of a line log_line reads: the patterns above take time that grows with the square of a line's length.
LOG_LINE_READ = 500


def log_line(line: str, *paths: Path | None) -> str:
    """A yt-dlp error line for the server log: the text of the error without the site's name and the video id in
    front of it. Links are cut out: a pasted link may carry an access token (a private Vimeo or Dropbox link), and
    the log may be sent to someone looking into an error. paths (the download folder, the data folder) become
    <path>, as in ff_tail: the user's folder names do not go into the log. No cookie value, no control characters,
    at most 300 characters."""
    line = line[:LOG_LINE_READ]
    known = {str(p) for p in paths if p} | {os.path.realpath(p) for p in paths if p}
    for p in sorted(known, key=len, reverse=True):
        line = line.replace(p, "<path>")
    return clean(LINK_IN_TEXT_RE.sub("<link>", clean(vc.scrub(ERROR_PREFIX_RE.sub("", line, count=1)))), 300)


def link_host(url) -> str:
    """Host of a link for a log line, or "?"."""
    try:
        return (urlsplit(url).hostname or "?") if isinstance(url, str) else "?"
    except ValueError:
        return "?"


# What a host the proxy could not reach looks like to yt-dlp and ffmpeg: a plain http request gets "HTTP Error 502"
# from the proxy, ffmpeg exits with a bare error code.
UNREACHABLE_LOOKS_LIKE = ("dl_failed", "dl_outdated", "dl_site_down")


def via_proxy(code: str, px) -> str:
    """The error code of a failed run, corrected by what the run's proxy saw: a tunnel it refused to a port other
    than the web's (yt-dlp then says "Tunnel connection failed") is dl_odd_port, a host it could not reach turns a
    generic error into dl_no_network."""
    if getattr(px, "odd_port", 0) and code in (*UNREACHABLE_LOOKS_LIKE, "dl_no_network", "dl_forbidden"):
        return "dl_odd_port"
    if getattr(px, "unreachable", 0) and code in UNREACHABLE_LOOKS_LIKE:
        return "dl_no_network"
    return code


# --- names and files -------------------------------------------------------------------------------

# Unsafe in a file name, and ` and $, which a shell would run inside double quotes: the bridge shows the name to
# Claude, and Claude Code may put it into a command.
BAD_CHARS_RE = re.compile(r'[/\\:*?"<>|`$\u0000-\u001f\u007f]')


def safe_part(s: str, limit: int) -> str:
    s = clean(s or "")
    s = BAD_CHARS_RE.sub(" ", s).replace("%", " ")
    s = re.sub(r"\s+", " ", s).strip(" .-_")
    while len(s.encode("utf-8")) > limit:
        s = s[:-1]
    return s.strip(" .-_")


def file_stem(probe: dict) -> str:
    """Builds "Title - Author [id]" without characters unsafe for the file system and the yt-dlp template,
    up to ~200 bytes."""
    title = safe_part(probe["title"], 120) or "video"
    author = safe_part(probe["author"], 50)
    vid = re.sub(r"[^A-Za-z0-9_-]", "", probe.get("vid") or "")[:24]
    stem = title + (f" - {author}" if author and author.lower() not in title.lower() else "")
    return stem + (f" [{vid}]" if vid else "")


def section_label(start: float | None, end: float | None) -> str:
    def t(x):
        s = int(round(x))
        return f"{s // 3600:02d}-{s % 3600 // 60:02d}-{s % 60:02d}"
    return f" ({t(start)}_{t(end)})" if start is not None and end is not None else ""


def reserve(folder: Path, stem: str, ext: str) -> tuple[Path, Path]:
    """Free names for the file and its origin record: "name.mp4" and "name.json", or "name (2)" when taken.
    Both files are created empty at once (O_EXCL), so someone else's file is never overwritten."""
    for n in range(1, 1000):
        s = stem if n == 1 else f"{stem} ({n})"
        path, meta = folder / f"{s}.{ext}", folder / f"{s}.json"
        if path.exists() or meta.exists():
            continue
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        os.close(fd)
        try:
            fd = os.open(meta, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            path.unlink()
            continue
        os.close(fd)
        return path, meta
    raise DownloadError(409, "dl_name_taken")


def sha256_of(path: Path, stop: threading.Event | None = None) -> str:
    """stop is the download cancel: hashing a large file takes minutes, and a cancel interrupts it (_Canceled)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(4 * 1024 * 1024):
            if stop is not None and stop.is_set():
                raise _Canceled()
            h.update(chunk)
    return h.hexdigest()


def ff_tail(lines: list[str], *paths: Path | None, n: int = FF_TAIL) -> str:
    """The last lines of an ffmpeg error for the log. Paths are replaced with <path>: the user's folder and file
    names do not go into the log. First the exact job paths (they may contain spaces), then anything that looks
    like a path."""
    known = sorted({str(p) for p in paths if p}, key=len, reverse=True)
    out = []
    for line in lines[-n:]:
        for p in known:
            line = line.replace(p, "<path>")
        out.append(re.sub(r"(?:file:)?/[^\s'\"]*/[^\s'\"]*", "<path>", line)[:300])
    return " | ".join(out) or "?"


# A finished file shorter than this share of the length asked for is not what was asked for. A site's copy can end
# sooner than its listed length; ffmpeg then writes a part with a few frames or none at all and still succeeds.
SHORT_SHARE = 0.5


def file_problem(info: dict, audio_only: bool, want: float | None) -> tuple[str, dict] | None:
    """Why a finished download (its ffprobe info) is not what was asked for, or None: no video stream (no sound for
    an audio preset), or a length under SHORT_SHARE of want, the length asked for in s (unknown: not checked)."""
    what = "sound" if audio_only else "video"
    if not info.get("audio_codec" if audio_only else "video_codec"):
        return "dl_empty_file", {"what": what}
    got = info.get("duration")
    if want and want >= 1 and isinstance(got, (int, float)) and got < want * SHORT_SHARE:
        return "dl_short_file", {"what": what, "got": f"{got:.1f}".removesuffix(".0"), "want": f"{want:.1f}".removesuffix(".0")}
    return None


def ffprobe(path: Path) -> dict:
    """Streams and length of a downloaded file; {} if ffprobe can't read it, {"unlisted": True} if the file's format
    is not in DEMUXERS, {"unread": "no_ffprobe"} without ffprobe (an ffmpeg installed without it) and
    {"unread": "timeout"} when it didn't answer in time: the file itself may be fine then."""
    try:
        res = subprocess.run([brew_program("ffprobe"), "-v", "error", *INPUT_GUARD, "-show_entries",
                              "format=duration:stream=codec_type,codec_name,profile,width,height,avg_frame_rate,"
                              "sample_rate,channels,pix_fmt,color_transfer,color_primaries,sample_aspect_ratio", "-of", "json",
                              str(path)],
                             capture_output=True, text=True, timeout=60)
        if res.returncode != 0 and NOT_LISTED in (res.stderr or ""):
            return {"unlisted": True}
        d = json.loads(res.stdout) if res.returncode == 0 else {}
    except OSError:
        return {"unread": "no_ffprobe"}
    except subprocess.TimeoutExpired:
        return {"unread": "timeout"}
    except ValueError:
        return {}
    out: dict = {}
    for s in d.get("streams", []):
        if s.get("codec_type") == "video" and "video_codec" not in out:
            out.update(video_codec=s.get("codec_name"), profile=s.get("profile"), width=s.get("width"),
                       height=s.get("height"), fps=s.get("avg_frame_rate"), pix_fmt=s.get("pix_fmt"),
                       sar=s.get("sample_aspect_ratio"))
            if s.get("color_transfer") in hdr.HDR_TRANSFERS:
                out["hdr"] = s["color_transfer"]          # PQ or HLG: converted to BT.709
        elif s.get("codec_type") == "audio" and "audio_codec" not in out:
            out.update(audio_codec=s.get("codec_name"), sample_rate=s.get("sample_rate"), channels=s.get("channels"))
    try:
        out["duration"] = round(float(d.get("format", {}).get("duration")), 3)
    except (TypeError, ValueError):
        pass
    return out


def h264_fits(info: dict) -> bool:
    """The downloaded file (ffprobe) can be converted to H.264: the frame is not larger than H264_MAX_PIXELS. The
    site's details may be wrong or missing, so the file itself decides before conversion."""
    return (info.get("width") or 0) * (info.get("height") or 0) <= H264_MAX_PIXELS


def _sar_square(sar) -> bool:
    """ffprobe's sample aspect ratio says square pixels or nothing: "1:1", "0:1" (unknown), "N/A" or missing."""
    return sar in (None, "1:1", "0:1", "N/A", "")


def shown_frame(info: dict, site: dict | None) -> tuple[int, int] | None:
    """The frame size to convert to when the file shows a picture of a clearly different shape than the site names
    for it: the file keeps one side of the site's frame, the other side differs by more than SHAPE_TOLERANCE of the
    shape, and the file marks no pixel shape of its own. This is an encoder that squeezed one side and dropped the
    pixel shape (archive.org MPEG-4 368x480 for a 640x480 film). A file scaled on both sides, turned (the sides
    swapped) or with its own pixel shape keeps its shape. None: the file's shape stands. info is ffprobe of the file;
    site is {"w", "h"} from yt-dlp (FRAME_TEMPLATE)."""
    if not isinstance(site, dict):
        return None
    sw, sh = _num(site.get("w"), 16, 20000), _num(site.get("h"), 16, 20000)
    fw, fh = _num(info.get("width"), 16, 20000), _num(info.get("height"), 16, 20000)
    if not (sw and sh and fw and fh) or not _sar_square(info.get("sar")):
        return None
    if (sw == fw) == (sh == fh):
        return None                     # the same frame, or not one side kept
    if abs((sw / sh) / (fw / fh) - 1) <= SHAPE_TOLERANCE:
        return None
    w, h = int(sw) // 2 * 2, int(sh) // 2 * 2
    return (w, h) if w * h <= H264_MAX_PIXELS else None


def _picture(retime: bool, hdr_lut: Path | None, frame: tuple[int, int] | None = None, even: bool = False) -> list[str]:
    """Filters of the conversion: timestamps from the frame number (retime), an HDR picture to ordinary BT.709
    by the LUT the cuts use (server/hdr.py), the frame size the site names with square pixels (frame, see
    shown_frame), and even sides for libx264, which refuses odd ones (even)."""
    vf = ["setpts=N/FRAME_RATE/TB"] if retime else []
    if hdr_lut is not None:
        vf.append(f"{hdr.to_bt709(hdr_lut)},scale=out_color_matrix=bt709:out_range=tv")
    if frame is not None:
        vf.append(f"scale={frame[0]}:{frame[1]}:flags=lanczos,setsar=1")
    if even:
        vf.append(EVEN_FRAME)
    out = ["-vf", ",".join(vf)] if vf else []
    return out + (["-af", "asetpts=PTS-STARTPTS"] if retime else [])


def _bt709_tags(hdr_lut: Path | None) -> list[str]:
    """After the HDR conversion the file says it is ordinary BT.709, without HDR labels."""
    return ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"] if hdr_lut is not None else []


def _rate(x) -> float | None:
    """Frame rate from ffprobe: "30000/1001" -> 29.97."""
    try:
        a, _, b = str(x).partition("/")
        v = float(a) / float(b or 1)
    except (ValueError, ZeroDivisionError):
        return None
    return v if 1 <= v <= 1000 else None


def premiere_ok(info: dict, container: str) -> bool:
    """Whether Premiere Pro opens the file without re-encoding: H.264/HEVC/ProRes in MP4 or MOV, AAC/PCM sound;
    WAV and M4A. VP9, AV1, Opus, WebM and MKV do not, or not in every version."""
    v, a = info.get("video_codec"), info.get("audio_codec")
    if container in ("wav", "m4a"):
        return a in ("pcm_s16le", "pcm_s24le", "aac")
    if container not in ("mp4", "mov", "m4v"):
        return False
    return v in ("h264", "hevc", "prores") and (a is None or a in ("aac", "pcm_s16le", "pcm_s24le", "mp3"))


def provenance(job: "Job", sha: str, size: int, info: dict, now: datetime | None = None) -> dict:
    p = job.probe
    now = now or datetime.now(timezone.utc)
    return {
        "source_url": job.url,
        "page": p["page"],
        "title": p["title"],
        "author": p["author"],
        "site": p["site"],
        "video_id": p["vid"],
        "upload_date": p["upload_date"] or None,
        "downloaded_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "preset": job.preset,
        "convert_to": job.convert_to if job.converted else None,
        "height_limit": job.height or None,
        "section_seconds": [job.start, job.end] if job.start is not None else None,
        "tool": f"yt-dlp {job.tool_version}" if job.tool_version else "yt-dlp",
        "file": {"name": job.path.name if job.path else None, "sha256": sha, "bytes": size, **info},
        "note": "Rights belong to the owner of the video; check the license before using it.",
    }


# --- jobs ------------------------------------------------------------------------------------------

@dataclass
class Job:
    id: str
    url: str
    probe: dict
    preset: str
    height: int
    audio_format: str
    start: float | None
    end: float | None
    folder: Path
    state: str = "queued"           # queued, download, convert, done, failed, canceled
    progress: Progress | None = None
    error: str | None = None
    error_params: dict = field(default_factory=dict)
    warning: str | None = None      # for example, the site gave no H.264
    path: Path | None = None
    bytes: int | None = None
    info: dict = field(default_factory=dict)
    premiere: bool | None = None
    thumb: str | None = None
    tool_version: str | None = None
    finished: float | None = None
    raw: dict = field(default_factory=dict)        # the yt-dlp -J answer: the download follows it
    expected: float | None = None                   # how many bytes are expected from the details
    fmt: str | None = None                          # stream ids from plan(), "video+audio": best, and edit for a
                                                    # codec yt-dlp does not know
    cookie: bool = False                            # the probe needed the user's Vimeo cookie: so does the download
    convert_to: str = DEFAULT_TARGET                # best: what to convert into if Premiere will not open the file
    converted: bool = False                         # the file was converted to convert_to
    frame: tuple[int, int] | None = None            # conversion: the site's frame size, see shown_frame()
    history_id: str | None = None
    admitted: bool = False                          # got a place among max_jobs
    beside: bool = False                            # the folder is next to a project (AE and PR buttons), not one
                                                    # of the Download tab's
    cancel: threading.Event = field(default_factory=threading.Event)
    proc: subprocess.Popen | None = None

    @property
    def seconds(self) -> float | None:
        return self.end - self.start if self.start is not None and self.end is not None else None


def _env(extra: dict | None = None) -> dict:
    """The environment of a child process: ours plus extra; a key with the value None is removed."""
    env = dict(os.environ)
    env.update({"PYTHONUNBUFFERED": "1", "NO_COLOR": "1"})
    for k, v in (extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


def _kill(proc: subprocess.Popen | None) -> None:
    """Stops a running program and its whole group: SIGTERM, up to 5 s for the program, then SIGKILL to the group
    either way. The program may exit at once and leave a child behind: an ffmpeg waiting on a stalled network read
    does not exit on one SIGTERM. A group's id is not given to a new process while the group has members, so the
    SIGKILL reaches only what is left of this group. A program that had already exited is left alone: its group's
    id may belong to another process by now."""
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:      # stuck in the kernel (a drive that went away): stop waiting for it
        log.warning("downloader: a stopped program (pid %s) didn't exit in 5 s", proc.pid)


def _kill_group(proc: subprocess.Popen) -> None:
    """Ends the program's whole group once its time limit is up. Unlike _kill, it signals the group even when
    the program itself has exited, because a child it started may still hold the output open. It runs before
    anything waits for the program, so the program's id is not yet free and still names its group. The group is
    stopped first and killed after: a signal reaches the processes of a group one by one, and a shell that saw its
    child die could run its next command in between. A child that moved to a session of its own may keep the
    output open for as long as it lives, so then the output is closed without reading it to the end."""
    for sig in (signal.SIGSTOP, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.communicate(timeout=KILL_WAIT)
        return
    except subprocess.TimeoutExpired:
        pass
    for f in (proc.stdout, proc.stderr):
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
    try:
        proc.wait(timeout=KILL_WAIT)
    except subprocess.TimeoutExpired:
        pass


# How long _kill_group waits for the output to close after the group is killed, s.
KILL_WAIT = 2


def _dir_state(d: Path) -> tuple[int, int, int]:
    """The size of the folder's largest file, how many bytes all its files hold and when the newest of them changed
    (ns)."""
    largest = total = newest = 0
    try:
        for p in d.rglob("*"):
            try:
                st = p.stat()
                if p.is_file():
                    largest = max(largest, st.st_size)
                    total += st.st_size
                    newest = max(newest, st.st_mtime_ns)
            except OSError:
                pass
    except OSError:
        pass
    return largest, total, newest


def template_dir(path: Path) -> str:
    """The folder for the yt-dlp file name template (-o): % there means a template field, so it is doubled
    (otherwise a folder named "100% final" gives a strange error)."""
    return str(path).replace("%", "%%")


def _write_json(path: Path, data) -> None:
    """The downloader queue, history with links and folders are private: only the user running the server may
    read the file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=1) + "\n")
    os.chmod(tmp, 0o600)   # a file left over from an interrupted write may have been created with other permissions
    os.replace(tmp, path)


def _read_json(path: Path, default):
    """A downloader file, or default. A broken file or a file of the wrong kind (null, a number, a list instead of
    an object) does not stop the service from starting: it is skipped with one line in the log."""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return default
    except ValueError:
        log.warning("ignored %s: it isn't valid JSON", path.name)
        return default
    if not isinstance(d, type(default)):
        got = {type(None): "null", bool: "true or false", int: "a number", float: "a number", str: "text",
               list: "a list", dict: "an object"}.get(type(d), type(d).__name__)
        log.warning("ignored %s: expected a JSON %s, got %s", path.name,
                    "object" if isinstance(default, dict) else "list", got)
        return default
    return d


ENTRY_TEXT = ("job", "url", "title", "author", "site", "vid", "preset", "audio_format", "folder", "path", "warning",
              "state", "error", "thumb", "convert_to")
ENTRY_NUMBER = ("duration", "height", "start", "end", "bytes", "finished")
ENTRY_FLAG = ("converted", "premiere", "beside")


def _clean_entry(h: dict) -> dict:
    """A history or queue record from disk: a field of the wrong kind counts as empty. Otherwise one damaged
    record would give a 500 on every poll of the Download tab."""
    h = dict(h)
    for k in ENTRY_TEXT:
        if k in h and not isinstance(h[k], str):
            h[k] = None
    for k in ENTRY_NUMBER:
        if k in h and (isinstance(h[k], bool) or not isinstance(h[k], (int, float)) or h[k] != h[k]):
            h[k] = None
    for k in ENTRY_FLAG:
        if k in h and not isinstance(h[k], bool):
            h[k] = None
    for k in ("info", "error_params"):
        if k in h and not isinstance(h[k], dict):
            h[k] = {}
    if isinstance(h.get("error_params"), dict):
        h["error_params"] = {k: v for k, v in h["error_params"].items() if isinstance(v, (str, int, float))}
    # The thumbnail name is joined to the thumbs folder and deleted with the record: only a name of our own
    # pattern, never a path out of the folder.
    if h.get("thumb") is not None and not THUMB_RE.fullmatch(h["thumb"]):
        h["thumb"] = None
    return h


def parse_time(x) -> float | None:
    """Parses "1:15", "01:02:03", "75", "75.5" -> seconds; empty -> None; anything else -> ValueError."""
    if x is None:
        return None
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        if x != x or x < 0 or x > 1e6:
            raise ValueError
        return float(x)
    s = str(x).strip().replace(",", ".")
    if not s:
        return None
    if not re.fullmatch(r"\d{1,6}(\.\d{1,3})?|(\d{1,3}:)?\d{1,2}:\d{1,2}(\.\d{1,3})?", s):
        raise ValueError
    parts = s.split(":")
    sec = 0.0
    for p in parts:
        sec = sec * 60 + float(p)
    if len(parts) > 1 and any(float(p) >= 60 for p in parts[1:]):
        raise ValueError
    return sec


def same_video(pl: dict | None, info: dict) -> bool:
    """A file from the history (ffprobe) matches what plan() will give: the same frame height and the same codec.
    A codec the site did not name ('') matches any codec except ProRes."""
    if not pl or pl.get("kind") != "video" or not info.get("height"):
        return False
    codec = info.get("video_codec")
    return info["height"] == pl["h"] and (codec == pl["codec"] or (pl["codec"] == "" and codec != "prores"))


def target_of(x) -> str:
    """Conversion target from a history or queue record: without the field or with an unknown value, ProRes."""
    return x if x in CONVERT_TARGETS else DEFAULT_TARGET


class RunnerStopped(OSError):
    """The runner was stopped (the service is shutting down): it starts no more programs."""


class Runner:
    """Runs external programs; the caller can pass its own. stop() ends every program started here that still
    runs: a link probe (up to PROBE_TIMEOUT) or the folder window (up to DIALOG_TIMEOUT) would otherwise keep its
    worker thread busy, and Ctrl+C would wait for that thread before the process exits. After stop() a start
    raises RunnerStopped: a request that came in the last seconds of the service starts nothing that outlives it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.children: weakref.WeakSet[subprocess.Popen] = weakref.WeakSet()
        self.stopped = False

    def _start(self, args: list[str], env: dict | None, cwd: Path | None = None) -> subprocess.Popen:
        # Under the lock: stop() either sees the new program or the start sees stopped.
        with self.lock:
            if self.stopped:
                raise RunnerStopped("the service is shutting down")
            p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 env=_env(env), cwd=cwd, start_new_session=True)
            self.children.add(p)
        return p

    def popen(self, args: list[str], env: dict | None = None, cwd: Path | None = None) -> subprocess.Popen:
        return self._start(args, env, cwd)

    def run(self, args: list[str], timeout: float, env: dict | None = None) -> subprocess.CompletedProcess:
        """As subprocess.run with capture_output: TimeoutExpired after timeout s, the program's group stopped."""
        with self._start(args, env) as p:
            try:
                out, err = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_group(p)
                raise
        return subprocess.CompletedProcess(args, p.returncode, out, err)

    def stop(self) -> None:
        with self.lock:
            self.stopped = True
            live = [p for p in self.children if p.poll() is None]
        for p in live:
            _kill(p)


def _read_stream(stream, sink: Callable[[str], None], limit: int | None = None) -> bytes:
    """Reads process output line by line (\\n and \\r) and passes each line to sink. With limit, the output is
    collected and returned instead, and OverflowError is raised past limit bytes."""
    buf, kept, total = b"", [], 0
    while True:
        chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
        if not chunk:
            break
        if limit is not None:
            total += len(chunk)
            if total > limit:
                raise OverflowError(total)
            kept.append(chunk)
        if limit is not None:
            continue
        buf += chunk
        *lines, buf = re.split(rb"[\r\n]", buf)
        for ln in lines:
            if ln:
                sink(ln.decode("utf-8", "replace"))
        if len(buf) > 1_000_000:
            buf = buf[-100_000:]
    if buf and limit is None:
        sink(buf.decode("utf-8", "replace"))
    return b"".join(kept)


def _nfc(name: str) -> str:
    return unicodedata.normalize("NFC", name)


def find_moved(wanted: set[tuple[str, int]], films: Path | None, folders: list[Path]) -> dict[tuple[str, int], Path]:
    """Where moved files are now. wanted: (file name in NFC, size in bytes). A file counts when it has that name and
    size and lies in the films folder or any of its subfolders, or right in one of folders. Names are compared in NFC:
    a copy from another drive may spell accented letters in NFD. A key with no such file or with more than one (two
    different files on disk) is left out: which one was downloaded can't be told. Only reads names and sizes; hidden
    files and folders and links to folders are skipped."""
    names = {n for n, _ in wanted}
    seen: dict[tuple[str, int], dict[tuple[int, int], Path]] = {}

    def look(folder: str, files: list[str]) -> None:
        for f in files:
            if f.startswith(".") or _nfc(f) not in names:
                continue
            p = Path(folder, f)
            try:
                st = p.stat()
            except OSError:
                continue
            key = (_nfc(f), st.st_size)
            if stat.S_ISREG(st.st_mode) and key in wanted:
                seen.setdefault(key, {})[(st.st_dev, st.st_ino)] = p

    if names and films is not None:
        for root, dirs, files in os.walk(films):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            look(root, files)
    for folder in folders if names else ():
        try:
            look(str(folder), [e.name for e in os.scandir(folder) if e.is_file(follow_symlinks=False)])
        except OSError:
            continue
    return {k: next(iter(v.values())) for k, v in seen.items() if len(v) == 1}


class Downloader:
    """pictures: the thumbnail fetcher (photos.Photos); proxy: makes the proxy for one yt-dlp run from the address
    rule (publicproxy.PublicProxy). The caller can pass its own of both, and of runner, resolve and transport."""

    def __init__(self, data_dir: Path, settings: Settings | None = None, *, forbidden: tuple[Path, ...] = (),
                 films: Path | None = None, runner: Runner | None = None,
                 resolve: Callable[[str], list[str]] = default_resolver,
                 transport=urllib_transport, which: Callable[[str], str | None] | None = None,
                 start_threads: bool = True, pictures=None,
                 proxy: Callable[[Callable[[str], list[str] | None]], PublicProxy] = PublicProxy):
        from .photos import Photos     # not at the top: photos imports the downloader itself, through links and youtube

        self.s = settings or Settings()
        self.data = Path(data_dir)
        self.root = self.data / "downloads"
        self.thumbs = self.root / "thumbs"
        self.cache = self.root / "cache"
        self.forbidden = tuple(Path(p).resolve() for p in (Path(data_dir), *forbidden))
        self.films = Path(films) if films else None     # moved history files are looked for here too
        self.looked: float | None = None                 # when moved files were last looked for (monotonic)
        self.look_lock = threading.Lock()
        self.runner = runner or Runner()
        self.resolve = resolve
        self.transport = transport
        # No pause between requests to one host here (sleep does nothing): probes of one site are already
        # PROBE_GAP apart.
        self.pictures = pictures or Photos(sleep=lambda _s: None)
        self.proxy = proxy
        self.nasa = None                                 # NASA's library (nasa.Nasa), set by server/app.py
        self.youtube = None                              # YouTube search (youtube.YouTube), set by server/app.py
        self._which = which or shutil.which
        self.lock = threading.RLock()
        self.probes: dict[str, tuple[float, dict, dict]] = {}   # number -> (time, details, yt-dlp answer)
        self.probe_slots = threading.Semaphore(MAX_PROBES)
        self.probe_gap = PROBE_GAP
        self.pace: dict[str, float] = {}       # site -> when the next probe may start
        self.jobs: dict[str, Job] = {}
        self.order: deque[str] = deque()
        self.slots = threading.Semaphore(self.s.max_jobs)
        self.dialog_lock = threading.Lock()
        self.update_lock = threading.Lock()
        self.update = {"state": "idle", "log": [], "latest": None, "checked_at": None, "error": None,
                       "auto": None}
        self._version: tuple[float, str | None] | None = None
        st = _read_json(self.root / "state.json", {})
        folders = st.get("folders")
        self.folders: list[str] = [f for f in folders if isinstance(f, str)][:MAX_FOLDERS] \
            if isinstance(folders, list) else []
        pending = st.get("pending")
        self.pending: list[str] = [u for u in pending if _listed_link(u)][:MAX_PENDING] \
            if isinstance(pending, list) else []
        upd = st.get("update") if isinstance(st.get("update"), dict) else {}
        self.update["latest"] = upd.get("latest") if VERSION_RE.fullmatch(str(upd.get("latest") or "")) else None
        self.update["checked_at"] = upd.get("checked_at") if isinstance(upd.get("checked_at"), (int, float)) else None
        hist = _read_json(self.root / "history.json", [])
        self.history: list[dict] = [_clean_entry(h) for h in hist if isinstance(h, dict)
                                    and ID_RE.fullmatch(str(h.get("id", "")))] if isinstance(hist, list) else []
        self.stopping = False
        self._restore_queue()
        self.born = time.time()              # cookie folders older than this were left by an earlier run
        if self.s.enabled and start_threads:
            threading.Thread(target=self.sweep, name="dl-sweep", daemon=True).start()

    @classmethod
    def from_settings(cls, data_dir: Path, films_dir: Path | None = None) -> "Downloader":
        from .config import load

        return cls(data_dir, Settings.from_toml(load().get("downloader", {})),
                   forbidden=(films_dir,) if films_dir else (), films=films_dir)

    # --- helpers ----------------------------------------------------------------------------------

    def _check(self) -> None:
        if not self.s.enabled:
            raise DownloadError(404, "dl_off")
        self._check_running()

    def _check_running(self) -> None:
        if self.stopping:       # the service is shutting down: nothing new starts
            raise DownloadError(503, "dl_stopping")

    def ytdlp(self) -> str | None:
        if self.s.ytdlp:
            return self.s.ytdlp if os.access(self.s.ytdlp, os.X_OK) else None
        for p in ("/opt/homebrew/bin/yt-dlp", "/usr/local/bin/yt-dlp"):
            if os.access(p, os.X_OK):
                return p
        return self._which("yt-dlp")

    def ffmpeg(self) -> str | None:
        for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
            if os.access(p, os.X_OK):
                return p
        return self._which("ffmpeg")

    def version(self, fresh: bool = False) -> str | None:
        if not fresh and self._version and time.time() - self._version[0] < 600:
            return self._version[1]
        exe = self.ytdlp()
        v = None
        if exe:
            try:
                r = self.runner.run([exe, "--ignore-config", "--version"], timeout=30)
                out = r.stdout.decode("utf-8", "replace").strip() if isinstance(r.stdout, bytes) else str(r.stdout).strip()
                v = out if VERSION_RE.fullmatch(out) else None
            except (OSError, subprocess.TimeoutExpired):
                v = None
        self._version = (time.time(), v)
        return v

    def _save_state(self) -> None:
        with self.lock:
            _write_json(self.root / "state.json", {"folders": self.folders, "pending": self.pending, "update": {
                "latest": self.update["latest"], "checked_at": self.update["checked_at"]}})

    def _save_history(self) -> None:
        with self.lock:
            _write_json(self.root / "history.json", self.history[:MAX_HISTORY])

    # Queue on disk: data/downloads/queue.json holds the downloads that wait or run. A server stopped or killed in
    # the middle of them writes them to the history as interrupted on the next start, with a Download again button;
    # without the file a batch of 30 links would vanish without a trace.
    QUEUE_KEYS = ("title", "author", "site", "duration", "vid")

    def _save_queue(self) -> None:
        with self.lock:
            q = [{"id": j.id, "url": j.url, "probe": {k: j.probe.get(k) for k in self.QUEUE_KEYS},
                  "preset": j.preset, "height": j.height, "audio_format": j.audio_format, "start": j.start,
                  "end": j.end, "folder": str(j.folder), "thumb": j.thumb, "convert_to": j.convert_to,
                  "beside": j.beside}
                 for i in self.order if (j := self.jobs.get(i)) and j.state in ("queued", "download", "convert")]
            try:
                _write_json(self.root / "queue.json", q)
            except OSError as e:
                log.warning("downloader: the queue wasn't saved: %s", os_error_text(e))

    def _restore_queue(self) -> None:
        path = self.root / "queue.json"
        q = _read_json(path, [])
        done = {h.get("job") for h in self.history}
        for x in reversed(q):
            if not isinstance(x, dict) or not JOB_RE.fullmatch(str(x.get("id"))) or x["id"] in done:
                continue
            x = _clean_entry(x)
            p = x.get("probe") if isinstance(x.get("probe"), dict) else {}
            probe = {k: p.get(k) if isinstance(p.get(k), (str, int, float)) else None for k in self.QUEUE_KEYS}
            probe["title"] = probe["title"] or "video"
            job = Job(id=x["id"], url=x.get("url") or "", probe=probe, preset=x.get("preset") or "edit",
                      height=x.get("height") or 0, audio_format=x.get("audio_format") or "wav", start=x.get("start"),
                      end=x.get("end"), folder=Path(x.get("folder") or "/"), state="failed",
                      error="dl_interrupted", finished=time.time(), convert_to=target_of(x.get("convert_to")),
                      thumb=x["thumb"] if THUMB_RE.fullmatch(x.get("thumb") or "") else None,
                      beside=bool(x.get("beside")))
            try:
                self._remember(job, "failed")
            except OSError as e:
                log.warning("downloader: the download history wasn't saved: %s", os_error_text(e))
        if q:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def sweep(self) -> None:
        """After a restart: removes the temporary folders of interrupted downloads, cookie folders an interrupted
        run left in data/downloads and old probe thumbnails. A download the AE and PR buttons put next to a project
        is found by its history record: its folder is not among the Download tab's."""
        for f in list(self.folders):
            try:
                for d in Path(f).iterdir():
                    if d.is_dir() and d.name.startswith(WORK_PREFIX) and JOB_RE.fullmatch(d.name[len(WORK_PREFIX):]):
                        shutil.rmtree(d, ignore_errors=True)
            except OSError:
                continue
        for h in self.history:
            if h.get("beside") and h.get("error") == "dl_interrupted" and JOB_RE.fullmatch(str(h.get("job"))) \
                    and isinstance(h.get("folder"), str):
                shutil.rmtree(Path(h["folder"]) / f"{WORK_PREFIX}{h['job']}", ignore_errors=True)
        try:
            for d in self.root.iterdir():
                st = d.lstat()
                if d.name.startswith(COOKIE_PREFIX) and stat.S_ISDIR(st.st_mode) and st.st_mtime < self.born:
                    shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass
        keep = {h.get("thumb") for h in self.history if isinstance(h.get("thumb"), str)}
        try:
            for p in self.thumbs.iterdir():
                if p.name not in keep and time.time() - p.stat().st_mtime > 2 * 86400:
                    p.unlink(missing_ok=True)
        except OSError:
            pass

    # --- link details -----------------------------------------------------------------------------

    def info(self) -> dict:
        exe = self.ytdlp()
        version = self.version() if exe else None
        # These details do not go to the internet: the Download tab and the Settings tab ask for them when they open.
        # The daily version check is check_update(auto=True), which the Download tab calls itself.
        u = self.update
        tool = {
            "ytdlp": {"found": bool(exe), "version": version, "brew": bool(exe and self._brew_managed(exe))},
            "update": {"state": u["state"], "latest": u["latest"], "checked_at": u["checked_at"],
                       "available": newer(u["latest"], version),
                       "error": u["error"], "message": message(u["error"]) if u["error"] else None,
                       "auto": self.s.auto_update, "auto_done": u["auto"],
                       "log": u["log"][-80:]},
        }
        # YouTube and Vimeo for Claude (search, frames, watching) run yt-dlp with the Download tab off too, and Vimeo
        # frames have no switch: the Settings tab gets yt-dlp's version and its update either way.
        if not self.s.enabled:
            return {"enabled": False, **tool}
        return {
            "enabled": True,
            **tool,
            "ffmpeg": bool(self.ffmpeg()),
            "folders": self.info_folders(),
            "presets": list(PRESETS), "max_links": MAX_LINKS, "max_bytes": int(self.s.max_gb * 1e9), "heights": list(HEIGHTS),
            "max_jobs": self.s.max_jobs,
        }

    def probe(self, url) -> dict:
        self._check()
        if mia_link(check_link(url, None)):     # before the DNS request: the answer is the same without network
            raise DownloadError(400, "dl_mia_clip")
        url = check_link(url, self.resolve)
        exe = self.ytdlp()
        if not exe:
            raise DownloadError(503, "dl_no_ytdlp")
        self._youtube_free(url)
        if not self.probe_slots.acquire(timeout=PROBE_TIMEOUT):
            raise DownloadError(503, "dl_busy")
        try:
            self._pace(url)
            self._youtube_free(url)          # another link of the same batch may have met the check meanwhile
            pid = uuid.uuid4().hex[:16]
            # A vimeo.com link goes through the player; the history keeps the link as pasted (source).
            signed = False
            try:
                d = self._nasa(url) or self._probe_raw(exe, vimeo_player(url) or url)
            except DownloadError as e:
                page = vimeo_page(url) if e.code == "dl_vimeo_signin" else None
                if page is None:
                    if e.code == "dl_vimeo_signin" and vc.set_at(self.data) is not None:
                        # the cookie is set, but this link does not name the video's number to sign in with
                        raise DownloadError(400, "dl_vimeo_signin_link") from None
                    raise
                d, signed = self._probe_signed(exe, page), True
        finally:
            self.probe_slots.release()
        note = None
        if d.get("_type") in ("playlist", "multi_video"):
            entries = [e for e in d.get("entries") or [] if isinstance(e, dict)]
            if not entries:
                raise DownloadError(404, "dl_unavailable")
            count = d.get("playlist_count")
            note = {"playlist": clean(d.get("title"), 120),
                    "count": int(count) if isinstance(count, int) and 0 < count < 10**7 else None}
            d = entries[0]
        d = http_formats(d)
        for host in answer_hosts(d):
            if self._local_host(host):
                log.warning("downloader: yt-dlp returned a local network address, link rejected")
                raise DownloadError(400, "dl_local_link")
        p = summarize(d, url)
        p["source"] = url
        p["cookie"] = signed
        if p["live"]:
            raise DownloadError(400, "dl_live")
        if p["drm"]:
            raise DownloadError(400, "dl_drm")
        if not p["video"] and not p["audio"]:
            raise DownloadError(404, "dl_unavailable")
        p["thumb"] = self.fetch_thumb(pid, d)
        p["note"] = note
        with self.lock:
            now = time.time()
            for k in [k for k, v in self.probes.items() if now - v[0] > PROBE_SECONDS]:
                del self.probes[k]
            self.probes[pid] = (now, p, d)
            while len(self.probes) > PROBES_KEPT:
                del self.probes[next(iter(self.probes))]
        return self.probe_view(pid, p, url)

    def _youtube_free(self, url: str) -> None:
        """yt_paused for a YouTube link while the service keeps away from YouTube after a robot check. The site sees one
        address, so search and Download share the pause (YouTube.robot_pause)."""
        if self.youtube is not None and site_of(url) == "youtube.com":
            minutes = self.youtube.paused_minutes()
            if minutes:
                raise DownloadError(503, "yt_paused", minutes=minutes)

    def _met_refusal(self, url: str, code: str) -> None:
        """Starts the shared pause when YouTube answered a download with a robot check or a limit."""
        if self.youtube is not None and code in ("dl_robot", "dl_rate_limited") and site_of(url) == "youtube.com":
            self.youtube.robot_pause()

    def _nasa(self, url: str) -> dict | None:
        """The answer for an images.nasa.gov page: yt-dlp does not know this site, so the file addresses come from
        NASA's own list (Nasa.answer) and only the download goes through yt-dlp. None for any other link."""
        number = nasa.id_of(url) if self.nasa is not None else None
        if number is None:
            return None
        try:
            return self.nasa.answer(number)
        except nasa.NasaError as e:
            raise DownloadError(e.status, e.code, **e.params) from None

    def probe_video(self, source, video) -> dict:
        """The bridge's probe: the address from the number (bridge_url), then the same probe as a pasted link. The
        answer also lists the Download tab's folders: the bridge downloads only into one of them."""
        self._check()
        return self.probe(bridge_url(source, video)) | {"folders": self.info_folders()}

    def add_pending(self, url) -> dict:
        """A link from the bridge for the Download tab's list: the checks of a link pasted into the box (split_links,
        no DNS request), and nothing goes online. The tab takes the list when it opens (take_pending)."""
        self._check()
        if not isinstance(url, str) or len(url.split()) != 1:
            raise DownloadError(400, "dl_bad_link")
        items = split_links(url)["items"]
        if len(items) != 1:
            raise DownloadError(400, "dl_bad_link")
        if "error" in items[0]:
            raise DownloadError(400, items[0]["error"])
        link, key = items[0]["url"], items[0]["key"]
        with self.lock:
            if any(link_key(u) == key for u in self.pending):
                return {"added": False, "count": len(self.pending)}
            if len(self.pending) >= MAX_PENDING:
                raise DownloadError(429, "dl_pending_full", n=MAX_PENDING)
            self.pending.append(link)
            self._save_state()
            return {"added": True, "count": len(self.pending)}

    def take_pending(self) -> dict:
        """The Download tab takes the bridge's links into its box and empties the list: from there they go as pasted."""
        self._check()
        with self.lock:
            links, self.pending = self.pending, []
            if links:
                self._save_state()
        return {"links": links}

    def _pace(self, url: str) -> None:
        """Probes of links to the same site run no more often than once every probe_gap seconds: a batch of
        30 YouTube links must not run into the site's limit on requests."""
        site = site_of(url)
        with self.lock:
            now = time.monotonic()
            at = max(now, self.pace.get(site, 0.0) + self.probe_gap)
            self.pace[site] = at
            if len(self.pace) > 500:
                self.pace = {k: v for k, v in self.pace.items() if v > now - 60}
        if at > now:
            time.sleep(at - now)

    def links(self, text) -> dict:
        """Pasted text -> links in order (split_links), with an error code for each bad link."""
        self._check()
        return split_links(text)

    def _local_host(self, host: str) -> bool:
        """A file address from the yt-dlp answer leads to this computer or the local network. A name that cannot
        be resolved does not count as local: the proxy will not connect to it either."""
        try:
            return host_is_local(host, self.resolve)
        except DownloadError:
            return False

    def addresses(self, host: str) -> list[str] | None:
        """For the proxy: the checked IPs of host, or None if it is this computer or the local network. OSError
        if the name does not resolve."""
        try:
            return host_addresses(host, self.resolve)
        except DownloadError:
            raise OSError("no DNS answer") from None

    def _open_proxy(self) -> PublicProxy:
        """The local proxy for one yt-dlp run. DownloadError dl_start_failed if it can't take a port or start its
        thread (the Mac is out of free files or processes): not a problem of the site or the download folder."""
        try:
            return self.proxy(self.addresses)
        except (OSError, RuntimeError) as e:
            log.warning("downloader: the local proxy for yt-dlp didn't start: %s", e)
            raise DownloadError(503, "dl_start_failed") from None

    def _popen(self, args: list[str], env: dict, cwd: Path | None = None) -> subprocess.Popen:
        """Starts yt-dlp. DownloadError if it doesn't start: dl_no_ytdlp when the program is missing or can't be run,
        dl_start_failed otherwise. A missing working folder (cwd) stays an OSError: the disk with the download folder
        is gone, and _run reports that as a write error."""
        try:
            return self.runner.popen(args, env=env, cwd=cwd)
        except OSError as e:
            if cwd is not None and e.filename is not None and str(e.filename) == str(cwd):
                raise
            log.warning("downloader: yt-dlp didn't start: %s", os_error_text(e))
            code = "dl_no_ytdlp" if isinstance(e, (FileNotFoundError, PermissionError)) else "dl_start_failed"
            raise DownloadError(503, code) from None

    def _probe_raw(self, exe: str, url: str, cookies: Path | None = None) -> dict:
        args = [exe, "--ignore-config", "--no-plugin-dirs", "--no-warnings", "--color", "never",
                "--cache-dir", str(self.cache), "--socket-timeout", "20", "--no-playlist", "--playlist-end", "1",
                "-J", "--no-write-thumbnail"]
        if cookies is not None:
            args += ["--cookies", str(cookies), "--no-cookies-from-browser"]
        with self._open_proxy() as px:
            proc = self._popen([*args, "--proxy", px.url, "--", url], env=NO_PROXY_ENV)
            errors: list[str] = []
            out: dict = {}

            def read_out():
                try:
                    out["data"] = _read_stream(proc.stdout, lambda _: None, limit=MAX_INFO_JSON)
                except OverflowError:
                    out["big"] = True
                    _kill(proc)

            def on_err(line: str):
                k = parse_line(line)
                if k and k[0] == "error":
                    errors.append(k[1])

            t1 = threading.Thread(target=read_out, daemon=True)
            t2 = threading.Thread(target=lambda: _read_stream(proc.stderr, on_err), daemon=True)
            t1.start(); t2.start()
            try:
                proc.wait(PROBE_TIMEOUT)
            except subprocess.TimeoutExpired:
                _kill(proc)
                raise DownloadError(504, "dl_no_network") from None
            t1.join(5); t2.join(5)
        if out.get("big"):
            raise DownloadError(502, "dl_failed")
        if proc.returncode != 0:
            log.info("downloader: yt-dlp could not parse the link from %s, code %s: %s", link_host(url),
                     proc.returncode, log_line(errors[-1], self.data) if errors else "?")
            if px.refused:
                raise DownloadError(400, "dl_local_link")
            code = via_proxy(classify(errors), px)
            self._met_refusal(url, code)
            if code in ("dl_no_space", "dl_write_failed"):
                # yt-dlp writes its cache to data/downloads while it reads a link: the disk of the data folder is
                # full or can't be written to
                raise DownloadError(507 if code == "dl_no_space" else 500,
                                    "dl_disk_full" if code == "dl_no_space" else code,
                                    case="link", folder=self.data.name, free=free_text(self.data))
            raise DownloadError(400, code, version=self.version() or "?")
        try:
            d = json.loads(out.get("data") or b"null")
        except (ValueError, RecursionError):      # RecursionError: thousands of nested brackets
            d = None
        if not isinstance(d, dict):
            raise DownloadError(502, "dl_failed")
        return d

    def _probe_signed(self, exe: str, page: str) -> dict:
        """After Vimeo refused a video without a sign-in: one more probe with the user's Vimeo cookie, if they set
        it (server/vimeocookie.py), through the video's vimeo.com page. The cookie goes as a 0600 copy in a 0700
        folder of its own in data/downloads that is deleted right after; the answer comes back without cookies.
        dl_vimeo_signin without a cookie, dl_vimeo_cookie_expired if Vimeo still asks for a sign-in with it."""
        if vc.set_at(self.data) is None:
            raise DownloadError(400, "dl_vimeo_signin")
        self._pace(page)
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=COOKIE_PREFIX, dir=self.root))
        try:
            copy = vc.copy_to(self.data, tmp)
            if copy is None:
                raise DownloadError(400, "dl_vimeo_signin")
            try:
                d = self._probe_raw(exe, page, cookies=copy)
            except DownloadError as e:
                if e.code == "dl_vimeo_signin":
                    raise DownloadError(400, "dl_vimeo_cookie_expired") from None
                raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return vc.strip(d)

    def fetch_thumb(self, pid: str, d: dict) -> str | None:
        """The video's thumbnail for the Download tab, or None: the server fetches it itself through the photo fetcher
        (Photos.image: https only, every redirect and IP checked) and keeps it as data/downloads/thumbs/<pid>.jpg.
        Up to THUMB_TRIES addresses in order of preference within THUMB_SECONDS; no thumbnail is no error."""
        from .photos import PhotoError

        deadline = time.monotonic() + THUMB_SECONDS
        for url in thumb_urls(d)[:THUMB_TRIES]:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                body = self.pictures.image(url, THUMB_WIDTH, limit=MAX_THUMB, seconds=left)
            except PhotoError as e:
                log.info("downloader: no thumbnail from %s: %s", e.host or "?", e.code)
                continue
            try:
                self.thumbs.mkdir(parents=True, exist_ok=True)
                (self.thumbs / f"{pid}.jpg").write_bytes(body)
            except OSError as e:
                log.warning("downloader: the thumbnail wasn't saved: %s", os_error_text(e))
                return None
            return f"{pid}.jpg"
        return None

    def probe_view(self, pid: str, p: dict, url: str) -> dict:
        """What to show: details, what each preset and height gives (None for best when the file would be the same
        as for edit), chapters and already downloaded files of this video."""
        plans = {"edit": {str(h): plan(p, "edit", h) for h in (0, *HEIGHTS)},
                 "best": {str(h): best_plan(p, h) for h in (0, *HEIGHTS)},
                 "audio": {af: plan(p, "audio", 0, af) for af in AUDIO_FORMATS}}
        return {"id": pid, "url": url, "key": self.video_key(p), "title": p["title"], "author": p["author"],
                "site": p["site"], "duration": p["duration"], "page": p["page"],
                "thumb": f"/media/download/thumbs/{p['thumb']}" if p.get("thumb") else None,
                "note": p.get("note"), **heights_of(p), "plans": plans, "chapters": p.get("chapters") or [],
                "done": self.done_for(p)}

    @staticmethod
    def video_key(p: dict) -> str:
        """One video under different links: the site and its video id. A direct link to a file (yt-dlp did not
        name the site, the id is the file name) goes by address: master.mp4 from two sites is two videos."""
        return f"{p['site'].lower()}:{p['vid']}" if p.get("vid") and p.get("site") else f"url:{p['page']}"

    def done_for(self, p: dict) -> list[dict]:
        """Already downloaded files of this video that are still in place, for "Already downloaded". Each record
        has the switch heights that would give the same file (the same frame size and codec), and for best also
        the conversion target: a file in H.264 and a file in ProRes are different files."""
        with self.lock:
            hist = list(self.history)
        out = []
        for h in hist:
            if h.get("state") != "done" or not h.get("path"):
                continue
            same = (h.get("vid") and h.get("site") and h.get("vid") == p.get("vid") and h.get("site") == p.get("site")) \
                or h.get("url") in (p.get("source"), p.get("page"))
            preset = h.get("preset")
            if not same or preset not in PRESETS or not Path(h["path"]).is_file():
                continue
            info = h.get("info") if isinstance(h.get("info"), dict) else {}
            target = target_of(h.get("convert_to"))
            if preset == "audio":
                heights = [0, *HEIGHTS]
            else:
                heights = [x for x in (0, *HEIGHTS) if same_video(plan(p, preset, x, target=target), info)]
                if not heights:
                    continue
            out.append({"id": h["id"], "preset": preset, "audio_format": h.get("audio_format"), "heights": heights,
                        "convert_to": target if preset == "best" else None,
                        "start": h.get("start"), "end": h.get("end"), "file": Path(h["path"]).name,
                        "folder": str(Path(h["path"]).parent)})
            if len(out) >= 20:
                break
        return out

    def _probe(self, pid: str) -> tuple[dict, dict]:
        with self.lock:
            v = self.probes.get(pid) if isinstance(pid, str) and ID_RE.fullmatch(pid) else None
        if v is None or time.time() - v[0] > PROBE_SECONDS:
            raise DownloadError(410, "dl_probe_expired")
        return v[1], v[2]

    def thumb_file(self, name: str) -> tuple[Path, str]:
        self._check()
        if not THUMB_RE.fullmatch(name or ""):
            raise DownloadError(404, "not_found")
        path = self.thumbs / name
        if not path.is_file():
            raise DownloadError(404, "not_found")
        return path, "image/jpeg"

    # --- folders ----------------------------------------------------------------------------------

    def _forbidden(self, p: Path) -> bool:
        """The library films folder and the service data folder, with everything inside them. Compared the way
        placing.within does: names without case and Unicode form, as a Mac drive compares them, and the device and
        inode of p and each of its folders, which also catches a second way to the same folder
        (/System/Volumes/Data/...)."""
        def key(path: Path) -> list[str]:
            return [unicodedata.normalize("NFC", x).casefold() for x in path.parts]

        names = key(p)
        if any(names[:len(k)] == k for k in map(key, self.forbidden)):
            return True

        def ident(path: Path) -> tuple[int, int] | None:
            try:
                st = os.stat(path)
            except (OSError, ValueError):
                return None
            return st.st_dev, st.st_ino

        ids = {i for i in map(ident, self.forbidden) if i is not None}
        return bool(ids) and any(ident(x) in ids for x in (p, *p.parents))

    def add_folder(self, path: str) -> str:
        p = Path(path).expanduser()
        if not p.is_absolute():
            raise DownloadError(400, "dl_folder_unknown")
        p = p.resolve()
        if self._forbidden(p):
            raise DownloadError(400, "dl_folder_forbidden")
        if not p.is_dir():
            raise DownloadError(400, "dl_folder_missing", folder=str(p))
        s = str(p)
        with self.lock:
            self.folders = [s] + [f for f in self.folders if f != s][:MAX_FOLDERS - 1]
            self._save_state()
        return s

    def choose_folder(self) -> dict:
        """The folder for downloads, chosen in the system window."""
        self._check()
        chosen = self.ask_folder("Choose a folder for downloads",
                                 [*self.folders[:1], str(Path.home() / "Downloads"), str(Path.home())])
        if chosen is None:
            return {"canceled": True, "folders": self.info_folders()}
        return {"folder": self.add_folder(chosen), "folders": self.info_folders()}

    def ask_folder(self, prompt: str, starts: list[str]) -> str | None:
        """The system folder picker on this Mac (osascript), open at the first of the folders that exists. Returns the
        path, or None after Cancel. While the window is open, a second one does not open."""
        if not self.dialog_lock.acquire(blocking=False):
            raise DownloadError(409, "dl_dialog_busy")
        try:
            start = next((f for f in starts if Path(f).is_dir()), "/")
            script = ["on run argv", "activate",
                      "set f to choose folder with prompt (item 1 of argv) default location (POSIX file (item 2 of argv))",
                      "return POSIX path of f", "end run"]
            args = ["/usr/bin/osascript"]
            for line in script:
                args += ["-e", line]
            args += [prompt, start]
            try:
                r = self.runner.run(args, timeout=DIALOG_TIMEOUT)
            except (OSError, subprocess.TimeoutExpired):
                raise DownloadError(500, "dl_dialog_failed") from None
            out = (r.stdout.decode("utf-8", "replace") if isinstance(r.stdout, bytes) else str(r.stdout)).strip()
            err = (r.stderr.decode("utf-8", "replace") if isinstance(r.stderr, bytes) else str(r.stderr or ""))
            if r.returncode != 0:
                if "-128" in err:          # the user pressed Cancel
                    return None
                log.warning("downloader: folder window: %s", err.strip()[:200])
                raise DownloadError(500, "dl_dialog_failed")
            return out
        finally:
            self.dialog_lock.release()

    def info_folders(self) -> list[dict]:
        out = []
        for f in self.folders:
            ok = Path(f).is_dir()
            try:
                free = shutil.disk_usage(f).free if ok else None
            except OSError:
                free = None
            out.append({"path": f, "name": Path(f).name or f, "ok": ok, "free": free})
        return out

    def current_folder(self) -> Path:
        """The Download tab's latest folder, checked as for a download. Download on a collection's video cards
        (server/cardfiles.py) and the AE and PR buttons (server/placing.py) save there."""
        with self.lock:
            first = self.folders[0] if self.folders else None
        return self._folder(first)

    def find_active(self, key: str, preset: str, start: float | None, end: float | None) -> dict | None:
        """An unfinished download of the same video (video_key), preset and segment, so a second click joins it
        instead of downloading the same file twice."""
        near = lambda a, b: (a is None and b is None) or (a is not None and b is not None and abs(a - b) < 0.01)  # noqa: E731
        with self.lock:
            for i in self.order:
                j = self.jobs.get(i)
                if j and j.state in ("queued", "download", "convert") and j.preset == preset \
                        and self.video_key(j.probe) == key and near(j.start, start) and near(j.end, end):
                    return self.job_view(j)
        return None

    def job_state(self, job_id: str) -> tuple[str, Path | None, str | None, dict]:
        """A download's state, its finished file, and its error code with parameters; ("gone", None, None, {})
        when the server no longer has it."""
        with self.lock:
            j = self.jobs.get(job_id) if isinstance(job_id, str) else None
            if j is None:
                return "gone", None, None, {}
            return j.state, j.path, j.error, dict(j.error_params)

    def job_fraction(self, job_id: str) -> float | None:
        """How far a download is, 0..1, or None when the server no longer has it."""
        with self.lock:
            j = self.jobs.get(job_id) if isinstance(job_id, str) else None
            if j is None:
                return None
            return 1.0 if j.state == "done" else (j.progress.fraction if j.progress else 0.0)

    def _folder(self, folder) -> Path:
        if not isinstance(folder, str) or folder not in self.folders:
            raise DownloadError(400, "dl_folder_unknown")
        p = Path(folder)
        if self._forbidden(p.resolve()):
            raise DownloadError(400, "dl_folder_forbidden")
        if not p.is_dir():
            raise DownloadError(400, "dl_folder_missing", folder=folder)
        if not os.access(p, os.W_OK):
            raise DownloadError(400, "dl_folder_readonly", folder=folder)
        return p

    # --- downloads --------------------------------------------------------------------------------

    def start(self, probe_id, preset, height=0, audio_format="wav", start=None, end=None, folder=None,
              convert_to=DEFAULT_TARGET, checked: Path | None = None) -> dict:
        """checked: a folder the caller has checked itself instead of one of the Download tab's (the AE and PR
        buttons: the folder next to the open project, server/placing.py); still never the films or data folder."""
        self._check()
        if preset not in PRESETS:
            raise DownloadError(400, "bad_param", field="option")
        if convert_to not in CONVERT_TARGETS:
            raise DownloadError(400, "bad_param", field="convert to")
        if not isinstance(height, int) or isinstance(height, bool) or height not in (0, *HEIGHTS):
            raise DownloadError(400, "bad_param", field="height")
        if audio_format not in AUDIO_FORMATS:
            raise DownloadError(400, "bad_param", field="audio format")
        p, raw = self._probe(probe_id)
        try:
            a, b = parse_time(start), parse_time(end)
        except ValueError:
            raise DownloadError(400, "dl_section_bad", dur=_hms(p["duration"])) from None
        if a is not None or b is not None:
            a = a or 0.0
            b = b if b is not None else p["duration"]
            if b is None or b - a < 1 or (p["duration"] and b > p["duration"] + 0.5):
                raise DownloadError(400, "dl_section_bad", dur=_hms(p["duration"]))
            if a <= 0 and p["duration"] and b >= p["duration"] - 0.5:
                a = b = None   # a segment over the whole video is the whole video
        if not self.ytdlp():
            raise DownloadError(503, "dl_no_ytdlp")
        if not self.ffmpeg():
            raise DownloadError(503, "dl_no_ffmpeg")
        if checked is not None and self._forbidden(checked.resolve()):
            raise DownloadError(400, "dl_folder_forbidden")
        target = checked if checked is not None else self._folder(folder)
        seconds = (b - a) if a is not None else None
        pl = plan(p, preset, height, audio_format, seconds, convert_to)
        if pl is None:
            if preset == "best" and convert_to == "h264" and plan(p, preset, height, audio_format, seconds):
                raise DownloadError(400, "dl_no_h264_target")       # a frame larger than 4K
            raise DownloadError(400, "dl_no_h264" if preset == "edit" else "dl_format")
        fmt = pl.get("format")
        need = (pl.get("size") or 0) + (pl.get("source_size") or 0)
        if need > self.s.max_gb * 1e9:
            raise DownloadError(400, "dl_too_big", size=_gb(need), max=_gb(self.s.max_gb * 1e9))
        # Video and sound downloaded apart are merged into a new file while both parts are still there: about
        # twice the download at that moment.
        room = max(need, 2 * (pl.get("source_size") or pl.get("size") or 0)) if pl.get("merge") else need
        free = shutil.disk_usage(target).free
        if room * 1.1 > free:
            raise DownloadError(507, "dl_no_space", folder=target.name, need=_gb(room * 1.1), free=_gb(free))
        with self.lock:
            if self.update["state"] == "upgrading":      # brew is replacing yt-dlp right now
                raise DownloadError(409, "dl_update_busy", case="download")
            active = [j for j in self.jobs.values() if j.state in ("queued", "download", "convert")]
            if len(active) >= MAX_QUEUE:
                raise DownloadError(429, "dl_queue_full", n=MAX_QUEUE)
            job = Job(id=uuid.uuid4().hex[:12], url=p.get("source") or p["page"], probe=p, preset=preset,
                      height=height, audio_format=audio_format, start=a, end=b, folder=target, raw=raw,
                      expected=pl.get("source_size") or pl.get("size"), fmt=fmt, convert_to=convert_to,
                      cookie=bool(p.get("cookie")), beside=checked is not None)
            if p.get("thumb"):
                job.thumb = p["thumb"]
            self.jobs[job.id] = job
            self.order.append(job.id)
            while len(self.order) > 100:
                old = self.order.popleft()
                if self.jobs.get(old) and self.jobs[old].state in ("done", "failed", "canceled"):
                    del self.jobs[old]
                else:
                    self.order.appendleft(old)
                    break
        self._save_queue()
        threading.Thread(target=self._run, args=(job,), name=f"dl-{job.id}", daemon=True).start()
        return self.job_view(job)

    def cancel(self, job_id: str) -> dict:
        self._check()
        with self.lock:
            job = self.jobs.get(job_id) if isinstance(job_id, str) and JOB_RE.fullmatch(job_id) else None
        if job is None:
            raise DownloadError(404, "dl_job_unknown")
        if job.state in ("queued", "download", "convert"):
            job.cancel.set()
            _kill(job.proc)
        return self.job_view(job)

    @staticmethod
    def _check_file(job: Job, info: dict) -> None:
        """A finished file without the stream asked for, or a part much shorter than asked, is a failure and is never
        kept: an empty part would otherwise go to the history, to the card and to After Effects or Premiere. A whole
        video's length is not checked: the length a site lists for it is not always the file's. A file in a format
        outside DEMUXERS is dl_convert_format: nothing here opens it. Its advice depends on the option chosen
        (the case of the message)."""
        if info.get("unread") == "no_ffprobe":
            raise DownloadError(503, "dl_no_ffmpeg", case="probe")
        if info.get("unread") == "timeout":
            raise DownloadError(504, "dl_probe_timeout")
        if info.get("unlisted"):
            log.info("downloader: the finished file from %s is in a format outside the list", link_host(job.url))
            raise DownloadError(500, "dl_convert_format", **({} if job.preset == "best" else {"case": job.preset}))
        bad = file_problem(info, job.preset == "audio", job.seconds)
        if bad:
            log.info("downloader: the finished file from %s is not what was asked for (%s)", link_host(job.url), bad[0])
            raise DownloadError(502, bad[0], **bad[1])

    def build_args(self, job: Job, exe: str, work: Path, info_json: Path) -> list[str]:
        """yt-dlp arguments for the preset. Values come only from our own tables and checked numbers."""
        h = job.height
        hf = f"[height<={h}]" if h else ""
        args = [exe, "--ignore-config", "--no-plugin-dirs", "--color", "never", "--no-warnings",
                "--cache-dir", str(self.cache), "--socket-timeout", "30", "--retries", "5", "--fragment-retries", "5",
                "--no-playlist", "--playlist-items", "1", "--no-mtime", "--no-write-thumbnail",
                "--no-write-info-json", "--no-write-subs", "--no-embed-metadata",
                "--newline", "--progress", "--progress-template", DL_TEMPLATE, "--progress-template", PP_TEMPLATE,
                "--print", "after_move:FILE %(filepath)j", "--print", FRAME_TEMPLATE,
                "--max-filesize", str(int(self.s.max_gb * 1e9)),
                "-o", f"{template_dir(work)}/media.%(ext)s"]
        h264 = "[vcodec~='^(avc|h264)']"
        fmt = job.fmt if job.fmt and all(FORMAT_ID_RE.fullmatch(x) for x in job.fmt.split("+")) \
            and job.fmt.count("+") <= 1 else None
        if job.preset == "edit":
            # By id: a stream whose codec yt-dlp does not know (plan() gives format only for those)
            args += ["-f", fmt or f"bv*{h264}{hf}+ba[acodec^=mp4a]/bv*{h264}{hf}+ba/b{h264}{hf}/b[ext=mp4]{hf}",
                     "-S", "vcodec:h264,lang,quality,res,fps,+hdr,acodec:aac",
                     "--merge-output-format", "mp4"]
            if job.start is None:
                args += ["--remux-video", "mp4"]
        elif job.preset == "best":
            # Exactly the streams the tile showed (format ids from the yt-dlp answer, checked by FORMAT_ID_RE);
            # without ids, by the yt-dlp rule. Merged into MP4, not MKV: a segment without conversion starts at
            # a keyframe before the requested start, and only MP4 keeps the edit list that ffmpeg uses to cut off
            # the extra during conversion; from MKV the converted segment would start at that keyframe.
            args += ["-f", fmt or f"bv*{hf}+ba/b{hf}", "--merge-output-format", "mp4"]
        else:
            fmt = "ba[acodec^=mp4a]/ba/b" if job.audio_format == "m4a" else "ba/b"
            args += ["-f", fmt, "-x", "--audio-format", job.audio_format, "--audio-quality", "0"]
        if job.start is not None:
            # yt-dlp cuts a part with ffmpeg and, when it is quiet itself (--print makes it quiet), runs ffmpeg with
            # -loglevel quiet: ffmpeg then prints no progress and the part stays at 0%. --no-quiet only brings back
            # yt-dlp's own lines and ffmpeg's "time=" lines (Progress, "time"); no ffmpeg arguments of our own
            args += ["--download-sections", f"*{job.start:.3f}-{job.end:.3f}", "--no-quiet"]
        args += ["--load-info-json", str(info_json)]
        return args

    def prores_args(self, ffmpeg: str, src: Path, dst: Path, encoder: str, retime: bool = False,
                    hdr_lut: Path | None = None, frame: tuple[int, int] | None = None) -> list[str]:
        """retime: frame timestamps are recomputed from the frame number. A segment not from MP4 needs it: yt-dlp
        cuts it by copying, and for Theora from OGV (archive.org) the start timestamp comes out as garbage, so
        ffmpeg without recomputing silently drops all video frames and leaves only the sound. hdr_lut: the source is
        HDR, see _picture(). frame: the site's frame size, see shown_frame()."""
        v = (["-c:v", "prores_videotoolbox", "-profile:v", "standard"] if encoder == "videotoolbox"
             else ["-c:v", "prores_ks", "-profile:v", "2", "-vendor", "apl0"])
        return [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *INPUT_GUARD, "-i", str(src),
                "-map", "0:v:0", "-map", "0:a:0?", *_picture(retime, hdr_lut, frame), *v, "-pix_fmt", "yuv422p10le",
                *_bt709_tags(hdr_lut), "-c:a", "pcm_s16le", "-progress", "pipe:1", "-nostats", "-f", "mov", str(dst)]

    def h264_args(self, ffmpeg: str, src: Path, dst: Path, encoder: str, bitrate: int, copy_audio: bool = False,
                  retime: bool = False, hdr_lut: Path | None = None, frame: tuple[int, int] | None = None) -> list[str]:
        """H.264 High, 8 bit 4:2:0, MP4 with moov at the start. encoder: videotoolbox is the Mac hardware encoder,
        x264 is the fallback libx264 (veryfast: at this bitrate there is no visible difference from slower presets,
        and 4K runs faster than real time). The frame rate stays as in the source: ffmpeg does not change frame
        timestamps for MP4. retime is as in prores_args; with it the sound is always encoded, because the timestamp
        filter does not work with copying. copy_audio: the sound is already AAC and goes as is. hdr_lut and frame: as
        in prores_args."""
        v = ["-c:v", "h264_videotoolbox"] if encoder == "videotoolbox" else ["-c:v", "libx264", "-preset", "veryfast"]
        a = ["-c:a", "copy"] if copy_audio and not retime else ["-c:a", "aac", "-b:a", str(AAC_BPS)]
        return [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *INPUT_GUARD, "-i", str(src),
                "-map", "0:v:0", "-map", "0:a:0?", *_picture(retime, hdr_lut, frame, even=encoder == "x264"), *v,
                "-profile:v", "high", "-b:v", str(int(bitrate)), "-g", str(H264_GOP), "-pix_fmt", "yuv420p", *_bt709_tags(hdr_lut), *a,
                "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", "-f", "mp4", str(dst)]

    def _watch(self, job: Job, proc: subprocess.Popen, work: Path, on_line: Callable[[str], None],
               deadline: float) -> None:
        """Waits for the process; stops it on cancel, on time, on size and on a stall."""
        job.proc = proc
        last = [time.monotonic()]

        def sink(line: str):
            last[0] = time.monotonic()
            on_line(line)

        threads = [threading.Thread(target=_read_stream, args=(proc.stdout, sink), daemon=True),
                   threading.Thread(target=_read_stream, args=(proc.stderr, sink), daemon=True)]
        for t in threads:
            t.start()
        limit = self.s.max_gb * 1e9
        tick = 0
        seen = _dir_state(work)
        while proc.poll() is None:
            time.sleep(0.25)
            tick += 1
            reason = None
            size = None
            if tick % 8 == 0:
                # Merging video with sound is silent for minutes, but the file in the work folder grows or is
                # rewritten: this is work too, not a stall. The limit is for the file: while video and sound are
                # merged, both parts and the growing whole lie in the folder at once.
                state = _dir_state(work)
                if state[1:] != seen[1:]:
                    last[0] = time.monotonic()
                seen, size = state, state[0]
            if job.cancel.is_set():
                reason = "cancel"
            elif time.monotonic() > deadline:
                reason = "dl_too_long"
            elif time.monotonic() - last[0] > self.s.stall_seconds:
                reason = "dl_stalled"
            elif size is not None and size > limit:
                reason = "dl_too_big"
            if reason:
                _kill(proc)
                for t in threads:
                    t.join(3)
                if reason == "cancel":
                    raise _Canceled()
                over = {"case": "over", "size": _gb(size), "max": _gb(limit)} if reason == "dl_too_big" else {}
                raise DownloadError(500, reason, min=self.s.max_minutes, sec=self.s.stall_seconds, **over)
        for t in threads:
            t.join(10)

    def _run(self, job: Job) -> None:
        work = job.folder / f"{WORK_PREFIX}{job.id}"
        cookie_dir: Path | None = None
        acquired = False
        end = "failed"          # result: done, failed or canceled
        try:
            # A place in work goes to the first waiting job in the order added: otherwise a batch would run out of order
            while not job.cancel.is_set():
                if self._next_waiting() is not job:
                    time.sleep(0.1)
                elif self.slots.acquire(timeout=0.5):
                    acquired = job.admitted = True
                    break
            if job.cancel.is_set():
                raise _Canceled()
            exe, ffmpeg = self.ytdlp(), self.ffmpeg()
            if not exe:
                raise DownloadError(503, "dl_no_ytdlp")
            if not job.folder.is_dir():
                raise DownloadError(400, "dl_folder_missing", folder=str(job.folder))
            job.tool_version = self.version()
            job.state = "download"
            job.progress = Progress(job.expected, job.seconds)
            work.mkdir()
            info_json = work / "info.json"
            fd = os.open(info_json, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(download_answer(job.raw)))
            cookies = None
            if job.cookie:
                self.root.mkdir(parents=True, exist_ok=True)
                cookie_dir = Path(tempfile.mkdtemp(prefix=COOKIE_PREFIX, dir=self.root))
                cookies = vc.copy_to(self.data, cookie_dir)
            if job.cookie and cookies is None:
                raise DownloadError(400, "dl_vimeo_signin")        # the cookie was removed after the probe
            deadline = time.monotonic() + self.s.max_minutes * 60
            errors: list[str] = []
            files: list[str] = []
            site_frame: list[dict] = []

            def on_line(line: str):
                k = parse_line(line)
                if not k:
                    return
                if k[0] == "error":
                    errors.append(k[1])
                elif k[0] == "file":
                    files.append(k[1])
                elif k[0] == "frame":
                    site_frame.append(k[1])
                else:
                    job.progress.feed(*k)

            signed = ["--cookies", str(cookies), "--no-cookies-from-browser"] if cookies else []
            try:
                with self._open_proxy() as px:
                    proc = self._popen([*self.build_args(job, exe, work, info_json), *signed, "--proxy", px.url],
                                       env=NO_PROXY_ENV, cwd=work)
                    self._watch(job, proc, work, on_line, deadline)
            finally:
                vc.drop(cookies)
            if job.cancel.is_set():
                raise _Canceled()
            if proc.returncode != 0:
                log.info("downloader: yt-dlp exited with code %s for a link from %s: %s", proc.returncode,
                         link_host(job.url), log_line(errors[-1], job.folder, self.data) if errors else "?")
                if px.refused:
                    raise DownloadError(400, "dl_local_link")
                code = via_proxy(classify(errors), px)
                self._met_refusal(job.url, code)
                raise self._failure(job, "dl_vimeo_cookie_expired" if cookies and code == "dl_vimeo_signin" else code)
            src = next((Path(f) for f in reversed(files) if Path(f).parent == work and Path(f).is_file()), None)
            if src is None:
                cand = [x for x in work.iterdir() if x.is_file() and x.name.startswith("media.") and x.suffix != ".part"]
                src = cand[0] if len(cand) == 1 else None
            lone_part = src is not None and PAIR_PART_RE.fullmatch(src.name) is not None
            if (src is None or lone_part) and not errors and not any(work.glob("*.part")):
                # yt-dlp skips a file the site names as larger than --max-filesize before downloading it: no error
                # line, exit code 0 and no file (it says so only when it is not quiet). Of a video and sound pair
                # only the other part is left then, still under its own media.f<format id> name, never merged.
                limit = self.s.max_gb * 1e9
                raise DownloadError(500, "dl_too_big", case="over", size=_gb(limit), max=_gb(limit))
            if src is None:
                raise DownloadError(500, "dl_failed", version=job.tool_version or "?")
            if job.preset in ("edit", "best"):
                # The file itself decides, not the site's details. For editing gives H.264: any other codec (MPEG-4
                # Part 2, HEVC, VP9, a codec the site did not name) is converted. Best quality keeps H.264 or HEVC
                # in MP4 and converts what Premiere will not open to convert_to. Both convert an HDR picture to
                # ordinary BT.709, and a picture squeezed on one side back to the frame the site names
                # (shown_frame).
                ext0 = src.suffix.lstrip(".").lower()
                info0 = ffprobe(src)
                self._check_file(job, info0)
                job.frame = shown_frame(info0, site_frame[-1] if site_frame else None)
                if job.preset == "edit":
                    need = info0.get("video_codec") not in ("h264", None)
                else:
                    need = not premiere_ok(info0, ext0)
                if need or info0.get("hdr") or job.frame:
                    if job.preset == "edit":
                        job.convert_to = "h264"
                    if job.frame:
                        log.info("downloader: the file's picture shape differs from the site's frame size, "
                                 "converting to %dx%d", *job.frame)
                    out_frame = {"width": job.frame[0], "height": job.frame[1]} if job.frame else info0
                    if job.convert_to == "h264" and not h264_fits(out_frame):
                        # the site did not say the frame is larger than 4K: it is not converted to H.264
                        log.info("downloader: the frame is larger than 4K, converting to ProRes instead of H.264")
                        job.convert_to = "prores"
                    job.state = "convert"
                    src = self._convert(job, ffmpeg, src, work, deadline, info0)
                    job.converted = True
            ext = src.suffix.lstrip(".").lower()[:5] or "bin"
            # ffprobe and sha256 of the finished file run while it is in the temporary folder: on a large file the hash
            # takes minutes, and a cancel during that time removes the file together with the folder
            info = ffprobe(src)
            if job.cancel.is_set():
                raise _Canceled()
            self._check_file(job, info)
            sha = sha256_of(src, job.cancel)
            size = src.stat().st_size
            stem = file_stem(job.probe) + section_label(job.start, job.end)
            path, meta = reserve(job.folder, stem, ext)
            moved = False
            meta_tmp = work / "provenance.json"
            try:
                job.path, job.bytes, job.info = path, size, info
                job.premiere = premiere_ok(job.info, ext)
                if job.preset == "edit" and job.info.get("video_codec") not in ("h264", None):
                    # a frame larger than 4K, which H.264 does not hold
                    job.warning = "dl_warn_edit_prores" if job.info.get("video_codec") == "prores" else "dl_warn_not_h264"
                # The origin record is written next to it in the temporary folder and moves into place right after
                # the file
                meta_tmp.write_text(json.dumps(provenance(job, sha, job.bytes, job.info), ensure_ascii=False,
                                               indent=2) + "\n", encoding="utf-8")
                if job.cancel.is_set():
                    raise _Canceled()
                os.replace(src, path)
                moved = True
                os.replace(meta_tmp, meta)
            except BaseException:
                if not moved:
                    job.path = job.bytes = None
                    job.info = {}
                for x in (path, meta):
                    if not moved or x == meta:
                        x.unlink(missing_ok=True)
                raise
            end = "done"
            job.progress.fraction = 1.0
        except _Canceled:
            end = "canceled"
        except DownloadError as e:
            end, job.error, job.error_params = "failed", e.code, e.params
        except OSError as e:
            log.warning("downloader: writing the download failed: %s", os_error_text(e))
            end = "failed"
            f = self._failure(job, "dl_no_space" if getattr(e, "errno", None) == 28 else "dl_write_failed")
            job.error, job.error_params = f.code, f.params
        except Exception:
            log.exception("downloader: download failed")
            end, job.error = "failed", "dl_failed"
            job.error_params = {"version": job.tool_version or "?"}
        finally:
            job.proc = None
            if acquired:
                self.slots.release()
            if work.is_dir() and work.parent == job.folder and work.name == f"{WORK_PREFIX}{job.id}":
                shutil.rmtree(work, ignore_errors=True)
            if cookie_dir is not None:
                shutil.rmtree(cookie_dir, ignore_errors=True)
            # The result is visible only after the temporary folder is cleaned up and the history is written:
            # whoever sees "done" will find no leftovers there and will find the record
            job.finished = time.time()
            if end in ("done", "failed"):
                # history.json was not written (full disk, read-only data folder): the result is set anyway,
                # otherwise the job would stay "downloading" forever
                try:
                    self._remember(job, end)
                except OSError as e:
                    log.warning("downloader: the download history wasn't saved: %s", os_error_text(e))
                except Exception:
                    log.exception("downloader: the download history wasn't saved")
            job.state = end
            if not self.stopping:       # when the server stops, the queue stays on disk: see _restore_queue
                self._save_queue()

    def _failure(self, job: Job, code: str) -> DownloadError:
        """A download error with details for the message: folder, free space, yt-dlp version. If the folder is gone
        (the drive was removed during the download), the message says so instead of "update yt-dlp"."""
        if not job.folder.is_dir():
            return DownloadError(500, "dl_folder_missing", folder=str(job.folder))
        if code == "dl_no_space":       # space ran out during the download: how much was needed is unknown
            code = "dl_disk_full"
        return DownloadError(500, code, version=job.tool_version or "?", folder=job.folder.name,
                             free=free_text(job.folder))

    def _convert(self, job: Job, ffmpeg: str, src: Path, work: Path, deadline: float, info: dict) -> Path:
        """Converts the downloaded file to job.convert_to: the Mac hardware encoder first, the software one if it
        fails (ProRes: prores_videotoolbox, prores_ks; H.264: h264_videotoolbox, libx264). info is the source's
        ffprobe: it gives the H.264 bitrate and shows whether the sound can be copied."""
        dur = job.seconds or job.probe.get("duration") or 0
        job.progress = Progress(None, None)
        last_err: list[str] = []
        refused = False                 # ffmpeg did not open the file: the format is not in DEMUXERS
        target = job.convert_to
        name = "H.264" if target == "h264" else "ProRes"
        retime = job.start is not None and src.suffix.lower() not in (".mp4", ".mov", ".m4v")
        w, h = job.frame or (info.get("width") or 1920, info.get("height") or 1080)
        bitrate = h264_bitrate(w, h, _rate(info.get("fps")))
        if job.preset == "edit" and info.get("duration"):
            bitrate = edit_bitrate(bitrate, src.stat().st_size * 8 / info["duration"])
        lut = hdr.lut_file(info["hdr"], self.root / "luts") if info.get("hdr") else None
        for encoder in (("videotoolbox", "x264") if target == "h264" else ("videotoolbox", "ks")):
            dst = work / TARGET_FILES[target]
            dst.unlink(missing_ok=True)

            def on_line(line: str):
                if line.startswith("out_time_us=") and dur:
                    try:
                        job.progress.fraction = max(job.progress.fraction, min(0.99, int(line[12:]) / 1e6 / dur))
                    except ValueError:
                        pass
                elif line.startswith("speed="):
                    try:
                        job.progress.realtime = float(line[6:].strip().rstrip("x"))
                    except ValueError:
                        pass
                elif not re.match(r"^[a-z_0-9]+=", line):
                    last_err.append(line[:300])

            args = (self.h264_args(ffmpeg, src, dst, encoder, bitrate, info.get("audio_codec") == "aac", retime, lut,
                                   job.frame)
                    if target == "h264" else self.prores_args(ffmpeg, src, dst, encoder, retime, lut, job.frame))
            first = len(last_err)
            proc = self.runner.popen(args, cwd=work)
            self._watch(job, proc, work, on_line, deadline)
            if job.cancel.is_set():
                raise _Canceled()
            if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                if not ffprobe(dst).get("video_codec"):
                    # ffmpeg exited without an error, but the file has no video frames: this is not "done"
                    log.warning("downloader: no video in the file after converting to %s (%s)", name, src.suffix)
                    raise DownloadError(500, "dl_convert_failed")
                src.unlink(missing_ok=True)
                return dst
            tail = last_err[first:]
            log.info("downloader: ffmpeg %s could not convert to %s (%s): %s", encoder, name, src.suffix,
                     ff_tail(tail, src, dst, work, job.folder))
            if any(NOT_LISTED in x for x in tail):
                refused = True          # the other encoder will not open the file either
                break
        raise DownloadError(500, "dl_convert_format" if refused else "dl_convert_failed")

    def _remember(self, job: Job, state: str) -> None:
        entry = {
            "id": uuid.uuid4().hex[:16], "job": job.id, "url": job.url, "title": job.probe["title"],
            "author": job.probe["author"], "site": job.probe["site"], "duration": job.probe["duration"],
            "vid": job.probe.get("vid"), "converted": job.converted,
            "preset": job.preset, "height": job.height, "audio_format": job.audio_format,
            "convert_to": job.convert_to if job.preset == "best" else None,
            "start": job.start, "end": job.end, "folder": str(job.folder), "beside": job.beside,
            "path": str(job.path) if job.path else None, "bytes": job.bytes, "info": job.info,
            "premiere": job.premiere, "warning": job.warning, "state": state, "error": job.error,
            "error_params": {k: v for k, v in job.error_params.items() if isinstance(v, (str, int, float))},
            "finished": job.finished, "thumb": None,
        }
        if job.thumb:
            src = self.thumbs / job.thumb
            name = f"{entry['id']}{src.suffix}"
            try:
                shutil.copyfile(src, self.thumbs / name)
                entry["thumb"] = name
            except OSError:
                pass
        job.history_id = entry["id"]
        with self.lock:
            self.history.insert(0, entry)
            for old in self.history[MAX_HISTORY:]:
                if old.get("thumb"):
                    (self.thumbs / old["thumb"]).unlink(missing_ok=True)
            del self.history[MAX_HISTORY:]
            self._save_history()

    # --- what to show -----------------------------------------------------------------------------

    def job_view(self, job: Job) -> dict:
        pr = job.progress
        return {
            "id": job.id, "state": job.state, "title": job.probe["title"], "author": job.probe["author"],
            "site": job.probe["site"], "preset": job.preset, "height": job.height, "audio_format": job.audio_format,
            "converted": job.converted,
            # edit converts too (another codec, HDR) into H.264, or ProRes above 4K: the Download tab shows which
            "convert_to": job.convert_to if job.preset == "best" or job.state == "convert" else None,
            "start": job.start, "end": job.end, "folder": str(job.folder),
            "thumb": f"/media/download/thumbs/{job.thumb}" if job.thumb else None,
            "fraction": round(pr.fraction, 4) if pr else 0.0,
            "phase": pr.phase if pr and job.state == "download" else job.state,
            "speed": pr.speed if pr and job.state == "download" else None,
            "realtime": pr.realtime if pr else None,
            "file": job.path.name if job.path else None, "bytes": job.bytes, "info": job.info,
            "premiere": job.premiere, "warning": job.warning, "error": job.error,
            "error_params": job.error_params, "history": job.history_id,
        }

    def history_view(self, h: dict) -> dict:
        """moved: the folder the file was found in after it was moved away from the download folder. Without the
        file, drive names the unplugged drive the record's path is on, or films_drive the unplugged drive of the
        films folder, where the file couldn't be looked for."""
        path = Path(h["path"]) if h.get("path") else None
        preset = h.get("preset")
        exists = bool(path and path.is_file())
        moved = str(path.parent) if exists and h.get("folder") and path.parent != Path(h["folder"]) else None
        drive = drive_offline(path) if path and not exists and h.get("state") == "done" else None
        films_drive = drive_offline(self.films) if path and not exists and not drive and self.films \
            and h.get("state") == "done" else None
        return {**{k: h.get(k) for k in ("id", "job", "url", "title", "author", "site", "height", "audio_format",
                                           "start", "end", "folder", "bytes", "info", "premiere", "warning", "state",
                                           "error", "error_params", "finished", "converted")},
                "preset": preset,
                "convert_to": target_of(h.get("convert_to")) if preset == "best" else None,
                "file": path.name if path else None, "exists": exists, "moved": moved, "drive": drive,
                "films_drive": films_drive,
                "thumb": f"/media/download/thumbs/{h['thumb']}" if h.get("thumb") else None}

    def relocate(self) -> None:
        """History files that aren't where the download put them: one file of the same name and size in the films
        folder or a remembered folder is taken as the moved file, and the record keeps its new path. Looked for only
        when a shown record misses its file, at most once per MOVED_EVERY, and never in two threads at once."""
        with self.lock:
            lost = [h for h in self.history[:LIST_HISTORY] if h.get("state") == "done"
                    and isinstance(h.get("path"), str) and isinstance(h.get("bytes"), int) and h["bytes"] > 0
                    and not Path(h["path"]).is_file()]
            folders = [Path(f) for f in self.folders]
        now = time.monotonic()
        if not lost or (self.looked is not None and now - self.looked < MOVED_EVERY) \
                or not self.look_lock.acquire(blocking=False):
            return
        try:
            films = self.films if self.films and self.films.is_dir() else None
            # Without the films drive only the remembered folders are read, which is quick: the drive is looked
            # through on the first list after it is connected, not a minute later.
            if films is not None or self.films is None:
                self.looked = now
            found = find_moved({(_nfc(Path(h["path"]).name), h["bytes"]) for h in lost}, films, folders)
        finally:
            self.look_lock.release()
        changed = False
        with self.lock:
            for h in lost:
                p = found.get((_nfc(Path(h["path"]).name), h["bytes"]))
                if p is not None and any(x is h for x in self.history):
                    h["path"] = str(p)
                    changed = True
            if changed:
                self._save_history()

    def list(self) -> dict:
        self._check()
        try:
            self.relocate()
        except OSError as e:          # the history file wasn't written: the paths found are used until the restart
            log.warning("downloader: the download history wasn't saved: %s", os_error_text(e))
        with self.lock:
            active = [self.job_view(self.jobs[i]) for i in self.order if i in self.jobs
                      and self.jobs[i].state in ("queued", "download", "convert")]
            hist = [self.history_view(h) for h in self.history[:LIST_HISTORY]]
        for x in (*active, *hist):
            x["message"] = message(x["error"], **(x.get("error_params") or {})) if x.get("error") else None
            x["warning_text"] = message(x["warning"]) if x.get("warning") else None
        return {"active": active, "history": hist}

    def _history(self, hid: str) -> dict:
        with self.lock:
            h = next((x for x in self.history if x.get("id") == hid), None) if isinstance(hid, str) \
                and ID_RE.fullmatch(hid) else None
        if h is None:
            raise DownloadError(404, "dl_history_unknown")
        return h

    def reveal(self, hid: str) -> dict:
        """Shows the file in Finder: the path comes from the history, not from the request."""
        self._check()
        h = self._history(hid)
        path = Path(h["path"]) if h.get("path") else None
        if path is None or not path.is_file():
            raise DownloadError(404, "dl_file_gone")
        try:
            self.runner.run(["/usr/bin/open", "-R", str(path)], timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            raise DownloadError(500, "dl_dialog_failed") from None
        return {"ok": True}

    def forget(self, hid: str) -> dict:
        """Removes a record from the history. The file on disk stays."""
        self._check()
        h = self._history(hid)
        with self.lock:
            self.history = [x for x in self.history if x is not h]
            self._save_history()
        if h.get("thumb"):
            (self.thumbs / h["thumb"]).unlink(missing_ok=True)
        return {"ok": True}

    def retry(self, hid: str) -> dict:
        """Retry: fresh details for the same link and the same preset, conversion target, height, segment and
        folder. A record without a target is retried in ProRes (DEFAULT_TARGET)."""
        self._check()
        h = self._history(hid)
        # The record's folder may have dropped out of the last eight: it goes back into the list (it was once chosen
        # in the Finder window) and is checked before going to the site. A folder next to a project (the AE and PR
        # buttons) was never chosen there: the file goes back into it, and the Download tab's folder stays as it is.
        if not isinstance(h.get("folder"), str):
            raise DownloadError(400, "dl_folder_unknown")
        folder = beside = None
        if h.get("beside"):
            beside = Path(h["folder"])
            if not beside.is_dir():
                raise DownloadError(400, "dl_folder_missing", folder=h["folder"])
        else:
            folder = self.add_folder(h["folder"])
        pv = self.probe(h["url"])
        height = h.get("height") if h.get("height") in (0, *HEIGHTS) else 0
        af = h.get("audio_format") if h.get("audio_format") in AUDIO_FORMATS else "wav"
        return self.start(pv["id"], h.get("preset"), height, af, h.get("start"), h.get("end"), folder,
                          target_of(h.get("convert_to")), checked=beside)

    def stop(self) -> None:
        self.stopping = True
        with self.lock:
            jobs = list(self.jobs.values())
        for j in jobs:
            j.cancel.set()
            _kill(j.proc)
        # Link probes and the folder window started through the runner (Runner.stop); a runner passed by the
        # caller may have no stop.
        stop = getattr(self.runner, "stop", None)
        if stop is not None:
            stop()

    # --- yt-dlp update ----------------------------------------------------------------------------

    def _brew(self) -> str | None:
        for p in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
            if os.access(p, os.X_OK):
                return p
        return None

    def _brew_managed(self, exe: str) -> bool:
        real = os.path.realpath(exe)
        return "/Cellar/yt-dlp/" in real and self._brew() is not None

    def maybe_check_update(self) -> None:
        if not self.s.enabled or not self.s.check_updates:
            return
        last = self.update["checked_at"] or 0
        # Under the queue's lock, where upgrade() sets its state: a press of Update at this moment is not overwritten.
        with self.lock:
            if time.time() - last < UPDATE_EVERY or self.update["state"] in ("checking", "upgrading"):
                return
            self.update["state"] = "checking"  # the Settings tab sees at once that a check is running and waits for it
        threading.Thread(target=self._safe_check, name="dl-update-check", daemon=True).start()

    def _safe_check(self) -> None:
        try:
            self.check_update(_daily=True)
        except DownloadError:
            pass
        finally:
            if self.update_lock.acquire(blocking=False):
                with self.lock:
                    if self.update["state"] == "checking":
                        self.update["state"] = "idle"  # the button already did the check while the thread waited
                self.update_lock.release()

    def check_update(self, auto: bool = False, _daily: bool = False) -> dict:
        """One request to Homebrew: the latest yt-dlp version that brew upgrade will install. auto: the Download tab
        was opened; the check runs in the background, only if the last one was over a day ago and
        [downloader] check_updates is on. A press of the button works with the Download tab turned off too: yt-dlp
        serves YouTube, frames and watching (info)."""
        self._check_running()
        if auto:
            self.maybe_check_update()
            return self.info()["update"]
        # The daily background check waits for a button check to finish and is no longer needed after it
        if not self.update_lock.acquire(blocking=_daily, timeout=60 if _daily else -1):
            return self.info()["update"]
        with self.lock:                             # where upgrade() sets its state
            running = self.update["state"] == "upgrading"
            if not running:
                self.update["state"] = "checking"
        if running:                                 # brew is running: its end sets the state
            self.update_lock.release()
            return self.info()["update"]
        # The answer is built after finally: otherwise it would keep state "checking" next to the result.
        latest = None
        try:
            if not (_daily and time.time() - (self.update["checked_at"] or 0) < UPDATE_EVERY):
                # Two failures, two messages: the site didn't answer (no connection, a timeout, not a direct
                # 200), or it answered with something that isn't a version (too big, not JSON, no versions.stable).
                error = "dl_update_check_failed"
                try:
                    # The transport does not follow redirects (a 3xx is not 200), so a 200 answer comes from
                    # UPDATE_HOST itself.
                    r = self.transport("GET", UPDATE_URL, None, {"User-Agent": USER_AGENT, "Accept": "application/json"},
                                       20.0, 2_000_000)
                    if r.status != 200:
                        raise ConnectionError(f"HTTP {r.status}")
                    error = "dl_update_check_unreadable"
                    latest = json.loads(r.body).get("versions", {}).get("stable")
                    if not isinstance(latest, str) or not VERSION_RE.fullmatch(latest):
                        raise ValueError(f"no version in the answer: {str(latest)[:40]!r}")
                except OverflowError as e:
                    error = "dl_update_check_unreadable"
                    latest = self._check_failed(error, e)
                except (ConnectionError, TimeoutError, ValueError, AttributeError, RecursionError) as e:
                    latest = self._check_failed(error, e)
                else:
                    self.update.update(latest=latest, checked_at=time.time(), error=None)
                    self._save_state()
        finally:
            with self.lock:
                if self.update["state"] == "checking":      # an upgrade started meanwhile keeps its own state
                    self.update["state"] = "idle"
            self.update_lock.release()
        if latest is None:
            return self.info()["update"]
        v = self.version()
        if self.s.auto_update and newer(latest, v) and not self.busy():
            # The check itself has worked: a yt-dlp that Homebrew can't update is said by the Update button
            try:
                self.upgrade(auto=True)
            except DownloadError as e:
                log.info("downloader: yt-dlp wasn't updated by itself: %s", e.code)
        return self.info()["update"]

    def _check_failed(self, error: str, e: Exception) -> None:
        """A failed version check: the error for the page, the next attempt in an hour. Returns no version."""
        log.info("downloader: yt-dlp version check failed (%s): %s", error, str(e)[:200])
        self.update["error"] = error
        self.update["checked_at"] = time.time() - UPDATE_EVERY + 3600
        return None

    def _next_waiting(self) -> Job | None:
        with self.lock:
            for i in self.order:
                j = self.jobs.get(i)
                if j is not None and j.state == "queued" and not j.admitted and not j.cancel.is_set():
                    return j
        return None

    def busy(self) -> bool:
        """Whether a download is queued or running."""
        with self.lock:
            return any(j.state in ("queued", "download", "convert") for j in self.jobs.values())

    def upgrade(self, auto: bool = False) -> dict:
        """brew upgrade yt-dlp in the background; the output is shown in the Settings tab, also with the Download tab
        turned off (check_update). The previous version stays in Cellar for a rollback (HOMEBREW_NO_INSTALL_CLEANUP),
        Homebrew analytics are off (HOMEBREW_NO_ANALYTICS)."""
        self._check_running()
        exe = self.ytdlp()
        brew = self._brew()
        if not exe:
            raise DownloadError(503, "dl_no_ytdlp")
        if not brew or not self._brew_managed(exe):
            raise DownloadError(400, "dl_update_not_brew", path=exe)
        # Under the queue's lock: start() checks the state under the same lock, so no download starts while brew
        # replaces yt-dlp, and two presses start one brew
        with self.lock:
            running = self.update["state"] == "upgrading"
            if not running:
                if self.busy():
                    raise DownloadError(409, "dl_update_busy")
                self.update.update(state="upgrading", log=[], error=None)
        if not running:
            threading.Thread(target=self._upgrade, args=(brew, auto), name="dl-upgrade", daemon=True).start()
        return self.info()["update"]

    def _upgrade(self, brew: str, auto: bool) -> None:
        before = self.version(fresh=True)
        logs = self.update["log"]
        try:
            proc = self.runner.popen([brew, "upgrade", "yt-dlp"], env={
                "HOMEBREW_NO_ANALYTICS": "1", "HOMEBREW_NO_ENV_HINTS": "1", "HOMEBREW_NO_INSTALL_CLEANUP": "1",
                "HOMEBREW_NO_COLOR": "1", "HOMEBREW_NO_EMOJI": "1"})

            def sink(line: str):
                logs.append(clean(line, 300))
                del logs[:-400]

            ts = [threading.Thread(target=_read_stream, args=(s, sink), daemon=True) for s in (proc.stdout, proc.stderr)]
            for t in ts:
                t.start()
            try:
                proc.wait(BREW_TIMEOUT)
            except subprocess.TimeoutExpired:
                _kill(proc)
                self.update["error"] = "dl_update_failed"
                return
            for t in ts:
                t.join(5)
            after = self.version(fresh=True)
            if proc.returncode != 0:
                self.update["error"] = "dl_update_failed"
            elif auto and after != before:
                self.update["auto"] = {"from": before, "to": after, "at": time.time()}
            log.info("downloader: brew upgrade yt-dlp: code %s, version %s -> %s", proc.returncode, before, after)
        except OSError:
            self.update["error"] = "dl_update_failed"
        finally:
            self.update["state"] = "idle"


def newer(latest: str | None, current: str | None) -> bool:
    """latest is a later version than current, part by part as numbers, so a part with a leading zero equals the
    same part without it."""
    try:
        return bool(latest and current) and tuple(map(int, latest.split("."))) > tuple(map(int, current.split(".")))
    except ValueError:
        return False


class _Canceled(Exception):
    pass


def _gb(n: float) -> str:
    """Size for a message: 2.5 GB, 40 MB."""
    if n >= 1e9:
        return f"{n / 1e9:.1f} GB"
    return f"{max(1, round(n / 1e6))} MB"


def os_error_text(e: OSError) -> str:
    """A system error for the log without its paths: the user's folder and file names do not go into the log."""
    return f"{e.strerror or type(e).__name__} (errno {e.errno})"


def free_text(folder: Path) -> str:
    """Free space on the folder's disk for a message: 2.5 GB, 40 MB, 0 MB, or ? if it can't be read."""
    try:
        n = shutil.disk_usage(folder).free
    except OSError:
        return "?"
    return _gb(n) if n >= 1e6 else "0 MB"


def _hms(sec) -> str:
    if not sec:
        return "?"
    s = int(sec)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"
