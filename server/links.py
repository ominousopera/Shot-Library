"""External collection items: a Moving Image Archive clip, a YouTube video, a Vimeo video,
a photo link, an Internet Archive film (kind ia) or a NASA video (kind nasa): the whole film or a moment in it, no
preview.

A collection keeps them next to its shots: as a row in the board_links table (server/userdb.py), without
files and without images (video stills, photo images and pictures of Internet Archive films and NASA videos are
stored separately, server/frames.py). This module never goes to the network.

Where a row comes from:
- an archive clip, an Internet Archive film, a NASA video and a YouTube video come only from the server's memory
  of what it has itself seen in results (Archive.known, InternetArchive.known, Nasa.known, YouTube.known). The
  client sends the id and the caption, and for a YouTube video or a film also the start and end in seconds; it
  cannot set the title, year, source, a clip's time or the preview address. A film's id has the same form as a
  clip's (a UUID made from the identifier, openarchives.clip_id). Its row holds the identifier (ref) and the key:
  the id, or "id@second" for a moment inside the film (film_key); the page address is built from the identifier
  and opens the film at that second (ia_url). A NASA video works the same way with its NASA number (nasa.clip_id),
  only its page has no address for a moment;
- a Vimeo video comes from an address sent by the client (server/vimeo.py, parse): id and time from the
  address; title, author, length and cover from vimeo.com's answer to an oEmbed request when it is added
  (Vimeo.info);
- a photo link is the only kind whose title comes from the client (Claude finds photos by web search, so
  it is someone else's text). The link goes through photo_url, the title through the common text cleaning.
  The server fetches the photo image by the link once and keeps a small copy on this Mac
  (server/photos.py through server/frames.py); building an archive and list.txt never follow photo links.

On reading (link_json) every row is checked again by the same functions: the server trusts the user.db
file no more than an answer from another site. An address that fails the check never goes out
(url or thumb becomes null); the item stays visible so it can be removed. The caption and the time
added are turned into text already in the query (userdb.entries): the order is built from them.
"""

from __future__ import annotations

import math
import re
from urllib.parse import urlsplit

from . import archive as ar
from . import nasa
from . import openarchives as oa
from . import text
from . import vimeo as vm
from . import youtube as yt
from .storyboard import LINE_MAX   # caption characters when shown: as many as adding accepts

MAX_LINKS = 1500         # external items in a collection, separate from the 600 shots (boards.MAX_ITEMS)
PHOTO_URL_MAX = 500      # characters in a photo link
PHOTO_TITLE_MAX = 120    # characters in a photo title
SOURCE_MAX = 100
TITLE_MAX = 300          # characters in a clip or video title when shown (in memory they are already shorter)
TIME_MAX = 7 * 24 * 3600

KIND_NAMES = {"archive": ar.SOURCE_NAME, "ia": oa.SOURCE_NAME, "nasa": nasa.SOURCE_NAME, "youtube": "YouTube",
              "vimeo": "Vimeo", "photo": "Photo"}
# Films added by their id: what a card without a time stands for.
WHOLE = {"ia": "whole film", "nasa": "whole video"}

# Host of a photo link: a name with a dot, of Latin letters, digits and hyphens, the last part starting with
# a letter. This rejects IP addresses in any notation (127.0.0.1, 127.1, 2130706433, 0x7f000001,
# 0x7f.0.0.1, [::1]) and names without a dot.
HOST_RE = re.compile(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Zones that lead to this computer or the home network, not to the internet.
LOCAL_ZONES = ("localhost", "local", "internal", "lan", "home", "arpa", "test", "invalid")
# What may follow the host in a link: URL characters per RFC 3986 without square brackets.
REST_RE = re.compile(r"[A-Za-z0-9._~:/?#@!$&'()*+,;=%-]*")
# A YouTube video and a Moving Image Archive page are not added as photo links: they have their own kinds
# (video and clip) with title, year and preview from the server's memory. Added as photos, they would stay a
# bare link without an image and without a check that the server has seen this video or clip.
# Domains: the domain itself and any subdomain match (www, m, music, gaming…), but not another domain
# that merely ends with the same letters (notyoutube.com).
VIDEO_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
CLIP_HOSTS = (ar.SITE.removeprefix("www."),)
VIMEO_HOSTS = (vm.SITE,)          # a Vimeo video is its own kind too, with title and cover from vimeo.com


def _under(host: str | None, domains: tuple[str, ...]) -> bool:
    return bool(host) and any(host == d or host.endswith("." + d) for d in domains)


# Time added as user.db stores it: to the second or with fractions (userdb.now).
STAMP_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?\+00:00", re.ASCII)


def photo_url(x) -> str | None:
    """Photo link from the client in checked form, or None. Only https, up to PHOTO_URL_MAX characters,
    only visible ASCII characters (no spaces, no control characters, no Unicode), no user name or password,
    no port, the host is a name with a dot, not an IP and not this computer, not YouTube, Vimeo or the archive
    site (own_kind). Returns the same link with the host in lower case."""
    url = _public_url(x)
    return None if url is None or own_kind(url) else url


def own_kind(x) -> str | None:
    """"video": the link leads to YouTube, "vimeo": to Vimeo, "clip": to the Moving Image Archive site;
    such a link goes into a collection as its own kind, not as a photo link. Otherwise None."""
    host = host_of(_public_url(x))
    return ("video" if _under(host, VIDEO_HOSTS) else "vimeo" if _under(host, VIMEO_HOSTS)
            else "clip" if _under(host, CLIP_HOSTS) else None)


def _public_url(x, limit: int = PHOTO_URL_MAX) -> str | None:
    """An https link to a public site in checked form, or None (rules in photo_url). limit: characters
    in the link; a photo image taken from a page (server/photos.py) goes through the same rules with a longer limit."""
    if not isinstance(x, str) or not 12 <= len(x) <= limit:
        return None
    if any(not "!" <= ch <= "~" for ch in x) or x[:8].lower() != "https://":
        return None
    try:
        u = urlsplit(x)
    except ValueError:
        return None
    host = u.netloc.lower()                  # no "name:password@" and no ":port": netloc is the bare host
    if u.scheme != "https" or not HOST_RE.fullmatch(host) or host.rsplit(".", 1)[-1] in LOCAL_ZONES:
        return None
    rest = x[8 + len(host):]
    if not REST_RE.fullmatch(rest) or (rest and rest[0] not in "/?#"):
        return None
    return f"https://{host}{rest}"


def photo_title(x) -> str:
    """Photo title from the client: the common text cleaning (server/text.py), at most PHOTO_TITLE_MAX."""
    return text.clean(x, PHOTO_TITLE_MAX)


def host_of(url: str | None) -> str:
    return urlsplit(url).netloc if url else ""


def _time(x) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or not 0 <= x <= TIME_MAX:
        return None
    return round(float(x), 1)


def _year(x) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) and 1800 <= x <= 2100 else None


