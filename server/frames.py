"""Still frame of the chosen moment of a YouTube or Vimeo video in a collection.

A video card with a time, on the collection page and on the Figma board, shows not the video's common cover
but the frame of the moment that goes into the edit. The frame is stored on this Mac next to the collection:
data/board_frames/<collection id>/<youtube|vimeo>-<video id>-<tenths of a second>.jpg. The name is
built only from ids, it holds no outside text. A video without a time keeps its cover.

How a frame is taken (grab): the server runs yt-dlp from Homebrew, the same one the downloader and YouTube
search use, with an argument list and no shell. The video address is built here from a checked id
(https://www.youtube.com/watch?v=<id>, https://player.vimeo.com/video/<id>) and goes as one argument after
"--". FLAGS: no outside config or plugins are read, no cookies are used (the one exception is a Vimeo video
that needs a sign-in, see below), no disk cache, no retries. yt-dlp takes only SECTION seconds of the video
from the moment (--download-sections) in low quality (FORMAT: video up to 480p, without sound if such a
stream exists) into the temporary folder data/board_frames/.work/grab-*; ffmpeg takes the first frame of that
piece (the piece is re-encoded with a keyframe exactly at the moment, --force-keyframes-at-cuts) and writes a
JPEG up to WIDTH wide.
The temporary folder is deleted right away, whatever the outcome; leftovers after a server crash are removed
at start.

When: when a video with a time is added and when a video without a time gets one (in the background, the add
response does not wait), and lazily, for videos that have no frame yet, when the collection is shown by its
own page or the bridge. One thread takes the frames, one at a time.

In a hurry (stills): the bridge asks for up to STILLS_MAX cards of a collection to look at their frames while picking.
Their jobs go first in the queue, YouTube ones without the QUIET wait below and with all of BUDGET but
YT_HURRY_RESERVE launches. Every other rule stays: GAP, BUDGET, the pause after a robot check, RETRY_AFTER, the Vimeo
limit. The request waits up to STILLS_WAIT seconds for what can be taken in that time; the rest stays first in the
queue, and the next request finds it ready.

YouTube: frames must not eat into shot picking. The yt-dlp launch for a frame
goes through the server's shared launch queue (server/youtube.py, YouTube._launch: GAP pause, BUDGET per
BUDGET_WINDOW, pause after a robot check), but only when the window holds fewer than BUDGET - YT_RESERVE
launches: frames get at most 10 per 10 minutes, search and the bridge always keep 50. Frames also wait while
there was a YouTube search or a bridge request in the last QUIET seconds (YouTube.busy_for): during picking
only the frames asked for in a hurry run. Only yt-dlp goes through the shared queue; ffmpeg takes the frame outside it.

Vimeo: its own limit, VIMEO_BUDGET launches per VIMEO_WINDOW and VIMEO_GAP between them. A refusal of a
still frame, a robot check included, does not hold the other videos (a 403 for a video with embedding disabled
looks like "too often"). Only a robot check on a sheet or on a signed run pauses all Vimeo launches (below).

Failure (video closed, region, error, timeout, Vimeo robot check): the card keeps its cover, the next try of
the same moment comes no sooner than RETRY_AFTER; no error is shown to a person, the log gets one line
without the video id. The same frame in another collection is not taken again: the file is copied.

Deletion: a frame goes with its card (sync), a new time replaces the old frame with a new one (sync and
want), deleting a collection removes its folder (drop_board), and folders of collections that no longer
exist are removed at server start (sweep). Files live only inside data/board_frames, names are checked
against NAME_RE.

YouTube frames follow the same switch as YouTube covers and the player on the page ([youtube] bridge,
covers_on in server/app.py); Vimeo has no switch, like its covers. What goes out: the Mac's IP address and
the video id; the site sees that the video is watched from a given second. The whole video is never
downloaded.

Photo picture (server/photos.py): a photo card uses the same queue, the same
thread, the same storage and the same deletion and retry rules as frames. The file is
data/board_frames/<collection>/photo-<sha1 of the card link>.jpg; Photos.picture takes it (page,
og:image, picture, all checks there), without yt-dlp and ffmpeg. A ShotDeck or Flim link (photos.BLOCKED)
gets no picture at all: name_of returns None and it does not enter the queue. Without Photos
there are no photo pictures. A photo failure logs the code and host of the failing step, and photo_http
adds the response code ("photo_http 403 at www.loc.gov"), without path or query.

Internet Archive film cover: a card of kind ia uses the same
queue, thread, storage, deletion and retry as a photo picture. The file is
data/board_frames/<collection>/ia-<sha1 of the identifier>.jpg (openarchives.cover_name); it comes from
InternetArchive.cover (archive.org/services/img/<identifier>, redirects only to its storage nodes
(openarchives.STORE_RE), the per-minute limit and the pause after 429 are shared with the bridge sheet). A card of a
moment in the film (a start) gets ia-<sha1>-<start in tenths>.jpg instead: the archive thumbnail nearest to the
start (InternetArchive.moment: the film's file list and one thumbnail from the storage node, like a frame of
archive_shot), or the cover when the film has no such thumbnails. Either way
Pillow shrinks it by the same rules as a photo picture (photos.shrink: width up to WIDTH, JPEG without
metadata). The per-minute limit or a pause after 429 raises Busy, and the job waits in the queue. Without
InternetArchive or with [ia] enabled = false (for_app) there are no covers and the card stays text. The log
gets code and host, no path.

NASA video (kind nasa): nasa-<sha1 of its NASA number>.jpg is NASA's preview of it (Nasa.cover), and for a card of
a moment nasa-<sha1>-<start in tenths>.jpg is the frame at that moment (Nasa.moment: ffmpeg reads that place of the
small copy, server/nasa.py). Shrunk by the same rules; the per-minute limit and NASA's pauses keep the job in the
queue like an Internet Archive cover. With [nasa] enabled = false the card stays text.

Frame sheet of a Vimeo video for the Claude bridge (youtube_frames with a Vimeo address; sheet_info and
sheet_cells). YouTube has storyboards, Vimeo does not: without a sheet Claude would pick Vimeo videos
blind, without times. The server takes, the same way as a still frame,
about a second of video around each of SHEET_FRAMES moments: one yt-dlp launch, all pieces at once
(several --download-sections), the same FLAGS and FORMAT, the player address
built from the id. ffmpeg takes one frame from each piece, frames live in memory for SHEET_KEEP and are
put together into a sheet in memory; the temporary folder .work/sheet-* is deleted whatever the outcome, the
sheet is never written to disk. Moments are whole seconds at the middles of equal parts of the video or of the
from–to range (plan_sheet): Claude gives such a second to a collection as t, and the card's still frame comes
from the sheet memory without a new launch (_from_sheet). The video length comes from the oEmbed answer
(server/vimeo.py, kept for an hour). Limits: one sheet at a time, one more may wait (up to SHEET_WAIT), a third
gets vimeo_frames_busy at once; overall deadline SHEET_DEADLINE, launches within the shared Vimeo limit
(VIMEO_BUDGET, VIMEO_GAP, the slot is taken at once under the lock); still frames leave SHEET_RESERVE
launches to sheets; frame memory holds at most SHEET_KEEP_MAX frames and SHEET_KEEP_BYTES bytes. If some
frames are already in memory and the launch for the rest fails, the sheet has grey cells instead of a
refusal. Video closed (private, password, embedding disabled, removed): refusal vimeo_frames_closed, and Claude
does not open it again. A video Vimeo serves only under DRM (copy protection, VIMEO_PRINT): refusal
vimeo_frames_drm, also final. The player answers 401 (Vimeo shows this public video to yt-dlp only after a
sign-in): one more launch with the user's Vimeo cookie if they set one (server/vimeocookie.py: a copy per
launch, through the vimeo.com page, within the same limit, stopped in time to leave ffmpeg its part of the
deadline). Without a cookie: refusal vimeo_frames_signin, Claude does not open the video again and may look at
it in the user's browser; if Vimeo still asks for a sign-in with the cookie: vimeo_frames_cookie_expired.
Otherwise the service never signs in. A Vimeo robot check (vimeo_classify): refusal vimeo_robot and
VIMEO_ROBOT_PAUSE with no Vimeo launches at all, neither sheets nor still frames.

Why a card has no picture (picture): for a photo, an Internet Archive film or a NASA video without a picture the
collection view names the state: pending (queued or being taken), rest (the site asked for a pause: 429, the photo
site's own pause, a pause of archive.org or NASA), failed (did not work, next try after RETRY_AFTER); for failed it
adds a short reason (reason_of) and whether it is final (FINAL): the site refused (refused), no such page
(not_found), no picture on the page (no_image), a search page (search_page), no such site (no_site), unusable address
(bad_url), ShotDeck or Flim (blocked). A retry of the same address will not fix a final reason: Claude gives the card
another page of the same photo (Library.link_photo). The reason is kept together with the retry time (failed),
without the address.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import links as lk
from . import nasa as na
from . import openarchives as oa
from . import photos as ph
from . import vimeo as vm
from . import vimeocookie as vc
from . import youtube as ytm
from .downloader import VIMEO_DRM_RE, Runner, _kill, _read_stream
from .userdb import BOARD_ID_RE

log = logging.getLogger("server.frames")

DIR = "board_frames"
WORK = ".work"
NAME_RE = re.compile(r"(?:(youtube|vimeo)-([A-Za-z0-9_-]{1,12})-([0-9]{1,8})|photo-[0-9a-f]{40}"
                     r"|(?:ia|nasa)-[0-9a-f]{40}(?:-[0-9]{1,8})?)\.jpg", re.ASCII)
KINDS = ("youtube", "vimeo")
PHOTO = "photo"
IA = "ia"                             # Internet Archive film cover
NASA = "nasa"                         # NASA video preview or frame
WHAT = {"youtube": "a YouTube frame", "vimeo": "a Vimeo frame", PHOTO: "a photo picture",
        IA: "an Internet Archive cover", NASA: "a NASA picture"}
TENTHS_MAX = 7 * 24 * 3600 * 10       # a time in a collection is at most a week (links.TIME_MAX)
SECTION = 1.0                         # s of video from the moment
WIDTH = 640                           # frame width in pixels (a narrower source is not upscaled)
# Video up to 480p, H.264 in MP4, no sound; if none, any up to 480p, then up to 720p, then the smallest.
FORMAT = ("bv*[height<=480][vcodec^=avc1]/bv*[height<=480]/b[height<=480]/"
          "bv*[height<=720]/b[height<=720]/wv*/w")
FLAGS = ("--ignore-config", "--no-plugin-dirs", "--no-cache-dir", "--no-cookies", "--no-cookies-from-browser",
         "--no-warnings", "--quiet", "--no-progress", "--color", "never", "--socket-timeout", "10",
         "--retries", "0", "--extractor-retries", "0", "--fragment-retries", "0", "--no-playlist",
         "--no-mtime", "--no-write-thumbnail", "--no-write-info-json", "--no-write-subs", "--no-write-comments",
         "--force-keyframes-at-cuts")
# For Vimeo yt-dlp also prints, before each piece, the playlist address of the chosen format and the format itself.
# The address tells a video Vimeo serves only under DRM (downloader.VIMEO_DRM_RE) apart from a failure in the same
# launch; it is only matched, never logged. The format line (id, protocol, height) and the number of such lines,
# one per piece begun, go to the log when the deadline stops a run: they show which stream it was reading.
VIMEO_PRINT = ("--no-simulate", "--print", "before_dl:%(manifest_url,url)s",
               "--print", "before_dl:format %(format_id)s %(protocol)s %(height)s")
FORMAT_LINE_RE = re.compile(r"format ([\w.+-]{1,80}) ([\w.+-]{1,40}) ([0-9]{1,5}|NA)", re.ASCII)
TAIL_LINES = 5                        # last yt-dlp stderr lines in the log when the deadline stops a run
# ffmpeg reads a piece downloaded from the internet only as a file (no network) and only in the formats in which
# yt-dlp saves YouTube and Vimeo pieces: MP4 (mov demuxer), WebM (matroska), MPEG-TS just in case.
# No hls, dash or concat: a file that poses as a video but is really a playlist cannot make ffmpeg read
# other files on this Mac (the same in server/music.py and server/downloader.py).
INPUT_GUARD = ("-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm,mpegts")
TIMEOUT = 30.0                        # s for yt-dlp together with its ffmpeg (a frame usually takes 5–17 s)
FFMPEG_TIMEOUT = 15.0                 # s to extract the frame, outside the shared YouTube queue
MAX_CLIP_BYTES = 40_000_000           # a bigger piece means something is wrong; the process is stopped
MAX_FRAME_BYTES = 2_000_000
STDERR_LINES = 50
RETRY_AFTER = 6 * 3600                # s: after a failure the same moment is not tried sooner
FAILED_MAX = 5000                     # moments remembered as failed; beyond that the oldest are forgotten
IA_PAUSES = 5                         # site pauses (429, 5xx) for one Internet Archive or NASA picture; then: failed
YT_RESERVE = 50                       # launches of the YouTube budget (60 per 10 min) left to others: frames get 10
QUIET = 120.0                         # s after a YouTube search or a bridge request while YouTube frames wait
YT_HURRY_RESERVE = 5                  # the same for frames asked for in a hurry: they get 55
STILLS_MAX = 12                       # cards in one request of stills: one sheet of 4 x 3
STILLS_WAIT = 40.0                    # s such a request waits; a chat app gives a whole tool call about a minute
JOB_GAP = 1.0                         # s after each frame: search and the bridge get a chance to queue
VIMEO_GAP = 3.0                       # s between launches for Vimeo frames
VIMEO_BUDGET = 20                     # launches per VIMEO_WINDOW
VIMEO_WINDOW = 600.0
QUEUE_MAX = 3200                      # frames in the queue (more than two collections of 1500 videos)
TMP_KEEP = 600.0                      # s: sync leaves alone an unfinished .tmp-* younger than this (being written)
SAVE_RETRY = 30.0                     # s: writing a frame failed (folder removed at that moment); retry after this long
JPEG_MAGIC = b"\xff\xd8\xff"
# Reasons a photo, Internet Archive film or NASA video card has no picture (picture) that a retry of the same address
# will not fix: another page of the same photo is needed. The others (rest, failed) are a failure of this try.
FINAL = frozenset({"refused", "not_found", "no_image", "search_page", "no_site", "bad_url", "blocked"})
NO_IMAGE = frozenset({"no_image", "not_image", "bad_image", "too_small", "too_many_pixels", "too_big", "encoded",
                      "bad_json", "bad_frame"})
BAD_URL = frozenset({"bad_url", "private", "redirects", "redirect"})

# Frame sheet of a Vimeo video for the bridge.
SHEET_FRAMES = 12                     # frames per sheet unless the bridge asks for fewer
SHEET_MAX = 16
SHEET_TIMEOUT = 75.0                  # s for the sheet's yt-dlp: all pieces come in one launch
SHEET_DEADLINE = 95.0                 # s for the whole sheet, yt-dlp and ffmpeg: frames that miss it stay grey
SHEET_WAIT = 60.0                     # s to wait while another sheet is being taken (sheets go one at a time)
SHEET_KEEP = 15 * 60                  # s: sheet frames in memory, like YouTube answers (youtube.CACHE_SECONDS)
SHEET_KEEP_MAX = 300                  # frames in memory (a frame is 640 px wide, 20–60 KB)
SHEET_KEEP_BYTES = 30_000_000         # bytes in memory: a frame can be up to MAX_FRAME_BYTES, older sheets go first
SHEET_BUSY_SECONDS = 60               # when to call again while one sheet is being taken and another waits
SHEET_AFTER_WAIT_SECONDS = 30         # when to call again after waiting SHEET_WAIT for the sheet before it
VIMEO_DOWN_SECONDS = 300              # when to call again when Vimeo answers 429 or 5xx
SHEET_RESERVE = 10                    # launches of VIMEO_BUDGET that still frames leave to sheets
VIMEO_ROBOT_PAUSE = 30 * 60           # s without Vimeo launches after its robot check
SHEET_CLIP_RE = re.compile(r"clip-([0-9]{1,6})\.(?:mp4|webm|mkv|ts)", re.ASCII)
# Vimeo refusals in yt-dlp's wording (extractor/vimeo.py), in the order vimeo_classify checks them.
# Robot check: the player answered 403 or 429 not because of the video's settings ("blocked due to its TLS
# fingerprint", "when using impersonate target", "data center IP"), a captcha, rate limiting. It goes first: it has
# none of the closed-video words.
# Then a Vimeo or format failure (5xx, "Service Unavailable", "Requested format is not available"): not a closed
# video but a failure of this try; otherwise "unavailable" and "not available" would make it a closed video, and
# the bridge would say never to open it again.
# Sign-in: the player answers 401 for a video it does not serve without an account, and the vimeo.com page needs
# yt-dlp's web client, which runs only with an account ("The web client only works when logged-in"). The video is
# public (the sheet runs only after oEmbed has called it public) and a closed video gets its own words from the
# player (password, embed-only, 404), so this is a sign-in the service does not make, not a closed video. Sign-in
# comes before closed: yt-dlp's sign-in text ends with a hint that names --password.
# Closed video: "embed-only video" (embedding allowed only on chosen sites, "privacy settings"), password, an
# account needed for this video ("registered users"), 403/404 and "video unavailable".
VIMEO_ROBOT_RE = re.compile(r"TLS fingerprint|impersonat|data center IP|HTTP Error 429|Too Many Requests|captcha|"
                            r"not a robot|not a bot|verify (?:that )?you|rate.?limit", re.I)
VIMEO_DOWN_RE = re.compile(r"HTTP Error 5[0-9][0-9]|Service Unavailable|Bad Gateway|Gateway Time-?out|"
                           r"Internal Server Error|Requested format is not available", re.I)
VIMEO_SIGNIN_RE = re.compile(r"HTTP Error 401|401: Unauthorized|only works when logged-in", re.I)
VIMEO_CLOSED_RE = re.compile(r"embed-only|privacy settings|password|registered users|private|"
                             r"HTTP Error 40[34]|video (?:is )?(?:not available|unavailable)|unavailable video|"
                             r"not available (?:in|from) your|does not exist|removed", re.I)
# oEmbed refusals (server/vimeo.py) in sheet terms: "not added to the collection" does not fit here.
# vimeo_no_answer with answered: Vimeo answered, but not 200 (429, 5xx, other): not the network or a firewall.
SHEET_OEMBED = {"vimeo_not_found": (404, "vimeo_frames_not_found"), "vimeo_not_shared": (403, "vimeo_frames_closed"),
                "vimeo_no_answer": (504, "vimeo_frames_timeout"), "vimeo_bad_answer": (502, "vimeo_frames_failed"),
                "vimeo_busy": (503, "vimeo_frames_busy")}
SHEET_STATUS = {"vimeo_frames_closed": 403, "vimeo_frames_signin": 403, "vimeo_frames_cookie_expired": 403,
                "vimeo_frames_drm": 403, "vimeo_frames_timeout": 504, "vimeo_frames_failed": 502, "vimeo_no_ytdlp": 503}
# Sheet refusals for which frames already taken from memory are still not returned: Claude must learn of them.
SHEET_STOP = ("vimeo_robot", "vimeo_frames_closed", "vimeo_frames_signin", "vimeo_frames_cookie_expired",
              "vimeo_frames_drm", "vimeo_frames_not_found")


def vimeo_classify(errors: list[str]) -> str:
    """Last lines of yt-dlp errors for a Vimeo video -> sheet refusal code."""
    out = "\n".join(errors[-5:])
    if VIMEO_ROBOT_RE.search(out):
        return "vimeo_robot"
    if VIMEO_DOWN_RE.search(out):
        return "vimeo_frames_failed"
    if VIMEO_SIGNIN_RE.search(out):
        return "vimeo_frames_signin"
    if VIMEO_CLOSED_RE.search(out):
        return "vimeo_frames_closed"
    if ytm.NETWORK_RE.search(out):
        return "vimeo_frames_timeout"
    return "vimeo_frames_failed"


def plan_sheet(duration: float, start: float | None, end: float | None, n: int = SHEET_FRAMES) -> dict:
    """Whole seconds of the Vimeo sheet frames: n frames at the middles of n equal parts of [start, end] (no
    start: from the beginning, no end: to the end of the video), at most one frame per second. Middles, not
    edges: in commercials the first and last frames are most often black or a title card. Whole seconds: Claude
    gives such a second to a collection as t, and the card's still frame comes from the sheet memory. A SECTION
    piece from the last frame is still inside the video; a range past the end is pulled back to the end."""
    last = max(0, int(duration - SECTION))
    lo = min(max(0.0, float(start or 0.0)), float(last))
    hi = max(lo, min(float(duration), float(end)) if end is not None else float(duration))
    k = max(1, min(n, int(hi - lo)))
    times = sorted({min(last, int(lo + (i + 0.5) * (hi - lo) / k)) for i in range(k)})
    return {"start": round(lo, 1), "end": round(hi, 1), "step": round((hi - lo) / k, 1) if len(times) > 1 else None,
            "times": times}


def reason_of(code: str, status: int | None = None) -> str:
    """Failure code of a photo picture (photos.PhotoError), an Internet Archive cover (ia_cover_*) or a NASA picture
    (nasa_*) and the site's response code -> short reason for the bridge (picture). Final reasons are in FINAL."""
    c = code.removeprefix("photo_").removeprefix("ia_cover_").removeprefix("nasa_picture_")
    if c == "nasa_video_gone":
        return "not_found"
    if c == "http":
        if status in (404, 410):
            return "not_found"
        if status == 429:
            return "rest"
        return "refused" if isinstance(status, int) and 400 <= status < 500 else "failed"
    if c in ("rest", "not_json"):            # not_json: the site answered with a check page instead of JSON (loc.gov)
        return "rest"
    if c in ("search_page", "blocked"):
        return c
    if c == "dns":
        return "no_site"
    if c in BAD_URL:
        return "bad_url"
    if c in NO_IMAGE:
        return "no_image"
    return "failed"


