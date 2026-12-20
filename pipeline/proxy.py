"""Proxy: a light copy of the film for preview, cutting and thumbnails.

360 pixels high, H.264, no audio or subtitles, square pixels, a keyframe
every second, fast start. Frame timestamps are the original's, counted from the
container start; no frame is added or dropped.
"""

from __future__ import annotations

import errno
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from server import hdr

from .probe import ProbeInfo, read_video_pts, remake_hint

PROXY_HEIGHT = 360
KEYFRAME_SECONDS = 1
# Every Nth frame of the original goes to cropdetect and idet. cropdetect passes over the first two it gets, and
# the bars need five measured frames (pipeline/analyze.py), so a clip with fewer than SAMPLES_NEEDED such frames is
# sampled more densely for the bars: SHORT_SAMPLES of its frames or a few more.
SAMPLE_EVERY = 24
SAMPLES_NEEDED = 7
SHORT_SAMPLES = 24

log = logging.getLogger("pipeline")


def sample_step(frames: int) -> int:
    """Which frames of a film with this many are looked at for black bars: every Nth."""
    if frames > (SAMPLES_NEEDED - 1) * SAMPLE_EVERY:
        return SAMPLE_EVERY
    return max(1, frames // SHORT_SAMPLES)


def build_filter(info: ProbeInfo, meta_file: Path, hdr_lut: Path | None = None, every: int = SAMPLE_EVERY) -> str:
    """Filter graph: one branch to the proxy, the other looks for bars and combing on a sample of frames, every Nth.
    A short clip, sampled more densely, is looked at for bars only: the combing verdict needs more of a film than it
    has (pipeline/analyze.py, Interlace), and neighbouring frames of one scene would repeat one wrong guess.
    hdr_lut: for an HDR film, the LUT that brings it to ordinary BT.709 (server/hdr.py): thumbnails and vectors
    come from the proxy, and without the conversion its colours are dull and dark."""
    deint = "yadif=mode=send_frame:deint=interlaced," if info.interlaced_by_header else ""
    combing = "idet," if every == SAMPLE_EVERY else ""
    # dar accounts for non-square pixels: the width follows the frame shape on screen.
    size = f"w='trunc({PROXY_HEIGHT}*dar/2)*2':h={PROXY_HEIGHT}:flags=bicubic"
    if hdr_lut is not None:
        scale = f"{hdr.to_bt709(hdr_lut, size)},scale=out_color_matrix=bt709:out_range=tv,setsar=1,format=yuv420p"
    else:
        scale = f"scale={size},setsar=1,format=yuv420p"
    # The file path is escaped for the filter option and again for the graph (hdr.escape): a quote, colon,
    # comma or bracket in the data folder's path would otherwise end the option or the filter early.
    return (
        f"[0:{info.video_index}]split[a][b];"
        f"[a]{deint}{scale}[out];"
        f"[b]select='not(mod(n\\,{every}))',{combing}cropdetect=reset=1,"
        f"metadata=print:file={hdr.escape(meta_file)},nullsink"
    )


def track_timescale(time_base: Fraction) -> int:
    return time_base.denominator if time_base.numerator == 1 else 90000


def build_args(src: Path, dst: Path, info: ProbeInfo, meta_file: Path, hdr_lut: Path | None = None,
               every: int = SAMPLE_EVERY) -> list[str]:
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error",
        "-progress", "pipe:1", "-stats_period", "5",
        # The film is read only as a file, without network access: a film from the internet is an untrusted file.
        "-protocol_whitelist", "file",
        # Frame times stay as in the file and are moved back by the container start below, so the proxy
        # runs on film time (from the container start) in every format. Without -copyts ffmpeg counts
        # from the first video frame in transport streams (.ts, .mts), where the audio often starts
        # first, and from the container start in .mp4 and .mov.
        "-copyts",
        "-i", str(src),
        "-filter_complex", build_filter(info, meta_file, hdr_lut, every),
        "-map", "[out]",
        "-an", "-sn", "-dn",
        "-map_metadata", "-1", "-map_chapters", "-1",
        # Frame timestamps as in the original: no frames added or dropped,
        # in the same time unit.
        "-fps_mode", "passthrough",
        "-enc_time_base:v", "demux",
        "-video_track_timescale", str(track_timescale(info.time_base)),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-force_key_frames", f"expr:gte(t,n_forced*{KEYFRAME_SECONDS})",
        # The picture of an HDR film is converted to BT.709 in the filter (build_filter); the file says so.
        *(["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"] if info.is_hdr else []),
        "-output_ts_offset", f"{-info.format_start:.6f}",
        "-movflags", "+faststart",
        "-f", "mp4", "-y", str(dst),
    ]


@dataclass
class TimeCheck:
    ok: bool
    message: str


