"""HTTP server: the search API and the web interface from web/. One process.

Start: open Shot Library, or uv run python -m tools.launcher start in the project folder
(address http://127.0.0.1:8700).

The server listens only on this computer (127.0.0.1) and lets everyone in without login: there is no login,
so another address in [server] of settings.toml is refused (server/config.py). The Host header
is accepted only as 127.0.0.1 and localhost (protection against DNS rebinding); changing requests from other
pages are rejected.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path

import anyio
import anyio.to_thread
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Path as P, Query as Q, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from tools import jobs

from . import elsewhere, identity
from . import frames as fm
from . import sheet as sh
from . import storyboard as sb
from .archive import MEDIA_HOSTS, PAGE as ARCHIVE_PAGE, Archive, ArchiveError
from .config import LOCAL_HOSTS, PROJECT_ROOT, brand_settings
from .downloader import (AUDIO_FORMATS, CONVERT_TARGETS, DEFAULT_TARGET, PRESETS, Downloader,
                         DownloadError)
from .export import MAX_SHIFT
from .filters import Raw
from . import hosts as hm
from .hosts import Hosts
from .library import ApiError, Library, Query
from .messages import message
from .music import MAX_PATH as MUSIC_MAX_PATH, Music, MusicError
from .commons import MAX_SHEET as COMMONS_SHEET, Commons
from .placing import Placer
from .news import News
from .program import Program
from .setup import Setup
from .nasa import Nasa
from .openarchives import MAX_PAGES as IA_PAGES, MAX_SHEET as IA_SHEET, InternetArchive, OpenArchiveError
from .userdb import UserDBBusyError, UserDBWriteError
from .vimeo import PLAYER_PREFIX as VIMEO_PLAYER, THUMB_PREFIX as VIMEO_COVERS, Vimeo, VimeoError
from .ytcaptions import SAY_MAX
from .watch import MAX_VIDEOS as WATCH_MAX, TEXT_MAX as WATCH_TEXT, Watcher
from .youtube import EMBED_PREFIX as YOUTUBE_EMBED, THUMB_HOST as YOUTUBE_THUMBS, YouTube, YouTubeError

log = logging.getLogger("server")

MAX_QUERY_CHARS = 300
# A request body: the largest the service takes is a pasted list of links (200 000 characters, under 1 MB as UTF-8),
# so 2 MiB leaves room and keeps a program on this Mac from filling the memory with one request.
MAX_BODY = 2 * 2**20
EXPORT_THREADS = 8      # threads waiting for cuts: ffmpeg still runs at most [export] max_jobs at once
HOST_THREADS = 4        # AE and PR placements: each waits for a cut or a download, then for the host
WEB_DIR = PROJECT_ROOT / "web"

CSP = ("default-src 'self'; img-src 'self'; media-src 'self'; style-src 'self'; "
       "script-src 'self'; connect-src 'self'; font-src 'self'; object-src 'none'; "
       "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


def players(youtube_on: bool) -> dict[str, str]:
    """Prefixes of the player URLs that the collection page embeds on a click on a video card: YouTube
    from www.youtube-nocookie.com, Vimeo from player.vimeo.com. An empty string means no player.
    YouTube follows the same switch as covers (covers_on in create_app), Vimeo has no
    switch, like its covers. Both the collection answer (the players field) and the page policy
    (csp, frame-src) take them from here: the page code holds no outside site addresses of its own."""
    return {"youtube": YOUTUBE_EMBED if youtube_on else "", "vimeo": VIMEO_PLAYER}


def csp(archive_on: bool, youtube_on: bool = False) -> str:
    """Page policy. With the Archives tab on, the browser takes previews and videos of archive shots
    straight from the archive storage: only from these hosts and only images and video (video is the
    hover preview in the Archives tab and the clip that plays on a click on the collection page). youtube_on
    is the [youtube] bridge switch (covers_on in create_app): the browser takes video covers from i.ytimg.com,
    images only. Vimeo video covers in a collection are always allowed, but only images and only under
    VIMEO_COVERS (https://i.vimeocdn.com/video/). frame-src: the players that the collection page
    embeds on a click (players), only these two URL prefixes, with the path (/embed/ for YouTube,
    /video/ for Vimeo), not the whole host; YouTube follows the same switch as covers. Always, not
    only on the collection page: the site is one page, a collection opens without a reload, and the
    policy comes from the page the person arrived at. Before the click there is no player. Player scripts
    live inside their frame: script-src and connect-src stay own only."""
    media = " ".join(f"https://{h}" for h in MEDIA_HOSTS) if archive_on else ""
    img = " ".join(x for x in (media, f"https://{YOUTUBE_THUMBS}" if youtube_on else "", VIMEO_COVERS) if x)
    out = CSP
    if img:
        out = out.replace("img-src 'self'", f"img-src 'self' {img}")
    if media:
        out = out.replace("media-src 'self'", f"media-src 'self' {media}")
    frames = " ".join(p for p in players(youtube_on).values() if p)
    return out.replace("default-src 'self';", f"default-src 'self'; frame-src {frames};") if frames else out


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# A bridge sheet cell: shot id, preview number after ":", the film time of the found moment after "@" (open_at).
SHEET_ITEM = re.compile(r"[0-9a-f]{8}-(0|[1-9][0-9]{0,6})(:[0-9])?(@[0-9]{1,6}(\.[0-9]{1,4})?)?")
LINK_NO = re.compile(r"[1-9][0-9]{0,17}", re.ASCII)        # an external item's number in a list (stills)
# Parameter names in the "Invalid value for …" message.
FIELD_NAMES = {"q": "query", "film": "film", "min": "min, s", "max": "max, s", "year": "film year",
               "ok": "placed", "result": "what was placed", "error": "why it wasn't placed",
               "era": "era on screen", "kind": "genre", "type": "film type", "rights": "rights", "res": "resolution",
               "country": "shot in",
               "color": "color", "aspect": "aspect ratio", "has": "only", "no": "hidden", "prefer": "shown first",
               "mix": "mix films", "titles": "push text and titles down", "page": "page", "size": "page size",
               "k": "thumbnail", "mark": "channel logo or mark", "mode": "export mode", "at": "shot",
               "audio": "audio", "margin": "handles", "start": "start offset",
               "end": "end offset", "to": "last shot of the range", "name": "collection name", "shot": "shot",
               "item": "collection item", "board": "collection", "job": "archive", "seed": "showcase",
               "ymin": "years", "ymax": "years", "clip": "archive shot", "clips": "archive shots", "nonce": "nonce",
               "per_film": "shots per film", "not_film": "films to leave out", "job_name": "setup job",
               "not_folder": "folders to leave out", "shots": "shots", "cols": "columns",
               "w": "cell width", "first": "first number", "replace": "replace", "url": "link", "text": "links", "probe": "video",
               "preset": "format", "height": "height", "audio_format": "audio format", "folder": "folder",
               "video": "video", "t": "start time", "title": "title", "note": "caption", "link": "collection item",
               "src": "item kind", "dir": "direction", "group": "caption", "picked": "picked",
               "path": "track path", "passport": "passport", "parts": "parts", "lines": "lines", "part": "part",
               "source": "source", "more": "more like this", "less": "less like this", "convert_to": "convert to",
               "drop": "lines to remove", "videos": "videos", "line": "script line", "reason": "reason", "full": "full watch", "say": "words said",
               "op": "storyboard step", "time": "time", "after": "line above", "id": "collection item", "undo": "step to undo"}


class BoardName(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=1000)


class LinkBody(BaseModel):
    """External collection item: exactly one of clip, video or url (server/links.py). An extra field is
    an error: the client cannot set the title, year, source or preview of a clip or video, the server
    takes them from its memory of the results or from the Vimeo answer. video is a YouTube video id or a
    Vimeo video URL. Exact checks (id pattern, Vimeo URL, photo link) are done by Library.link_add, which
    answers with a clear text; here only types and length limits."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    clip: str | None = Field(default=None, max_length=40)
    video: str | None = Field(default=None, max_length=300)
    t: float | None = Field(default=None, ge=0, le=7 * 24 * 3600)
    end: float | None = Field(default=None, ge=0, le=7 * 24 * 3600)
    url: str | None = Field(default=None, max_length=4000)
    title: str | None = Field(default=None, max_length=1000)
    note: str | None = Field(default=None, max_length=600)


class CopyBody(BaseModel):
    """An external item of another collection to copy (Library.link_copy): its collection, its number and
    optionally a new caption."""
    model_config = ConfigDict(extra="forbid")
    board: str = Field(max_length=20)
    link: int = Field(ge=1, le=2**62)
    note: str | None = Field(default=None, max_length=600)


class PhotoBody(BaseModel):
    """Another page of the same photo for a card without a picture (Library.link_photo): link and title.
    Exact link checks are there; here only types and length limits, as in LinkBody."""
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=4000)
    title: str = Field(max_length=1000)


class NoteBody(BaseModel):
    """Caption of one collection item: an empty string removes the caption."""
    model_config = ConfigDict(extra="forbid")
    note: str = Field(max_length=600)


