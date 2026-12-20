"""Export a shot from the original film file.

Two modes:
  exact  frame-accurate: the first frame of the file is the first frame of the shot, the last one
         is the last frame of the shot. Video is re-encoded to H.264, audio is written as PCM.
  fast   copies the video without re-encoding. Start and end move to keyframes, so the file is
         longer than the shot; by how much is given in the response and in the file itself.
         Only MP4 and MOV originals are copied: their index lists every frame with its time. Other
         containers (MKV, AVI, MPEG, transport streams), HDR films and copies that don't decode in
         full (an open GOP) are cut in exact mode, and the response says so in `note`.
Every cut is checked before it goes to the cache: the decoded frames and the video length must be
what was cut (check_output).
Both modes write MOV with uncompressed 16-bit audio (no AAC encoder delay, audio is cut to the
sample). Margin: exactly the shot, or margin_seconds on each side.
Start and end shifts (Options.start, Options.end) are counted in film frames, that is, in positions
on the grid of its frame rate: minus moves earlier, plus later, including past the shot edges into
the neighbouring shots. The margin is added on top of the shift. What goes into the file depends only
on the final positions of the first and last frame, so the cache key is built from them.

Time in the project is the frame timestamp minus the container start (pipeline/timing.py).
ffmpeg's -ss before an input counts the same way, from the container start.

Exact mode. Video and audio are opened as two inputs of the same file:
  video  -ss a little before the range (SEEK_PREROLL; in a transport stream before a keyframe,
         packet_seek), then grid_filter puts the frames on the film's frame-rate grid from the first
         position and drops the earlier ones, so the file has a constant rate, and uneven timestamps
         do not produce extra frames;
  audio  -ss half a second earlier, then atrim to the sample at the first frame time.
         If audio is seeked straight to the point, ffmpeg starts the track a few
         milliseconds after zero and stores that as an offset in the container; Premiere may
         ignore such an offset. With atrim the audio in the file starts exactly at zero.
Length is set in the filters: trim=end_frame (number of shot frames on the grid) for video and
atrim=end_sample (video length in samples, the audio sample rate comes from ffprobe) for audio, so
the audio ends with the last frame to the sample. -frames:v does not work as a limit:
on reaching it ffmpeg closes the whole file, and the audio stops at whatever it has written
(a few milliseconds before the video ends). -t does not work either: it rounds the audio length down.

The original is found by content (server/sources.py): first by the index record (path,
size, modification time), otherwise among files of the same size by sha256. If the file is missing
or its content differs, export refuses: the shots could have shifted. ffmpeg is called with
an argument list, without a shell; all its options come from a fixed set, and
numbers and names from the settings are checked when settings.toml is read.

Cache: data/exports/cache/<key>.mov with <key>.json next to it. The key is built from the film
hash, the shot bounds and the parameters. Writes go through a temp file and a rename; the cache
has a size limit, and the least recently used files are removed first.
At most max_jobs ffmpeg processes run at once; a repeated request for the same file
waits for the cut already running instead of starting a second one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from dataclasses import asdict, dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import Callable

from . import cadence, hdr
from .sources import SourceError, Sources, Want

log = logging.getLogger("server.export")

MODES = ("exact", "fast")
EXPORT_VERSION = 13          # bump when the cutting method changes: the old cache is not reused
FAST_VERSION = 6             # the same for fast mode
KEY_RE = re.compile(r"[0-9a-f]{16}-[0-9]+-[0-9]+-(exact|fast|dedup)-[an]-[0-9a-f]{8}")
MAX_SHIFT = 100_000          # an edge shift larger than this many frames is rejected
KEYFRAME_LOOKAHEAD = 30.0    # how far past the shot end to look for a keyframe, s
FAST_STOP_MARGIN = 1.0       # fast mode stops reading this long after the end of the copy, s (fast_args)
PACKET_PREROLL = 1.0         # how far before the wanted start packets are read from, s (video_packets)
SEEK_PREROLL = 1.0           # how far before the shot an exact cut starts decoding, s (exact_args)
PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow")


class ExportError(Exception):
    """User-facing error: a message code from messages.py and its parameters."""

    def __init__(self, status: int, code: str, **params):
        super().__init__(code)
        self.status, self.code, self.params = status, code, params


@dataclass(frozen=True)
class Settings:
    margin: bool = False          # default for the margin: False means exactly the shot
    margin_seconds: float = 1.0
    max_seconds: float = 300.0    # longest export (margin included)
    cache_gb: float = 20.0
    max_jobs: int = 2
    wait_seconds: float = 600.0   # how long a request waits for a free ffmpeg
    crf: int = 17
    preset: str = "fast"
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"

    @classmethod
    def from_toml(cls, raw: dict) -> "Settings":
        known = {k: raw[k] for k in cls.__dataclass_fields__ if k in raw}
        s = cls(**known)
        s.validate()
        return s

    def validate(self) -> None:
        """Everything that goes into ffmpeg arguments is checked here: a mistake in settings.toml
        stops the server at start instead of failing every export."""
        def got(v) -> str:   # a huge number is cut short in the error text
            s = repr(v)
            return s if len(s) <= 40 else f"{s[:20]}…"

        def num(name: str, lo: int, hi: int) -> None:
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise ValueError(f"[export] {name}: needs a whole number from {lo} to {hi}, got {got(v)}")

        # Fractional numbers: a wrong type would otherwise pass the start and break every cut. The range check
        # also rejects nan, inf and a huge integer that does not fit in a float.
        def real(name: str, lo: float, hi: float) -> None:
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise ValueError(f"[export] {name}: needs a number from {lo:g} to {hi:g}, got {got(v)}")

        if not isinstance(self.preset, str) or self.preset not in PRESETS:
            raise ValueError(f"[export] preset: needs one of {', '.join(PRESETS)}, got {self.preset!r}")
        num("crf", 0, 51)
        num("max_jobs", 1, 16)
        if not isinstance(self.margin, bool):
            raise ValueError(f"[export] margin: needs true or false, got {self.margin!r}")
        real("margin_seconds", 0, 60)
        real("max_seconds", 1, 86400)
        real("cache_gb", 1, 100000)     # a collection ZIP may grow to half of it: with 0 it stops at the first file
        real("wait_seconds", 1, 86400)
        for name in ("ffmpeg", "ffprobe"):
            v = getattr(self, name)
            if not isinstance(v, str) or not v.strip():
                raise ValueError(f"[export] {name}: needs the name or the full path of {name}, got {v!r}")

    def encoder(self) -> list[str]:
        """libx264 options."""
        return ["-preset", self.preset, "-crf", str(self.crf)]

    def digest(self, mode: str = "exact") -> str:
        """Parameters the file content depends on. Fast mode has its own version: changing it
        does not reset the exact-mode cache or the collection archives."""
        parts = [EXPORT_VERSION, self.crf, self.preset]
        if mode == "fast":
            parts.append(FAST_VERSION)
        text = json.dumps(parts, sort_keys=True)
        return hashlib.sha1(text.encode()).hexdigest()[:8]


@dataclass(frozen=True)
class Film:
    file_hash: str
    path: str                 # relative to the films folder
    size: int
    mtime_ns: int
    fps: Fraction
    title_ru: str
    title_en: str
    year: int | None
    video_start: float        # timestamp of the film's first frame, s
    video_end: float          # end of the last frame, s
    format_start: float = 0.0
    has_audio: bool = True
    # Frame repeats (server/cadence.py): the real frame rate if the file is stored at a higher rate than
    # the real one, and the phase of the repeat pattern on the fps grid. None: no repeats or not checked.
    real_fps: Fraction | None = None
    cadence_phase: float | None = None
    rights: str = ""          # rights code from films.csv: copyrighted, public_domain; empty means not given


@dataclass(frozen=True)
class Shot:
    shot_id: str              # 1a2b3c4d-120
    start_time: float         # timestamp of the first frame, s
    end_time: float           # timestamp of the first frame of the next shot, s
    start_frame: int          # positions on the fps grid, end exclusive
    end_frame: int


@dataclass(frozen=True)
class Options:
    mode: str = "exact"
    audio: bool = True
    margin: bool = False
    start: int = 0                # shift of the first frame, in film frames: minus is earlier
    end: int = 0                  # shift of the end: plus is later


@dataclass(frozen=True)
class Span:
    """What goes into an exact-mode file: grid frames first_slot .. first_slot + frames - 1."""
    first_slot: int
    frames: int
    first_time: float         # time of the first frame (for a shot without margin, its real timestamp)


@dataclass
class Result:
    key: str
    path: Path
    filename: str             # name for the download (not stored in the cache)
    first_slot: int           # positions of the file's first and last frame on the film grid
    last_slot: int
    mode: str
    audio: bool
    frames: int               # video frames in the file
    fps: str                  # frame rate of the file
    duration: float           # file length, s
    start: float              # film time of the file's first frame and of the file's end, s
    end: float
    size: int
    seconds: float            # how long the cut took
    note: str = ""            # why fast mode was asked for but the file is cut exactly (FAST_NOTES); empty otherwise
    cached: bool = False
    # The fields below belong to the request, not to the file: one file serves different requests.
    margin: bool = False
    before: float = 0.0       # how much earlier than the shot the file starts (minus: later), s
    after: float = 0.0        # how much later than the shot the file ends, s
    over_before: float = 0.0  # how much longer than the requested range the file is at the start (fast mode)
    over_after: float = 0.0

    REQUEST = ("filename", "cached", "margin", "before", "after", "over_before", "over_after")

    def to_json(self) -> dict:
        d = asdict(self)
        d.pop("path")
        return d

    def meta(self) -> dict:
        d = self.to_json()
        for k in self.REQUEST:
            d.pop(k)
        return d


# --- bounds ----------------------------------------------------------------------

def film_slots(film: Film) -> tuple[int, int]:
    """First and last (exclusive) grid positions where the film has frames."""
    return round(film.video_start * film.fps), round(film.video_end * film.fps)


def bounds(film: Film, shot: Shot, margin_frames: int = 0, start: int = 0, end: int = 0) -> tuple[int, int]:
    """Positions of the file's first frame and of the one after its last: shot, shift and margin, but
    not past the start and end of the film. An empty range gives hi <= lo."""
    lo_film, hi_film = film_slots(film)
    lo = max(shot.start_frame + start - margin_frames, lo_film)
    hi = min(shot.end_frame + end + margin_frames, hi_film)
    return lo, hi


def exact_span(film: Film, shot: Shot, margin_frames: int = 0, start: int = 0, end: int = 0) -> Span:
    lo, hi = bounds(film, shot, margin_frames, start, end)
    if hi <= lo:
        raise ValueError("empty shot")
    # The exact timestamp of the shot's first frame is known; for a margin or shifted frame we use
    # its grid position. Timestamps stray from the grid by less than 0.4 frame (timing.exact_frames),
    # and decoding starts well before that (exact_args), so the first frame is not lost.
    first_time = float(shot.start_time) if lo == shot.start_frame else float(lo / film.fps)
    return Span(lo, hi - lo, first_time)


def slot_time(film: Film, shot: Shot, slot: int) -> float:
    """Time of a position: shot edges use their exact timestamps, other positions use the grid."""
    if slot == shot.start_frame:
        return float(shot.start_time)
    if slot == shot.end_frame:
        return float(shot.end_time)
    return float(slot / film.fps)


def margin_frames(fps: Fraction, seconds: float) -> int:
    return round(seconds * fps)


@dataclass(frozen=True)
class FastCut:
    """What fast mode takes: frames from start to end (end of the last frame, film time).
    packets: how many video packets to keep in decode order; None means up to the end of the film.
    last: film time of the last frame."""
    start: float
    end: float
    packets: int | None
    last: float


def fast_cut(want_start: float, want_end: float, packets: list[tuple[float, bool]], fps: Fraction,
             video_end: float, lookahead: float = KEYFRAME_LOOKAHEAD) -> FastCut:
    """Fast-mode bounds from video packets (time, a copy can start here) in decode order (video_packets),
    starting at a keyframe no later than the start.

    Start: the last keyframe no later than the requested start. End: the first keyframe no
    earlier than the requested end, but only the packets that come before it in decode order go
    into the file. Cutting by time (-t) does not work: when copying, ffmpeg compares it with the decode
    timestamp, and the file would get the keyframe of the next group without its B-frames (a gap at the tail).
    If the packets before the keyframe do not cover the requested range (B-frames of an
    open GOP before it), the next keyframe is taken. If there is none up to the end plus
    lookahead, the file is cut at that limit; if the film ends earlier, at the end of the film."""
    frame = 1 / float(fps)
    slot = lambda t: round(t * fps)  # noqa: E731
    first, last = slot(want_start), slot(want_end)
    starts = [i for i, (t, k) in enumerate(packets) if k and slot(t) <= first]
    if not starts:
        raise ValueError("no keyframe before the start of the range")
    i0 = starts[-1]
    start = packets[i0][0]
    cap = want_end + lookahead
    # A position no packet falls on is a gap in the film itself (often one frame right after the first):
    # the copy can't hold it, and it isn't waited for.
    have = {slot(t) for t, _ in packets}
    need = {p for p in range(first, last) if p in have}

    def cut(e: int) -> FastCut | None:
        times = [t for t, _ in packets[i0:e] if slot(t) >= slot(start)]
        if not times or not need <= {slot(t) for t in times}:
            return None
        return FastCut(start, max(times) + frame, len(times), max(times))

    for e in range(i0 + 1, len(packets)):
        t, key = packets[e]
        if t > cap:
            break
        if key and slot(t) >= last:
            c = cut(e)
            if c is not None:
                return c
    if video_end <= cap + frame:
        return FastCut(start, video_end, None, max(t for t, _ in packets[i0:]))
    e = next((i for i in range(i0 + 1, len(packets)) if packets[i][0] > cap), len(packets))
    c = cut(e)
    if c is None:
        raise ValueError("packets up to the limit do not cover the range")
    return c


def seek_arg(t: float) -> str:
    """Time for -ss, rounded up to the microsecond. ffmpeg converts -ss to
    microseconds and looks for a keyframe no later than that time; rounding down
    would send it to the previous keyframe."""
    us = math.ceil(round(t * 1_000_000, 3))
    return f"{us // 1_000_000}.{us % 1_000_000:06d}"


def ts(t: float) -> str:
    return f"{max(t, 0.0):.6f}"


AUDIO_PREROLL = 0.5   # audio opens this many seconds earlier and is cut with atrim


def audio_input(t: float, samples: int | None = None, preroll: float = AUDIO_PREROLL,
                origin: float | None = None) -> tuple[list[str], str]:
    """Arguments of the second input (audio from time t) and the filter that cuts it to the sample.
    samples: audio length in samples; if the original has less audio, the tail is padded with silence.
    origin: with -copyts the audio keeps the container's timestamps, and atrim cuts at t + origin."""
    start = max(t - preroll, 0.0)
    f = f"atrim=start={(t - start) if origin is None else (t + origin):.6f},asetpts=PTS-STARTPTS"
    if samples is not None:
        f += f",apad=whole_len={samples},atrim=end_sample={samples}"
    # With -ss 0, for some files (clips ffmpeg wrote itself) ffmpeg drops the AAC encoder delay
    # of 1024 samples a second time, and the audio runs about 21 ms (at 48 kHz) ahead of the picture.
    # Reading from the very start of the file without -ss gives correct audio for any file.
    return ([] if start <= 0.0 else ["-ss", ts(start)], f)


