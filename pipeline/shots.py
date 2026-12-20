"""Shots from cuts: time, frames, thumbnail moments, suspicious shots.

There is no video and no database here, only calculations. A cut is the sequence number of the frame
in the proxy stream where a new shot starts. The shot time comes from the
real timestamp of that frame; the frame number is computed on the fps grid (see timing.py).
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, replace
from fractions import Fraction

from .timing import frame_index_at, frame_number

THUMB_POSITIONS = (0.15, 0.50, 0.85)
SHORT_SHOT = 0.4  # seconds: a shot shorter than this is suspicious (false cut, flash)
LONG_SHOT = 60.0  # seconds: a shot longer than this is suspicious (missed cut)


@dataclass(frozen=True)
class Shot:
    shot_no: int
    first_index: int  # sequence number of the first frame in the proxy stream
    end_index: int  # first frame of the next shot (not part of the shot)
    start_time: float
    end_time: float
    start_frame: int  # frame number on the fps grid
    end_frame: int  # not part of the shot, equals start_frame of the next one
    is_black: bool = False  # a black gap between shots, not a shot
    is_transition: bool = False  # a dissolve between shots, not a shot
    source: str = ""  # where the leading boundary came from: the values are under cut_source in pipeline/db.py
    tn_score: float | None = None  # TransNetV2 probability at the start of the shot or inside the dissolve

    @property
    def is_shot(self) -> bool:
        return not (self.is_black or self.is_transition)

    @property
    def frame_count(self) -> int:
        return self.end_index - self.first_index

    @property
    def duration(self) -> float:
        return self.end_time - self.start_time


def film_end(times: list[float], fps: Fraction) -> float:
    """End of the last frame: its timestamp plus the frame duration on the grid."""
    return float(times[-1]) + float(1 / fps)


def build_shots(cuts: list[int], times: list[float], fps: Fraction,
                gaps: list[tuple[int, int]] = ()) -> list[Shot]:
    """Shots in sequence, without gaps or overlaps, from the first frame to the end of the last one.
    gaps are black gaps (first frame, the one after the last); their edges
    must be among cuts; such pieces are marked is_black."""
    n = len(times)
    if n == 0:
        return []
    bounds = [0, *sorted({c for c in cuts if 0 < c < n}), n]
    black = set(gaps)
    end = film_end(times, fps)
    shots = []
    for no, (a, b) in enumerate(zip(bounds, bounds[1:])):
        t0 = float(times[a])
        t1 = float(times[b]) if b < n else end
        shots.append(Shot(no, a, b, t0, t1, frame_number(t0, fps), frame_number(t1, fps),
                          (a, b) in black))
    return shots


def build_pieces(pieces, times: list[float], fps: Fraction) -> list[Shot]:
    """Shots, black gaps and dissolves from the layout (transitions.Piece)."""
    gaps = [(p.first, p.end) for p in pieces if p.kind == "black"]
    trans = {(p.first, p.end) for p in pieces if p.kind == "transition"}
    source = {p.first: p.source for p in pieces}
    shots = build_shots([p.first for p in pieces], times, fps, gaps)
    return [replace(s, is_transition=(s.first_index, s.end_index) in trans,
                    source=source.get(s.first_index, "")) for s in shots]


def thumb_indices(shot: Shot, times: list[float], black=None) -> list[int]:
    """Frames for thumbnails: the ones shown at 15%, 50% and 85% of the shot duration.
    In a short shot the moments can fall on the same frame. If a frame is
    black (black is a mask by sequence number), the nearest non-black frame
    of the same shot is taken."""
    out = []
    for p in THUMB_POSITIONS:
        t = shot.start_time + p * shot.duration
        i = frame_index_at(t, times)
        i = min(max(i, shot.first_index), shot.end_index - 1)
        if black is not None and shot.is_shot and black[i]:
            i = _nearest_not_black(i, shot, black)
        out.append(i)
    return out


def _nearest_not_black(i: int, shot: Shot, black) -> int:
    for d in range(1, shot.frame_count):
        for j in (i - d, i + d):
            if shot.first_index <= j < shot.end_index and not black[j]:
                return j
    return i


def suspicious(shots: list[Shot], short: float = SHORT_SHOT, long: float = LONG_SHOT
               ) -> tuple[list[Shot], list[Shot]]:
    """Shots shorter than short and longer than long seconds."""
    eps = 1e-6  # the length is a difference of timestamps; an exact 0.4 s must not become shorter
    real = [s for s in shots if s.is_shot]
    return ([s for s in real if s.duration < short - eps], [s for s in real if s.duration > long + eps])


def summary(shots: list[Shot]) -> dict:
    """Number and lengths of shots without black gaps and dissolves."""
    d = [s.duration for s in shots if s.is_shot]
    if not d:
        return dict(count=0, mean=0.0, median=0.0, min=0.0, max=0.0)
    return dict(count=len(d), mean=statistics.fmean(d), median=statistics.median(d),
                min=min(d), max=max(d))


def count(n: int, what: str) -> str:
    """"1 shot", "5 shots"."""
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def shots_word(n: int) -> str:
    return count(n, "shot")