class LinkEditBody(BaseModel):
    """A change of an external item: its caption (note, as in NoteBody) or its moment in the video (t, and end if
    the passage has one), one of the two at a time."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    note: str | None = Field(default=None, max_length=600)
    t: float | None = Field(default=None, ge=0, le=7 * 24 * 3600)
    end: float | None = Field(default=None, ge=0, le=7 * 24 * 3600)


class GroupBody(BaseModel):
    """Caption of a whole group: note as it stands in the collection answer, to is the new one (empty removes it)."""
    model_config = ConfigDict(extra="forbid")
    note: str = Field(min_length=1, max_length=600)
    to: str = Field(max_length=600)


class StoryBody(BaseModel):
    """Storyboard text change (server/storyboard.py, parse_patch): passport, parts, lines come from the Claude
    bridge at once; part is one part from the page. Here only "which keys"; fields, types and limits are
    checked by parse_patch, which answers with a clear text (story_bad)."""
    model_config = ConfigDict(extra="forbid")
    passport: dict | None = None
    parts: list | None = Field(default=None, max_length=1000)
    lines: list | None = Field(default=None, max_length=1000)
    part: dict | None = None
    drop: list | None = Field(default=None, max_length=1000)


class StoryStep(BaseModel):
    """One step of building the storyboard by hand on the page (storyboard.parse_edit): op and the fields of that step.
    Here only "which keys", as in StoryBody."""
    model_config = ConfigDict(extra="forbid")
    op: str = Field(max_length=20)
    text: str | None = None
    title: str | None = None
    time: str | None = None
    line: str | None = None
    after: str | None = None
    part: int | None = None
    to: int | None = None
    src: str | None = None
    id: int | None = Field(default=None, ge=1, le=2**62)


class StepBody(BaseModel):
    """The storyboard step to undo: its number from the answer to that step."""
    model_config = ConfigDict(extra="forbid")
    undo: str = Field(pattern="^[0-9a-f]{16}$")


class MoveBody(BaseModel):
    """Moves "up" or "down": exactly one of item (shot), link (external item), group (group caption)."""
    model_config = ConfigDict(extra="forbid")
    item: int | None = Field(default=None, ge=1, le=2**62)
    link: int | None = Field(default=None, ge=1, le=2**62)
    group: str | None = Field(default=None, min_length=1, max_length=600)
    dir: str = Field(pattern="^(up|down)$")


class ProbeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=4000)


class MusicBody(BaseModel):
    """Track path from the Claude bridge (server/music.py). An extra field is an error: the client can set
    neither ffmpeg parameters nor its own limits."""
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=MUSIC_MAX_PATH)


class LinksBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=200_000)


class JobBody(BaseModel):
    """Only these fields come from the browser to the downloader, no yt-dlp or ffmpeg parameters: an extra
    field is an error. convert_to: what the best option converts files Premiere will not open into, a value
    from a closed list; a request without the field gets ProRes (DEFAULT_TARGET)."""
    model_config = ConfigDict(extra="forbid")
    probe: str = Field(max_length=40)
    preset: str = Field(pattern="^(" + "|".join(PRESETS) + ")$")
    height: int = Field(default=0, ge=0, le=4320)
    audio_format: str = Field(default="wav", pattern="^(" + "|".join(AUDIO_FORMATS) + ")$")
    start: str | None = Field(default=None, max_length=20)
    end: str | None = Field(default=None, max_length=20)
    folder: str = Field(max_length=2000)
    convert_to: str = Field(default=DEFAULT_TARGET, pattern="^(" + "|".join(CONVERT_TARGETS) + ")$")


class BridgeVideoBody(BaseModel):
    """A video for the Claude bridge's download: the source and the number only. The address is built by the
    server (downloader.bridge_url), so the bridge cannot send yt-dlp to a site of its choosing this way."""
    model_config = ConfigDict(extra="forbid")
    source: str = Field(pattern="^(youtube|vimeo|ia|nasa)$")
    video: str = Field(min_length=1, max_length=200)


class HostProject(BaseModel):
    """The open project's file as the extension's panel tells it ("" when it isn't saved). Only text here: the path
    is checked as input when a press uses it (server/placing.py, Placer.where)."""
    model_config = ConfigDict(extra="forbid")
    path: Annotated[str, Field(max_length=hm.PROJECT_MAX)]


class HostAnswer(BaseModel):
    """The Shot Library extension's answer to a job (server/hosts.py): ok with the placement's summary, or an error
    with its code and the host's own text. server/hosts.py reads only what it knows from them."""
    model_config = ConfigDict(extra="forbid")
    ok: bool
    result: dict | None = None
    error: dict | None = None


class WatchVideo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(pattern="^(youtube|ia)$")
    video: str = Field(min_length=1, max_length=100)
    line: str = Field(min_length=1, max_length=WATCH_TEXT)
    reason: str = Field(min_length=1, max_length=WATCH_TEXT)


class WatchBody(BaseModel):
    """Videos to watch on this Mac for the Claude bridge (server/watch.py): the source and number of each, its
    script line and why it is watched. The server builds the addresses, as for the bridge's downloads."""
    model_config = ConfigDict(extra="forbid")
    videos: list[WatchVideo] = Field(min_length=1, max_length=WATCH_MAX)
    full: bool = False


class BridgeLinkBody(BaseModel):
    """A link to another site for the Download tab's list: the server does not open it on this request."""
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=2000)


def foreign(request: Request) -> bool:
    """The request came from another page. The browser sets Origin and Sec-Fetch-Site itself, a page cannot
    fake them: own address means the same Host, Sec-Fetch-Site only same-origin (same-site would let in a
    page from another port of this computer). A request without both headers is not caught by this check:
    that is how both the bridge and an image on another page come in a browser without Sec-Fetch-Site. So
    changing requests and those that send the server online also need a positive mark of the own page or
    the bridge (marked)."""
    origin = request.headers.get("origin")
    site = request.headers.get("sec-fetch-site")
    host = request.headers.get("host", "")
    # The whole string: a browser sends the origin in lower case and without a path, so any other spelling of the
    # own address (HTTP://, a trailing slash) is not the own page.
    if origin is not None and origin != f"http://{host}":
        return True
    return site is not None and site != "same-origin"


BRIDGE_HEADER = "x-shot-library-bridge"      # sent by the Claude bridge (mcp/server/api.mjs)


def not_from_page(request: Request) -> None:
    """Routes only the Claude bridge calls (YouTube, Vimeo, Internet Archive, and the Download tab's video by
    number and its link list): for a program, not for a page. Two signs at once. Negative: the browser sets Origin
    or Sec-Fetch-Site itself on any page request and on navigation to an address; the bridge does not send them.
    Positive: the bridge sends its own BRIDGE_HEADER. An <img src> image, a form or a simple page request cannot
    set such a header, and a request with a custom header from another page is first negotiated by the browser
    with the server (preflight), and the server does not agree. This way a browser or web view that does not send
    Sec-Fetch-Site to http://127.0.0.1 still cannot make the server go online for the bridge.
    This is neither a secret nor a login: a program on this Mac can set the header, as for any service address.
    It sits as a route dependency (Depends): it runs before parameters and body are parsed, so a page
    gets 403 even if it sent a valid request."""
    if not from_bridge(request):
        raise ApiError(403, "foreign_origin")


def page_only(request: Request) -> None:
    """Routes only the service's own page calls, with its mark from its own address: the Settings tab and the
    program, the AE and PR buttons (they put clips into After Effects or Premiere Pro), building the storyboard by hand
    and the Download tab's own box and buttons. Another page is already stopped by guard (foreign_origin); the Claude
    bridge, whose mark is otherwise as good, gets page_only here. Like the other marks this is neither a secret nor a
    login: a program on this Mac can set the header."""
    if request.headers.get(PAGE_HEADER) != "1" or request.headers.get(BRIDGE_HEADER) is not None \
            or not marked(request):
        raise ApiError(403, "page_only")


EXTENSION_ROUTE = re.compile(r"/api/hosts/(ae|pr)/(next|project|jobs/[^/]+)")


def extension_route(request: Request) -> bool:
    """The routes of the Shot Library extension in After Effects and Premiere Pro (server/hosts.py)."""
    return EXTENSION_ROUTE.fullmatch(request.url.path) is not None


def from_extension(request: Request) -> bool:
    """The Shot Library extension: its own header naming the host of the route, and nothing a web page sends. The
    CEP panels ask through Node's http module and send no Origin. A web page always sends its Origin and
    Sec-Fetch-Site, and cannot add HOST_HEADER without the service's consent (preflight), so it can neither take a
    job nor answer one. The page and the Claude bridge have routes of their own and none here. Like
    the other marks this is neither a secret nor a login: a program on this Mac can set the header."""
    m = EXTENSION_ROUTE.fullmatch(request.url.path)
    h = request.headers
    return (m is not None and h.get(hm.HOST_HEADER) == m.group(1)
            and h.get("origin") is None and h.get("sec-fetch-site") in (None, "none")
            and h.get(PAGE_HEADER) is None and h.get(BRIDGE_HEADER) is None)


def from_bridge(request: Request) -> bool:
    """Both signs of the Claude bridge (not_from_page): its own header and no Origin or Sec-Fetch-Site."""
    return request.headers.get("origin") is None and request.headers.get("sec-fetch-site") is None \
        and request.headers.get(BRIDGE_HEADER) == "1"


PAGE_HEADER = "x-shot-library-page"          # sent by the own page in every request (web/app.js, api())


def marked(request: Request) -> bool:
    """Positive mark: the request was sent by the own page or the bridge. The own page sends PAGE_HEADER from
    its own address (another page cannot send such a header without the server's consent: preflight, and
    the server does not consent), the bridge sends its BRIDGE_HEADER without Origin and Sec-Fetch-Site.
    Without the mark come an <img src> image, a form, navigation to an address and a program without the
    header. The mark is needed because checking foreign Origin and Sec-Fetch-Site alone is not enough: a
    browser or web view that does not send them (Safari before 16.4) would let another page send the server
    to the archive with outside text through an image. This is neither a secret nor a
    login: a program on this Mac can set the header, as for any service address."""
    if request.headers.get(PAGE_HEADER) == "1":
        return not foreign(request) and request.headers.get("sec-fetch-site") in (None, "same-origin")
    if request.headers.get(BRIDGE_HEADER) == "1":
        return request.headers.get("origin") is None and request.headers.get("sec-fetch-site") is None
    return False


def needs_mark(request: Request) -> bool:
    """The request changes data or sends the server online. Changing methods; everything that sends the server
    to the Moving Image Archive (search, preview sheet), to Internet Archive and Wikimedia Commons
    (/api/openarchives/) and to YouTube (yt-dlp, covers): reading /api/archive/* and /api/youtube/* from another page would send the
    server online without the user's action. The same for the Figma board (storyboard.svg: the server fetches
    clip and video covers), the archive clip file URL for the player on the collection page
    (…/links/{id}/video), the stills of collection cards (…/stills) and Vimeo video frames for the bridge
    (/api/vimeo/: yt-dlp on Vimeo)."""
    path = request.url.path
    return (request.method not in SAFE_METHODS or path.startswith(("/api/archive/", "/api/youtube/", "/api/openarchives/",
                                                                     "/api/vimeo/"))
            or (path.startswith("/api/boards/") and path.endswith(("/video", "/stills", "/storyboard.svg"))))


def foreign_read(request: Request) -> bool:
    """A read of /api/ or /media/ that the browser says came from another site: Sec-Fetch-Site cross-site, or
    same-site (a page on another port of this computer). Such a page cannot read the answer (CORP, no CORS), but
    an <img>, <video> or fetch would still make the server work: stream a proxy from the drive, start ffmpeg, and
    let the page time the answer to learn whether a shot or a collection exists. Allowed: a top-level navigation
    (Sec-Fetch-Mode navigate to a document), which the person sees in the address bar; the own page
    (same-origin); an address typed by hand (none); and the bridge and programs on this Mac, which send no
    Sec-Fetch-Site."""
    if not request.url.path.startswith(("/api/", "/media/")):
        return False
    if request.headers.get("sec-fetch-site") not in ("cross-site", "same-site"):
        return False
    return not (request.headers.get("sec-fetch-mode") == "navigate"
                and request.headers.get("sec-fetch-dest") in (None, "document"))


# YouTube video id and a moment in the video for the bridge routes (/api/youtube/bridge/*).
VideoId = Annotated[str, Q(min_length=11, max_length=11, pattern=r"^[A-Za-z0-9_-]{11}$")]
WatchSource = Annotated[str, Q(pattern="^(youtube|ia)$")]
WatchVideoId = Annotated[str, Q(min_length=1, max_length=100)]
# Vimeo video id for bridge frames (/api/vimeo/bridge/*): digits without a leading zero, like vimeo.ID_RE.
VimeoId = Annotated[str, Q(min_length=1, max_length=12, pattern=r"^[1-9][0-9]{0,11}$")]
Seconds = Annotated[float | None, Q(ge=0, le=7 * 24 * 3600)]
# Spoken words to look up in the video subtitles (server/ytcaptions.py): searched in server memory, not sent online.
Say = Annotated[str | None, Q(min_length=1, max_length=SAY_MAX)]
Shift = Annotated[int, Q(ge=-MAX_SHIFT, le=MAX_SHIFT)]
# Edge of a collection item: None means not given (with replace such an edge stays as it is, Library.board_add).
EdgeShift = Annotated[int | None, Q(ge=-MAX_SHIFT, le=MAX_SHIFT)]
ShotParam = Annotated[str, Q(max_length=40)]
Src = Annotated[str, P(pattern="^(item|link)$")]          # pick mark: a shot or an external item
ItemNo = Annotated[int, P(ge=1, le=2**62)]
HostKey = Annotated[str, P(pattern="^(ae|pr)$")]          # After Effects or Premiere Pro (server/hosts.py)