def audio_rate(s: "Settings", src: Path) -> int | None:
    """Sample rate of the original's first audio track."""
    res = subprocess.run([s.ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate",
                          "-of", "csv=p=0", str(src)], capture_output=True, text=True, timeout=60)
    text = res.stdout.strip().split("\n")[0] if res.returncode == 0 else ""
    return int(text) if text.isdigit() else None


# --- file name -------------------------------------------------------------------
# Name of the downloaded file: title in Latin letters, year, timecodes of the first and last frame
# (on the film's frame-rate grid, as on the shot page), mode marks:
#   Film-Title_1975_00-12-30-00_00-12-35-12.mov
#   Another-Film_1990_01-02-03-04_01-02-10-00_fast_mute.mov
# Only Latin letters, digits, hyphen and underscore: Premiere, Windows and macOS handle these
# without trouble. The English title is used if the catalog has one (the last part of
# "Russian / Original / English" without Cyrillic), otherwise the Russian one transliterated.

TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    ["a", "b", "v", "g", "d", "e", "yo", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r",
                     "s", "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya"]))
CYRILLIC = re.compile(r"[\u0400-\u04FF]")
TITLE_LIMIT = 40


def translit(text: str) -> str:
    out = []
    for ch in text:
        low = ch.lower()
        if low in TRANSLIT:
            t = TRANSLIT[low]
            out.append(t.capitalize() if ch != low and t else t)
        else:
            out.append(ch)
    return "".join(out)


