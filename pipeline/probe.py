"""Parsing ffprobe data. Commands are always run with an argument list."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from .catalog import QUIET_SECONDS
from .timing import parse_rate

HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
INTERLACED_ORDERS = {"tt", "bb", "tb", "bt"}

# Containers and codecs Premiere Pro opens as is. The check is only reported (premiere_compatible, premiere_note).
PREMIERE_CODECS = {"h264", "hevc", "prores", "dnxhd", "mpeg2video", "mjpeg"}
PREMIERE_CONTAINERS = {"mov", "mp4", "m4a", "3gp", "3g2", "mj2", "mpegts", "mxf"}


class ProbeError(RuntimeError):
    pass


# A new film is an untrusted file: ffprobe opens it only as a file, without network access,
# like the proxy ffmpeg. The time limits are generous: reading all packets of a long film from a slow external
# drive takes tens of minutes, but a hung run must not hold the pipeline forever.
INPUT_GUARD = ("-protocol_whitelist", "file")
HEADER_TIMEOUT = 10 * 60
DAMAGED_HINT = ("The file may be damaged or not fully copied: check that it plays in a video player, "
                "or copy it again from the card or the camera.")
PACKETS_TIMEOUT = 3 * 60 * 60

# Containers where a frame may come without a time in its packet and still be cut exactly: MPEG program and
# transport streams (.mpg, .mpeg, .ts, .mts, .m2ts). Their exact cut decodes from a keyframe and picks frames by the
# decoder's times (server/export.py, PACKET_SEEK_FORMATS), the same times decoded_pts gives. Any other file with such
# frames is refused: its cut seeks by packet times and would start on the wrong frame. In practice that is AVI:
# XviD and DivX with B-frames, and H.264 in AVI with or without them.
DECODER_TIME_FORMATS = {"mpeg", "mpegts"}
UNTIMED = ("some frames in this file carry no time of their own (common in AVI files: old XviD and DivX files, "
           "H.264 in AVI), so shots can't be cut from it to the exact frame. ")


def remake_hint(src: Path, video: tuple[str, ...] = ()) -> str:
    """What to do with a film the pipeline can't take as it is: every step of replacing it with a fresh copy, up to
    the new index, and the ffmpeg command that makes the copy in ~/Movies. The command comes last, so no full stop
    sticks to the copy's path when the user copies it. The copy is "<name> copy.mp4", so it never overwrites the film
    itself, even one that lies in ~/Movies. video: extra ffmpeg options for the picture (the HDR conversion,
    pipeline/proxy.py)."""
    out = Path.home() / "Movies" / f"{src.stem} copy.mp4"
    args = ["ffmpeg", "-i", str(src), *video, "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(out)]
    return ("Make a new copy of it and put the copy in the films folder in place of this file. In films.csv delete "
            "this file's row; if you filled in anything there by hand, move it to the new row once the catalog adds "
            f"it. The catalog takes the copy {QUIET_SECONDS // 60} minutes after it was made: then run "
            "uv run python -m pipeline catalog and uv run python -m pipeline all. "
            f"Command for the copy: {' '.join(shlex.quote(a) for a in args)}")


def _ffprobe(args: list[str], timeout: int, what: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        limit = f"{timeout // 3600} h" if timeout >= 3600 else f"{timeout // 60} min"
        raise ProbeError(f"ffprobe was stopped: reading the {what} took more than {limit}. "
                         "Check that the drive is connected and the file plays in a video player.") from None


def said(stderr: str) -> str:
    """ffprobe's error text for a message: one line, without the "[mov,mp4,… @ 0x…]" prefixes of its log."""
    return " ".join(re.sub(r"\[[^\]]*@ 0x[0-9a-f]+\]\s*", "", stderr or "").split())[:300]


def run_ffprobe(path: Path) -> dict:
    args = [
        "ffprobe", "-v", "error", *INPUT_GUARD, "-print_format", "json",
        "-show_format", "-show_streams", "-i", str(path),
    ]
    res = _ffprobe(args, HEADER_TIMEOUT, "file")
    if res.returncode != 0:
        raise ProbeError(f"ffprobe could not read the file ({said(res.stderr)}). {DAMAGED_HINT}")
    return json.loads(res.stdout)