# Shared result parameters.

Many = Annotated[list[str] | None, Q(max_length=20)]
# How many films one request can name, in film and in not_film, and how many folders. Each is one click of the user's
# (a whole folder goes as not_folder, not as a list of its films), so the size of the library doesn't matter here: the
# limit only keeps a page address within what the server reads (64 KB of headers). The page cuts at the same number
# (web/app.js, MAX_FILMS).
MAX_FILMS = 2000
Films = Annotated[list[str] | None, Q(max_length=MAX_FILMS)]
One = Annotated[str | None, Q(max_length=40)]


def query(film: Films = None, not_film: Films = None, not_folder: Films = None,
          type: Many = None,  # noqa: A002
          per_film: Annotated[int | None, Q(ge=1, le=120)] = None,
          min: Annotated[float | None, Q(ge=0, le=36000)] = None,  # noqa: A002
          max: Annotated[float | None, Q(ge=0, le=36000)] = None,  # noqa: A002
          page: Annotated[int, Q(ge=1, le=1000)] = 1,
          size: Annotated[int, Q(ge=1, le=120)] = 48,
          year: One = None, era: Many = None, kind: Many = None, rights: Many = None, res: One = None,
          country: Many = None, mark: One = None, color: One = None, aspect: One = None,
          has: Many = None, no: Many = None, prefer: Many = None,
          mix: bool | None = None, titles: bool | None = None) -> Query:
    raw = Raw(not_folder=not_folder, type=type, year=year, era=era, kind=kind, rights=rights, country=country,
              res=res, mark=mark, color=color, aspect=aspect,
              has=has, no=no, prefer=prefer, mix=mix, titles=titles)
    return Query(films=[f for f in film if f] if film else None, min_duration=min, max_duration=max,
                 page=page, size=size, raw=raw, not_films=[f for f in not_film if f] if not_film else None,
                 per_film=per_film)

Params = Annotated[Query, Depends(query)]
MAX_MARKS = 40   # shots marked "more like this" and "less like this" together


def split_ids(values: list[str] | None) -> list[str]:
    """["a,b", "c"] -> ["a", "b", "c"], empty parts dropped, order kept."""
    return [x.strip() for v in values or [] for x in v.split(",") if x.strip()]


def sheet_list(text: str) -> list[str]:
    """The comma-separated list a bridge sheet is asked for, empty parts dropped. An empty list is 400 sheet_empty,
    before any preview is fetched."""
    ids = [x for x in text.split(",") if x]
    if not ids:
        raise ApiError(400, "sheet_empty")
    return ids