def latin_words(text: str) -> list[str]:
    """Words in Latin letters: Cyrillic is transliterated, letters lose their diacritics,
    apostrophes and dots inside a word are dropped (Joe's → Joes, A.B.C. → ABC)."""
    text = unicodedata.normalize("NFKD", translit(unicodedata.normalize("NFC", text or "")))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"(?<=\w)['’.,](?=\w)", "", text)
    return re.findall(r"[A-Za-z0-9]+", text)


def latin_title(title: str, limit: int = TITLE_LIMIT) -> str:
    """Film title for the file name: the English one if present, otherwise a transliteration.

    The English title is the last Latin part without diacritics: in "<Russian title> / Morning Train /
    Asa no kishâ" it is Morning Train, not the romanized Japanese one.
    If every Latin part has diacritics, the last one is used."""
    parts = [p.strip() for p in re.split(r"\s+/\s+", title or "") if p.strip()]
    latin = [p for p in parts if not CYRILLIC.search(p) and latin_words(p)]
    plain = [p for p in latin if p.isascii()]
    words = latin_words((plain or latin)[-1] if latin else (parts[0] if parts else ""))
    out = ""
    for w in words:
        nxt = f"{out}-{w}" if out else w
        if len(nxt) > limit:
            break
        out = nxt
    return out or (words[0][:limit] if words else "film")


NAME_RE = re.compile(r"[A-Za-z0-9_-]+\.mov")


RIGHTS = {"copyrighted": "copyrighted", "public_domain": "public domain"}


def rights_text(code: str | None) -> str:
    """Film rights in words: in the comment of the cut file and in list.txt of a collection archive.
    An unknown code from films.csv is passed as is, an empty one becomes unknown."""
    return RIGHTS.get(code, code) if code else "unknown"