def _stamp(x) -> str | None:
    """Time added from the database: only in the form the server writes it, otherwise None."""
    return x if isinstance(x, str) and STAMP_RE.fullmatch(x) else None


def youtube_url(vid: str, start: float | None) -> str:
    """Video address starting at the given second. Built from the id, as in YouTube search."""
    url = f"https://{yt.SITE}/watch?v={vid}"
    return f"{url}&t={int(start)}s" if start else url


# --- row for the database ------------------------------------------------------------------------

def clip_key(clip_id) -> str | None:
    return clip_id if isinstance(clip_id, str) and ar.UUID_RE.fullmatch(clip_id) else None


def video_key(vid, start: float | None) -> str | None:
    """"video@second": the same video from another start second is another collection item."""
    if not isinstance(vid, str) or not yt.ID_RE.fullmatch(vid):
        return None
    return f"{vid}@{int(start or 0)}"


def from_clip(clip: dict) -> dict:
    """Archive clip from the server's memory (Archive.known) as a row for board_links."""
    return {"kind": "archive", "key": clip["id"], "ref": clip["id"], "url": clip["page"], "title": clip["title"],
            "source": ar.SOURCE_NAME, "year": clip.get("year"), "start_time": clip.get("start"),
            "end_time": clip.get("end"), "thumb": clip.get("thumb") or ""}


def film_key(item_id, start: float | None) -> str | None:
    """Key of an Internet Archive film or NASA video card: its id for the whole film (as for an archive clip),
    "id@second" for a moment inside it, as for a YouTube video: the same film from another second is another card. A
    start under one second is the whole film's key, so a card from the very start takes the time of a card without
    one."""
    if not isinstance(item_id, str) or not ar.UUID_RE.fullmatch(item_id):
        return None
    sec = int(start or 0)
    return f"{item_id}@{sec}" if sec else item_id


def ia_url(identifier: str, start: float | None) -> str:
    """Film page on archive.org, opening the player at the given second (?start=; the #start/ form leaves the
    player at the beginning). identifier is already checked against the pattern."""
    url = oa.details_url(identifier)
    return f"{url}?start={int(start)}" if start and start >= 1 else url


def from_ia(item: dict, start: float | None = None, end: float | None = None) -> dict:
    """Internet Archive film from the server's memory (InternetArchive.known) as a row for board_links: ref is
    the identifier, the key and the page address carry the start second (film_key, ia_url), no preview."""
    return {"kind": "ia", "key": film_key(item["id"], start), "ref": item["identifier"],
            "url": ia_url(item["identifier"], start), "title": item["title"], "source": oa.SOURCE_NAME,
            "year": item.get("year"), "start_time": start, "end_time": end, "thumb": ""}


def from_nasa(item: dict, start: float | None = None, end: float | None = None) -> dict:
    """NASA video from the server's memory (Nasa.known) as a row for board_links: ref is its NASA number. No year: the
    record's date is often the day old film was digitised."""
    return {"kind": "nasa", "key": film_key(item["id"], start), "ref": item["nasa_id"], "url": item["page"],
            "title": item["title"], "source": nasa.SOURCE_NAME, "year": None, "start_time": start, "end_time": end,
            "thumb": ""}