def read_video_pts(path: Path, stream_index: int) -> list[int]:
    """Presentation timestamps of all frames of the stream in its time_base units, ascending.
    Usually only the container is read, without decoding. Packets flagged D (discard) are left out: a file trimmed
    without re-encoding keeps the frames before its new start, hidden by an edit list, and a player never shows
    them. When some packets carry no timestamp at all, an MPEG program or transport stream is decoded and its
    times taken from the decoder (decoded_pts): that takes longer, but gives the times the proxy and the cut get.
    Any other such file is refused with a ProbeError that says how to make a copy the pipeline takes."""
    args = [
        "ffprobe", "-v", "error", *INPUT_GUARD, "-select_streams", str(stream_index),
        "-show_entries", "packet=pts,flags", "-of", "csv=p=0", "-i", str(path),
    ]
    res = _ffprobe(args, PACKETS_TIMEOUT, "frames")
    if res.returncode != 0:
        raise ProbeError(f"ffprobe could not read the frames ({said(res.stderr)}). {DAMAGED_HINT}")
    pts, untimed = [], 0
    for line in res.stdout.splitlines():
        value, _, flags = line.strip().partition(",")
        if not value or "D" in flags:
            continue
        if value == "N/A":
            untimed += 1
            continue
        pts.append(int(value))
    if untimed:
        if not decoder_times(path):
            raise ProbeError(UNTIMED + remake_hint(path))
        return decoded_pts(path, stream_index)
    pts.sort()
    return pts


def decoder_times(path: Path) -> bool:
    """Whether the file is a container whose frames may take their times from the decoder (DECODER_TIME_FORMATS)."""
    args = ["ffprobe", "-v", "error", *INPUT_GUARD, "-show_entries", "format=format_name", "-of", "csv=p=0",
            "-i", str(path)]
    res = _ffprobe(args, HEADER_TIMEOUT, "file")
    return res.returncode == 0 and bool(set(res.stdout.strip().split(",")) & DECODER_TIME_FORMATS)


def decoded_pts(path: Path, stream_index: int) -> list[int]:
    """Frame timestamps as the decoder gives them (best_effort_timestamp), in time_base units, ascending.
    The video is decoded, so this is several times slower than reading packets; it is only used for MPEG program
    and transport streams whose packets don't all carry a timestamp. A frame the decoder leaves without a time
    gets the previous frame's time plus its duration, as ffmpeg gives it when it makes the proxy."""
    args = [
        "ffprobe", "-v", "error", *INPUT_GUARD, "-threads", "0", "-select_streams", str(stream_index),
        "-show_entries", "frame=best_effort_timestamp,duration", "-of", "compact=p=0", "-i", str(path),
    ]
    res = _ffprobe(args, PACKETS_TIMEOUT, "frames")
    if res.returncode != 0:
        raise ProbeError(f"ffprobe could not decode the frames ({said(res.stderr)}). {DAMAGED_HINT}")
    pts: list[int] = []
    step = 0
    for line in res.stdout.splitlines():
        fields = dict(f.partition("=")[::2] for f in line.strip().split("|") if "=" in f)
        value, duration = fields.get("best_effort_timestamp", "N/A"), fields.get("duration", "N/A")
        if value != "N/A":
            pts.append(int(value))
        elif pts and step > 0:
            pts.append(pts[-1] + step)
        if duration != "N/A" and int(duration) > 0:
            step = int(duration)
        elif len(pts) >= 2:
            step = pts[-1] - pts[-2]
    pts.sort()
    return pts