def compare_times(original: list[float], proxy: list[float], tolerance: float = 1e-4) -> TimeCheck:
    """The proxy frame timestamps must match the original's one to one."""
    if len(original) != len(proxy):
        return TimeCheck(False, f"frame count differs: {len(original)} in the original, {len(proxy)} in the proxy")
    diff = max((abs(a - b) for a, b in zip(original, proxy)), default=0.0)
    ok = diff <= tolerance
    msg = "all frame timestamps match" if ok else f"timestamps differ by up to {diff * 1000:.2f} ms"
    return TimeCheck(ok, msg)


def film_times(path: Path, info: ProbeInfo) -> list[float]:
    """Frame timestamps in seconds from the start of the file (film time)."""
    tb = info.time_base
    return [float(p * tb) - info.format_start for p in read_video_pts(path, info.video_index)]


def proxy_times(path: Path) -> list[float]:
    """The video is the proxy's only stream. Its timestamps are already on the film's time scale:
    ffmpeg subtracts the original's start_time, and the proxy's own start_time is not subtracted."""
    from .probe import parse_probe, run_ffprobe

    pinfo = parse_probe(run_ffprobe(path))
    return [float(p * pinfo.time_base) for p in read_video_pts(path, pinfo.video_index)]


class ProxyError(RuntimeError):
    pass


def rejected_hint(src: Path, hdr_lut: Path | None = None) -> str:
    """What to do when the proxy's frame times don't match the original's: a fresh encode of the film has frames
    and times that agree. The copy goes outside the films folder, which the pipeline never writes to.
    hdr_lut: the film is HDR, and the copy is converted to ordinary Rec.709 with the same LUT as the proxy and the
    cut. An 8-bit H.264 copy can't carry HDR, and without the conversion its colours would come out wrong."""
    video: tuple[str, ...] = ()
    if hdr_lut is not None:
        video = ("-vf", f"{hdr.to_bt709(hdr_lut)},scale=out_color_matrix=bt709:out_range=tv",
                 "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709")
    return ("The file's frame times don't match the frames decoded from it: it is damaged, or it was cut or joined "
            f"without re-encoding. {remake_hint(src, video)}")


def make_proxy(src: Path, dst: Path, tmp_dir: Path, info: ProbeInfo, film_hash: str,
               original_times: list[float]) -> tuple[Path, TimeCheck, float]:
    """Writes the proxy to a temporary file, checks the frame timestamps, and only then
    renames it to dst. Returns the filter metadata file, the check and the run time."""
    if not film_hash:
        raise ValueError("empty film hash")
    part = tmp_dir / f"{film_hash}.part.mp4"
    meta = tmp_dir / f"{film_hash}.meta.txt"
    errfile = tmp_dir / f"{film_hash}.ffmpeg.txt"
    for stale in (part, meta, errfile):
        stale.unlink(missing_ok=True)

    lut = hdr.lut_file(info.color_transfer, tmp_dir / "luts") if info.is_hdr else None
    args = build_args(src, part, info, meta, lut, sample_step(len(original_times)))
    log.info("ffmpeg %s", args)
    started = time.monotonic()
    with open(errfile, "w") as err:
        code = _run_with_progress(args, err, info.duration, film_hash, started)
    stderr = errfile.read_text(errors="replace")
    errfile.unlink(missing_ok=True)
    elapsed = time.monotonic() - started
    if stderr.strip():
        log.warning("ffmpeg stderr %s: %s", film_hash[:8], stderr.strip()[:2000])
    if code != 0:
        part.unlink(missing_ok=True)
        full = os.strerror(errno.ENOSPC)
        if full in stderr or code == 256 - errno.ENOSPC:    # ffmpeg ends with the code of the error that stopped it
            raise OSError(errno.ENOSPC, full, str(part))
        raise ProxyError(f"ffmpeg failed with code {code}: {stderr.strip()[:300]}")

    check = compare_times(original_times, proxy_times(part))
    log.info("%s: timestamp check: %s", film_hash[:8], check.message)
    if not check.ok:
        part.unlink(missing_ok=True)
        raise ProxyError(f"proxy rejected: {check.message}. {rejected_hint(src, lut)}")
    os.replace(part, dst)
    return meta, check, elapsed


def _run_with_progress(args: list[str], err, duration: float, film_hash: str,
                       started: float) -> int:
    """Runs ffmpeg and logs progress every 5%. stderr goes to a file
    so that heavy output doesn't block the process."""
    last_logged = -5
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=err, text=True)
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            if not line.startswith("out_time_us="):
                continue
            try:
                done = int(line.split("=", 1)[1]) / 1e6
            except ValueError:
                continue
            pct = int(100 * done / duration) if duration else 0
            if pct >= last_logged + 5:
                last_logged = pct - pct % 5
                log.info("%s: %d%% (%.0f s of film in %.0f s)", film_hash[:8], pct, done,
                         time.monotonic() - started)
        return proc.wait()
    finally:
        # Interrupted (Ctrl+C, an error): ffmpeg must not keep writing the file on its own.
        if proc.poll() is None:
            proc.kill()
            proc.wait()