def from_video(vid: str, info: dict, start: float | None, end: float | None) -> dict:
    """YouTube video from the server's memory (YouTube.known) as a row for board_links."""
    return {"kind": "youtube", "key": video_key(vid, start), "ref": vid, "url": youtube_url(vid, start),
            "title": info["title"], "source": info.get("channel") or "", "year": info.get("year"),
            "start_time": start, "end_time": end, "thumb": ""}


def vimeo_key(vid, start: float | None) -> str | None:
    """"id@second", as for YouTube: the same video from another start second is another item."""
    if not isinstance(vid, str) or not vm.ID_RE.fullmatch(vid):
        return None
    return f"{vid}@{int(start or 0)}"


def from_vimeo(vid: str, info: dict, start: float | None, end: float | None) -> dict:
    """Vimeo video from the oEmbed answer (Vimeo.info) as a row for board_links."""
    return {"kind": "vimeo", "key": vimeo_key(vid, start), "ref": vid, "url": vm.video_url(vid, start),
            "title": info.get("title") or "", "source": info.get("author") or "", "year": None,
            "start_time": start, "end_time": end, "thumb": info.get("thumb") or ""}


def from_photo(url: str, title: str) -> dict:
    """Photo link as a row for board_links. url has already passed photo_url, title the cleaning."""
    return {"kind": "photo", "key": url, "ref": "", "url": url, "title": title, "source": host_of(url),
            "year": None, "start_time": None, "end_time": None, "thumb": ""}


# --- row from the database -----------------------------------------------------------------------

def link_json(row: dict) -> dict | None:
    """External item for an API answer. Every field of the database row is checked again; None if the item
    kind is not ours. Clip and video addresses are built from the id, the archive preview address is checked
    by the same function as in the Archives tab (archive.media_url), the Vimeo cover by vimeo.thumb_url,
    the photo link by photo_url. For an Internet Archive film the page address is built from the identifier and
    the start (ia_url), there is no preview, and clip is its id for the bridge (openarchives.clip_id, computed
    again); for a NASA video the same from its NASA number (nasa.details_url, nasa.clip_id)."""
    kind, ref = row.get("kind"), row.get("ref")
    start, end = _time(row.get("start_time")), _time(row.get("end_time"))
    url = thumb = None
    source = text.clean(row.get("source"), SOURCE_MAX)
    if kind == "archive":
        ref = clip_key(ref)
        if ref:
            url, thumb = ar.clip_page(row.get("url"), ref), ar.media_url(row.get("thumb"))
        source = ar.SOURCE_NAME
    elif kind == "ia":
        ref = oa.ident(ref)
        if ref:
            url = ia_url(ref, start)
        source = oa.SOURCE_NAME
    elif kind == "nasa":
        ref = nasa.ident(ref)
        if ref:
            url = nasa.details_url(ref)
        source = nasa.SOURCE_NAME
    elif kind == "youtube":
        ref = ref if video_key(ref, None) else None
        if ref:
            url, thumb = youtube_url(ref, start), f"https://{yt.THUMB_HOST}/vi/{ref}/mqdefault.jpg"
    elif kind == "vimeo":
        ref = ref if vimeo_key(ref, None) else None
        if ref:
            url, thumb = vm.video_url(ref, start), vm.thumb_url(row.get("thumb"))
    elif kind == "photo":
        ref, url = None, photo_url(row.get("url"))
        source = host_of(url)
        start = end = None
    else:
        return None
    if end is not None and (start is None or end <= start):
        end = None
    out = {"id": int(row["id"]), "kind": kind, "ref": ref, "url": url, "host": host_of(url),
           "title": text.clean(row.get("title"), TITLE_MAX), "source": source,
           "year": _year(row.get("year")), "start": start, "end": end, "thumb": thumb,
           "note": text.clean(row.get("note"), LINE_MAX), "added_at": _stamp(row.get("added_at")),
           "place": row.get("place")}
    if kind in WHOLE:
        out["clip"] = (oa if kind == "ia" else nasa).clip_id(ref) if ref else None
    return out


# --- line for list.txt -------------------------------------------------------------------------

def clock(sec: float) -> str:
    return yt.clock_text(sec)


def list_lines(link: dict) -> list[str]:
    """External item in the list.txt of a collection archive: kind, title, year, time and link. link is an
    already checked record (link_json)."""
    head = [link["title"] or "Untitled"]
    if link["kind"] in ("youtube", "vimeo") and link["source"]:
        head.append(link["source"])
    if link["year"]:
        head.append(str(link["year"]))
    if link["kind"] in WHOLE and not link["start"] and link["end"] is None:
        head.append(WHOLE[link["kind"]])
    if link["start"] is not None and link["end"] is not None:
        head.append(f"{clock(link['start'])} – {clock(link['end'])}")
    elif link["start"]:
        head.append(f"from {clock(link['start'])}")
    return [f"{KIND_NAMES[link['kind']]}: {', '.join(head)}", link["url"] or "(the link didn't pass the check and is not shown)"]