def timecode(frame: int, fps: Fraction, sep: str = ":") -> str:
    """Frame number on the film grid -> HH:MM:SS:FF, as in an editing app. Frames per second are counted
    as a whole number: 24 for 23.976, 20 for 19.98, 30 for 29.97 (no drop frame)."""
    n = max(1, round(float(fps)))
    s, f = divmod(max(0, int(frame)), n)
    return sep.join(f"{x:02d}" for x in (s // 3600, s % 3600 // 60, s % 60, f))


def download_name(film: Film, first_slot: int, last_slot: int, opts: Options) -> str:
    """File name in Latin letters. first_slot, last_slot: the file's first and last frame on the film grid."""
    title = latin_title(f"{film.title_ru} / {film.title_en}" if film.title_en != film.title_ru else film.title_ru)
    parts = [title]
    if film.year:
        parts.append(str(int(film.year)))
    parts += [timecode(first_slot, film.fps, "-"), timecode(max(first_slot, last_slot), film.fps, "-")]
    if opts.mode == "fast":
        parts.append("fast")
    if not opts.audio:
        parts.append("mute")
    name = "_".join(parts) + ".mov"
    return name if NAME_RE.fullmatch(name) else f"film_{film.file_hash[:8]}.mov"


# --- ffmpeg commands -------------------------------------------------------------

def _common_tail(film: Film, comment: str, start_tc: str, out: Path) -> list[str]:
    """start_tc: timecode of the file's first frame in the source film. With -timecode ffmpeg writes a
    timecode track (tmcd) into the MOV: an editing app shows the clip starting there, not at zero."""
    return ["-map_metadata", "-1", "-map_chapters", "-1",
            "-metadata", f"title={film.title_en}",
            "-metadata", f"comment={comment}",
            "-timecode", start_tc,
            "-movflags", "+faststart", "-f", "mov", "-y", str(out)]


def grid_filter(fps: Fraction, first_slot: int, origin: float = 0.0, time_base: Fraction | None = None) -> str:
    """Filters that put decoded frames on the film grid from position first_slot. Output frame k is the frame the
    index shows at position first_slot + k: the last frame whose own position round(t * fps) is not after it, so a
    position without a frame holds the frame before it, and of two frames on one position the later one stays. The
    grid is the film's, not one that starts at the first decoded frame: in a film whose frames drift against the
    grid the two part ways, and the cut would show a neighbour's frame and end on the next shot's first frame.
    Input timestamps are the container's own (-copyts); origin is the container's start time, which film time counts
    from; time_base is the video stream's. The timestamps go to a time base in which they, the grid time of
    first_slot and origin are all whole numbers, so the fps filter rounds each frame exactly as the index does: a
    frame a microsecond from the middle between two positions still lands on its own. eof_action=pass keeps a last
    frame that lasts less than half a position."""
    n = math.lcm(fps.numerator, time_base.denominator if time_base else 1_000_000, 1_000_000 if origin else 1)
    shift = first_slot * fps.denominator * n // fps.numerator + round(origin * 1_000_000) * (n // 1_000_000)
    return (f"settb=1/{n},setpts=PTS-{shift},"
            f"fps={fps.numerator}/{fps.denominator}:round=near:start_time=0:eof_action=pass")


# H.264 in 4:2:0 holds only even sides: of an odd one (853x480) the last column or row goes. An even frame passes as is.
EVEN_FRAME = "crop=trunc(iw/2)*2:trunc(ih/2)*2:0:0"


def exact_args(s: Settings, src: Path, film: Film, span: Span, audio: bool,
               comment: str, out: Path, rate_hz: int | None = None, plan=None,
               seek: float | None = None, fields: str = "", hdr_lut: Path | None = None,
               tracks: str = "1:a:0", fill: tuple[tuple[str, str], ...] = (), rgb709: bool = False,
               time_base: Fraction | None = None) -> list[str]:
    """The frames are put on the film grid from the range's first position (grid_filter), so frame k of the
    file is the frame the index shows at position span.first_slot + k.
    plan: what to keep when removing frame repeats (cadence.Plan). Then, after snapping to the
    film grid, the select filter keeps only the positions in plan.kept, and timestamps are set again
    at the real frame rate; audio of the same length is taken and shifted by plan.audio_lead().
    seek: film time to start decoding from, before a keyframe (packet_seek). By default decoding starts
    SEEK_PREROLL before the range: an MP4 without an edit list is sought by decode time, and a seek right to the
    range can land on a keyframe shown after its first frame.
    fields: "tt" or "bb" for an interlaced original (Source.fields). The file is then coded as interlaced
    with the same field order, not deinterlaced: an editing app shows it as interlaced, without combing.
    hdr_lut: the original is HDR (PQ or HLG), and this LUT (server/hdr.py) converts it to ordinary BT.709; the file
    is tagged so. An 8-bit H.264 file cannot carry HDR, and an SDR edit shows it with the expected colours.
    tracks: which audio tracks of the second input go into the file (Source.audio_map).
    fill: colour fields to tag BT.709 (Source.bt709_fill). setparams tags the frames, and the encoder writes the
    tags of its frames into the file: with untagged frames the -color_* options alone leave primaries and transfer
    unset.
    rgb709: the original is an HD picture in RGB (Source.rgb709). The conversion to YCbCr then uses the BT.709 matrix
    and the file says so; ffmpeg's default for RGB is the BT.601 matrix, which an editing app would read as BT.709
    in HD and show with shifted colours.
    time_base: of the video stream (Source.time_base), for exact rounding onto the grid."""
    fps = film.fps
    out_fps = plan.real_fps if plan is not None else fps
    frames = len(plan.kept) if plan is not None else span.frames
    duration = frames / out_fps
    # The container's own timestamps are kept (-copyts): the grid and the sound are cut at film time plus the
    # container start, whatever ffmpeg's seek did.
    at = max(span.first_time - 0.5 / float(fps) - SEEK_PREROLL, 0.0) if seek is None else seek
    args = [s.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-copyts",
            *(["-ss", ts(at)] if at > 0 else []), "-i", str(src)]
    if audio:
        samples = round(duration * rate_hz) if rate_hz else None
        lead = plan.audio_lead() if plan is not None else 0.0
        aseek, afilter = audio_input(span.first_time + lead, samples,
                                     AUDIO_PREROLL if seek is None else PACKET_SEEK_AUDIO_PREROLL, film.format_start)
        if rate_hz and tracks != "1:a:0":
            # The length in samples is counted at the first track's rate: other tracks are brought to that rate
            # first, so every track ends with the picture.
            afilter = f"aresample={rate_hz},{afilter}"
        args += [*aseek, "-i", str(src)]
    args += ["-map", "0:v:0"]
    if audio:
        # -af cuts every mapped track the same way.
        args += ["-map", tracks, "-af", afilter, "-c:a", "pcm_s16le"]
    else:
        args += ["-an"]
    vf = f"{grid_filter(fps, span.first_slot, film.format_start, time_base)},trim=end_frame={span.frames}"
    if plan is not None:
        vf += f",select='{plan.select_expr()}',settb={out_fps.denominator}/{out_fps.numerator},setpts=N"
    vf += f",{EVEN_FRAME}"
    if hdr_lut is not None:
        vf += f",{hdr.to_bt709(hdr_lut)},scale=out_color_matrix=bt709:out_range=tv"
    else:
        if rgb709:
            vf += ",scale=out_color_matrix=bt709:out_range=tv"
            # An RGB original may say its matrix is "gbr"; the cut is YCbCr in the BT.709 matrix whatever it said.
            fill = tuple(f for f in fill if f[0] != "colorspace") + (("colorspace", "matrix_coefficients"),)
        if fill:
            vf += ",setparams=" + ":".join(f"{opt}=bt709" for opt, _ in fill)
    if fields:
        vf += ",setfield=" + ("tff" if fields == "tt" else "bff")
    args += ["-sn", "-dn", "-vf", vf,
             "-c:v", "libx264", *s.encoder(),
             "-pix_fmt", "yuv420p", "-profile:v", "high", "-g", str(max(1, round(float(out_fps)))),
             "-video_track_timescale", str(timescale(out_fps))]
    if fields:
        # x264 takes the field order from its own parameter, the container from -field_order.
        args += ["-flags", "+ilme+ildct", "-x264-params", "tff=1" if fields == "tt" else "bff=1",
                 "-field_order", fields]
    if hdr_lut is not None:
        args += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    if plan is not None:
        args += ["-fps_mode", "cfr", "-r", f"{out_fps.numerator}/{out_fps.denominator}"]
    # With frame repeats removed the file's rate is below the film's: timecode of the same point on the file's grid
    start_tc = timecode(round(span.first_slot * out_fps / fps), out_fps)
    return args + _common_tail(film, comment, start_tc, out)


def fast_args(s: Settings, src: Path, film: Film, start: float, end: float, audio: bool,
              comment: str, out: Path, packets: int | None = None, tracks: str = "1:a:0",
              fill: tuple[tuple[str, str], ...] = (), codec: str = "", rate_hz: int | None = None) -> list[str]:
    """packets: how many video packets to keep in decode order (fast_cut); the noise bitstream
    filter drops the rest. -t only stops reading, FAST_STOP_MARGIN after the end: the sound is cut by atrim, and a
    stop right at the end can cut off the end of a sound padded with silence. tracks: as in exact_args.
    rate_hz: the sound's sample rate (audio_rate);
    with it the sound is as long as the picture, end - start, and past the end of the film's sound it is filled with
    silence, as in exact mode.
    fill: colour fields to tag BT.709 (Source.bt709_fill) without decoding: the -color_* options set the tags of
    the MOV container, and for H.264 and HEVC (codec) a bitstream filter writes them into the stream header too.
    That filter parses the stream more strictly than a decoder; when it fails on a damaged packet, the cut is made
    again with codec="" and keeps the tags in the container only (Exporter._make)."""
    args = [s.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-ss", seek_arg(start), "-i", str(src)]
    if audio:
        seek, afilter = audio_input(start, round((end - start) * rate_hz) if rate_hz else None)
        if rate_hz and tracks != "1:a:0":
            afilter = f"aresample={rate_hz},{afilter}"   # lengths in samples at the first track's rate (exact_args)
        args += [*seek, "-i", str(src), "-map", "0:v:0", "-map", tracks, "-af", afilter, "-c:a", "pcm_s16le"]
    else:
        args += ["-map", "0:v:0", "-an"]
    args += ["-sn", "-dn", "-t", f"{end - start + FAST_STOP_MARGIN:.6f}"]
    bsf = [f"noise=drop=gte(n\\,{int(packets)})"] if packets is not None else []
    if fill and codec in VUI_FILTERS:
        bsf.append(VUI_FILTERS[codec] + "=" + ":".join(f"{vui}=1" for _, vui in fill))
    if bsf:
        args += ["-bsf:v", ",".join(bsf)]
    args += ["-c:v", "copy"]
    for opt, _ in fill:
        args += [f"-{opt}", "bt709"]
    return args + _common_tail(film, comment, timecode(round(start * film.fps), film.fps), out)


def timescale(fps: Fraction) -> int:
    """Track timescale in which a frame duration is a whole number: 24000 for 23.976."""
    n = fps.numerator
    while n < 10000:
        n *= 10
    return n


def video_packets(s: Settings, src: Path, film: Film, lo: float, hi: float) -> list[tuple[float, bool]]:
    """Video packets (film time, a copy can start here) in decode order, from a keyframe no later
    than lo up to hi. Only the container is read; the video is not decoded.
    The read starts PACKET_PREROLL before lo: an MP4 is sought by decode time, and a keyframe decoded before lo
    can be shown after it when lo falls on the B-frames that end the previous group.
    For the same reason a copy can start only on a keyframe that a seek to its time lands on. When a later keyframe
    is decoded before this one is shown (two keyframes a frame or two apart), the seek lands on the later one, and
    the copy would start a frame or two after the frame it names."""
    lo = lo - PACKET_PREROLL
    abs_lo, abs_hi = lo + film.format_start, hi + film.format_start
    # From the film start the file is read without a seek: in a transport stream a seek to its very start
    # can land past the first keyframe.
    interval = f"{abs_lo:.6f}%{abs_hi:.6f}" if lo > 0 else f"%{abs_hi:.6f}"
    args = [s.ffprobe, "-v", "error", "-select_streams", "v:0",
            "-read_intervals", interval,
            "-show_entries", "stream=time_base:packet=pts,dts,flags", "-of", "json", str(src)]
    res = subprocess.run(args, capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe: {res.stderr.strip()[:300]}")
    data = json.loads(res.stdout)
    tb = Fraction(data["streams"][0]["time_base"])
    out: list[tuple[float, bool]] = []
    later = math.inf    # decode time of the next keyframe in decode order
    for p in reversed([p for p in data.get("packets", []) if p.get("pts") is not None]):
        pts, key = int(p["pts"]), "K" in p.get("flags", "")
        out.append((float(pts * tb) - film.format_start, key and pts < later))
        if key and p.get("dts") is not None:
            later = int(p["dts"])
    out.reverse()
    return out


def frame_time(s: Settings, src: Path, film: Film, slot: int) -> float | None:
    """Exact timestamp of the frame at position slot (film time) from the container, without decoding.
    Needed when an edge is shifted off a shot boundary: the index has timestamps for shot edges, but for
    other frames the timestamp may stray from the grid (by several milliseconds in some files),
    and audio cut on the grid would drift from the picture by the same amount."""
    t = float(slot / film.fps)
    lo, hi = t - 1.0 + film.format_start, t + 1.0 + film.format_start
    args = [s.ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", f"{max(lo, 0):.6f}%{hi:.6f}",
            "-show_entries", "stream=time_base:packet=pts", "-of", "json", str(src)]
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=60)
        data = json.loads(res.stdout) if res.returncode == 0 else None
        tb = Fraction(data["streams"][0]["time_base"]) if data else None
    except (subprocess.TimeoutExpired, OSError, ValueError, KeyError, IndexError):
        return None
    if tb is None:
        return None
    best = None
    for p in data.get("packets", []):
        if p.get("pts") is None:
            continue
        pt = float(int(p["pts"]) * tb) - film.format_start
        if round(pt * film.fps) == slot and (best is None or abs(pt - t) < abs(best - t)):
            best = pt
    return best


# MPEG transport and program streams (.ts, .mts, .m2ts, .mpg) have no keyframe index. When ffmpeg seeks in
# them it lands on any packet before the time, and the decoder throws away every frame up to the next
# keyframe: with -ss the cut would silently start at that keyframe, seconds after the shot. For these
# containers the exact cut seeks to a point before the last keyframe ahead of the shot and drops the frames up
# to the shot in the filter graph.
PACKET_SEEK_FORMATS = {"mpegts", "mpeg"}

# Fast mode copies packets from MP4 and MOV only: their index gives every frame its time and marks the keyframes,
# so the copy starts on a keyframe and holds the packets it was meant to. In other containers a stream copy can
# start on a frame that can't be decoded (MKV with B-frames) or hold far more than the shot (MPEG program
# streams), so they are cut exactly.
FAST_FORMATS = {"mov", "mp4"}
FAST_NOTES = {
    "container": "Cut in exact mode: fast mode copies only MP4 and MOV files.",
    "hdr": "Cut in exact mode: an HDR film is converted to Rec.709.",
    "copy": "Cut in exact mode: a copy without re-encoding lost frames of this shot.",
}
PACKET_SEEK_MARGIN = 1.0          # seek this many seconds before the keyframe, s
PACKET_SEEK_AUDIO_PREROLL = 3.0   # audio packets lie near the video ones; open the audio this much earlier, s
KEYFRAME_SEARCH = (10.0, 60.0)    # how far back from the shot to look for a keyframe, s; then from the start


# Field order as ffprobe names it -> the field shown first: "tb" is coded top first but shown bottom first.
SHOWN_FIRST = {"tt": "tt", "bt": "tt", "bb": "bb", "tb": "bb"}

# The colour fields of a picture: the ffprobe stream field, the ffmpeg option (and setparams name) and the field of
# the H.264/HEVC header (VUI) that carry it. Value 1 in the header is BT.709 for all three.
COLOR_FIELDS = (("color_primaries", "color_primaries", "colour_primaries"),
                ("color_transfer", "color_trc", "transfer_characteristics"),
                ("color_space", "colorspace", "matrix_coefficients"))
COLOR_UNSET = ("", "unknown", "unspecified", "reserved")
VUI_FILTERS = {"h264": "h264_metadata", "hevc": "hevc_metadata"}   # rewrite the header of a stream copy
# Pixel formats of an RGB picture as ffprobe names them (rgb24, bgra, gbrp10le, ...); pal8 is RGB with a palette.
RGB_PIX = ("rgb", "bgr", "gbr", "argb", "abgr", "0rgb", "0bgr", "x2rgb", "x2bgr", "pal8")


@dataclass(frozen=True)
class Source:
    format_name: str          # ffprobe's format name, e.g. "mpegts" or "mov,mp4,m4a,3gp,3g2,mj2"; empty if unknown
    fields: str = ""          # interlaced picture: "tt" top field first, "bb" bottom first; empty: progressive
    transfer: str = ""        # "smpte2084" (PQ) or "arib-std-b67" (HLG) for an HDR picture; empty: ordinary
    audio_channels: tuple[int, ...] = ()   # channels of each audio track, in order
    codec: str = ""           # video codec as ffprobe names it, e.g. "h264"
    size: tuple[int, int] = (0, 0)         # picture width and height; (0, 0) if unknown
    colors: tuple[str, ...] = ("", "", "")  # primaries, transfer, matrix as ffprobe gives them (COLOR_FIELDS)
    pix_fmt: str = ""         # pixel format as ffprobe names it, e.g. "yuv420p"; empty if unknown
    time_base: Fraction | None = None      # time base of the video stream's timestamps; None if unknown

    @property
    def hdr(self) -> bool:
        return bool(self.transfer)

    @property
    def fast(self) -> bool:
        """Whether fast mode may copy this original (FAST_FORMATS)."""
        return bool(set(self.format_name.split(",")) & FAST_FORMATS)

    @property
    def hd(self) -> bool:
        """An HD picture: editing apps read an untagged one as BT.709 (a standard-definition one as BT.601)."""
        w, h = self.size
        return bool(h) and not (h <= 576 and w < 1280)

    @property
    def rgb709(self) -> bool:
        """An HD picture in RGB that is not HDR: the exact cut converts it with the BT.709 matrix (exact_args)."""
        return not self.hdr and self.hd and self.pix_fmt.startswith(RGB_PIX)

    @property
    def audio_map(self) -> str:
        """Audio tracks for the cut: all of them, each as its own track, when there are several and every one is
        mono, as a camera records separate microphones (MXF, XDCAM). Otherwise only the first: several full tracks
        are usually other languages or a commentary."""
        ch = self.audio_channels
        return "1:a" if len(ch) > 1 and all(c == 1 for c in ch) else "1:a:0"

    @property
    def bt709_fill(self) -> tuple[tuple[str, str], ...]:
        """Colour fields the cut tags BT.709, as (ffmpeg option, header field) pairs: those an SDR original leaves
        unset, so that every editing app reads the file as Rec.709 instead of guessing. Only the tags are written;
        the picture is not converted. Tags the original has stay as they are: relabelling a BT.601 picture as BT.709
        without converting it would shift its colours. A standard-definition picture without tags (at most
        576 lines and narrower than 1280) stays untagged: editing apps take it as BT.601 and would shift it too.
        An HDR original is converted and tagged in full by the cut itself."""
        if self.hdr or not self.hd:
            return ()
        return tuple((opt, vui) for (_, opt, vui), v in zip(COLOR_FIELDS, self.colors) if v in COLOR_UNSET)


def source_info(s: Settings, src: Path) -> Source:
    """Container format, field order, codec, size, pixel format, colour tags and time base of the first video stream
    and the channels of each audio track, in one ffprobe call. RuntimeError if ffprobe can't read the file (and
    OSError or TimeoutExpired if it doesn't start or doesn't answer): the cut fails then, rather than being made
    as if the container were unknown."""
    res = subprocess.run([s.ffprobe, "-v", "error", "-show_entries",
                          "format=format_name:stream=codec_type,codec_name,width,height,field_order,pix_fmt,"
                          "color_primaries,color_transfer,color_space,channels,time_base",
                          "-of", "json", str(src)], capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe: {res.stderr.strip()[:300]}")
    try:
        data = json.loads(res.stdout)
    except ValueError:
        raise RuntimeError("ffprobe gave no readable answer") from None
    streams = [x or {} for x in data.get("streams") or []]
    video = next((x for x in streams if x.get("codec_type") == "video"), {})
    channels = tuple(int(x.get("channels") or 0) for x in streams if x.get("codec_type") == "audio")

    def number(x) -> int:
        return x if isinstance(x, int) and not isinstance(x, bool) and x > 0 else 0

    try:
        tb = Fraction(str(video.get("time_base") or ""))
    except (ValueError, ZeroDivisionError):
        tb = None
    return Source((data.get("format") or {}).get("format_name", ""), SHOWN_FIRST.get(video.get("field_order", ""), ""),
                  video.get("color_transfer", "") if video.get("color_transfer") in hdr.HDR_TRANSFERS else "",
                  channels, str(video.get("codec_name") or ""), (number(video.get("width")), number(video.get("height"))),
                  tuple(str(video.get(f) or "") for f, _, _ in COLOR_FIELDS), str(video.get("pix_fmt") or ""),
                  tb if tb is not None and tb > 0 else None)


def packet_seek(format_name: str) -> bool:
    return bool(set(format_name.split(",")) & PACKET_SEEK_FORMATS)


def keyframe_seek(s: Settings, src: Path, film: Film, t: float) -> float:
    """Film time to seek to so that decoding passes the last video keyframe at or before t."""
    for back in (*KEYFRAME_SEARCH, None):
        lo = 0.0 if back is None else max(t - back, 0.0)
        keys = [pt for pt, key in video_packets(s, src, film, lo, t + 1e-3) if key and pt <= t + 1e-6]
        if keys:
            return max(keys) - PACKET_SEEK_MARGIN
        if lo <= 0.0:
            break
    return -PACKET_SEEK_MARGIN   # no keyframe found: decode from the start of the file


def window_reader(s: Settings, film: Film, source: Source):
    """Frame reader for the repeat pattern (cadence.plan_span): the frames the exact cut puts on the same positions
    (grid_filter), downscaled and in luma, decoded from where the cut decodes them (exact_args; in a transport
    stream from before a keyframe, packet_seek)."""
    def read(src: Path, fps: Fraction, start_slot: int, seconds: float, ffmpeg: str) -> cadence.Window:
        t = (start_slot - 0.5) / float(fps)
        if packet_seek(source.format_name):
            at = keyframe_seek(s, src, film, max(t, 0.0))
        else:
            at = max(t - SEEK_PREROLL, 0.0)
        vf = (f"{grid_filter(fps, start_slot, film.format_start, source.time_base)},"
              f"trim=end_frame={round(seconds * fps)},scale={cadence.W}:{cadence.H}:flags=area,format=gray")
        args = [ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-copyts", *(["-ss", ts(at)] if at > 0 else []),
                "-i", str(src), "-an", "-sn", "-dn", "-vf", vf, "-f", "rawvideo", "-"]
        code, err, d = cadence._frame_diffs(args, cadence.READ_TIMEOUT)
        if code != 0:
            raise RuntimeError(err[-300:])
        return cadence.Window(start_slot, d, t)
    return read


def probe_output(s: Settings, path: Path, timeout: float = 120.0) -> tuple[int, float, float]:
    """Number of video frames a decoder gets from the cut file, the video length from the container and the time its
    first frame is shown, s. The frames are decoded because a stream copy can hold packets that don't decode:
    counted by its packets, such a file looks whole while an editing app shows nothing or a frozen picture."""
    args = [s.ffprobe, "-v", "error", "-threads", "0", "-select_streams", "v:0", "-count_frames",
            "-show_entries", "stream=nb_read_frames,duration,start_time", "-of", "json", str(path)]
    res = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe: {res.stderr.strip()[:300]}")
    try:
        st = json.loads(res.stdout)["streams"][0]
        return int(st.get("nb_read_frames") or 0), float(st.get("duration") or 0), float(st.get("start_time") or 0)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        # ffprobe ran, but the file has no video stream or a value isn't a number ("N/A"): the cut isn't usable.
        raise RuntimeError("ffprobe: no video stream with a frame count and length in the cut file: "
                           f"{res.stdout.strip()[:300]}") from None


def check_output(frames: int, duration: float, frames_expected: int | None, seconds_expected: float,
                 fps: Fraction, start: float = 0.0) -> None:
    """RuntimeError if the cut file doesn't hold what was cut: the decodable frames must be the frames expected
    (when known), the video length must be the length expected, to two frames, and the video must start with the
    file (start: when its first frame is shown), to half a frame. A stream copy from a keyframe after the one it
    named starts a frame late: the count and the length still match, the sound runs ahead of the picture."""
    if frames <= 0 or (frames_expected is not None and frames != frames_expected):
        raise RuntimeError(f"the file has {frames} decodable frames, expected {frames_expected}")
    if abs(duration - seconds_expected) > 2 / float(fps):
        raise RuntimeError(f"the video lasts {duration:.3f} s, expected {seconds_expected:.3f} s")
    if abs(start) > 0.5 / float(fps):
        raise RuntimeError(f"the video starts at {start:.3f} s, not with the file")


STALL_SECONDS = 60.0   # the cut file has not grown for this many seconds: ffmpeg is stuck and gets killed
LOW_SPACE = 256 * 2**20   # less free space than this on the data disk after a failed cut: it filled up during the cut


class Stalled(Exception):
    """ffmpeg was killed: nothing was written to the file or the overall time limit ran out."""


class Stopped(Exception):
    """ffmpeg was killed: the server is stopping."""


# --- cache and cutting -----------------------------------------------------------

def cache_key(film: Film, shot: Shot, opts: Options, s: Settings) -> str:
    """Key from the final positions: a shifted shot and the same range reached with margin
    share one file. The audio does not depend on how the range was reached: it is cut by the positions."""
    margin = margin_frames(film.fps, s.margin_seconds) if opts.margin else 0
    lo, hi = bounds(film, shot, margin, opts.start, opts.end)
    mode = "dedup" if dedup(film, opts) else opts.mode
    return (f"{film.file_hash[:16]}-{lo}-{hi}-{mode}-"
            f"{'a' if opts.audio else 'n'}-{s.digest(opts.mode)}")


def dedup(film: Film, opts: Options) -> bool:
    """Exact mode removes frame repeats in a film that has them. Fast mode copies as is."""
    return opts.mode == "exact" and film.real_fps is not None and film.real_fps < film.fps


LEFTOVER_TMP = re.compile(r"[0-9a-z-]+\.([0-9]+)\.[0-9]+\.(?:part\.mov|json)")
LEFTOVER_ARCHIVE = re.compile(r"[0-9a-f]{16}\.([0-9]+)\.part")


def _alive(pid: int) -> bool:
    """Whether process pid is alive. Our own process counts as alive: another thread may be writing its files."""
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:          # the process exists but belongs to another user (no permission to signal it)
        return True
    return True


@dataclass
class _Job:
    done: threading.Event = field(default_factory=threading.Event)
    result: Result | None = None
    error: BaseException | None = None


@dataclass(frozen=True)
class _Cut:
    """One cut to run and what its file must hold."""
    args: list[str]
    start: float              # film time of the file's first frame and of its end, s
    end: float
    first_slot: int
    last_slot: int
    audio: bool
    frames: int | None        # decodable frames expected; None: not known (fast mode up to the end of the film)
    fps: Fraction             # frame rate of the file
    seconds: float            # video length expected, s
    retry: list[str] | None = None   # fast mode: the same copy without the stream header rewrite (fast_args)


class Exporter:
    def __init__(self, data_dir: Path, films_dir: Path, settings: Settings,
                 runner: Callable[[list[str], float], None] | None = None, sources: Sources | None = None):
        """runner: runs ffmpeg; the caller can pass its own. By default our own, which watches for stalls
        and server shutdown (_run_ffmpeg)."""
        self.root = data_dir / "exports"
        self.cache = self.root / "cache"
        self.tmp = self.root / "tmp"
        self.films_dir = films_dir
        settings.validate()
        self.s = settings
        self.runner = runner or self._run_ffmpeg
        self.lock = threading.Lock()
        self.procs: set[subprocess.Popen] = set()   # running ffmpeg processes: stop() kills them
        self.stopping = False
        self.inflight: dict[str, _Job] = {}
        self.slots = threading.BoundedSemaphore(max(1, settings.max_jobs))
        self.runs = 0   # how many times a cut was started
        # Where the film file is: found by content. File hashes are kept in data/source-hashes.json.
        self.sources = sources or Sources(films_dir, data_dir / "source-hashes.json")
        self.sweep()

    def sweep(self) -> int:
        """Removes unfinished cut and archive files left by an interrupted process (crash,
        kill -9, reboot): exports/tmp/<key>.<pid>.<thread>.part.mov and .json,
        exports/archives/<archive>.<pid>.part. The name holds the pid of the process that wrote them;
        files of a live process (a second server on the same data folder) are left alone."""
        removed = 0
        for d, pattern in ((self.tmp, LEFTOVER_TMP), (self.root / "archives", LEFTOVER_ARCHIVE)):
            try:
                names = list(d.iterdir()) if d.is_dir() else []
            except OSError:
                continue
            for p in names:
                m = pattern.fullmatch(p.name)
                if m is None or _alive(int(m.group(1))):
                    continue
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        if removed:
            log.info("removed unfinished files from the last run: %d", removed)
        return removed

    def source(self, film: Film) -> Path:
        """The film file in the films folder (found by content), or an ExportError with a clear message."""
        try:
            path = self.sources.locate(Want(film.file_hash, film.size, film.path, film.mtime_ns))
        except SourceError as e:
            if e.code in ("films_offline", "films_folder_missing"):
                raise ExportError(503, e.code, folder=str(self.films_dir)) from None
            if e.code == "films_no_access":
                raise ExportError(403, e.code, folder=str(self.films_dir)) from None
            raise ExportError(503 if e.code == "source_checking" else 409, e.code, title=film.title_en) from None
        # The file is visible, but macOS may refuse to read it: the app's switch in Files & Folders is off, or
        # macOS asked again after Shot Library was installed anew. ffmpeg would then fail with "Operation not
        # permitted" and the original on the shot page would break off. Read one byte and say so plainly.
        try:
            with open(path, "rb") as fh:
                fh.read(1)
        except PermissionError:
            raise ExportError(403, "films_no_access", folder=str(self.films_dir)) from None
        return path

    # --- ffmpeg ------------------------------------------------------------------

    def _run_ffmpeg(self, args: list[str], timeout: float) -> None:
        """Runs ffmpeg and watches it. It is killed if the output file (the last argument) is not written to
        for STALL_SECONDS (otherwise a stuck ffmpeg would hold the queue until timeout, which is minutes),
        if the overall timeout runs out, or if the server is stopping (stop)."""
        import tempfile

        out = Path(args[-1])
        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
            with self.lock:
                self.procs.add(proc)
            why = None
            try:
                t0 = last_change = time.monotonic()
                last = None
                while True:
                    try:
                        code = proc.wait(timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    now = time.monotonic()
                    try:
                        # The time too: +faststart rewrites the finished file in place, and its size stays the same.
                        st = out.stat()
                        state = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        state = None
                    if state != last:
                        last, last_change = state, now
                    if self.stopping:
                        why = Stopped()
                    elif now - last_change > STALL_SECONDS:
                        why = Stalled(f"nothing was written for {STALL_SECONDS:.0f} s")
                    elif now - t0 > timeout:
                        why = Stalled(f"did not finish in {timeout:.0f} s")
                    if why is not None:
                        proc.kill()
                        proc.wait()
                        raise why
            finally:
                with self.lock:
                    self.procs.discard(proc)
            if self.stopping and code != 0:
                raise Stopped()
            if code != 0:
                err.seek(0)
                text = err.read().decode(errors="replace").strip()
                raise RuntimeError(f"ffmpeg exited with code {code}: {text[-500:]}")

    def stop(self) -> None:
        """Server shutdown: new cuts do not start, running ffmpeg processes are killed. Otherwise Ctrl+C
        would wait for the cut to finish."""
        self.stopping = True
        with self.lock:
            procs = list(self.procs)
        for p in procs:
            try:
                p.kill()
            except OSError:
                pass

    # --- cache -------------------------------------------------------------------

    def cached(self, key: str, touch: bool = True) -> Result | None:
        """A finished file from the cache. touch: mark it as used (modification time) so that old
        files are evicted first. Not marked when the file is downloaded: ETag and Last-Modified depend
        on that time, and a resumed download with If-Range would start the file over."""
        mov, meta = self.cache / f"{key}.mov", self.cache / f"{key}.json"
        if not (mov.is_file() and meta.is_file()):
            return None
        try:
            d = json.loads(meta.read_text())
            size = mov.stat().st_size
        except (OSError, json.JSONDecodeError):
            return None       # unreadable, or removed meanwhile (eviction, another server on the same data folder)
        if d.get("size") != size:
            return None
        now = time.time()
        for p in (mov, meta) if touch else ():
            try:
                os.utime(p, (now, now))   # last use: old files are removed first
            except OSError:
                pass
        for k in Result.REQUEST:
            d.pop(k, None)
        try:
            return Result(path=mov, filename="", cached=True, **d)
        except TypeError:   # a file from another export version
            return None

    def file_for(self, key: str) -> tuple[Path, dict]:
        """A finished file by key, for download. The key is checked against the pattern."""
        if not KEY_RE.fullmatch(key or ""):
            raise ExportError(404, "export_not_found")
        with self.lock:       # evict() removes files under the same lock
            res = self.cached(key, touch=False)
        if res is None:
            raise ExportError(404, "export_not_found")
        return res.path, res.meta()

    def evict(self, keep: str | None = None) -> int:
        """Removes the least recently used files while the cache is over the limit. Returns how many were removed.
        Runs under the lock, so that cached() never sees a file half removed."""
        with self.lock:
            return self._evict(keep)

    def _evict(self, keep: str | None) -> int:
        limit = int(self.s.cache_gb * 2**30)
        files = []
        total = 0
        for mov in self.cache.glob("*.mov"):
            try:
                st = mov.stat()
            except OSError:
                continue
            total += st.st_size
            files.append((st.st_mtime, mov))
        removed = 0
        for _, mov in sorted(files):
            if total <= limit:
                break
            if mov.stem == keep:
                continue
            try:
                size = mov.stat().st_size
                mov.unlink()
                mov.with_suffix(".json").unlink(missing_ok=True)
            except OSError:
                continue
            total -= size
            removed += 1
        return removed

    # --- cutting -----------------------------------------------------------------

    def check(self, film: Film, shot: Shot, opts: Options) -> None:
        if opts.mode not in MODES:
            raise ExportError(400, "bad_param", field="mode")
        if abs(opts.start) > MAX_SHIFT or abs(opts.end) > MAX_SHIFT:
            raise ExportError(400, "bad_param", field="start" if abs(opts.start) > MAX_SHIFT else "end")
        margin = margin_frames(film.fps, self.s.margin_seconds) if opts.margin else 0
        lo, hi = bounds(film, shot, margin, opts.start, opts.end)
        if hi <= lo:
            raise ExportError(400, "export_empty")
        length = float((hi - lo) / film.fps)
        if length > self.s.max_seconds + 1e-6:
            raise ExportError(413, "export_too_long", max=int(self.s.max_seconds),
                              length=round(length))

    def export(self, film: Film, shot: Shot, opts: Options) -> Result:
        self.check(film, shot, opts)
        if self.stopping:
            raise ExportError(503, "server_stopping")
        key = cache_key(film, shot, opts, self.s)
        with self.lock:
            hit = self.cached(key)
            if hit is not None:
                return self._named(hit, film, shot, opts)
            job = self.inflight.get(key)
            owner = job is None
            if owner:
                job = self.inflight[key] = _Job()
        if not owner:
            if not job.done.wait(self.s.wait_seconds + 3600):
                raise ExportError(503, "export_busy")
            if job.error is not None:
                raise job.error
            return self._named(job.result, film, shot, opts)
        try:
            if not self.slots.acquire(timeout=self.s.wait_seconds):
                raise ExportError(503, "export_busy")
            try:
                if self.stopping:
                    raise ExportError(503, "server_stopping")
                job.result = self._make(film, shot, opts, key)
            finally:
                self.slots.release()
            self.evict(keep=key)
            return self._named(job.result, film, shot, opts)
        except BaseException as e:
            job.error = e
            raise
        finally:
            with self.lock:
                self.inflight.pop(key, None)
            job.done.set()

    def _named(self, res: Result, film: Film, shot: Shot, opts: Options) -> Result:
        """Request fields: the file name and how much longer the file is than the shot and the requested range."""
        named = Result(**res.__dict__)
        m = margin_frames(film.fps, self.s.margin_seconds) if opts.margin else 0
        lo, hi = bounds(film, shot, m, opts.start, opts.end)
        named.margin = opts.margin
        named.before = round(shot.start_time - res.start, 4)
        named.after = round(res.end - shot.end_time, 4)
        named.over_before = round(max(0.0, slot_time(film, shot, lo) - res.start), 4)
        named.over_after = round(max(0.0, res.end - slot_time(film, shot, hi)), 4)
        if res.mode == "exact":
            # An exact-mode file is exactly positions lo .. hi-1: compute from them, without timestamp jitter.
            named.before = round(float((shot.start_frame - lo) / film.fps), 4)
            named.after = round(float((hi - shot.end_frame) / film.fps), 4)
            named.over_before = named.over_after = 0.0
        named.filename = download_name(film, res.first_slot, res.last_slot, replace(opts, mode=res.mode))
        return named

    def _failed(self, film: Film, src: Path, error: str = "") -> ExportError:
        """The error after ffmpeg failed: the reason ffmpeg itself does not name if there is one (the films drive
        was disconnected, the film file is gone, the data disk is full), otherwise export_failed."""
        if not src.is_file():
            if not self.films_dir.is_dir():
                return ExportError(503, self.sources.missing(), folder=str(self.films_dir))
            return ExportError(409, "source_missing", title=film.title_en)
        try:
            low = shutil.disk_usage(self.root).free < LOW_SPACE
        except OSError:
            low = False
        if low or "No space left on device" in error:
            return ExportError(507, "export_no_space")
        return ExportError(500, "export_failed")

    def _make(self, film: Film, shot: Shot, opts: Options, key: str) -> Result:
        src = self.source(film)
        try:
            self.cache.mkdir(parents=True, exist_ok=True)
            self.tmp.mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(self.root).free
        except OSError as e:
            # The data folder can't be written or its disk is gone: the same cut error as a failed ffmpeg.
            log.error("export %s: %s", shot.shot_id, e)
            raise self._failed(film, src, str(e)) from None
        if free < 2 * 2**30:
            raise ExportError(507, "export_no_space")
        audio = opts.audio and film.has_audio
        part = self.tmp / f"{key}.{os.getpid()}.{threading.get_ident()}.part.mov"
        t0 = time.monotonic()
        fps = film.fps
        m = margin_frames(fps, self.s.margin_seconds) if opts.margin else 0
        lo, hi = bounds(film, shot, m, opts.start, opts.end)
        try:
            source = source_info(self.s, src)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            # ffprobe can't read the film: then ffmpeg can't cut it either. Said plainly, and nothing is cached.
            log.error("export %s: %s", shot.shot_id, e)
            raise self._failed(film, src, str(e)) from None
        note = ""
        if opts.mode == "fast" and (source.hdr or not source.fast):
            # A stream copy would carry PQ or HLG into the edit, and outside MP4 and MOV it may not decode or may
            # hold far more than asked (FAST_FORMATS). Such a film is cut exactly (an HDR one converted to BT.709);
            # the answer says mode "exact" and why.
            note = FAST_NOTES["hdr" if source.hdr else "container"]
            opts = replace(opts, mode="exact")
        timeout = max(120.0, 20 * ((hi - lo) / float(fps) + 2))

        def run(cut: _Cut, argv: list[str]) -> tuple[int, float]:
            self.runs += 1
            self.runner(argv, timeout)
            frames, duration, start = probe_output(self.s, part, timeout) if part.is_file() else (0, 0.0, 0.0)
            check_output(frames, duration, cut.frames, cut.seconds, cut.fps, start)
            return frames, duration

        try:
            got = None
            if opts.mode == "fast":
                cut = self._fast_cut(film, shot, opts, src, source, part, audio, m)
                for argv in (cut.args, cut.retry):
                    if argv is None:
                        continue
                    try:
                        got = run(cut, argv)
                        break
                    except RuntimeError as e:
                        # The stream header rewrite stops at a damaged packet that a decoder skips (a broken SEI
                        # message): the copy is made again without it, the colour tags in the container only.
                        log.warning("export %s: fast copy failed: %s", shot.shot_id, e)
                if got is None:
                    # The copy doesn't hold the shot's frames (an open GOP, whose frames right after the keyframe
                    # need the frames before it) or starts after the frame it names. The shot is cut exactly instead.
                    note = FAST_NOTES["copy"]
                    opts = replace(opts, mode="exact")
            if got is None:
                cut = self._exact_cut(film, shot, opts, src, source, part, audio, m)
                got = run(cut, cut.args)
            frames, duration = got
            start, end, first_slot, last_slot = cut.start, cut.end, cut.first_slot, cut.last_slot
            if opts.mode == "fast":
                end = start + duration
            else:
                duration = float(frames / cut.fps)
            meta = {"key": key, "first_slot": first_slot, "last_slot": last_slot, "mode": opts.mode,
                    "audio": cut.audio, "frames": frames, "fps": f"{cut.fps.numerator}/{cut.fps.denominator}",
                    "duration": round(duration, 6), "start": round(start, 6), "end": round(end, 6),
                    "size": part.stat().st_size, "seconds": round(time.monotonic() - t0, 2), "note": note}
            mov = self.cache / f"{key}.mov"
            meta_tmp = self.tmp / f"{key}.{os.getpid()}.{threading.get_ident()}.json"
            meta_tmp.write_text(json.dumps(meta, ensure_ascii=False))
            os.replace(part, mov)
            os.replace(meta_tmp, mov.with_suffix(".json"))
        except (subprocess.TimeoutExpired, Stalled) as e:
            log.error("export %s got stuck and was stopped: %s", shot.shot_id, e)
            raise ExportError(504, "export_stalled") from None
        except Stopped:
            log.warning("export %s stopped: the server is shutting down", shot.shot_id)
            raise ExportError(503, "server_stopping") from None
        except (RuntimeError, OSError) as e:
            # OSError: ffmpeg or ffprobe didn't start, or the data disk failed while the file was put in place.
            log.error("export %s: %s", shot.shot_id, e)
            raise self._failed(film, src, str(e)) from None
        finally:
            part.unlink(missing_ok=True)
        log.info("export %s %s: %d frames, %.1f MB, %.1f s", shot.shot_id, opts.mode, meta["frames"],
                 meta["size"] / 2**20, meta["seconds"])
        return Result(path=mov, filename="", **meta)

    def _exact_cut(self, film: Film, shot: Shot, opts: Options, src: Path, source: Source, part: Path,
                   audio: bool, m: int) -> _Cut:
        fps = film.fps
        fmt = source.format_name
        span = exact_span(film, shot, m, opts.start, opts.end)
        if span.first_slot != shot.start_frame:
            real_t = frame_time(self.s, src, film, span.first_slot)
            if real_t is not None:
                span = replace(span, first_time=real_t)
        first_slot, last_slot = span.first_slot, span.first_slot + span.frames - 1
        try:
            rate_hz = audio_rate(self.s, src) if audio else None
        except (subprocess.TimeoutExpired, OSError) as e:
            # A drive that is slow to wake up or was disconnected, or no ffprobe: a clear cut error for this
            # request and for everyone waiting on the same cut.
            log.error("audio rate %s: %s", shot.shot_id, e)
            raise self._failed(film, src) from None
        audio = audio and rate_hz is not None
        plan = None
        if dedup(film, opts):
            try:
                plan = cadence.plan_span(src, fps, film.real_fps, span.first_slot,
                                         span.first_slot + span.frames, film.cadence_phase, self.s.ffmpeg,
                                         window_reader(self.s, film, source))
            except (RuntimeError, ValueError, subprocess.TimeoutExpired, OSError) as e:
                log.error("frame repeats %s: %s", shot.shot_id, e)
                raise ExportError(500, "export_failed") from None
        comment = describe(film, first_slot, last_slot, opts, 0.0, 0.0, plan)
        seek = None
        if packet_seek(fmt):
            try:
                seek = keyframe_seek(self.s, src, film, span.first_time)
            except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError, KeyError, IndexError) as e:
                log.error("keyframes %s: %s", shot.shot_id, e)
                raise ExportError(500, "export_failed") from None
        lut = hdr.lut_file(source.transfer, self.root / "luts") if source.hdr else None
        args = exact_args(self.s, src, film, span, audio, comment, part, rate_hz, plan, seek, source.fields,
                          lut, source.audio_map, source.bt709_fill, source.rgb709, source.time_base)
        frames = len(plan.kept) if plan is not None else span.frames
        out_fps = plan.real_fps if plan is not None else fps
        return _Cut(args, span.first_time, span.first_time + float(span.frames / fps), first_slot, last_slot,
                    audio, frames, out_fps, float(frames / out_fps))

    def _fast_cut(self, film: Film, shot: Shot, opts: Options, src: Path, source: Source, part: Path,
                  audio: bool, m: int) -> _Cut:
        fps = film.fps
        lo, hi = bounds(film, shot, m, opts.start, opts.end)
        want_start, want_end = slot_time(film, shot, lo), slot_time(film, shot, hi)
        try:
            pk = video_packets(self.s, src, film, want_start, want_end + KEYFRAME_LOOKAHEAD)
            cut = fast_cut(want_start, want_end, pk, fps, film.video_end)
        except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError, KeyError, IndexError) as e:
            log.error("keyframes %s: %s", shot.shot_id, e)
            raise ExportError(500, "export_failed") from None
        start, end = cut.start, cut.end
        length = end - start
        if length > self.s.max_seconds + 2 * KEYFRAME_LOOKAHEAD:   # keyframes are very sparse
            raise ExportError(413, "export_too_long", max=int(self.s.max_seconds), length=round(length))
        try:
            rate_hz = audio_rate(self.s, src) if audio else None
        except (subprocess.TimeoutExpired, OSError) as e:
            log.error("audio rate %s: %s", shot.shot_id, e)
            raise self._failed(film, src) from None
        audio = audio and rate_hz is not None
        first_slot, last_slot = round(start * fps), max(round(start * fps), round(cut.last * fps))
        comment = describe(film, first_slot, last_slot, opts, want_start - start, end - want_end)
        args = fast_args(self.s, src, film, start, end, audio, comment, part, cut.packets, source.audio_map,
                         source.bt709_fill, source.codec, rate_hz)
        retry = None
        if source.bt709_fill and source.codec in VUI_FILTERS:
            retry = fast_args(self.s, src, film, start, end, audio, comment, part, cut.packets, source.audio_map,
                              source.bt709_fill, "", rate_hz)
        return _Cut(args, start, end, first_slot, last_slot, audio, cut.packets, fps, end - start, retry)


def describe(film: Film, first_slot: int, last_slot: int, opts: Options, over_before: float,
             over_after: float, plan=None) -> str:
    """Comment stored in the file: where the piece comes from, the film's rights and, in fast mode,
    how much longer than requested the file is."""
    text = (f"film {film.file_hash[:8]} {film.title_en}; source {timecode(first_slot, film.fps)}-"
            f"{timecode(last_slot, film.fps)}; rights: {rights_text(film.rights)}; mode {opts.mode}; "
            f"audio {'yes' if opts.audio and film.has_audio else 'no'}")
    if plan is not None:
        text += (f"; repeated frames removed: source {float(film.fps):.3f} fps, real {float(plan.real_fps):.3f} fps, "
                 f"{len(plan.kept)} of {plan.hi - plan.lo} frames kept")
    if over_before > 0.0005 or over_after > 0.0005:
        text += (f"; longer than requested by {over_before:.3f}s at the start and {over_after:.3f}s at the end"
                 " (approximate at the end)")
    return text