def tenths(start) -> int | None:
    """Video time in tenths of a second for the frame name; None means such a video gets no frame (no time,
    zero or not a number)."""
    if isinstance(start, bool) or not isinstance(start, (int, float)) or not start > 0:
        return None
    n = round(float(start) * 10)
    return n if 0 < n <= TENTHS_MAX else None


def name_of(link: dict) -> str | None:
    """Frame file name for an external collection item (already checked, links.link_json) or None:
    not a YouTube or Vimeo video, no id or no time. For a photo: photo-<sha1 of the link>.jpg if the link
    passes links.photo_url and does not lead to ShotDeck or Flim (photos.BLOCKED). For an Internet Archive
    film: ia-<sha1 of the identifier>.jpg if the identifier matches the pattern (openarchives.ident), and for a
    card of a moment in it ia-<sha1>-<start in tenths of a second>.jpg (openarchives.cover_name); for a NASA video the
    same with nasa and its NASA number (nasa.picture_name)."""
    kind, ref = link.get("kind"), link.get("ref")
    if kind == PHOTO:
        url = link.get("url")
        if not isinstance(url, str) or lk.photo_url(url) != url or ph.blocked(lk.host_of(url)):
            return None
        return ph.name_of(url)
    if kind == IA:
        return oa.cover_name(ref, tenths(link.get("start"))) if oa.ident(ref) else None
    if kind == NASA:
        return na.picture_name(ref, tenths(link.get("start"))) if na.ident(ref) else None
    n = tenths(link.get("start"))
    if kind not in KINDS or n is None or not isinstance(ref, str):
        return None
    if not (ytm.ID_RE.fullmatch(ref) if kind == "youtube" else vm.ID_RE.fullmatch(ref)):
        return None
    return f"{kind}-{ref}-{n}.jpg"