NOT_FOUND_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Nothing here · Shot Library</title><link rel="icon" href="/favicon.svg?v=2" type="image/svg+xml">
<link rel="stylesheet" href="/app.css"></head>
<body><main><p class="empty">Nothing here. Check the address or <a href="/">go back to the home page</a>.</p></main></body></html>
"""


def error(status: int, code: str, headers: dict | None = None, **params) -> JSONResponse:
    return JSONResponse({"error": code, "message": message(code, **params)}, status_code=status,
                        headers=headers)


class BodyLimit:
    """Refuses a request body over limit bytes with 413 body_too_large before the route reads it. A chunked body
    (Transfer-Encoding) is read here up to the limit and handed on whole; otherwise Content-Length decides.
    Transfer-Encoding is checked first: with both headers the HTTP parser reads the body as chunked and ignores
    Content-Length (RFC 9112, 6.3), so a small Content-Length must not let a large chunked body through."""

    def __init__(self, app, limit: int = MAX_BODY):
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        if b"transfer-encoding" not in headers:
            length = headers.get(b"content-length")
            if length is not None and (not length.isdigit() or int(length) > self.limit):
                return await self.refuse(scope, receive, send)
            return await self.app(scope, receive, send)
        chunks, total = [], 0
        while True:
            m = await receive()
            if m["type"] != "http.request":
                return                          # the client went away
            chunks.append(m.get("body", b""))
            total += len(chunks[-1])
            if total > self.limit:
                return await self.refuse(scope, receive, send)
            if not m.get("more_body"):
                break
        whole = {"type": "http.request", "body": b"".join(chunks), "more_body": False}

        async def replay():
            nonlocal whole
            if whole is not None:
                m, whole = whole, None
                return m
            return await receive()

        return await self.app(scope, replay, send)

    async def refuse(self, scope, receive, send):
        await error(413, "body_too_large", max=self.limit // 2**20)(scope, receive, send)


PAGE_FILES = (".js", ".css", ".html", ".json")


def page_build(web_dir: Path) -> str | None:
    """A short hash of the page's own files (scripts, styles, HTML, texts), taken when the service starts. An update
    restarts the service; an open page compares this with the build it started with and reloads (web/app.js,
    checkUpdate). None without the folder."""
    if not web_dir.is_dir():
        return None
    h = hashlib.sha256()
    for p in sorted(web_dir.rglob("*")):
        if p.suffix in PAGE_FILES and p.is_file():
            h.update(p.relative_to(web_dir).as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()[:12]


def create_app(library: Library, web_dir: Path = WEB_DIR, archive: Archive | None = None,
               downloader: Downloader | None = None, youtube: YouTube | None = None,
               music: Music | None = None, vimeo: Vimeo | None = None,
               frames: "fm.Frames | None" = None, ia: InternetArchive | None = None,
               brand: "sb.Brand | None" = None, commons: Commons | None = None,
               hosts: Hosts | None = None, watcher: Watcher | None = None, nasa: Nasa | None = None,
               program: Program | None = None, setup: Setup | None = None) -> FastAPI:
    """archive: Moving Image Archive client; if not given, from the [archive] section of settings.toml.
    downloader: the downloader; if not given, from the [downloader] section of settings.toml.
    youtube: YouTube for the Claude bridge; if not given, from the [youtube] section of settings.toml.
    music: track tempo measurement for the Claude bridge; if not given, from the [music] section.
    vimeo: oEmbed requests for Vimeo videos in collections (server/vimeo.py); if not given, the real one.
    frames: still frames of the chosen moment of videos in collections (server/frames.py); if not given, the
    real ones, through the downloader's yt-dlp and ffmpeg and the shared YouTube launch queue.
    ia: Internet Archive search for the Claude bridge (server/openarchives.py); if not given, from the [ia] section.
    commons: Wikimedia Commons photo search for the Claude bridge (server/commons.py); if not given, from the
    [commons] section.
    nasa: NASA Image and Video Library for the Claude bridge and the downloader (server/nasa.py); if not given, from
    the [nasa] section.
    watcher: watching other videos on this Mac for the Claude bridge (server/watch.py); if not given, in the data
    folder.
    brand: the studio name, logo and heading font of the storyboard (server/storyboard.py, Brand); if not given,
    from the [storyboard] section.
    hosts: the job queues for the Shot Library extension in After Effects and Premiere Pro, behind the AE and PR
    buttons (server/hosts.py); if not given, one that keeps its marker in the library's data folder.
    program: Update, Check and Turn off of the Settings tab (server/program.py); if not given, the real ones.
    setup: the folders and the long jobs of the same tab (server/setup.py); if not given, the real ones."""
    app = FastAPI(title="Shot Library", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.library = library
    build = page_build(web_dir)
    mia = archive if archive is not None else Archive.from_settings(library.data, glossary=library.glossary)
    app.state.archive = mia

    def films_folder() -> Path | None:
        try:
            from .config import films_dir
            return films_dir()
        except (ValueError, OSError):
            return None

    if downloader is None:
        downloader = Downloader.from_settings(library.data, films_folder())
    dl = downloader
    app.state.downloader = dl
    mu = music if music is not None else Music.from_settings(library.data, films_folder())
    app.state.music = mu
    yt = youtube if youtube is not None else YouTube.from_settings(dl, glossary=library.glossary)
    app.state.youtube = yt
    vim = vimeo if vimeo is not None else Vimeo()
    app.state.vimeo = vim
    oa = ia if ia is not None else InternetArchive.from_settings()
    app.state.ia = oa
    wc = commons if commons is not None else Commons.from_settings()
    app.state.commons = wc
    ns = nasa if nasa is not None else Nasa.from_settings(dl)
    app.state.nasa = ns
    dl.nasa = ns
    dl.youtube = yt
    if watcher is None:
        from .config import settings_path
        # The programs a watch runs (yt-dlp and ffmpeg): a missing one is named before anything is downloaded.
        watcher = Watcher(library.data, yt, oa, settings_file=settings_path(),
                          programs=lambda: [n for n, f in (("yt-dlp", dl.ytdlp), ("ffmpeg", dl.ffmpeg)) if not f()])
    wt = watcher
    app.state.watcher = wt
    mark = brand if brand is not None else brand_settings()
    app.state.brand = mark
    busy = lambda: dl.busy() or library.busy()             # noqa: E731  (what a restart of the service would cut short)
    prog = program if program is not None else Program(library.data, busy=busy, news=News.from_settings(library.data))
    app.state.program = prog
    su = setup if setup is not None else Setup(library, ask=dl.ask_folder, busy=busy, watching=wt.running)
    app.state.setup = su
    hs = hosts if hosts is not None else Hosts(library.data)
    app.state.hosts = hs
    placer = Placer(library, mia, dl, hs)
    cards = placer.cards
    # YouTube video covers from i.ytimg.com and the YouTube player on the collection page: only with YouTube
    # on for the bridge ([youtube] bridge), since it is Claude who adds videos to collections. The only place
    # where this is decided: the page policy (csp), the covers field in GET /api/youtube/info, the collection
    # players, the covers on the Figma board and the still frames take it from here.
    covers_on = yt.bridge
    page_csp = csp(mia.enabled, covers_on)
    # YouTube frames follow the same switch as covers and the YouTube player on the collection page; Internet
    # Archive film covers follow the [ia] switch, NASA video pictures [nasa], pictures of US National Archives
    # records from their Commons copies the [commons] switch.
    fr = frames if frames is not None else fm.for_app(library, yt, dl, covers_on, ia=oa, commons=wc.enabled,
                                                      nasa=ns)
    library.frames = fr
    app.state.frames = fr
    service_key = identity.load_or_create(library.data, used_before=getattr(library.user, "existed", False))
    lib = library

    def threads(name: str, size: int) -> anyio.CapacityLimiter:
        """Own threads for slow requests (app.state.<name>_limiter): the shared FastAPI pool does not wait
        behind them. Created on the first request: a running event loop is needed."""
        key = f"{name}_limiter"
        if getattr(app.state, key, None) is None:
            setattr(app.state, key, anyio.CapacityLimiter(size))
        return getattr(app.state, key)

    # --- protection and headers -------------------------------------------------------

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # Changing requests and everything that sends the server online (needs_mark) only from the own page and
        # from the bridge: another page gets 403 by Origin and Sec-Fetch-Site, and a request without the mark of
        # the own page or the bridge (marked) gets its own 403 (no_page_mark), whose text asks to reload the page.
        # Reads of the library from another site get 403 too (foreign_read).
        if foreign_read(request):
            return error(403, "foreign_origin")
        if extension_route(request):
            if not from_extension(request):
                return error(403, "extension_only")
        elif needs_mark(request):
            if foreign(request):
                return error(403, "foreign_origin")
            if not marked(request):
                return error(403, "no_page_mark")
        response = await call_next(request)
        h = response.headers
        h.setdefault("Content-Security-Policy", page_csp)
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("Referrer-Policy", "no-referrer")
        # The browser does not resolve site addresses from the page links in advance (archive, "Search elsewhere"):
        # on http pages Chrome would otherwise ask DNS about every link host even before a click.
        h.setdefault("X-DNS-Prefetch-Control", "off")
        h.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        if request.url.path.startswith("/api/"):
            h.setdefault("Cache-Control", "no-store")
        elif not request.url.path.startswith("/media/"):
            # The browser revalidates the page, script and styles with the server every time: after an
            # interface update nobody stays on the old version.
            h.setdefault("Cache-Control", "no-cache")
        return response

    app.add_middleware(BodyLimit)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(LOCAL_HOSTS))

    @app.exception_handler(ApiError)
    async def api_error(request: Request, e: ApiError):
        # vimeo_busy: own limit of requests to Vimeo per minute, seconds until a free slot.
        headers = {"Retry-After": str(e.params.get("seconds", 60))} if e.code == "vimeo_busy" else None
        return error(e.status, e.code, headers=headers, **e.params)

    @app.exception_handler(sh.EmptySheet)
    async def empty_sheet(request: Request, e: sh.EmptySheet):
        return error(400, "sheet_empty")

    @app.exception_handler(ArchiveError)
    async def archive_error(request: Request, e: ArchiveError):
        headers = {"Retry-After": str(e.params.get("retry", 60))} if e.status == 503 else None
        return error(e.status, e.code, headers=headers, **e.params)

    @app.exception_handler(OpenArchiveError)
    async def open_archive_error(request: Request, e: OpenArchiveError):
        headers = {"Retry-After": str(e.params.get("retry", 60))} if e.status == 503 else None
        return error(e.status, e.code, headers=headers, **e.params)

    @app.exception_handler(YouTubeError)
    async def youtube_error(request: Request, e: YouTubeError):
        # yt_busy carries exact seconds until the nearest free launch; the pause after a robot check
        # goes in minutes.
        wait = e.params.get("seconds") or 60 * e.params.get("minutes", 30)
        headers = {"Retry-After": str(wait)} if e.status == 503 else None
        return error(e.status, e.code, headers=headers, **e.params)

    @app.exception_handler(VimeoError)
    async def vimeo_error(request: Request, e: VimeoError):
        # Vimeo frames for the bridge: the limit and the pause after a robot check name seconds.
        headers = {"Retry-After": str(e.params.get("seconds", 60))} if e.status == 503 else None
        return error(e.status, e.code, headers=headers, **e.params)

    @app.exception_handler(DownloadError)
    async def download_error(request: Request, e: DownloadError):
        return error(e.status, e.code, **e.params)

    @app.exception_handler(MusicError)
    async def music_error(request: Request, e: MusicError):
        headers = {"Retry-After": "5"} if e.code == "music_busy" else None
        return error(e.status, e.code, headers=headers, **e.params)

    @app.exception_handler(UserDBWriteError)
    async def userdb_write(request: Request, e: UserDBWriteError):
        return error(503, "userdb_write_failed")

    @app.exception_handler(UserDBBusyError)
    async def userdb_busy(request: Request, e: UserDBBusyError):
        return error(503, "userdb_busy")

    @app.exception_handler(RequestValidationError)
    async def bad_param(request: Request, e: RequestValidationError):
        field = next((str(x) for err in e.errors() for x in reversed(err.get("loc", ())) if isinstance(x, str)
                      and x not in ("query", "path", "body")), "?")
        if field == "q" and any(err.get("type") == "string_too_long" for err in e.errors()):
            return error(400, "query_too_long", max=MAX_QUERY_CHARS)
        # The request body is sent by the page, not by a person: it cannot be fixed in the filters or the address.
        # An empty or unreadable body goes without a field name. The error code is the same.
        body = any((err.get("loc") or ("",))[0] == "body" for err in e.errors())
        if body or field == "?":
            text = message("bad_body", field=FIELD_NAMES.get(field, field)) if field != "?" else message("bad_request")
            return JSONResponse({"error": "bad_param", "message": text}, status_code=400)
        return error(400, "bad_param", field=FIELD_NAMES.get(field, field))

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, e: StarletteHTTPException):
        if e.status_code == 405:
            return error(405, "method_not_allowed")
        if e.status_code == 404:
            # A wrong page address in the browser: a short page with a link to the home page, not raw
            # JSON. /api/ and /media/ answer with JSON.
            path = request.url.path
            if request.method == "GET" and not path.startswith(("/api/", "/media/")):
                return HTMLResponse(NOT_FOUND_PAGE, status_code=404)
            return error(404, "not_found")
        return error(e.status_code, "internal")

    @app.exception_handler(Exception)
    async def crash(request: Request, e: Exception):
        log.exception("error while handling %s %s", request.method, request.url.path)
        return error(500, "internal")

    # --- API ------------------------------------------------------------------------

    @app.get("/api/health")
    def health(request: Request, nonce: Annotated[str | None, Q(max_length=64)] = None, films: bool = False):
        # nonce from the Claude bridge: port_proof = HMAC of the service key over the port and the number
        # (server/identity.py); with it the bridge tells our service from another program on its port, including one
        # that forwards the number to our service on another port. The port is that of the socket the request came in
        # on, not the Host header. Without nonce the answer has no port and port_proof fields.
        h = lib.health()
        h["service"] = "shot-library"
        # Whether there is a Download tab: by it the page shows the header item and the button on videos. The
        # details (/api/download/info) are asked only when the Download or Settings tab is opened.
        h["download"] = bool(dl.s.enabled)
        # The build of the page's files: a page that started with another one reloads (page_build)
        h["page_build"] = build
        # The newer version of Shot Library, if one is out: a dot on the Settings tab. Only the own page asks, and its
        # question is what starts the daily request to GitHub (server/news.py).
        if request.headers.get(PAGE_HEADER) == "1" and marked(request):
            h["new_version"] = prog.page_open()
        if nonce is not None:
            if not identity.NONCE_RE.fullmatch(nonce):
                raise ApiError(400, "bad_param", field="nonce")
            server = request.scope.get("server")
            port = server[1] if server and isinstance(server[1], int) else None
            h["port"] = port
            h["port_proof"] = identity.port_proof(service_key, port, nonce) if service_key and port else None
        if films and not foreign(request):
            # films=1 (tools.doctor): whether the service itself can read the films folder. macOS gives access to an
            # external drive to the program that started the server, so Terminal may see the drive while the service
            # does not. Only reading the listing and one byte; not done by default: the drive may sleep, and /api/health
            # is asked often. From another page films=1 does nothing: it cannot make the server read the drive.
            h["films_access"] = lib.exporter.sources.access()
        return h

    # The Settings tab (server/program.py), all of it for its own page only: not for the Claude bridge and not for
    # another page.
    @app.get("/api/program", dependencies=[Depends(page_only)])
    def program_info():
        return prog.info()

    @app.post("/api/program/update", dependencies=[Depends(page_only)])
    def program_update():
        return prog.update()

    @app.post("/api/program/check", dependencies=[Depends(page_only)])
    async def program_check():
        return await anyio.to_thread.run_sync(prog.check, limiter=threads("program", 1))

    @app.post("/api/program/off", dependencies=[Depends(page_only)])
    def program_off():
        return prog.turn_off()

    # Setup in the same tab (server/setup.py), all of it for the page only: it shows folders of this Mac, reads the
    # drive and starts jobs that take hours.
    @app.get("/api/setup", dependencies=[Depends(page_only)])
    def setup_info():
        return su.info()

    @app.get("/api/setup/videos", dependencies=[Depends(page_only)])
    async def setup_videos():
        return await anyio.to_thread.run_sync(su.videos, limiter=threads("setup", 2))

    @app.post("/api/setup/films", dependencies=[Depends(page_only)])
    async def setup_films():
        return await anyio.to_thread.run_sync(su.choose_films, limiter=threads("setup", 2))

    @app.post("/api/setup/library", dependencies=[Depends(page_only)])
    async def setup_library():
        return await anyio.to_thread.run_sync(su.choose_library, limiter=threads("setup", 2))

    @app.post("/api/setup/jobs/{job_name}", dependencies=[Depends(page_only)])
    def setup_job(job_name: Literal["models", "films", "speech", "captions"]):
        return su.start(job_name)

    @app.post("/api/setup/stop", dependencies=[Depends(page_only)])
    def setup_stop():
        return su.stop()

    @app.get("/api/films")
    def films():
        return lib.films()

    @app.get("/api/filters")
    def filters():
        return lib.filters()

    @app.get("/api/themes")
    def themes():
        return lib.themes()

    @app.get("/api/films/{film_id}/shots")
    def film_shots(film_id: str, p: Params, at: Annotated[str | None, Q(max_length=40)] = None):
        return lib.film_shots(film_id, p, at)

    @app.get("/api/search")
    def search(p: Params, q: Annotated[str, Q(max_length=MAX_QUERY_CHARS)] = "", more: Many = None,
               less: Many = None):
        # more, less: shots marked "more like this" and "less like this" (the bridge), comma-separated or repeated.
        marks = [split_ids(more), split_ids(less)]
        if len(marks[0]) + len(marks[1]) > MAX_MARKS:
            raise ApiError(400, "bad_param", field=FIELD_NAMES["more"])
        return lib.search_text(q, p, *marks)

    @app.get("/api/search/told")
    def search_told(p: Params, q: Annotated[str, Q(max_length=MAX_QUERY_CHARS)] = ""):
        # The bridge's second list: shots whose caption names what the query asks (server/captions.py).
        return lib.search_told(q, p)

    @app.get("/api/speech")
    def speech_search(say: Annotated[str, Q(max_length=MAX_QUERY_CHARS)] = "",
                      size: Annotated[int, Q(ge=1, le=48)] = 24, in_a_row: bool = False,
                      film: Films = None, not_film: Films = None, not_folder: Films = None):
        # Words said in the films (pipeline speech): read from memory, nothing goes online.
        return lib.said(say, size, in_a_row, split_ids(film), split_ids(not_film), not_folder)

    @app.get("/api/elsewhere")
    def search_elsewhere(q: Annotated[str, Q(max_length=MAX_QUERY_CHARS)] = ""):
        # This route does not go online.
        return elsewhere.links(q, lib.glossary)

    # --- YouTube (server/youtube.py) ------------------------------------------------------------
    # Search and the full video request wait for yt-dlp up to 40 s: own threads, as for the archive.

    def yt_threads():
        return threads("youtube", 4)

    @app.get("/api/youtube/info")
    def youtube_info():
        # covers: the prefix of cover URLs the page policy allows, or empty. The page
        # inserts a collection video's cover only if its URL starts with this string.
        return yt.info() | {"covers": f"https://{YOUTUBE_THUMBS}/" if covers_on else ""}

    # Bridge routes send the server to YouTube and i.ytimg.com, so they answer only a program, not
    # a page: a request from any browser, even from the own page, is rejected (not_from_page).

    @app.get("/api/youtube/bridge/search", dependencies=[Depends(not_from_page)])
    async def youtube_bridge_search(q: Annotated[str, Q(min_length=1, max_length=MAX_QUERY_CHARS)]):
        return await anyio.to_thread.run_sync(lambda: yt.search(q), limiter=yt_threads())

    @app.get("/api/youtube/bridge/sheet", dependencies=[Depends(not_from_page)])
    async def youtube_bridge_sheet(videos: Annotated[str, Q(max_length=24 * 12)],
                                   cols: Annotated[int, Q(ge=1, le=8)] = 5,
                                   w: Annotated[int, Q(ge=120, le=480)] = 256,
                                   first: Annotated[int, Q(ge=1, le=1000)] = 1):
        # Cover sheet: the server itself fetches covers from i.ytimg.com, only for videos from its recent
        # results, into memory. Grey cells (cover did not come, not an image) are counted in X-Sheet-Missing.
        ids = sheet_list(videos)
        images = await anyio.to_thread.run_sync(lambda: yt.covers(ids), limiter=yt_threads())
        body, grey = await anyio.to_thread.run_sync(
            lambda: sh.render(list(zip(images, ids)), cols, w, ratio=9 / 16, first=first))
        return Response(body, media_type="image/jpeg", headers={"X-Sheet-Missing": str(grey)})

    @app.get("/api/youtube/bridge/video", dependencies=[Depends(not_from_page)])
    async def youtube_bridge_video(video: VideoId, start: Seconds = None, end: Seconds = None,
                                   n: Annotated[int, Q(ge=1, le=48)] = 48, say: Say = None):
        # say: spoken words. The server fetches the video's subtitle file from www.youtube.com/api/timedtext and
        # searches them in its own memory; the words themselves do not go online.
        return await anyio.to_thread.run_sync(lambda: yt.frames_info(video, start, end, n, say), limiter=yt_threads())

    @app.get("/api/youtube/bridge/frames", dependencies=[Depends(not_from_page)])
    async def youtube_bridge_frames(video: VideoId, start: Seconds = None, end: Seconds = None,
                                    n: Annotated[int, Q(ge=1, le=48)] = 48,
                                    cols: Annotated[int, Q(ge=1, le=8)] = 8,
                                    w: Annotated[int, Q(ge=120, le=480)] = 190, say: Say = None):
        # Storyboard frame sheet of one video with timecodes in the cells, in memory. With say: 4 frames
        # around each place where the words are spoken.
        cells = await anyio.to_thread.run_sync(lambda: yt.frames_cells(video, start, end, n, say), limiter=yt_threads())
        body, grey = await anyio.to_thread.run_sync(lambda: sh.render(cells, cols, w, ratio=9 / 16))
        return Response(body, media_type="image/jpeg", headers={"X-Sheet-Missing": str(grey)})

    # --- Watching other videos on this Mac for the Claude bridge (server/watch.py) ------------------------------
    # plan only estimates the time; start runs a list plan showed in the last half hour, in the background, one
    # video at a time. Downloads go to YouTube or archive.org at an address the server builds itself, so these
    # routes answer only a program, not a page.

    def watch_videos(body: WatchBody) -> list[dict]:
        return [{"source": v.source, "id": v.video, "line": v.line, "reason": v.reason} for v in body.videos]

    @app.post("/api/watch/bridge/plan", dependencies=[Depends(not_from_page)])
    async def watch_plan(body: WatchBody):
        return await anyio.to_thread.run_sync(lambda: wt.plan(watch_videos(body), body.full), limiter=yt_threads())

    @app.post("/api/watch/bridge/start", dependencies=[Depends(not_from_page)])
    async def watch_start(body: WatchBody):
        if jobs.running(lib.data):
            raise ApiError(409, "watch_job")
        return await anyio.to_thread.run_sync(lambda: wt.start(watch_videos(body), body.full), limiter=yt_threads())

    @app.get("/api/watch/bridge/status", dependencies=[Depends(not_from_page)])
    def watch_status():
        return wt.status()

    @app.get("/api/watch/bridge/shots", dependencies=[Depends(not_from_page)])
    def watch_shots(source: WatchSource, video: WatchVideoId, page: Annotated[int, Q(ge=1, le=1000)] = 1):
        return wt.shots(source, video, page)

    @app.get("/api/watch/bridge/sheet", dependencies=[Depends(not_from_page)])
    async def watch_sheet(source: WatchSource, video: WatchVideoId, page: Annotated[int, Q(ge=1, le=1000)] = 1,
                          cols: Annotated[int, Q(ge=1, le=8)] = 8, w: Annotated[int, Q(ge=120, le=480)] = 190):
        # One preview frame a shot from the watch folder's own data, in memory.
        body, grey = await anyio.to_thread.run_sync(lambda: wt.sheet(source, video, page, cols, w))
        return Response(body, media_type="image/jpeg", headers={"X-Sheet-Missing": str(grey)})

    # --- Vimeo video frames for the Claude bridge (server/frames.py) ---------------------------------------
    # youtube_frames with a Vimeo URL. The same way as a still frame: yt-dlp takes about a second of video around
    # each of 12 moments, and the pieces are deleted at once. The user's Vimeo cookie, if set, goes only to a video
    # that asks for a sign-in. Only for a program, not a page.
    # Own threads: a sheet waits for yt-dlp up to a minute and a half and must not take YouTube search threads.
    # Details (/video, oEmbed only) and sheets (/frames) have separate threads: a quick question about a video does
    # not wait behind sheets. Sheets do not pile up: one is being taken, one waits,
    # the next gets vimeo_frames_busy at once (Frames._sheet_frames).

    def vimeo_threads(name: str):
        return threads(f"vimeo_{name}", 3)

    @app.get("/api/vimeo/bridge/video", dependencies=[Depends(not_from_page)])
    async def vimeo_bridge_video(video: VimeoId, start: Seconds = None, end: Seconds = None,
                                 n: Annotated[int, Q(ge=1, le=fm.SHEET_MAX)] = fm.SHEET_FRAMES):
        return await anyio.to_thread.run_sync(lambda: fr.sheet_info(vim, video, start, end, n), limiter=vimeo_threads("info"))

    @app.get("/api/vimeo/bridge/frames", dependencies=[Depends(not_from_page)])
    async def vimeo_bridge_frames(video: VimeoId, start: Seconds = None, end: Seconds = None,
                                  n: Annotated[int, Q(ge=1, le=fm.SHEET_MAX)] = fm.SHEET_FRAMES,
                                  cols: Annotated[int, Q(ge=1, le=8)] = 4,
                                  w: Annotated[int, Q(ge=120, le=480)] = 320):
        # The sheet is put together in memory, not written to disk. Grey cells (frame did not come) in X-Sheet-Missing.
        cells = await anyio.to_thread.run_sync(lambda: fr.sheet_cells(vim, video, start, end, n), limiter=vimeo_threads("sheet"))
        body, grey = await anyio.to_thread.run_sync(lambda: sh.render(cells, cols, w, ratio=9 / 16))
        return Response(body, media_type="image/jpeg", headers={"X-Sheet-Missing": str(grey)})

    # --- Internet Archive for the Claude bridge (server/openarchives.py) ------------------------------------
    # Own switch ([ia] enabled). The routes send the server to archive.org, so they answer only
    # a program, not a page (not_from_page, like the YouTube bridge routes). Search and previews run in
    # archive threads: archive.org takes up to 20 s to answer.

    # source commons: Wikimedia Commons picture files (server/commons.py, own switch [commons] enabled), the same
    # two routes; years are not a Commons filter and are left out there.
    # source nasa and nasa_photos: videos and photos of the NASA Image and Video Library (server/nasa.py, own switch
    # [nasa] enabled); the frames routes below take its videos too.

    @app.get("/api/openarchives/search", dependencies=[Depends(not_from_page)])
    async def open_search(source: Annotated[str, Q(pattern="^(ia|commons|nasa|nasa_photos)$")],
                          q: Annotated[str, Q(min_length=1, max_length=MAX_QUERY_CHARS)],
                          ymin: Annotated[int | None, Q(ge=1800, le=2100)] = None,
                          ymax: Annotated[int | None, Q(ge=1800, le=2100)] = None,
                          page: Annotated[int, Q(ge=1, le=IA_PAGES)] = 1):
        if source == "commons":
            return await anyio.to_thread.run_sync(lambda: wc.search(q, page), limiter=arch_threads())
        if source != "ia":
            media = "image" if source == "nasa_photos" else "video"
            return await anyio.to_thread.run_sync(lambda: ns.search(q, media, page, ymin, ymax), limiter=arch_threads())
        return await anyio.to_thread.run_sync(lambda: oa.search(q, ymin, ymax, page), limiter=arch_threads())

    @app.get("/api/openarchives/sheet", dependencies=[Depends(not_from_page)])
    async def open_sheet(source: Annotated[str, Q(pattern="^(ia|commons|nasa|nasa_photos)$")],
                         items: Annotated[str, Q(max_length=max(IA_SHEET * 37, COMMONS_SHEET * 11))],
                         cols: Annotated[int, Q(ge=1, le=8)] = 6,
                         w: Annotated[int, Q(ge=120, le=480)] = 224,
                         first: Annotated[int, Q(ge=1, le=1000)] = 1):
        # Cover sheet for the bridge: the server fetches film covers from archive.org or file previews from
        # upload.wikimedia.org or images-assets.nasa.gov on request, only for items from its recent results, into
        # memory. Grey cells are counted in the X-Sheet-Missing header. A Commons or NASA cell is labelled with
        # nothing: its number is enough.
        ids = sheet_list(items)
        if source == "commons":
            if not all(x.isascii() and x.isdigit() and len(x) <= 10 for x in ids):
                raise OpenArchiveError(400, "bad_param", field="Commons file")
            nums = [int(x) for x in ids]
            images = await anyio.to_thread.run_sync(lambda: wc.thumbs(nums), limiter=arch_threads())
            cells = [(b, "") for b in images]
        elif source != "ia":
            images = await anyio.to_thread.run_sync(lambda: ns.thumbs(ids), limiter=arch_threads())
            cells = [(b, "") for b in images]
        else:
            images = await anyio.to_thread.run_sync(lambda: oa.thumbs(ids), limiter=arch_threads())
            cells = [(b, i[:8]) for b, i in zip(images, ids)]
        ratio = 9 / 16 if source == "nasa" else 3 / 4
        body, grey = await anyio.to_thread.run_sync(lambda: sh.render(cells, cols, w, ratio=ratio, first=first))
        return Response(body, media_type="image/jpeg", headers={"X-Sheet-Missing": str(grey)})

    # Frames from inside a film: on an archive_shot request, only for a film from the server's own
    # recent results. The server fetches the item file list and up to 12 previews the archive made from the video,
    # into memory for 15 minutes; it does not fetch the video (server/openarchives.py, frames_info and frames_cells).
    # start and end: the previews of that part of the film only (window_of). For a NASA video ffmpeg takes the frames
    # from NASA's small copy of it (server/nasa.py, _frame).

    @app.get("/api/openarchives/film", dependencies=[Depends(not_from_page)])
    async def open_film(source: Annotated[str, Q(pattern="^(ia|nasa)$")], item: Annotated[str, Q(max_length=36)],
                        start: Seconds = None, end: Seconds = None):
        films = ns if source == "nasa" else oa
        return await anyio.to_thread.run_sync(lambda: films.frames_info(item, start, end), limiter=arch_threads())

    @app.get("/api/openarchives/frames", dependencies=[Depends(not_from_page)])
    async def open_frames(source: Annotated[str, Q(pattern="^(ia|nasa)$")], item: Annotated[str, Q(max_length=36)],
                          start: Seconds = None, end: Seconds = None,
                          cols: Annotated[int, Q(ge=1, le=8)] = 4,
                          w: Annotated[int, Q(ge=120, le=480)] = 280):
        # Grey cells (frame did not come, not an image, per-minute limit) are counted in the X-Sheet-Missing header.
        films, ratio = (ns, 9 / 16) if source == "nasa" else (oa, 3 / 4)
        cells = await anyio.to_thread.run_sync(lambda: films.frames_cells(item, start, end), limiter=arch_threads())
        body, grey = await anyio.to_thread.run_sync(lambda: sh.render(cells, cols, w, ratio=ratio))
        return Response(body, media_type="image/jpeg", headers={"X-Sheet-Missing": str(grey)})

    # --- track tempo for the Claude bridge (server/music.py) ---------------------------------------
    # The server reads audio by a path from the bridge, only from allowed folders ([music] folders), so
    # the route answers only a program, not a page (not_from_page). Measuring takes up to a minute (decoding)
    # in own threads; one measurement at a time, a second one gets music_busy at once.

    def music_threads():
        return threads("music", 2)

    @app.post("/api/music/measure", dependencies=[Depends(not_from_page)])
    async def music_measure(body: MusicBody):
        return await anyio.to_thread.run_sync(lambda: mu.measure(body.path), limiter=music_threads())

    @app.get("/api/showcase")
    def showcase(p: Params, seed: Annotated[int | None, Q(ge=0, le=2**31 - 1)] = None):
        return lib.showcase(p, seed)

    @app.get("/api/shots/{shot_id}")
    def shot(shot_id: str, to: Annotated[str | None, Q(max_length=40)] = None):
        return lib.card(shot_id, to)

    @app.get("/api/shots/{shot_id}/similar")
    def similar(shot_id: str, p: Params):
        return lib.similar(shot_id, p)

    @app.post("/api/shots/{shot_id}/hide")
    def hide(shot_id: str):
        return lib.hide(shot_id)

    @app.delete("/api/shots/{shot_id}/hide")
    def unhide(shot_id: str):
        return lib.unhide(shot_id)

    @app.get("/api/hidden")
    def hidden():
        return lib.hidden_list()

    @app.delete("/api/hidden/{mark}")
    def remove_mark(mark: Annotated[int, P(ge=1, le=2**62)]):
        return lib.remove_mark(mark)

    # --- files ----------------------------------------------------------------------

    @app.get("/media/thumbs/{shot_id}/{k}")
    def thumb(shot_id: str, k: Annotated[str, P(pattern="^[0-9]$")]):
        # The URL has ?v=<index build date>, so the browser cache is safe. k is one digit, as the server writes it:
        # "01" is not the same address as "1".
        return FileResponse(lib.thumb_path(shot_id, int(k)), media_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/media/proxy/{film_id}")
    def proxy(film_id: str):
        return FileResponse(lib.proxy_path(film_id), media_type="video/mp4",
                            headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/media/original/{film_id}")
    def original(request: Request, film_id: str):
        # Original from the films folder: the path comes only from the index, by content (server/sources.py).
        # Another page does not get the video even by reading: the same refusal as for changing requests.
        if foreign(request):
            return error(403, "foreign_origin")
        path, kind = lib.original_path(film_id)
        return FileResponse(path, media_type=kind, headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/sheet")
    async def sheet(request: Request, shots: Annotated[str, Q(max_length=2400)], cols: Annotated[int, Q(ge=1, le=8)] = 6,
                    w: Annotated[int, Q(ge=120, le=480)] = 256, first: Annotated[int, Q(ge=1, le=10000)] = 1,
                    frames: Annotated[int, Q(ge=1, le=sh.STRIP)] = 1):
        # The bridge passes shots from search answers: id and preview number (the result cover). Without a number,
        # the middle preview. The file path comes from the index, as for /media/thumbs. A long shot that opens at
        # its found moment also carries that film time after "@": its cell is the proxy frame at that time, the
        # frame the shot page opens at. Only the bridge gets it: an <img> on another page must not start ffmpeg,
        # so it gets the preview.
        # frames=3: each shot is a strip of its first, middle and last preview, cols counts shots; a found moment takes
        # the middle place.
        if frames not in (1, sh.STRIP):
            raise ApiError(400, "bad_param", field="frames")
        parts = sheet_list(shots)
        if len(parts) > sh.MAX_SHOTS or not all(SHEET_ITEM.fullmatch(x) for x in parts):
            raise ApiError(400, "bad_param", field=FIELD_NAMES["shot"])
        bridge = from_bridge(request)

        def build() -> bytes:
            cells = []
            for x in parts:
                x, _, at = x.partition("@")
                sid, _, k = x.partition(":")
                frame = lib.moment_frame(sid, float(at)) if at and bridge else None
                if frames == sh.STRIP:
                    strip = lib.thumb_strip(sid, sh.STRIP)
                    if frame is not None:
                        strip[sh.STRIP // 2] = frame
                    cells += [(p, sid) for p in strip]
                    continue
                if frame is not None:
                    cells.append((frame, sid))
                    continue
                # No preview file: a grey cell (None), not a 404 for the whole sheet.
                try:
                    cells.append((lib.thumb_path(sid, int(k or 1), missing_ok=True), sid))
                except ApiError as e:
                    if k or e.code != "not_found":
                        raise
                    cells.append((lib.thumb_path(sid, 0, missing_ok=True), sid))   # the shot has one preview
            return sh.build(cells, cols * frames, w, first=first, group=frames)

        # A sheet with moment frames runs ffmpeg per cell: its own two threads, like the shot card frames below,
        # so it never holds the shared pool. A sheet of previews only reads files and goes in the shared pool.
        moments = bridge and any("@" in x for x in parts)
        body = await anyio.to_thread.run_sync(build, limiter=threads("sheet", 2) if moments else None)
        return Response(body, media_type="image/jpeg")

    @app.get("/api/shots/{shot_id}/frames", dependencies=[Depends(not_from_page)])
    async def shot_frames(shot_id: Annotated[str, P(max_length=40)]):
        # The bridge's shot card (shots_shot): frames spread over the shot in a grid, the film timecode in each cell.
        # ffmpeg reads only the proxy in the data folder; nothing goes online. Only for the bridge: a page has the
        # player, and an <img> on another page must not start ffmpeg. Grey cells are counted in X-Sheet-Missing.
        cells = await anyio.to_thread.run_sync(lambda: lib.grid_cells(shot_id, sh.GRID_FRAMES),
                                               limiter=threads("grid", 2))
        body, grey = await anyio.to_thread.run_sync(
            lambda: sh.render(cells, sh.GRID_COLS, sh.GRID_WIDTH, ratio=sh.frame_ratio(cells)))
        return Response(body, media_type="image/jpeg", headers={"X-Sheet-Missing": str(grey)})

    @app.post("/api/shots/{shot_id}/export")
    async def export(shot_id: str,
                     mode: Annotated[str, Q(pattern="^(exact|fast)$")] = "exact",
                     audio: bool = True, margin: bool | None = None,
                     start: Annotated[int, Q(ge=-MAX_SHIFT, le=MAX_SHIFT)] = 0,
                     end: Annotated[int, Q(ge=-MAX_SHIFT, le=MAX_SHIFT)] = 0,
                     to: Annotated[str | None, Q(max_length=40)] = None):
        if margin is None:
            margin = lib.exporter.s.margin
        # An export request waits minutes for the cut. In the shared thread pool (40 threads) waiting requests
        # would stop the whole server, so export has its own EXPORT_THREADS threads,
        # and requests beyond them wait in a queue without taking threads at all.
        return await anyio.to_thread.run_sync(
            lambda: lib.export(shot_id, mode, audio, margin, start, end, to),
            limiter=threads("export", EXPORT_THREADS))

    @app.api_route("/media/exports/{key}", methods=["GET", "HEAD"])   # HEAD is needed by download managers
    def export_file(key: Annotated[str, P(max_length=80)]):
        path, name = lib.export_file(key)
        return FileResponse(path, media_type="video/quicktime", filename=name,
                            headers={"Cache-Control": "private, no-store"})

    # --- AE and PR buttons (server/placing.py, server/hosts.py) ----------------------------------------
    # A click prepares the file as the card's Download does, keeps it next to the open project (or in the Download
    # tab's folder when that can't be used) and hands it to
    # the Shot Library extension in After Effects or Premiere Pro, which imports and places it. Only the own page
    # (page_only): the routes change a project in another app. Each waits for a cut or a download, then for the
    # host: own threads.

    def host_threads():
        return threads("host", HOST_THREADS)

    # Which buttons to show: hosts with the extension installed or seen (data/hosts.json), and which of them are
    # open right now. Only the page shows these buttons.
    @app.get("/api/hosts", dependencies=[Depends(page_only)])
    def hosts_info():
        return hs.available()

    # The extension's side (server/hosts.py): it asks for the next job, the request is held up to hm.WAIT s; then it
    # brings the job's answer. guard lets only the extension in (from_extension). A request from an older or newer
    # extension gets host_old, which its panel shows.
    @app.get("/api/hosts/{host}/next")
    async def host_next(host: HostKey, request: Request):
        if request.headers.get(hm.PROTOCOL_HEADER) != hm.PROTOCOL:
            raise ApiError(409, "host_old", app=hm.HOSTS[host].app)
        job = await hs.next(host, request.is_disconnected, anyio.sleep)
        return job if job is not None else Response(status_code=204)

    @app.post("/api/hosts/{host}/project")
    def host_project(host: HostKey, body: HostProject):
        try:
            hs.set_project(host, body.path)
        except hm.HostError as e:
            raise ApiError(e.status, e.code, **e.params) from None
        return {"ok": True}

    @app.post("/api/hosts/{host}/jobs/{job}")
    def host_answer(host: HostKey, job: Annotated[str, P(pattern="^[0-9a-f]{24}$")], body: HostAnswer):
        if not hs.answer(host, job, body.model_dump()):
            raise ApiError(404, "host_job_gone")
        return {"ok": True}

    @app.post("/api/hosts/{host}/shots/{shot_id}", dependencies=[Depends(page_only)])
    async def host_shot(host: HostKey, shot_id: Annotated[str, P(max_length=40)],
                        mode: Annotated[str, Q(pattern="^(exact|fast)$")] = "exact",
                        audio: bool = True, margin: bool | None = None,
                        start: Annotated[int, Q(ge=-MAX_SHIFT, le=MAX_SHIFT)] = 0,
                        end: Annotated[int, Q(ge=-MAX_SHIFT, le=MAX_SHIFT)] = 0,
                        to: Annotated[str | None, Q(max_length=40)] = None,
                        board: Annotated[str | None, Q(max_length=20)] = None):
        return await anyio.to_thread.run_sync(
            lambda: placer.place_shot(host, shot_id, board, mode=mode, audio=audio, margin=margin, start=start,
                                      end=end, to=to), limiter=host_threads())

    @app.post("/api/hosts/{host}/boards/{board}/links/{link}", dependencies=[Depends(page_only)])
    async def host_link(host: HostKey, board: Annotated[str, P(max_length=20)], link: ItemNo):
        return await anyio.to_thread.run_sync(lambda: placer.place_link(host, board, link), limiter=host_threads())

    @app.post("/api/hosts/{host}/boards/{board}/picked", dependencies=[Depends(page_only)])
    async def host_picked(host: HostKey, board: Annotated[str, P(max_length=20)]):
        return await anyio.to_thread.run_sync(lambda: placer.place_picked(host, board), limiter=host_threads())

    # How the running (or the last) Picked press of this collection goes: the page asks while it waits.
    @app.get("/api/hosts/{host}/boards/{board}/picked", dependencies=[Depends(page_only)])
    def host_picked_progress(host: HostKey, board: Annotated[str, P(max_length=20)]):
        return placer.run_view(host, board)

    # An archive clip of the search results or the Archives tab: the file its Download gives.
    @app.post("/api/hosts/{host}/archive/{clip}", dependencies=[Depends(page_only)])
    async def host_archive(host: HostKey, clip: Annotated[str, P(max_length=40)]):
        return await anyio.to_thread.run_sync(lambda: placer.place_archive(host, clip), limiter=host_threads())

    # A finished download of the Download tab's history: its file as it is, by the history's own record.
    @app.post("/api/hosts/{host}/downloads/{hid}", dependencies=[Depends(page_only)])
    async def host_download(host: HostKey, hid: Annotated[str, P(max_length=20)]):
        return await anyio.to_thread.run_sync(lambda: placer.place_download(host, hid), limiter=host_threads())

    # --- collections ---------------------------------------------------------------------

    @app.get("/api/boards")
    def boards(shot: Annotated[str | None, Q(max_length=40)] = None, start: Shift = 0, end: Shift = 0,
               to: Annotated[str | None, Q(max_length=40)] = None,
               clip: Annotated[str | None, Q(max_length=40)] = None):
        return lib.boards(shot, start, end, to, clip)

    @app.post("/api/boards")
    def board_create(body: BoardName):
        return lib.board_create(body.name)

    @app.get("/api/boards/{board}")
    def board(request: Request, board: Annotated[str, P(max_length=20)]):
        # players: prefixes of player URLs for watching on a click (players, page policy).
        # Showing by the own page or the bridge queues missing still frames, photo pictures and Internet Archive film
        # covers: for them the server goes to YouTube, Vimeo, photo sites and archive.org. A positive
        # mark (marked) is needed; without it frames are not started.
        # brand: the studio name, logo address and heading font for the Storyboard header ([storyboard] settings).
        return lib.board(board, lazy=marked(request)) | {"players": players(covers_on), "brand": mark.page()}

    @app.get("/api/boards/{board}/frames")
    def board_frames(board: Annotated[str, P(max_length=20)]):
        return lib.board_frames(board)

    # The bridge looks at the real frames of collection cards while Claude picks (server/frames.py, stills): the same
    # frames the cards show, the missing ones taken in a hurry. The answer waits for them up to STILLS_WAIT, so it has
    # its own threads: they only wait, the frames are taken by the one thread of the queue. A sheet of the frames that
    # are ready, each cell with its card's place and time; which cards those are, and which are still loading or
    # failed, is in the X-Stills header. With no frame ready the same data is the answer itself, as JSON.
    @app.get("/api/boards/{board}/stills", dependencies=[Depends(not_from_page)])
    async def board_stills(board: Annotated[str, P(max_length=20)], links: Annotated[str, Q(max_length=240)]):
        ids = [int(x) for x in links.split(",") if LINK_NO.fullmatch(x)]
        if not 1 <= len(ids) <= fm.STILLS_MAX or len(ids) != links.count(",") + 1:
            raise ApiError(400, "bad_param", field=FIELD_NAMES["link"])
        got = await anyio.to_thread.run_sync(lambda: lib.board_stills(board, ids), limiter=threads("stills", 4))
        cells, info = got["cells"], got["info"]
        if not cells:
            return info
        cols, width = (len(cells), 480) if len(cells) <= 3 else (4, 384)      # up to 1556 px: Claude shrinks over 1568
        body, grey = await anyio.to_thread.run_sync(
            lambda: sh.render([(file, text) for _, text, file in cells], cols, width, numbers=[n for n, _, _ in cells]))
        return Response(body, media_type="image/jpeg",
                        headers={"X-Sheet-Missing": str(grey), "X-Stills": json.dumps(info, separators=(",", ":"))})

    @app.get("/media/frames/{board}/{name}")
    def frame_file(board: Annotated[str, P(max_length=20)], name: Annotated[str, P(max_length=60)]):
        path = fr.file(board, name) if fr is not None else None
        if path is None:
            raise ApiError(404, "not_found")
        # Content under one name never changes: the name is built from the video id and time, or from the hash
        # of the photo link or of the Internet Archive film identifier.
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    @app.patch("/api/boards/{board}")
    def board_rename(board: Annotated[str, P(max_length=20)], body: BoardName):
        return lib.board_rename(board, body.name)

    @app.delete("/api/boards/{board}")
    def board_delete(board: Annotated[str, P(max_length=20)]):
        return lib.board_delete(board)

    @app.post("/api/boards/{board}/items")
    def board_add(board: Annotated[str, P(max_length=20)], shot: ShotParam, start: EdgeShift = None,
                  end: EdgeShift = None, to: Annotated[str | None, Q(max_length=40)] = None,
                  note: Annotated[str | None, Q(max_length=600)] = None, replace: bool = False):
        return lib.board_add(board, shot, start, end, to, note, replace)

    @app.delete("/api/boards/{board}/items/{item}")
    def board_remove(board: Annotated[str, P(max_length=20)], item: Annotated[int, P(ge=1, le=2**62)]):
        return lib.board_remove(board, item)

    # External collection items (server/links.py): an archive clip, a YouTube or Vimeo video, a photo
    # link. A clip and a YouTube video come from the server's memory of its results; for a new Vimeo video the
    # server asks vimeo.com once (oEmbed, server/vimeo.py), up to 10 s.
    @app.post("/api/boards/{board}/links")
    def board_link_add(board: Annotated[str, P(max_length=20)], body: LinkBody):
        return lib.link_add(board, clip=body.clip, video=body.video, t=body.t, end=body.end, url=body.url,
                            title=body.title, note=body.note, archive=mia, youtube=yt, vimeo=vim, ia=oa,
                            nasa=ns)

    # Copy an external item from another collection, as it is stored there: merging collections needs no
    # new search and no request to any site. Only for a program (not_from_page): the site does not use this.
    @app.post("/api/boards/{board}/links/copy", dependencies=[Depends(not_from_page)])
    def board_link_copy(board: Annotated[str, P(max_length=20)], body: CopyBody):
        return lib.link_copy(board, body.board, body.link, body.note)

    @app.delete("/api/boards/{board}/links/{link}")
    def board_link_remove(board: Annotated[str, P(max_length=20)], link: Annotated[int, P(ge=1, le=2**62)]):
        return lib.link_remove(board, link)

    # Another page of the same photo for a card without a picture: link and title change in place; place,
    # caption and mark stay, and the server fetches the picture again in the background.
    # Only for a program (not_from_page): the site does not use this.
    @app.put("/api/boards/{board}/links/{link}/photo", dependencies=[Depends(not_from_page)])
    def board_link_photo(board: Annotated[str, P(max_length=20)], link: ItemNo, body: PhotoBody):
        return lib.link_photo(board, link, body.url, body.title)

    # An archive clip plays on the collection page on a click: the page asks for the URL of its file in
    # the archive storage (from server memory or with one request to the site), the browser fetches the file.
    # The server may go to the archive site for it, so the request needs the page's or the bridge's mark (guard).
    @app.get("/api/boards/{board}/links/{link}/video")
    async def board_link_video(board: Annotated[str, P(max_length=20)], link: ItemNo):
        return await anyio.to_thread.run_sync(lambda: lib.link_video(board, link, mia), limiter=arch_threads())

    # Download on an external card (server/cardfiles.py): an archive clip answers its file for the browser, as on the
    # Archives tab; a YouTube or Vimeo video or an Internet Archive film starts the download of the card's moment
    # into the Download tab's folder (the page follows it in GET /api/download/jobs). A photo has its own route.
    @app.post("/api/boards/{board}/links/{link}/download")
    async def board_link_download(board: Annotated[str, P(max_length=20)], link: ItemNo):
        return await anyio.to_thread.run_sync(lambda: cards.link_download(board, link), limiter=dl_threads())

    # Download on a photo card: its full-size photo into the Download tab's folder. Only the library page: the
    # server fetches it from the photo's site only when someone presses the button, never for the bridge (page_only).
    @app.post("/api/boards/{board}/links/{link}/photo-file", dependencies=[Depends(page_only)])
    async def board_link_photo_file(board: Annotated[str, P(max_length=20)], link: ItemNo):
        return await anyio.to_thread.run_sync(lambda: cards.photo_download(board, link), limiter=dl_threads())

    # Pick mark, caption and manual order from the collection page. These routes change data,
    # so another page gets 403 foreign_origin from guard, as for the other collection routes.
    @app.put("/api/boards/{board}/picks/{src}/{item}")
    def board_pick(board: Annotated[str, P(max_length=20)], src: Src, item: ItemNo):
        return lib.board_pick(board, src, item, True)

    @app.delete("/api/boards/{board}/picks/{src}/{item}")
    def board_unpick(board: Annotated[str, P(max_length=20)], src: Src, item: ItemNo):
        return lib.board_pick(board, src, item, False)

    @app.patch("/api/boards/{board}/items/{item}")
    def board_item_note(board: Annotated[str, P(max_length=20)], item: ItemNo, body: NoteBody):
        return lib.board_note(board, "item", item, body.note)

    @app.patch("/api/boards/{board}/links/{link}")
    def board_link_edit(board: Annotated[str, P(max_length=20)], link: ItemNo, body: LinkEditBody):
        # The caption, or the moment of a video card. A Vimeo video's length may take one request to vimeo.com, as on
        # adding it.
        if body.t is None and body.end is None and body.note is not None:
            return lib.board_note(board, "link", link, body.note)
        if body.t is None or body.note is not None:
            raise ApiError(400, "bad_param", field=FIELD_NAMES["note" if body.end is None else "t"])
        return lib.link_time(board, link, body.t, body.end, youtube=yt, vimeo=vim, ia=oa, nasa=ns)

    @app.patch("/api/boards/{board}/groups")
    def board_group(board: Annotated[str, P(max_length=20)], body: GroupBody):
        return lib.board_group(board, body.note, body.to)

    @app.post("/api/boards/{board}/move")
    def board_move(board: Annotated[str, P(max_length=20)], body: MoveBody):
        return lib.board_move(board, item=body.item, link=body.link, group=body.group, down=body.dir == "down")

    @app.post("/api/boards/{board}/archive")
    def archive(board: Annotated[str, P(max_length=20)], picked: bool = False):
        return lib.archive_start(board, picked)

    @app.get("/api/archives/{job}")
    def archive_status(job: Annotated[str, P(max_length=40)]):
        return lib.archive_status(job)

    @app.api_route("/media/archives/{job}", methods=["GET", "HEAD"])
    def archive_file(job: Annotated[str, P(max_length=40)]):
        path, name = lib.archive_file(job)
        return FileResponse(path, media_type="application/zip", filename=name,
                            headers={"Cache-Control": "private, no-store"})

    def attachment(body: bytes, media_type: str, name: str, info: dict):
        """A finished collection file and a summary of it in X-Shots-* headers: the page reads them and writes
        a line under the buttons. The file name is Latin letters, digits and hyphens (boards.folder_name)."""
        headers = {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "private, no-store"}
        headers.update({f"X-Shots-{k.replace('_', '-').title()}": str(v) for k, v in info.items()})
        return Response(body, media_type=media_type, headers=headers)

    # Storyboard (server/storyboard.py): board texts are edited by the Claude bridge and the page; the board as one SVG
    # for Figma fetches external item covers (archive clip previews, YouTube and Vimeo covers) into memory, up to
    # LINK_COVERS_DEADLINE seconds: in its own thread, the shared FastAPI pool does not wait.
    @app.patch("/api/boards/{board}/storyboard")
    def board_story(request: Request, board: Annotated[str, P(max_length=20)], body: StoryBody):
        return lib.story_patch(board, body.model_dump(), page=not from_bridge(request))

    # Building the storyboard by hand, one step a request, and its Undo. Only the library page: the bridge sends the whole
    # board with the PATCH above.
    @app.post("/api/boards/{board}/storyboard/edit", dependencies=[Depends(page_only)])
    def board_story_edit(board: Annotated[str, P(max_length=20)], body: StoryStep):
        return lib.story_edit(board, body.model_dump())

    @app.post("/api/boards/{board}/storyboard/undo", dependencies=[Depends(page_only)])
    def board_story_undo(board: Annotated[str, P(max_length=20)], body: StepBody):
        return lib.story_undo(board, body.undo)

    @app.get("/api/boards/{board}/storyboard.svg")
    async def board_svg(board: Annotated[str, P(max_length=20)]):
        body, name, info = await anyio.to_thread.run_sync(
            lambda: lib.board_svg(board, archive=mia, youtube=yt if covers_on else None, vimeo=vim, brand=mark),
            limiter=arch_threads())
        return attachment(body, "image/svg+xml", name, info)

    @app.get(sb.LOGO_URL)
    def board_logo():
        # The studio logo for the Storyboard header: only the file named in [storyboard] logo, rebuilt from its
        # outlines (storyboard.logo_shape). The address takes no path, so no other file can be asked for.
        shape = sb.logo_shape(mark.logo)
        if shape is None:
            raise ApiError(404, "not_found")
        return Response(sb.logo_svg(shape), media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})

    # --- Archives tab: Moving Image Archive ----------------------------------------
    # Archive requests run in own threads, one per browser request: the FastAPI pool is shared
    # (40 threads), and the archive may take up to 30 s to answer. At most two requests go to the site at once
    # (server/archive.py), the rest wait without taking threads at all.

    def arch_threads():
        return threads("archive", 4)

    # A shot file may take minutes: downloads have their own threads and don't hold search and sheets.
    def arch_file_threads():
        return threads("archive_files", 2)

    @app.get("/api/archive/info")
    def archive_info():
        # media: prefixes of archive preview URLs the page policy allows (empty
        # with the tab off). The collection page checks a clip preview against them before inserting it.
        return mia.info() | {"media": [f"https://{h}/" for h in MEDIA_HOSTS] if mia.enabled else []}

    @app.get("/api/archive/shots")
    async def archive_shots(q: Annotated[str, Q(max_length=MAX_QUERY_CHARS)] = "",
                            color: Annotated[str | None, Q(pattern="^(color|bw)$")] = None,
                            aspect: Annotated[str | None, Q(pattern="^(4:3|3:2|16:9)$")] = None,
                            ymin: Annotated[int | None, Q(ge=1800, le=2100)] = None,
                            ymax: Annotated[int | None, Q(ge=1800, le=2100)] = None,
                            page: Annotated[int, Q(ge=1, le=1000)] = 1,
                            size: Annotated[int, Q(ge=1, le=100)] = ARCHIVE_PAGE):
        return await anyio.to_thread.run_sync(lambda: mia.shots(q, color, aspect, ymin, ymax, page, size),
                                              limiter=arch_threads())

    @app.get("/api/archive/sheet")
    async def archive_sheet(clips: Annotated[str, Q(max_length=24 * 37)],
                            cols: Annotated[int, Q(ge=1, le=8)] = 6,
                            w: Annotated[int, Q(ge=120, le=480)] = 224,
                            first: Annotated[int, Q(ge=1, le=1000)] = 1,
                            dark_last: bool = False):
        # Contact sheet of archive shots for the Claude bridge: previews are fetched from the archive storage on
        # request, only for shots from recent results (URL from server memory), into memory, not written to disk.
        # Grey cells (preview did not come, broken, an image bomb or over the per-minute limit) are counted in the
        # X-Sheet-Missing header.
        # dark_last: shots with a near-black preview (the library's own rule, sheet.near_black) go to the last
        # cells, the rest keep the archive's order. The previews are the ones fetched for this sheet: the order
        # costs no request. X-Sheet-Order gives the new order as the shots' places in clips, from 1.
        ids = sheet_list(clips)
        images = await anyio.to_thread.run_sync(lambda: mia.thumbs(ids), limiter=arch_threads())
        cells = [(b, i[:8]) for b, i in zip(images, ids)]
        headers = {}
        if dark_last:
            dark = await anyio.to_thread.run_sync(lambda: [sh.near_black(b, library.order) for b in images])
            order = [k for k in range(len(cells)) if not dark[k]] + [k for k in range(len(cells)) if dark[k]]
            cells = [cells[k] for k in order]
            headers["X-Sheet-Order"] = ",".join(str(k + 1) for k in order)
        body, grey = await anyio.to_thread.run_sync(lambda: sh.render(cells, cols, w, ratio=3 / 4, first=first))
        headers["X-Sheet-Missing"] = str(grey)
        return Response(body, media_type="image/jpeg", headers=headers)

    @app.post("/api/archive/shots/{clip}/download")
    async def archive_download(clip: Annotated[str, P(max_length=40)]):
        return await anyio.to_thread.run_sync(lambda: mia.download(clip), limiter=arch_file_threads())

    @app.api_route("/media/archive/{name}", methods=["GET", "HEAD"])
    def archive_media(name: Annotated[str, P(max_length=130)]):
        return FileResponse(mia.file(name), media_type="video/mp4", filename=name,
                            headers={"Cache-Control": "private, no-store"})

    # --- Download tab: the yt-dlp downloader ------------------------------------------------
    # Link parsing takes up to 90 s, the folder picker waits for a person up to 10 minutes: the Download tab has its
    # own threads, the shared FastAPI pool is not used for them. The tab's own box and buttons (check links, cancel,
    # choose a folder, show in Finder, retry, forget, take the bridge's links) answer only its page (page_only); the
    # bridge has its own routes below and shares only the details, the start of a download and the list of jobs.

    def dl_threads():
        return threads("dl", 4)

    @app.get("/api/download/info")
    def dl_info():
        return dl.info()

    @app.post("/api/download/links", dependencies=[Depends(page_only)])
    def dl_links(body: LinksBody):
        r = dl.links(body.text)
        for x in r["items"]:
            if "error" in x:
                x["message"] = message(x["error"])
        return r

    @app.post("/api/download/probe", dependencies=[Depends(page_only)])
    async def dl_probe(body: ProbeBody):
        return await anyio.to_thread.run_sync(lambda: dl.probe(body.url), limiter=dl_threads())

    @app.get("/api/download/jobs")
    def dl_jobs():
        return dl.list()

    # The Claude bridge: a YouTube or Vimeo video or an Internet Archive film by its number (the server builds the
    # address), and a link to another site put into the Download tab's list without opening it. Only for a program,
    # not a page (not_from_page); the download itself goes through POST /api/download/jobs like the tab's.

    @app.post("/api/download/bridge/probe", dependencies=[Depends(not_from_page)])
    async def dl_bridge_probe(body: BridgeVideoBody):
        return await anyio.to_thread.run_sync(lambda: dl.probe_video(body.source, body.video), limiter=dl_threads())

    @app.post("/api/download/bridge/links", dependencies=[Depends(not_from_page)])
    def dl_bridge_link(body: BridgeLinkBody):
        return dl.add_pending(body.url)

    # The tab takes the bridge's links when it opens and puts them into its box unchecked: the server probes them
    # only after the person presses Enter in the box; a line of the bridge's that the person rewrote is checked as theirs.
    @app.post("/api/download/pending", dependencies=[Depends(page_only)])
    def dl_pending():
        return dl.take_pending()

    @app.post("/api/download/jobs")
    def dl_start(body: JobBody):
        return dl.start(body.probe, body.preset, body.height, body.audio_format, body.start, body.end, body.folder,
                        body.convert_to)

    @app.post("/api/download/jobs/{job}/cancel", dependencies=[Depends(page_only)])
    def dl_cancel(job: Annotated[str, P(max_length=20)]):
        return dl.cancel(job)

    @app.post("/api/download/folders/choose", dependencies=[Depends(page_only)])
    async def dl_choose():
        return await anyio.to_thread.run_sync(dl.choose_folder, limiter=dl_threads())

    @app.post("/api/download/history/{hid}/reveal", dependencies=[Depends(page_only)])
    def dl_reveal(hid: Annotated[str, P(max_length=20)]):
        return dl.reveal(hid)

    @app.post("/api/download/history/{hid}/retry", dependencies=[Depends(page_only)])
    async def dl_retry(hid: Annotated[str, P(max_length=20)]):
        return await anyio.to_thread.run_sync(lambda: dl.retry(hid), limiter=dl_threads())

    @app.delete("/api/download/history/{hid}", dependencies=[Depends(page_only)])
    def dl_forget(hid: Annotated[str, P(max_length=20)]):
        return dl.forget(hid)

    # The yt-dlp check and update are buttons of the Settings tab: for its own page only, as the other buttons there.
    @app.post("/api/download/update/check", dependencies=[Depends(page_only)])
    async def dl_check(auto: bool = False):
        return await anyio.to_thread.run_sync(lambda: dl.check_update(auto), limiter=dl_threads())

    @app.post("/api/download/update", dependencies=[Depends(page_only)])
    def dl_upgrade():
        return dl.upgrade()

    @app.get("/media/download/thumbs/{name}")
    def dl_thumb(name: Annotated[str, P(max_length=40)]):
        path, ctype = dl.thumb_file(name)
        return FileResponse(path, media_type=ctype, headers={"Cache-Control": "private, max-age=86400"})

    @app.api_route("/api/{rest:path}", methods=["GET", "HEAD", "POST", "DELETE", "PUT", "PATCH"])
    def api_unknown(rest: str):
        raise ApiError(404, "not_found")

    if web_dir.is_dir():
        app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")
    return app
