"""Frame rate, variable frame rate and converting time to frames.

Film time in this project is a frame's presentation timestamp (pts) in seconds from the start
of the file, that is, pts minus the container's start_time. The proxy keeps the same timestamps,
so the time in the original and in the proxy is the same.

A frame number is a position on the grid of a constant frame rate fps, as in an editing app:
the frame with timestamp t sits at position round(t * fps). The frame's sequence number in the
stream can differ if the file has missing frames.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from fractions import Fraction

STANDARD_RATES = [
    Fraction(n)
    for n in (
        "12", "15", "16", "18", "20000/1001", "20", "24000/1001", "24", "25",
        "30000/1001", "30", "48", "50", "60000/1001", "60", "120",
    )
]

# Relative difference up to which a measured frame rate is taken for a standard or the declared one.
SNAP_TOLERANCE = 0.002
# Difference between the declared and the measured frame rate above which the declared one is not trusted.
DECLARED_MISMATCH = 0.01
# Deviation of a frame's duration from the nominal one that counts as irregular.
IRREGULAR_DELTA = 0.01
# Share of irregular intervals above which the file is marked as variable frame rate.
IRREGULAR_SHARE = 0.001
# Deviation from the grid, in frames, up to which the frame number from the formula is exact.
# Rounding goes wrong only from half a frame; this leaves a margin.
GRID_EXACT = 0.4
# Share of one-frame intervals at the declared rate for it to count as the capture rate (nominal_rate).
ONE_FRAME_SHARE = 0.25
# Changes when the timestamp analysis changes: records of an older version are recomputed.
ANALYSIS_VERSION = 2


def parse_rate(text: str | None) -> Fraction | None:
    """'24000/1001' -> Fraction. Empty and zero values -> None."""
    if not text or text in ("N/A", "0/0"):
        return None
    try:
        value = Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None
    return value if value > 0 else None


def snap_rate(rate: float, tolerance: float = SNAP_TOLERANCE) -> Fraction:
    """The nearest standard frame rate if it is within tolerance, otherwise as is."""
    best = min(STANDARD_RATES, key=lambda r: abs(float(r) - rate))
    if abs(float(best) - rate) / rate <= tolerance:
        return best
    return Fraction(rate).limit_denominator(1001)


def exact_on(pts: list[int], time_base: Fraction, rate: Fraction) -> bool:
    """Every frame has its own position on the grid of rate, less than GRID_EXACT frame away from it."""
    slots: set[int] = set()
    for p in pts:
        x = p * time_base * rate
        slot = round(x)
        if slot in slots or abs(float(x) - slot) >= GRID_EXACT:
            return False
        slots.add(slot)
    return True


def one_frame_share(pts: list[int], time_base: Fraction, rate: Fraction) -> float:
    """Share of frame intervals equal to one frame of rate (within a quarter of a frame). A phone that drops
    frames keeps most of them one frame apart; a 24 fps film declared as 120 has every interval five frames."""
    step = 1 / (rate * time_base)
    deltas = [b - a for a, b in zip(pts, pts[1:])]
    return sum(1 for d in deltas if abs(d - step) < step / 4) / max(len(deltas), 1)


def evenly_spaced(pts: list[int], step: Fraction) -> bool:
    """Every frame is where an even step (in ticks of the container's clock) from the first one puts it, to within
    one tick: no frame is missing and the rate doesn't change."""
    num, den = step.numerator, step.denominator
    return all(abs((p - pts[0]) * den - i * num) <= den for i, p in enumerate(pts))


def nominal_rate(pts: list[int], time_base: Fraction, fps_avg: float, snapped: Fraction,
                 declared: Fraction | None) -> Fraction | None:
    """Capture rate of a file with frames missing: a phone drops frames in low light, and the average rate
    (a 30 fps clip can average well under 30) is no rate of the recording. None: the snapped average is the grid.
    - The average is no standard rate, but the frames are evenly spaced (1, 10 or 12.5 fps: a timelapse, a screen
      or a security camera recording): the average is the rate of the recording, or the declared rate if only that
      one is exact. Not if a standard rate would give the same times: the average of a clip of a few frames is off
      by the rounding of the container's clock.
    - The average is no standard rate: the lowest standard rate above it on which every frame has its own
      grid position (exact_on).
    - The average happens to be near a standard rate, but frames collide on its grid: the declared rate, if it
      is a standard rate clearly above the average, every frame has its own position on it, and at least
      ONE_FRAME_SHARE of the intervals are one of its frames (the recording ran at that rate)."""
    if snapped not in STANDARD_RATES:
        if evenly_spaced(pts, Fraction(pts[-1] - pts[0], len(pts) - 1)) and not any(
                evenly_spaced(pts, 1 / (r * time_base)) for r in STANDARD_RATES):
            near = declared if declared and abs(float(declared) - fps_avg) / fps_avg <= SNAP_TOLERANCE else None
            # Counted from the first frame: in a transport stream it doesn't stand at a whole frame from zero.
            steps = [p - pts[0] for p in pts]
            for rate in (snapped, near):
                if rate and exact_on(steps, time_base, rate):
                    return rate
        return next((r for r in STANDARD_RATES if float(r) >= fps_avg * 0.999 and exact_on(pts, time_base, r)), None)
    if (declared in STANDARD_RATES and float(declared) > fps_avg * (1 + DECLARED_MISMATCH)
            and one_frame_share(pts, time_base, declared) >= ONE_FRAME_SHARE
            and not exact_on(pts, time_base, snapped) and exact_on(pts, time_base, declared)):
        return declared
    return None


def format_rate(rate: Fraction | None) -> str:
    if rate is None:
        return "?"
    return f"{float(rate):.3f}".rstrip("0").rstrip(".")


@dataclass
class FrameTiming:
    frame_count: int
    fps: Fraction  # grid frame rate used for frame numbers
    fps_avg: float  # measured average frame rate
    fps_declared: Fraction | None
    declared_mismatch: bool  # the declared frame rate doesn't match the real one
    irregular_share: float  # share of intervals that differ from the nominal one by more than 1%
    grid_error_ms: float  # largest deviation of a timestamp from the fps grid
    slot_collisions: int  # two frames fell on the same grid position
    slot_gaps: int  # grid positions without a frame (missing frames)
    first_time: float  # timestamp of the first frame, seconds

    @property
    def exact_frames(self) -> bool:
        """Frame numbers from the formula round(t * fps) are exact: every frame is at its own
        grid position and is less than 0.4 frame away from it."""
        return self.slot_collisions == 0 and self.grid_error_ms < GRID_EXACT * 1000 / float(self.fps)

    @property
    def is_vfr(self) -> bool:
        return (
            self.declared_mismatch
            or self.irregular_share > IRREGULAR_SHARE
            or not self.exact_frames
        )

    @property
    def sparse(self) -> bool:
        """Frames are missing from the grid throughout: the grid is the capture rate (nominal_rate), and the
        file has noticeably fewer frames than slots."""
        return self.fps_avg < float(self.fps) * 0.99

    @property
    def vfr_kind(self) -> str:
        """cfr: even; jitter: timestamps are uneven, but the frame numbers from the formula are exact;
        vfr: real variable frame rate: frame numbers must come from the real timestamps, or frames are
        missing from the capture-rate grid."""
        if not self.is_vfr:
            return "cfr"
        return "jitter" if self.exact_frames and not self.sparse else "vfr"

    @property
    def drifts(self) -> bool:
        """Timestamps deviate from the grid by more than a quarter of a frame, yet the numbers are exact."""
        return self.exact_frames and self.grid_error_ms > 250 / float(self.fps)

    def to_json(self) -> dict:
        d = {k: getattr(self, k) for k in self.__dataclass_fields__}
        d["fps"] = str(self.fps)
        d["fps_declared"] = str(self.fps_declared) if self.fps_declared else None
        d.update(version=ANALYSIS_VERSION, is_vfr=self.is_vfr, vfr_kind=self.vfr_kind)
        return d

    @classmethod
    def from_json(cls, d: dict) -> "FrameTiming":
        kw = {k: d[k] for k in cls.__dataclass_fields__}
        kw["fps"] = Fraction(d["fps"])
        kw["fps_declared"] = Fraction(d["fps_declared"]) if d["fps_declared"] else None
        return cls(**kw)


def analyze_frame_times(
    pts: list[int], time_base: Fraction, declared: Fraction | None
) -> FrameTiming:
    """Parses the frame timestamps of a video stream (in time_base units, sorted)."""
    pts = sorted(pts)
    if len(pts) < 2 or pts[-1] == pts[0]:
        raise ValueError("too few frames at different times to measure the frame rate")
    span = (pts[-1] - pts[0]) * time_base
    fps_avg = (len(pts) - 1) / float(span)
    fps = snap_rate(fps_avg)
    # Frames missing throughout (a phone): the grid is the capture rate, so no frame shares a position.
    fps = nominal_rate(pts, time_base, fps_avg, fps, declared) or fps

    nominal = 1 / (fps * time_base)  # frame duration in ticks
    nominal_f = float(nominal)
    deltas = [b - a for a, b in zip(pts, pts[1:])]
    irregular = sum(1 for d in deltas if abs(d - nominal_f) / nominal_f > IRREGULAR_DELTA)

    slots: set[int] = set()
    collisions = 0
    grid_error = 0.0
    for p in pts:
        x = p * time_base * fps
        slot = round(x)
        grid_error = max(grid_error, abs(float(x) - slot))
        if slot in slots:
            collisions += 1
        slots.add(slot)
    gaps = (max(slots) - min(slots) + 1) - len(slots)

    mismatch = declared is not None and abs(float(declared) - fps_avg) / fps_avg > DECLARED_MISMATCH
    return FrameTiming(
        frame_count=len(pts),
        fps=fps,
        fps_avg=fps_avg,
        fps_declared=declared,
        declared_mismatch=mismatch,
        irregular_share=irregular / len(deltas),
        grid_error_ms=grid_error / float(fps) * 1000,
        slot_collisions=collisions,
        slot_gaps=gaps,
        first_time=float(pts[0] * time_base),
    )


def frame_number(t: float, fps: Fraction) -> int:
    """Grid frame number for the frame timestamp t (start of the frame). Timestamps jitter slightly,
    hence rounding rather than dropping the fraction."""
    return round(t * fps)


def frame_index_at(t: float, times: list[float]) -> int:
    """Sequence number of the frame shown at moment t, from the real timestamps.
    Works for variable frame rate too. times are sorted."""
    i = bisect.bisect_right(times, t + 1e-6) - 1
    return max(i, 0)