def page_url(kind: str, vid: str) -> str:
    """Video address for yt-dlp, from a checked id. For Vimeo it is the player address (vimeo.PLAYER_PREFIX):
    yt-dlp reads the vimeo.com/<id> page only with an account ("The web client only works when
    logged-in"), while the player serves a video that is open to it without a sign-in, as it does to a
    browser. A video the player does not serve that way (401) gets vimeo_frames_signin."""
    return f"https://{ytm.SITE}/watch?v={vid}" if kind == "youtube" else f"{vm.PLAYER_PREFIX}{vid}"


def signed_args(args: list[str], cookies: Path, vid: str) -> list[str]:
    """The same yt-dlp run with the user's Vimeo cookie: --cookies <copy> in place of --no-cookies (cookies from
    the browser stay off) and the vimeo.com page in place of the player address, from the checked id."""
    out = list(args)
    i = out.index("--no-cookies")
    out[i:i + 1] = ["--cookies", str(cookies)]
    if out[-2] != "--" or not vm.ID_RE.fullmatch(vid):
        raise ValueError("unexpected yt-dlp arguments")
    out[-1] = f"https://vimeo.com/{vid}"
    return out


class FrameError(Exception):
    """The frame did not work: code for the log (without the video id). detail is the log line for a photo:
    code, host and response code (photos.PhotoError.detail), without path or query."""

    def __init__(self, code: str, detail: str | None = None, status: int | None = None):
        super().__init__(code)
        self.code = code
        self.detail = detail or code
        self.status = status           # site response code for a photo or cover (for the bridge reason, reason_of)


class Busy(Exception):
    """Not now: launch budget, pause after a robot check. seconds is when to try again."""

    def __init__(self, seconds: float):
        super().__init__(seconds)
        self.seconds = max(1.0, float(seconds))


@dataclass
class Job:
    board: str
    kind: str
    vid: str
    tenths: int
    not_before: float = 0.0
    seq: int = 0
    body: bytes | None = None      # a finished frame, if writing it failed the first time
    saves: int = 0                 # how many times writing has already failed
    url: str = ""                  # for a photo: the card link (already checked, name_of)
    pauses: int = 0                # for an Internet Archive or NASA picture: how many times the site asked for a pause
    rest: bool = False             # for a photo or cover: waits because the site asked for a pause (picture: rest)
    hurry: bool = False            # the bridge waits for this frame (stills): first in the queue, no QUIET

    @property
    def name(self) -> str:
        if self.kind == PHOTO:
            return ph.name_of(self.url)
        if self.kind == IA:                # vid is the film identifier (already checked, name_of); tenths: its moment
            return oa.cover_name(self.vid, self.tenths or None)
        if self.kind == NASA:
            return na.picture_name(self.vid, self.tenths or None)
        return f"{self.kind}-{self.vid}-{self.tenths}.jpg"

    @property
    def t(self) -> float:
        return self.tenths / 10


