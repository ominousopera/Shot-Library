"""Labels for source file quirks in the cut reports (pipeline/shots_report.py)."""

from __future__ import annotations

FLAG_TEXT = {
    "timestamp_jitter": "frame timestamps are uneven but lie on the grid, frame numbers from the formula are exact",
    "vfr": "variable frame rate, frame numbers from the formula are not exact",
    "timestamp_drift": "frame timestamps drift slowly off the even grid, frame numbers are still exact",
    "fps_declared_wrong": "the declared frame rate doesn't match the real one",
    "video_starts_late": "the video starts later than the audio",
    "black_bars": "black bars",
    "interlaced": "interlaced",
    "interlace_suspected": "looks interlaced, although the file says progressive",
    "hdr": "HDR, thumbnails and exact cutting convert it to the standard range (BT.709)",
    "non_square_pixels": "non-square pixels",
    "subtitle_streams": "subtitles as separate streams",
    "low_bitrate": "low bitrate, cut shots will be soft",
    "several_video_streams": "several video streams, the first one is used",
}


def flag_text(flag: str) -> str:
    if flag.startswith("frames_missing:"):
        n = int(flag.split(":")[1])
        if n == 1:
            return "one frame is missing, usually the very start of the file"
        return f"frames missing: {n}"
    return FLAG_TEXT.get(flag, flag)