def _clock(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def cut_off(data: dict, video_index: int, pts: list[int], time_base: Fraction) -> str | None:
    """Why the file breaks off before the end its own index promises, or None. MP4, MOV and MXF list every
    frame (nb_frames) and the stream length in the header; when a copy or a recording was interrupted, the
    header is whole but the data past the break is missing. A file counts as cut off when it holds fewer frames
    than listed and its video ends well before the listed length: a clip trimmed with an edit list also holds
    fewer frames than its table, but its video runs to the end. Formats without frame counts
    (transport streams, most MKV) are not checked."""
    stream = next((s for s in data.get("streams", []) if s.get("index") == video_index), {})
    listed = str(stream.get("nb_frames", ""))
    length = _float(stream.get("duration"))
    if not (listed.isdigit() and length and pts):
        return None
    end = float(pts[-1] * time_base) - (_float(stream.get("start_time")) or 0.0)
    if len(pts) >= int(listed) or end > length - max(1.0, 0.05 * length):
        return None
    return (f"the file is cut off: its video breaks off at {_clock(end)} of {_clock(length)} "
            f"({len(pts)} of {listed} frames), as after an interrupted copy or recording. "
            "Copy the file again from the card or the camera and run the command again")


def too_few_frames(pts: list[int]) -> str | None:
    """Why the frame rate can't be measured, or None: the timing analysis needs at least two video frames at
    different times. A still picture saved as a video or a damaged file has fewer."""
    if len(set(pts)) >= 2:
        return None
    return ("the video has fewer than two frames at different times, so its frame rate can't be measured. It is a "
            "still picture or a damaged file: check that it plays in a video player, copy it again if it doesn't, "
            "and run the command again")


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ratio(text: str | None) -> str | None:
    if not text or text in ("N/A", "0:1", "0:0"):
        return None
    return text


def _bit_depth(stream: dict) -> int:
    raw = stream.get("bits_per_raw_sample")
    if raw and str(raw).isdigit():
        return int(raw)
    pix = stream.get("pix_fmt", "")
    for depth in (16, 12, 10):
        if f"p{depth}" in pix:
            return depth
    return 8


@dataclass
class ProbeInfo:
    format_name: str
    duration: float
    format_start: float
    size: int | None
    bit_rate: int | None
    video_index: int
    codec: str
    profile: str | None
    pix_fmt: str | None
    bit_depth: int
    width: int
    height: int
    sar: str | None  # None means square pixels or not specified
    dar: str | None
    time_base: Fraction
    fps_declared: Fraction | None
    field_order: str | None
    color_transfer: str | None
    video_start: float  # timestamp of the first frame relative to the start of the file
    audio_streams: int
    subtitle_streams: int
    flags: list[str] = field(default_factory=list)
    rotation: int = 0  # display rotation from the stream's display matrix, degrees: 0, 90, 180 or 270

    @property
    def is_hdr(self) -> bool:
        return (self.color_transfer or "") in HDR_TRANSFERS

    @property
    def interlaced_by_header(self) -> bool:
        return (self.field_order or "") in INTERLACED_ORDERS

    @property
    def square_pixels(self) -> bool:
        if self.sar is None:
            return True
        a, b = self.sar.split(":")
        return int(a) == int(b)


def _rotation(stream: dict) -> int:
    """Display rotation of the stream, 0, 90, 180 or 270 degrees: phones store a portrait video as a landscape
    frame with a display matrix that turns it on playback."""
    for side in stream.get("side_data_list") or []:
        if "rotation" in side:
            try:
                return round(float(side["rotation"])) % 360
            except (TypeError, ValueError):
                return 0
    return 0


def _flip(ratio: str | None) -> str | None:
    if ratio is None or ":" not in ratio:
        return ratio
    a, b = ratio.split(":", 1)
    return f"{b}:{a}"


def parse_probe(data: dict) -> ProbeInfo:
    """Picks the main video stream (not cover art) and collects the needed fields."""
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    video = [
        s for s in streams
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
    ]
    if not video:
        raise ProbeError("the file has no video, only sound or other data, so there is nothing to cut. Move it out of "
                         "the films folder and delete its row in films.csv")
    v = video[0]
    flags = []
    if len(video) > 1:
        flags.append("several_video_streams")

    fmt_start = _float(fmt.get("start_time")) or 0.0
    v_start = _float(v.get("start_time"))
    duration = _float(fmt.get("duration")) or _float(v.get("duration"))
    if duration is None:
        raise ProbeError(f"the file doesn't say how long it is. {DAMAGED_HINT}")
    time_base = Fraction(v.get("time_base", "1/90000"))

    count = lambda kind: sum(1 for s in streams if s.get("codec_type") == kind)  # noqa: E731
    # Sizes are those of the frame on screen. ffmpeg turns the picture by the display matrix when it decodes
    # (the proxy, the export), so the black bar box and the frame shape are measured on the turned frame and
    # must be compared with the turned size.
    rotation = _rotation(v)
    width, height = int(v["width"]), int(v["height"])
    sar, dar = _ratio(v.get("sample_aspect_ratio")), _ratio(v.get("display_aspect_ratio"))
    if rotation in (90, 270):
        width, height, sar, dar = height, width, _flip(sar), _flip(dar)
    return ProbeInfo(
        format_name=fmt.get("format_name", ""),
        duration=duration,
        format_start=fmt_start,
        size=int(fmt["size"]) if str(fmt.get("size", "")).isdigit() else None,
        bit_rate=int(fmt["bit_rate"]) if str(fmt.get("bit_rate", "")).isdigit() else None,
        video_index=int(v["index"]),
        codec=v.get("codec_name", "?"),
        profile=v.get("profile"),
        pix_fmt=v.get("pix_fmt"),
        bit_depth=_bit_depth(v),
        width=width,
        height=height,
        sar=sar,
        dar=dar,
        time_base=time_base,
        fps_declared=parse_rate(v.get("r_frame_rate")),
        field_order=v.get("field_order"),
        color_transfer=v.get("color_transfer"),
        video_start=(v_start - fmt_start) if v_start is not None else 0.0,
        audio_streams=count("audio"),
        subtitle_streams=count("subtitle"),
        flags=flags,
        rotation=rotation,
    )


def premiere_compatible(info: ProbeInfo) -> tuple[bool, str]:
    """Whether Premiere opens the file as is, and if not, why."""
    containers = set(info.format_name.split(","))
    if not containers & PREMIERE_CONTAINERS:
        return False, f"Premiere does not open the {info.format_name} container"
    if info.codec not in PREMIERE_CODECS:
        return False, f"Premiere does not always open the {info.codec} codec"
    if info.codec == "h264" and info.bit_depth > 8:
        return False, "Premiere does not decode H.264 above 8 bit"
    if info.codec == "h264" and info.pix_fmt and "444" in info.pix_fmt:
        return False, "Premiere does not decode H.264 4:4:4"
    return True, "yes"