class Frames:
    """Frames of the chosen moment: files, a queue and one thread that takes them."""

    def __init__(self, data: Path, youtube: "ytm.YouTube | None" = None, *,
                 ytdlp: Callable[[], str | None] = lambda: None, ffmpeg: Callable[[], str | None] = lambda: None,
                 runner: Runner | None = None, youtube_on: bool = True,
                 wanted: Callable[[str], set[str]] | None = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, threaded: bool = True,
                 photos: "ph.Photos | None" = None, ia: "oa.InternetArchive | None" = None,
                 nasa: "na.Nasa | None" = None):
        """youtube: the server's shared yt-dlp launch queue (for YouTube videos); None means no YouTube frames.
        photos: what takes photo pictures (server/photos.py); None means no photo pictures.
        ia: what takes Internet Archive film covers (server/openarchives.py); None means no covers.
        nasa: what takes pictures of NASA videos (server/nasa.py); None means no pictures.
        youtube_on: the YouTube covers switch ([youtube] bridge): off means no YouTube frames either.
        wanted(board): frame names the collection needs now (Library.frame_names); with it the thread does not
        write a frame for a card removed in the meantime. threaded: False means no own thread: the caller takes
        the frames with drain(), one job after another in its own thread, as the tests do to keep their order."""
        self.data = Path(data)
        self.root = self.data / DIR
        self.youtube = youtube
        self.ytdlp, self.ffmpeg = ytdlp, ffmpeg
        self.runner = runner or Runner()
        self.youtube_on = youtube_on and youtube is not None
        self.photos = photos
        self.ia = ia
        self.nasa = nasa
        self.wanted = wanted
        self.clock, self.sleep = clock, sleep
        self.threaded = threaded
        self.cv = threading.Condition()
        self.queue: list[Job] = []
        self.current: Job | None = None
        self.seq = 0
        self.failed: OrderedDict[str, float] = OrderedDict()   # frame name -> when to try again (clock)
        self.reasons: dict[str, tuple[str, int | None]] = {}   # frame name from failed -> (reason, response code)
        self.vimeo_window: deque[float] = deque()
        self.vimeo_last = -1e9
        self.vimeo_paused_until = -1e9        # until this time (clock) Vimeo is left alone: robot check
        # Vimeo sheet frames: (video id, second) -> (when taken, JPEG). Memory only.
        self.sheet_mem: OrderedDict[tuple[str, int], tuple[float, bytes]] = OrderedDict()
        self.sheet_state = threading.Lock()
        self.sheet_lock = threading.Lock()    # one sheet at a time
        self.sheet_bytes = 0                  # bytes of frames in sheet_mem
        self.sheet_waiting = 0                # how many sheets wait for sheet_lock (at most one)
        self.thread: threading.Thread | None = None
        self._clear_work()

    # --- files ------------------------------------------------------------------------------------

    def _board_dir(self, board_id: str) -> Path | None:
        return self.root / board_id if isinstance(board_id, str) and BOARD_ID_RE.fullmatch(board_id) else None

    def _clear_work(self) -> None:
        """Leftover temporary folders after a server crash."""
        work = self.root / WORK
        if work.is_dir() and not work.is_symlink():
            shutil.rmtree(work, ignore_errors=True)

    def file(self, board_id: str, name: str) -> Path | None:
        """Frame file to serve to the browser: collection id and name match their patterns, a regular file
        inside its folder. Otherwise None."""
        d = self._board_dir(board_id)
        if d is None or not isinstance(name, str) or not NAME_RE.fullmatch(name):
            return None
        p = d / name
        if p.is_symlink() or not p.is_file() or d.is_symlink():
            return None
        return p

    def url(self, board_id: str, link: dict) -> str | None:
        """Frame address on the service for a card, or None if there is no frame yet."""
        name = name_of(link)
        return f"/media/frames/{board_id}/{name}" if name and self.file(board_id, name) else None

    def path(self, board_id: str, link: dict) -> Path | None:
        """Frame file for the Figma board, or None."""
        name = name_of(link)
        return self.file(board_id, name) if name else None

    def sync(self, board_id: str, links: list[dict]) -> int:
        """Removes frames of cards that are no longer in the collection or have another time, and the matching
        jobs from the queue. Returns the number of removed files."""
        d = self._board_dir(board_id)
        if d is None:
            return 0
        keep = {n for n in map(name_of, links) if n}
        with self.cv:
            self.queue = [j for j in self.queue if j.board != board_id or j.name in keep]
        if not d.is_dir() or d.is_symlink():
            return 0
        gone = 0
        for p in d.iterdir():
            stale = NAME_RE.fullmatch(p.name) and p.name not in keep
            try:
                old_tmp = p.name.startswith(".tmp-") and time.time() - p.stat().st_mtime > TMP_KEEP
            except OSError:
                old_tmp = False
            if stale or old_tmp:
                try:
                    p.unlink()
                    gone += bool(stale)
                except OSError:
                    pass
        try:
            d.rmdir()            # an empty collection folder does not stay; rmdir leaves a non-empty one alone
        except OSError:
            pass
        return gone

    def drop_board(self, board_id: str) -> None:
        """The collection was deleted: its frame folder and its jobs go."""
        d = self._board_dir(board_id)
        if d is None:
            return
        with self.cv:
            self.queue = [j for j in self.queue if j.board != board_id]
        if d.is_dir() and not d.is_symlink():
            shutil.rmtree(d, ignore_errors=True)

    def sweep(self, boards: set[str]) -> int:
        """Frame folders of collections that no longer exist (deleted outside the service, for example by hand in
        the database)."""
        if not self.root.is_dir():
            return 0
        gone = 0
        for d in self.root.iterdir():
            if BOARD_ID_RE.fullmatch(d.name) and d.name not in boards and d.is_dir() and not d.is_symlink():
                shutil.rmtree(d, ignore_errors=True)
                gone += 1
        if gone:
            log.info("frames: removed the frames of %d collections that no longer exist", gone)
        return gone

    # --- queue ----------------------------------------------------------------------------------

    def want(self, board_id: str, links: list[dict], hurry: bool = False) -> int:
        """Queues the collection's video frames that do not exist yet. Does not wait: the thread takes them.
        hurry: these frames go first (stills), the ones already queued too. Returns how many frames of this
        collection are still in progress (for the page)."""
        d = self._board_dir(board_id)
        if d is None:
            return 0
        now = self.clock()
        added = False
        with self.cv:
            if hurry:
                names = {name_of(x) for x in links}
                for j in (*self.queue, self.current):
                    if j is None or j.board != board_id or j.name not in names or j.hurry:
                        continue
                    j.hurry = added = True
                    if j.kind in KINDS and j.body is None:
                        # It may be waiting out QUIET or the small lazy share: what really holds it (the budget, a
                        # pause) is checked anew, without a launch. A wait named by a photo site stays.
                        j.not_before = 0.0
            have = {(j.board, j.name) for j in self.queue}
            if self.current is not None:
                have.add((self.current.board, self.current.name))
            for x in links:
                name = name_of(x)
                if not name or (board_id, name) in have or (d / name).is_file():
                    continue
                if (x["kind"] == "youtube" and not self.youtube_on) or (x["kind"] == PHOTO and self.photos is None) \
                        or (x["kind"] == IA and self.ia is None) or (x["kind"] == NASA and self.nasa is None):
                    continue
                if self.failed.get(name, -1e18) > now or len(self.queue) >= QUEUE_MAX:
                    continue
                self.seq += 1
                if x["kind"] == PHOTO:
                    job = Job(board_id, PHOTO, "", 0, 0.0, self.seq, url=x["url"])
                elif x["kind"] in (IA, NASA):
                    job = Job(board_id, x["kind"], x["ref"], tenths(x.get("start")) or 0, 0.0, self.seq)
                else:
                    job = Job(board_id, x["kind"], x["ref"], tenths(x["start"]), 0.0, self.seq)
                job.hurry = hurry
                self.queue.append(job)
                have.add((board_id, name))
                added = True
            if added:
                self.cv.notify_all()
                if self.threaded and (self.thread is None or not self.thread.is_alive()):
                    self.thread = threading.Thread(target=self._loop, name="board-frames", daemon=True)
                    self.thread.start()
        return self.pending(board_id)

    def queued(self, board_id: str) -> dict[str, bool]:
        """Collection pictures queued or in progress: file name -> whether the job waits for a site pause (rest).
        One pass over the queue under the lock for the whole collection view: picture takes the ready answer
        instead of walking the queue (up to QUEUE_MAX jobs) for every card."""
        out: dict[str, bool] = {}
        with self.cv:
            for j in (*self.queue, self.current):
                if j is not None and j.board == board_id:
                    out[j.name] = out.get(j.name, False) or j.rest
        return out

    def stills(self, board_id: str, links: list[dict], wait: float = STILLS_WAIT) -> dict:
        """The frames of these cards for the bridge, the missing ones taken in a hurry (want). Waits up to wait
        seconds, less once nothing more can be taken in that time: all are done, or the rest waits for the launch
        budget or a pause. Returns {ready: [(card, file)], loading: [card ids], failed: [card ids], retry, paused}.
        failed: no frame and none on its way (the try failed and RETRY_AFTER has not passed, this kind is switched off,
        a card without a time). retry: seconds until the first of the loading ones may be taken, 0 if that is now.
        paused: {site: minutes left} of a pause after a robot check that concerns these cards."""
        self.want(board_id, links, hurry=True)
        names = {x["id"]: name_of(x) for x in links}
        deadline = time.monotonic() + wait
        with self.cv:
            while True:
                now, left = self.clock(), deadline - time.monotonic()
                waits = {j.name: max(0.0, j.not_before - now) for j in (*self.queue, self.current)
                         if j is not None and j.board == board_id and j.name in names.values()}
                if left <= 0 or not any(w <= left for w in waits.values()):
                    break
                self.cv.wait(min(left, 1.0))
        out = {"ready": [], "loading": [], "failed": []}
        for x in links:
            # The queue was read first: a frame that is saved after that counts as loading once more, never as failed.
            file = None if names[x["id"]] in waits else self.path(board_id, x)
            if file is not None:
                out["ready"].append((x, file))
            else:
                out["loading" if names[x["id"]] in waits else "failed"].append(x["id"])
        kinds = {x["kind"] for x in links if x["id"] in (*out["loading"], *out["failed"])}
        return out | {"retry": math.ceil(min(waits.values(), default=0)),
                      "paused": {site: minutes for site, minutes in self._pauses().items() if site in kinds}}

    def _pauses(self) -> dict[str, int]:
        """Minutes left of the pause after a robot check, for each site that has one now."""
        with self.cv:
            vimeo = math.ceil(max(0.0, self.vimeo_paused_until - self.clock()) / 60)
        youtube = self.youtube.info()["paused_minutes"] if self.youtube is not None else 0
        return {site: n for site, n in (("youtube", youtube), ("vimeo", vimeo)) if n}

    def picture(self, board_id: str, link: dict, queued: dict[str, bool] | None = None) -> dict | None:
        """Why a photo, Internet Archive film or NASA video card has no picture, for the bridge:
        {state: pending | rest | failed, reason, final, status}, or None if the picture exists, the card is of
        another kind or pictures of this kind are off. pending: queued or being taken (or not queued yet: the
        queue is full); rest: the site asked for a pause, the job waits; failed: did not work, reason from
        reason_of, final means a retry of the same address will not help. A ShotDeck or Flim link and a link that
        fails the check get no picture at all: failed, blocked or bad_url, final. queued is the answer of
        queued(board_id) taken once for the whole collection; without it the queue is walked now."""
        kind = link.get("kind")
        if {PHOTO: self.photos, IA: self.ia, NASA: self.nasa}.get(kind) is None:
            return None
        name = name_of(link)
        if name is None:
            if kind != PHOTO:
                return None
            url = link.get("url")
            checked = lk.photo_url(url) if isinstance(url, str) else None
            reason = "blocked" if checked and checked == url and ph.blocked(lk.host_of(checked)) else "bad_url"
            return {"state": "failed", "reason": reason, "final": True, "status": None}
        d = self._board_dir(board_id)
        if d is None or (d / name).is_file():
            return None
        if queued is None:
            queued = self.queued(board_id)
        if name in queued:
            return {"state": "rest" if queued[name] else "pending", "reason": None, "final": False, "status": None}
        with self.cv:
            if self.failed.get(name, -1e18) > self.clock():
                reason, status = self.reasons.get(name, ("failed", None))
                return {"state": "failed", "reason": reason, "final": reason in FINAL, "status": status}
        return {"state": "pending", "reason": None, "final": False, "status": None}

    def pending(self, board_id: str) -> int:
        """How many frames of the collection are queued or being taken now."""
        with self.cv:
            n = sum(j.board == board_id for j in self.queue)
            return n + (self.current is not None and self.current.board == board_id)

    def _next(self, block: bool) -> Job | None:
        """The job whose time has come: first the ones in a hurry, then in queue order. block: wait until one
        appears."""
        with self.cv:
            while True:
                now = self.clock()
                ready = [j for j in self.queue if j.not_before <= now]
                if ready:
                    job = min(ready, key=lambda j: (not j.hurry, j.seq))
                    self.queue.remove(job)
                    self.current = job
                    return job
                if not block:
                    return None
                soon = min((j.not_before for j in self.queue), default=None)
                self.cv.wait(None if soon is None else max(0.05, min(soon - now, 60.0)))

    def _loop(self) -> None:
        while True:
            job = self._next(block=True)
            try:
                self._do(job)
            except Exception:      # noqa: BLE001 — the thread must not die: frames are optional
                log.exception("frames: a frame failed unexpectedly")
            finally:
                with self.cv:
                    self.current = None
                    self.cv.notify_all()      # stills may be waiting for this one
            self.sleep(JOB_GAP)

    def drain(self) -> int:
        """Takes every job whose time has come, in this thread (threaded=False). Returns how many
        jobs ran."""
        n = 0
        while True:
            job = self._next(block=False)
            if job is None:
                return n
            try:
                self._do(job)
            finally:
                with self.cv:
                    self.current = None
            n += 1

    def _still_wanted(self, job: Job) -> bool:
        return self.wanted is None or job.name in self.wanted(job.board)

    def _later(self, job: Job, seconds: float) -> None:
        """Job back into the queue, no sooner than in seconds: launch budget, pause, write."""
        keep = self._still_wanted(job)
        with self.cv:
            job.not_before = self.clock() + seconds
            if keep and len(self.queue) < QUEUE_MAX:
                self.queue.append(job)
                self.cv.notify_all()

    def _fail(self, job: Job, code: str, reason: str = "failed", status: int | None = None) -> None:
        """The same moment is not tried for RETRY_AFTER; at most FAILED_MAX moments are remembered, older ones
        are forgotten. For a photo, code is the log line with the host (FrameError.detail): "photo_http 403 at
        www.loc.gov". reason and status are the reason for the bridge (reason_of) and the site's response code,
        kept for the same time."""
        with self.cv:
            now = self.clock()
            for k in [k for k, until in self.failed.items() if until <= now]:
                del self.failed[k]
                self.reasons.pop(k, None)
            self.failed[job.name] = now + RETRY_AFTER
            self.failed.move_to_end(job.name)
            self.reasons[job.name] = (reason, status)
            while len(self.failed) > FAILED_MAX:
                self.reasons.pop(self.failed.popitem(last=False)[0], None)
        if job.kind in (PHOTO, IA, NASA):
            log.info("frames: no %s (%s), the card stays text; next try in %d h",
                     {PHOTO: "photo picture", IA: "Internet Archive cover", NASA: "NASA picture"}[job.kind], code,
                     RETRY_AFTER // 3600)
            return
        log.info("frames: no %s frame (%s), the card keeps its cover; next try in %d h",
                 "YouTube" if job.kind == "youtube" else "Vimeo", code, RETRY_AFTER // 3600)

    def _do(self, job: Job) -> None:
        d = self._board_dir(job.board)
        if d is None or (d / job.name).is_file() or not self._still_wanted(job):
            return
        if self._copy(job, d) or self._from_sheet(job, d):
            return
        with self.cv:
            failed = self.failed.get(job.name, -1e18) > self.clock()
        if failed and job.body is None:
            # The same moment (or the same photo) already failed while this job waited in the queue, for example
            # for another collection: no network before RETRY_AFTER, the card keeps its cover or text.
            return
        if job.body is not None:          # the frame is already taken, only writing failed: no second yt-dlp run
            self._save(job, d, job.body)
            return
        t0 = time.monotonic()
        hurry = job.hurry
        try:
            body = self._grab(job)
        except Busy as e:
            # Budget, quiet time during picking, pause after a robot check. If the bridge asked for this very frame in a
            # hurry while the lazy rules were refusing it, it is tried again at once, by its own rules.
            self._later(job, 0.0 if job.hurry and not hurry else e.seconds)
            return
        except FrameError as e:
            self._fail(job, e.detail, reason_of(e.code, e.status), e.status)
            return
        took = time.monotonic() - t0
        self._save(job, d, body)
        log.info("frames: %s in %.1f s", WHAT.get(job.kind, "a frame"), took)

    def _save(self, job: Job, d: Path, body: bytes) -> None:
        """Frame into the collection folder: first into a temporary file next to it, then under its own name.
        If the card was removed while the frame was being taken, no file stays. If the temporary file vanished
        (.tmp-* cleanup at that moment), the same write is retried once after SAVE_RETRY, without a new yt-dlp
        run. The second time, or a full disk, a read-only disk or another write error, puts the video in failed
        for RETRY_AFTER (_fail), with one log line without the video id."""
        if not self._still_wanted(job):
            return
        tmp = d / f".tmp-{os.getpid()}-{threading.get_ident()}-{job.name}"
        try:
            d.mkdir(parents=True, exist_ok=True)
            if d.is_symlink():
                return
            tmp.write_bytes(body)
            os.replace(tmp, d / job.name)
        except OSError as e:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            if isinstance(e, FileNotFoundError) and job.saves < 1:
                job.saves += 1
                job.body = body
                self._later(job, SAVE_RETRY)
            else:
                job.body = None
                self._fail(job, "could_not_save")
            return
        if not self._still_wanted(job):
            (d / job.name).unlink(missing_ok=True)
            try:
                d.rmdir()
            except OSError:
                pass

    def _from_sheet(self, job: Job, d: Path) -> bool:
        """The same Vimeo frame was already taken for a bridge sheet (Claude gave a t it saw in a sheet cell):
        the frame comes from sheet memory, without a yt-dlp run. Piece and frame are taken the same way (FORMAT,
        FLAGS, ffmpeg_args)."""
        if job.kind != "vimeo" or job.tenths % 10:
            return False
        body = self._sheet_kept(job.vid, job.tenths // 10)
        if body is None:
            return False
        self._save(job, d, body)
        return True

    def _copy(self, job: Job, d: Path) -> bool:
        """The same frame already exists in another collection: a copy, without a yt-dlp run."""
        if not self.root.is_dir():
            return False
        for other in self.root.iterdir():
            if other.name == job.board or not BOARD_ID_RE.fullmatch(other.name) or other.is_symlink():
                continue
            src = other / job.name
            if src.is_symlink() or not src.is_file():
                continue
            try:
                body = src.read_bytes()
            except OSError:
                continue
            if 0 < len(body) <= MAX_FRAME_BYTES and body.startswith(JPEG_MAGIC):
                self._save(job, d, body)
                return True
        return False

    # --- frame -------------------------------------------------------------------------------------

    def _grab(self, job: Job) -> bytes:
        """Frame of the job's moment as JPEG bytes. yt-dlp takes the piece (YouTube in the server's shared
        launch queue, Vimeo with its own limit), ffmpeg takes the frame outside the queue. The temporary folder
        is deleted whatever the outcome. Busy means not now, FrameError means it failed. A photo goes to
        Photos.picture, an Internet Archive film cover to InternetArchive.cover, a NASA video to Nasa.cover or
        Nasa.moment, without yt-dlp."""
        if job.kind == PHOTO:
            return self._photo(job)
        if job.kind in (IA, NASA):
            return self._film_picture(job)
        if job.kind == "youtube" and not self.youtube_on:
            raise FrameError("youtube_off")
        ffmpeg = self.ffmpeg()
        if not ffmpeg:
            raise FrameError("no_ffmpeg")
        if job.kind == "youtube":
            # During picking frames do not run: there was a search or a bridge request just now. Except the ones the
            # bridge itself waits for.
            reserve, quiet = (YT_HURRY_RESERVE, 0.0) if job.hurry else (YT_RESERVE, QUIET)
            wait = self.youtube.busy_for(quiet)
            if wait > 0:
                raise Busy(wait)
        work = self._work_dir("grab-")       # before the Vimeo slot: a full drive mustn't use up its launches
        if work is None:
            raise FrameError("could_not_save")
        try:
            if job.kind == "youtube":
                try:
                    # quiet: checked again in the queue: a search may have come while the frame waited for quiet time.
                    self.youtube._launch(lambda: None, lambda exe: self._ytdlp(self.ytdlp_args(exe, ffmpeg, job, work), work, job.vid), "frame",
                                         reserve=reserve, quiet=quiet)
                except ytm.YouTubeError as e:
                    if e.code in ("yt_busy", "yt_quiet"):
                        raise Busy(e.params.get("seconds", 60)) from None
                    if e.code == "yt_paused":
                        raise Busy(60 * e.params.get("minutes", 30)) from None
                    raise FrameError(e.code) from None
            else:
                exe = self.ytdlp()
                if not exe:
                    raise FrameError("no_ytdlp")
                self._vimeo_room(SHEET_RESERVE)
                args = self.ytdlp_args(exe, ffmpeg, job, work)
                try:
                    self._ytdlp(args, work, job.vid, classify=vimeo_classify)
                except ytm.YouTubeError as e:
                    # Robot check included: for Vimeo a 403 of a closed video looks like that too. The video goes to
                    # failed for RETRY_AFTER and does not hold the other Vimeo videos; the code goes to the log.
                    code = self._vimeo_signed(args, work, job.vid, TIMEOUT, SHEET_RESERVE) \
                        if e.code == "vimeo_frames_signin" else e.code
                    if code:
                        raise FrameError(code) from None
            return self._extract(ffmpeg, work)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _photo(self, job: Job) -> bytes:
        """Photo picture as JPEG bytes or FrameError with a code; the log gets code and host, no path or query."""
        if self.photos is None:
            raise FrameError("photos_off")
        host = lk.host_of(lk.photo_url(job.url))       # for the log: only the host of the checked link
        at = f" at {host}" if host else ""
        job.rest = False
        try:
            body = self.photos.picture(job.url, WIDTH)
        except ph.PhotoError as e:
            if e.code == "photo_rest":
                # The site asked for a pause (429, a check): the job waits in the queue until the pause ends, not 6 h.
                job.rest = True
                raise Busy(e.wait) from None
            raise FrameError(e.code, e.detail, e.status) from None
        except Exception:      # noqa: BLE001 — unexpected error from an outside site: log only code and host
            raise FrameError("photo_failed", f"photo_failed{at}") from None
        if not 0 < len(body) <= MAX_FRAME_BYTES or not body.startswith(JPEG_MAGIC):
            raise FrameError("bad_frame", f"bad_frame{at}")
        return body

    def _film_picture(self, job: Job) -> bytes:
        """Internet Archive film cover, or for a card of a moment the archive thumbnail nearest to it
        (InternetArchive.cover or InternetArchive.moment); for a NASA video its preview or the frame at the moment
        (Nasa.cover or Nasa.moment). Shrunk like a photo picture (photos.shrink: width up to WIDTH, JPEG without
        metadata). The source's own per-minute limit raises Busy without counting; a site pause (429 or 5xx) also
        raises Busy, but the IA_PAUSES-th time for this picture it is a FrameError: failed for RETRY_AFTER instead
        of an endless queue. Other failures raise FrameError; the log gets the code, for a non-200 answer its code
        and host, no path."""
        source, name, host = ((self.ia, "ia_cover", oa.SITE) if job.kind == IA
                              else (self.nasa, "nasa_picture", na.ASSETS))
        if source is None:
            raise FrameError(f"{job.kind}_off")
        job.rest = False
        try:
            raw = source.moment(job.vid, job.t) if job.tenths else source.cover(job.vid)
        except oa.OpenArchiveError as e:
            host = e.params.get("host") or host
            if e.code == "ia_cover_rest" or (job.kind == NASA and "retry" in e.params):
                if e.params.get("paused"):
                    job.pauses += 1
                    if job.pauses >= IA_PAUSES:
                        raise FrameError(e.code, f"{e.code} at {host}, {job.pauses} pauses") from None
                    job.rest = True
                raise Busy(e.params.get("retry", 60)) from None
            http = e.params.get("http")
            raise FrameError(e.code, f"{e.code}{f' {http}' if http else ''} at {host}",
                             http if isinstance(http, int) else None) from None
        except Exception:      # noqa: BLE001 — unexpected error from an outside site: log only code and host
            raise FrameError(f"{name}_failed", f"{name}_failed at {host}") from None
        try:
            body = ph.shrink(raw, WIDTH)
        except ph.PhotoError as e:
            code = f"{name}_{e.code.removeprefix('photo_')}"
            raise FrameError(code, f"{code} at {host}") from None
        if not 0 < len(body) <= MAX_FRAME_BYTES or not body.startswith(JPEG_MAGIC):
            raise FrameError("bad_frame", f"bad_frame at {host}")
        return body

    def _vimeo_room(self, reserve: int = 0) -> None:
        """A slot for a yt-dlp launch for Vimeo: at most VIMEO_BUDGET per VIMEO_WINDOW, VIMEO_GAP between
        launches, nothing during the pause after a robot check. reserve: how many launches of the budget to leave
        to others (still frames leave SHEET_RESERVE to bridge sheets). If there is no slot: Busy with seconds."""
        with self.cv:
            now = self.clock()
            if now < self.vimeo_paused_until:
                raise Busy(self.vimeo_paused_until - now)
            while self.vimeo_window and now - self.vimeo_window[0] > VIMEO_WINDOW:
                self.vimeo_window.popleft()
            if len(self.vimeo_window) >= VIMEO_BUDGET - reserve:
                raise Busy(self.vimeo_window[len(self.vimeo_window) - (VIMEO_BUDGET - reserve)] + VIMEO_WINDOW - now + 1)
            # The slot is taken at once, under the same lock as the check: otherwise a still frame and a sheet could
            # pass the check together, and the window would hold more than VIMEO_BUDGET launches.
            start = max(now, self.vimeo_last + VIMEO_GAP)
            self.vimeo_last = start
            self.vimeo_window.append(start)
        if start > now:
            self.sleep(start - now)

    def _vimeo_signed(self, args: list[str], work: Path, vid: str, timeout: float, reserve: int = 0) -> str | None:
        """After Vimeo refused a video without a sign-in: one more run with the user's Vimeo cookie, if they set it
        (server/vimeocookie.py). Signed in, yt-dlp goes through the vimeo.com page (its web client). The run takes
        a place in the Vimeo limit like any other (Busy if there is none), and a 429 goes to the usual pause.
        None means it worked; otherwise the refusal code: vimeo_frames_signin without a cookie,
        vimeo_frames_cookie_expired if Vimeo still asks for a sign-in with it."""
        if vc.set_at(self.data) is None:
            return "vimeo_frames_signin"
        self._vimeo_room(reserve)
        copy = vc.copy_to(self.data, work)
        if copy is None:
            return "vimeo_frames_signin"
        try:
            self._ytdlp(signed_args(args, copy, vid), work, vid, timeout=timeout, classify=vimeo_classify)
        except ytm.YouTubeError as e:
            if e.code == "vimeo_robot":         # a robot check on the signed run (429 too) pauses Vimeo, as on a sheet
                with self.cv:
                    self.vimeo_paused_until = self.clock() + VIMEO_ROBOT_PAUSE
            return "vimeo_frames_cookie_expired" if e.code == "vimeo_frames_signin" else e.code
        finally:
            vc.drop(copy)
        return None

    def ytdlp_args(self, exe: str, ffmpeg: str, job: Job, work: Path) -> list[str]:
        """yt-dlp arguments: everything from own tables and checked numbers, the address from the video id. In the
        name template (-o) a % sign starts a template field, so it is doubled in the data folder path."""
        out = str(work).replace("%", "%%")
        return [exe, *FLAGS, *(VIMEO_PRINT if job.kind == "vimeo" else ()), "--ffmpeg-location", ffmpeg, "-f", FORMAT,
                "--download-sections", f"*{job.t:.1f}-{job.t + SECTION:.1f}",
                "-o", f"{out}/clip.%(ext)s", "--", page_url(job.kind, job.vid)]

    @staticmethod
    def ffmpeg_args(ffmpeg: str, clip: Path, out: Path) -> list[str]:
        """First frame of the piece: it is the chosen moment (the piece starts exactly there). -update 1: the
        file name is taken as is, not as a %d template (a data folder with % in its name)."""
        return [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *INPUT_GUARD, "-i", str(clip),
                "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale='min({WIDTH},iw)':-2", "-q:v", "3",
                "-f", "image2", "-update", "1", "-c:v", "mjpeg", str(out)]

    def _extract(self, ffmpeg: str, work: Path) -> bytes:
        """ffmpeg takes the first frame of the piece in work; JPEG bytes."""
        clips = [p for p in work.iterdir() if p.name.startswith("clip.") and p.is_file()
                 and not p.name.endswith((".part", ".ytdl", ".temp"))]
        if len(clips) != 1:
            raise FrameError("no_clip")
        return self._frame(ffmpeg, clips[0], work / "frame.jpg", FFMPEG_TIMEOUT)

    def _frame(self, ffmpeg: str, clip: Path, out: Path, timeout: float) -> bytes:
        """First frame of piece clip into out; JPEG bytes."""
        try:
            r = self.runner.run(self.ffmpeg_args(ffmpeg, clip, out), timeout=timeout)
        except subprocess.TimeoutExpired:
            raise FrameError("ffmpeg_timeout") from None
        except OSError:
            raise FrameError("no_ffmpeg") from None
        if r.returncode != 0 or not out.is_file():
            raise FrameError("ffmpeg_failed")
        body = out.read_bytes()
        if not 0 < len(body) <= MAX_FRAME_BYTES or not body.startswith(JPEG_MAGIC):
            raise FrameError("bad_frame")
        return body

    def _ytdlp(self, args: list[str], work: Path, vid: str, timeout: float = TIMEOUT,
               classify: Callable[[list[str]], str] = ytm.classify) -> None:
        """Runs yt-dlp with deadline timeout and a MAX_CLIP_BYTES limit on the folder; it is stopped together
        with its child ffmpeg (by process group). The video id is cut out of error lines: it does not reach the
        log. A yt-dlp refusal raises YouTubeError with the classify code (youtube.classify; vimeo_classify for
        Vimeo), a timeout raises YouTubeError yt_timeout; pieces that made it stay in work."""
        try:
            proc = self.runner.popen(args)
        except OSError:
            raise FrameError("no_ytdlp") from None
        errors: deque[str] = deque(maxlen=STDERR_LINES)
        drm: list[bool] = []
        chosen = {"format": None, "pieces": 0}      # from the VIMEO_PRINT format lines, for the timeout log

        def on_out(line: str) -> None:
            line = line.strip()
            if not drm and VIMEO_DRM_RE.match(line):
                drm.append(True)
            elif line.startswith("format "):
                m = FORMAT_LINE_RE.fullmatch(line)
                chosen["format"] = " ".join(m.groups()) if m else "?"
                chosen["pieces"] += 1

        t1 = threading.Thread(target=_read_stream, args=(proc.stdout, on_out), daemon=True)
        t2 = threading.Thread(target=_read_stream,
                              args=(proc.stderr, lambda line: errors.append(line.replace(vid, "<video>").strip()[:500])),
                              daemon=True)
        t1.start(); t2.start()
        deadline = time.monotonic() + timeout
        reason = None
        while True:
            try:
                proc.wait(0.25)
                break
            except subprocess.TimeoutExpired:
                pass
            if time.monotonic() > deadline:
                reason = "timeout"
            elif _size(work) > MAX_CLIP_BYTES:
                reason = "too_big"
            if reason:
                _kill(proc)
                break
        t1.join(5); t2.join(5)
        if reason == "timeout":
            # The video id is already cut out of the lines; a cookie value is cut out here (a signed Vimeo run).
            tail = " | ".join(vc.scrub(x) for x in list(errors)[-TAIL_LINES:] if x) or "none"
            log.warning("frames: yt-dlp gave no frame in %d s and was stopped (format %s, %d piece(s) begun; "
                        "last yt-dlp lines: %s)", timeout, chosen["format"] or "not chosen", chosen["pieces"], tail)
            raise ytm.YouTubeError(504, "yt_timeout")
        if reason:
            raise FrameError(reason)
        if proc.returncode != 0:
            if drm:
                raise ytm.YouTubeError(403, "vimeo_frames_drm")
            raise ytm.YouTubeError(502, classify(list(errors)))

    # --- Vimeo frame sheet for the bridge ---------------------------------------------------------

    def sheet_info(self, vimeo: "vm.Vimeo | None", vid, start: float | None = None, end: float | None = None,
                   n: int = SHEET_FRAMES) -> dict:
        """What the Vimeo frame sheet will hold: title, author and length (oEmbed, server/vimeo.py) and the
        cell seconds; no yt-dlp launch. cached: all frames are already in memory, the sheet will not touch
        Vimeo. The bridge takes this as text, and the sheet (sheet_cells) with the same parameters as a picture."""
        meta, plan = self._sheet_plan(vimeo, vid, start, end, n)
        kept = all(self._sheet_kept(vid, t) is not None for t in plan["times"])
        if not kept:
            self._sheet_paused()        # pause after a robot check: at once, not after the second call
        return {"id": vid, "title": meta.get("title") or f"Vimeo {vid}", "author": meta.get("author") or "",
                "duration": meta.get("duration"), "url": vm.video_url(vid), "frames": plan, "cached": kept}

    def sheet_cells(self, vimeo: "vm.Vimeo | None", vid, start: float | None = None, end: float | None = None,
                    n: int = SHEET_FRAMES) -> list[tuple[bytes | None, str]]:
        """Sheet frames in order: (JPEG or None, caption with the time). Frames missing from memory come from
        one yt-dlp launch; a frame that did not arrive leaves a grey cell. If none came: VimeoError with a code
        for the bridge."""
        _, plan = self._sheet_plan(vimeo, vid, start, end, n)
        got = self._sheet_frames(vid, plan["times"])
        return [(got.get(t), ytm.clock_text(t)) for t in plan["times"]]

    def _sheet_plan(self, vimeo, vid, start, end, n) -> tuple[dict, dict]:
        """Checks the request before any network call, then video details (oEmbed from the hour's memory or one
        request) and cell seconds. A bad id or range is refused without a request."""
        if not isinstance(vid, str) or not vm.ID_RE.fullmatch(vid):
            raise vm.VimeoError(400, "link_vimeo_url")
        nums = [x for x in (start, end) if x is not None]
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= SHEET_MAX \
                or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 <= x <= TENTHS_MAX / 10 for x in nums) \
                or (start is not None and end is not None and end <= start):
            raise vm.VimeoError(400, "bad_param", field="range")
        if vimeo is None:
            raise vm.VimeoError(504, "vimeo_frames_timeout")
        try:
            meta = vimeo.info(vid)
        except vm.VimeoError as e:
            answered = e.params.get("answered")
            if e.code == "vimeo_no_answer" and isinstance(answered, int):
                # Vimeo answered, but not 200: 429 and 5xx mean Vimeo is busy or down; anything else fails this try.
                if answered == 429 or answered >= 500:
                    raise vm.VimeoError(503, "vimeo_frames_down", seconds=VIMEO_DOWN_SECONDS) from None
                raise vm.VimeoError(502, "vimeo_frames_failed") from None
            status, code = SHEET_OEMBED.get(e.code, (e.status, e.code))
            raise vm.VimeoError(status, code, **e.params) from None
        if not meta.get("shared", True):
            # Vimeo does not share the video's details: embedding is disabled, the player will not serve it.
            raise vm.VimeoError(403, "vimeo_frames_closed")
        duration = meta.get("duration")
        if duration is None:
            if end is None:
                raise vm.VimeoError(422, "vimeo_no_length")
            duration = float(end)
        return meta, plan_sheet(float(duration), start, end, n)

    def _sheet_kept(self, vid: str, t: int) -> bytes | None:
        with self.sheet_state:
            got = self.sheet_mem.get((vid, t))
            if got is None:
                return None
            if self.clock() - got[0] > SHEET_KEEP:
                del self.sheet_mem[(vid, t)]
                self.sheet_bytes -= len(got[1])
                return None
            return got[1]

    def _sheet_keep(self, vid: str, frames: dict[int, bytes]) -> None:
        with self.sheet_state:
            now = self.clock()
            for t, body in frames.items():
                old = self.sheet_mem.pop((vid, t), None)
                if old is not None:
                    self.sheet_bytes -= len(old[1])
                self.sheet_mem[(vid, t)] = (now, body)
                self.sheet_bytes += len(body)
            # Older sheets go first: by frame count and by bytes (a frame can be up to MAX_FRAME_BYTES).
            while self.sheet_mem and (len(self.sheet_mem) > SHEET_KEEP_MAX or self.sheet_bytes > SHEET_KEEP_BYTES):
                _, (_, body) = self.sheet_mem.popitem(last=False)
                self.sheet_bytes -= len(body)

    def _sheet_paused(self) -> None:
        with self.cv:
            left = self.vimeo_paused_until - self.clock()
        if left > 0:
            raise vm.VimeoError(503, "vimeo_robot", minutes=math.ceil(left / 60), seconds=int(left) + 1)

    def _sheet_frames(self, vid: str, times: list[int]) -> dict[int, bytes]:
        """Frames for the seconds in times: from memory, the missing ones in one launch. Sheets go one at a
        time: one more waits up to SHEET_WAIT, then gets vimeo_frames_busy; while one is being taken and one
        waits, the next is refused at once and does not hold a thread: otherwise it would wait longer than the
        bridge deadline. If some frames are in memory and the launch for the rest fails, what there is goes
        back and the other cells are grey; refusals from SHEET_STOP are always passed on."""
        def kept() -> dict[int, bytes]:
            return {t: b for t in times if (b := self._sheet_kept(vid, t)) is not None}

        have = kept()
        if len(have) == len(times):
            return have
        if not self.sheet_lock.acquire(blocking=False):
            with self.sheet_state:
                if self.sheet_waiting:
                    raise vm.VimeoError(503, "vimeo_frames_busy", seconds=SHEET_BUSY_SECONDS)
                self.sheet_waiting += 1
            try:
                got_lock = self.sheet_lock.acquire(timeout=SHEET_WAIT)
            finally:
                with self.sheet_state:
                    self.sheet_waiting -= 1
            if not got_lock:
                raise vm.VimeoError(503, "vimeo_frames_busy", seconds=SHEET_AFTER_WAIT_SECONDS)
        try:
            have = kept()            # while we waited, another request may have taken the same frames
            need = [t for t in times if t not in have]
            if need:
                try:
                    have.update(self._sheet_grab(vid, need))
                except vm.VimeoError as e:
                    if not have or e.code in SHEET_STOP:
                        raise
                    log.info("frames: a Vimeo sheet from memory only, %d of %d frames (%s)", len(have), len(times), e.code)
            return have
        finally:
            self.sheet_lock.release()

    def _work_dir(self, prefix: str) -> Path | None:
        """A new temporary folder for one yt-dlp run, or None when it can't be made (a full or read-only drive):
        the caller turns that into a refusal, so the frame waits RETRY_AFTER like any other failure."""
        try:
            work_root = self.root / WORK
            work_root.mkdir(parents=True, exist_ok=True)
            return Path(tempfile.mkdtemp(prefix=prefix, dir=work_root))
        except OSError as e:
            log.warning("frames: no temporary folder for a frame: %s", e.strerror or type(e).__name__)
            return None

    def _sheet_grab(self, vid: str, need: list[int]) -> dict[int, bytes]:
        """One yt-dlp launch for all seconds in need, ffmpeg frames within SHEET_DEADLINE. The temporary
        folder is deleted whatever the outcome."""
        ffmpeg, exe = self.ffmpeg(), self.ytdlp()
        if not ffmpeg or not exe:
            raise vm.VimeoError(503, "vimeo_no_ytdlp")
        work = self._work_dir("sheet-")     # before the Vimeo slot: a full drive mustn't use up its launches
        if work is None:
            raise vm.VimeoError(507, "vimeo_frames_failed", case="disk")
        try:
            try:
                self._vimeo_room()
            except Busy as e:
                self._sheet_paused()        # a pause after a robot check is its own refusal, otherwise the limit
                raise vm.VimeoError(503, "vimeo_frames_busy", seconds=math.ceil(e.seconds)) from None
            deadline = time.monotonic() + SHEET_DEADLINE
            t0 = time.monotonic()
            code = None
            args = self.sheet_args(exe, ffmpeg, vid, need, work)
            try:
                self._ytdlp(args, work, vid, timeout=SHEET_TIMEOUT, classify=vimeo_classify)
            except ytm.YouTubeError as e:
                code = e.code
                if code == "vimeo_frames_signin":
                    # The signed run is stopped early enough to leave ffmpeg the same SHEET_DEADLINE - SHEET_TIMEOUT
                    # for the pieces that came as the first run leaves: a slow signed run gives a sheet with grey
                    # cells, not a refusal.
                    left = deadline - time.monotonic() - (SHEET_DEADLINE - SHEET_TIMEOUT)
                    try:
                        code = self._vimeo_signed(args, work, vid, min(SHEET_TIMEOUT, max(5.0, left)))
                    except Busy as b:
                        self._sheet_paused()
                        raise vm.VimeoError(503, "vimeo_frames_busy", seconds=math.ceil(b.seconds)) from None
                    except FrameError as f:
                        code = "vimeo_no_ytdlp" if f.code == "no_ytdlp" else "vimeo_frames_failed"
                code = "vimeo_frames_timeout" if code == "yt_timeout" else code
            except FrameError as e:
                code = "vimeo_no_ytdlp" if e.code == "no_ytdlp" else "vimeo_frames_failed"
            if code == "vimeo_robot":
                with self.cv:
                    self.vimeo_paused_until = self.clock() + VIMEO_ROBOT_PAUSE
                log.warning("frames: Vimeo asks to confirm it's not a robot, Vimeo frames rest for %d min",
                            VIMEO_ROBOT_PAUSE // 60)
                raise vm.VimeoError(503, "vimeo_robot", minutes=VIMEO_ROBOT_PAUSE // 60, seconds=VIMEO_ROBOT_PAUSE)
            frames = self._sheet_extract(ffmpeg, work, need, deadline)
            if not frames:
                code = code or "vimeo_frames_failed"
                log.info("frames: no Vimeo sheet (%s)", code)
                raise vm.VimeoError(SHEET_STATUS.get(code, 502), code)
            self._sheet_keep(vid, frames)
            log.info("frames: a Vimeo sheet of %d of %d frames in %.1f s%s", len(frames), len(need),
                     time.monotonic() - t0, f" ({code})" if code else "")
            return frames
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def sheet_args(self, exe: str, ffmpeg: str, vid: str, times: list[int], work: Path) -> list[str]:
        """yt-dlp arguments for a sheet: the same FLAGS and FORMAT as a still frame, one --download-sections
        per second (a SECTION piece), each piece into its own file clip-<second>.<ext>, the player address from the
        id."""
        out = str(work).replace("%", "%%")
        sections = [a for t in times for a in ("--download-sections", f"*{t:.1f}-{t + SECTION:.1f}")]
        return [exe, *FLAGS, *VIMEO_PRINT, "--ffmpeg-location", ffmpeg, "-f", FORMAT, *sections,
                "-o", f"{out}/clip-%(section_start)d.%(ext)s", "--", page_url("vimeo", vid)]

    def _sheet_extract(self, ffmpeg: str, work: Path, need: list[int], deadline: float) -> dict[int, bytes]:
        """First frame of each finished piece in work (clip-<second>.*, only seconds from need) until the
        deadline passes. A piece that gives no frame leaves its cell grey."""
        want, out = set(need), {}
        for p in sorted(work.iterdir()):
            m = SHEET_CLIP_RE.fullmatch(p.name)
            if m is None or p.is_symlink() or not p.is_file():
                continue
            t = int(m.group(1))
            left = deadline - time.monotonic()
            if t not in want or t in out:
                continue
            if left <= 0:
                break
            try:
                out[t] = self._frame(ffmpeg, p, work / f"frame-{t}.jpg", min(FFMPEG_TIMEOUT, left))
            except FrameError:
                continue
        return out


def _size(d: Path) -> int:
    total = 0
    try:
        for p in d.iterdir():
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def for_app(library, youtube, downloader, youtube_on: bool, ia: "oa.InternetArchive | None" = None,
            commons: bool = False, nasa: "na.Nasa | None" = None) -> Frames:
    """Frames for the running service: the same yt-dlp and ffmpeg as the downloader, the shared YouTube launch
    queue, photo pictures (server/photos.py), Internet Archive film covers with the same client as the bridge
    search (only with [ia] enabled), NASA video pictures (only with [nasa] enabled); folders of deleted collections
    are removed at once. commons: [commons] enabled, a US National Archives record then gets the picture of its
    Commons copy (photos.nara_api)."""
    fr = Frames(library.data, youtube, ytdlp=downloader.ytdlp, ffmpeg=downloader.ffmpeg, youtube_on=youtube_on,
                wanted=library.frame_names, photos=ph.Photos(nara=commons),
                ia=ia if ia is not None and ia.enabled else None,
                nasa=nasa if nasa is not None and nasa.enabled else None)
    try:
        fr.sweep({b["id"] for b in library.user.boards()})
    except Exception:      # noqa: BLE001 — cleanup is not required for the start
        log.warning("frames: could not tidy the frames folder")
    return fr
