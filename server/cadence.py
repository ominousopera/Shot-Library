"""The actual frame rate of a film, found from the picture, and its pattern of repeated frames.

Some files are stored at a higher rate than the real one: the film was shot at 24 or 25 frames
per second, the file has 30 or 60, and the extra slots hold repeats of adjacent frames.
Timestamps say nothing here (they are even); only the picture shows it.

Model. Grid slot i of the file (i = frame timestamp * file fps, as in export.py) shows
film frame number floor((i - phase) * q), where q = real_fps / fps < 1. Slot i starts a
new frame if this number is greater than for i - 1; the other slots are repeats. Every
frame rate conversion without frame blending works this way (ffmpeg fps, telecine without
fields). Rate and phase are shared by the whole film: this is checked on pieces across the film.

How it is found. Pieces across the film give the difference of each frame from the previous one
(luma, downscaled frame). A repeat differs from the previous frame only by compression noise;
a real frame differs by motion or at least by grain. For each candidate rate and phase the code
measures how much larger the difference is at "new" slots than at "repeats"
(in log, mean per class). The pair with the largest sum over the pieces wins. Then it checks
that the pieces with a clear picture give the same phase on their own. A static or black piece
does not decide the phase: its share of the sum is small, and it takes no part in the check.
Repeats that are part of the film itself (slow motion by repeated frames, newsreel footage
at 12 or 16 frames) are left alone: the model removes only repeats from frame rate
conversion, which follow an even pattern through the whole film.

The module is shared by the server (export) and the pipeline (writing the rate in the prepare step).
Dependencies: numpy and ffmpeg.
"""

from __future__ import annotations

import math
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import numpy as np

W, H = 320, 180                 # frame size for the difference
EPS = 0.02                      # added before the log: compression noise in repeats is typically 0.0–0.6
WINDOWS = 16                    # pieces across the film
WINDOW_SECONDS = 4.0
MIN_SEPARATION = 0.8            # a piece is clear if the class difference of its best phase is larger
MIN_AGREE = 0.9                 # share of clear pieces that must give the same phase
MIN_CLEAR = 4                   # how many clear pieces are needed to trust the pattern
STILL_FLOOR = 0.3               # a frame difference below this is a still picture
STILL_REACH = 2                 # how many slots on each side are looked at for movement

STANDARD = [Fraction(12), Fraction(15), Fraction(16), Fraction(18), Fraction(20), Fraction(24000, 1001),
            Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30), Fraction(48), Fraction(50)]


# Most phases a candidate rate may have (the denominator of real / fps). Standard file rates give up to 20000
# (119.88 fps from 18); an odd file rate such as 28571/1000 gives millions, and the [phase, slot] masks of
# window_scores would then need tens of GB. Such a file isn't a standard rate stretched by repeats anyway.
MAX_PHASES = 20000


def candidates(fps: Fraction) -> list[Fraction]:
    """Rates that could have been stretched to fps: standard ones below it whose pattern has at most MAX_PHASES
    phases."""
    return [r for r in STANDARD if r < fps * Fraction(99, 100) and (r / fps).denominator <= MAX_PHASES]


@dataclass(frozen=True)
class Cadence:
    """Repeat pattern of a film. fps is the rate of the file grid, real_fps the actual one."""
    fps: Fraction
    real_fps: Fraction
    phase: float                # in file grid slots

    @property
    def q(self) -> Fraction:
        return self.real_fps / self.fps

    @property
    def k2(self) -> int:
        """2k + 1, where phase = (k + 1/2) / num: the phase is always in the middle of a lattice interval."""
        return int(round(self.phase * self.q.numerator * 2))

    def frame_of(self, slots: np.ndarray) -> np.ndarray:
        """Number of the film frame shown at a grid slot (integer arithmetic)."""
        s = np.asarray(slots, dtype=np.int64)
        return np.floor_divide(2 * s * self.q.numerator - self.k2, 2 * self.q.denominator)

    def is_new(self, slots: np.ndarray) -> np.ndarray:
        s = np.asarray(slots, dtype=np.int64)
        return self.frame_of(s) > self.frame_of(s - 1)

    def kept(self, lo: int, hi: int) -> np.ndarray:
        """Slots lo .. hi-1 that stay in the file: the first slot of the piece and the starts
        of new frames. If the piece starts on a repeat, its frame is not in the file yet,
        so the first slot is always kept."""
        s = np.arange(lo, hi, dtype=np.int64)
        if len(s) == 0:
            return s
        keep = self.is_new(s)
        keep[0] = True
        return s[keep]

    def pattern(self, n: int = 12) -> str:
        """Pattern: how many slots each frame takes, "3-2-2-3-2" for 25 in 60."""
        starts = self.kept(0, int(math.ceil(n / float(self.q))) * 4 + 10)
        starts = starts[self.is_new(starts)]
        gaps = np.diff(starts)[:n]
        return "-".join(str(int(g)) for g in gaps)

    def to_json(self) -> dict:
        return {"fps": f"{self.fps.numerator}/{self.fps.denominator}",
                "real_fps": f"{self.real_fps.numerator}/{self.real_fps.denominator}",
                "phase": round(self.phase, 9), "pattern": self.pattern()}

    @classmethod
    def from_json(cls, d: dict | None) -> "Cadence | None":
        if not d or not d.get("real_fps"):
            return None
        return cls(Fraction(d["fps"]), Fraction(d["real_fps"]), float(d["phase"]))


# --- measuring ----------------------------------------------------------------------------

@dataclass
class Window:
    start_slot: int             # slot of the piece's first frame
    d: np.ndarray               # d[j]: difference of frame j+1 from frame j
    t: float = 0.0

    @property
    def slots(self) -> np.ndarray:
        """Slots of the frames that have a difference from the previous one."""
        return np.arange(len(self.d), dtype=np.int64) + self.start_slot + 1


def read_window(src: Path, fps: Fraction, start_slot: int, seconds: float, ffmpeg: str = "ffmpeg") -> Window:
    """Frames from slot start_slot on the fps grid, downscaled and in luma. The window starts half a slot before
    the first frame, and the fps filter counts the grid from the first frame in it; an exact cut reads through
    export.window_reader, on the film's own grid.
    Decoding is in software: on a Mac it is several times faster than VideoToolbox here."""
    t = (start_slot - 0.5) / float(fps)
    rate = f"{fps.numerator}/{fps.denominator}"
    tail = f"fps={rate}:round=near,scale={W}:{H}:flags=area,format=gray"
    # Decoding starts SEEK_PREROLL earlier and the trim filter drops the frames before the window: an MP4
    # without an edit list is sought by decode time, and a seek right to the window can land past its first
    # frame (server/export.py, exact_args).
    at = max(t - SEEK_PREROLL, 0.0)
    args = [ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-ss", f"{at:.6f}", "-t", f"{seconds + t - at:.6f}",
            "-i", str(src), "-an", "-sn", "-dn",
            "-vf", f"trim=start={max(t - at, 0.0):.6f},setpts=PTS-STARTPTS,{tail}", "-f", "rawvideo", "-"]
    code, err, d = _frame_diffs(args, READ_TIMEOUT)
    if code != 0:
        raise RuntimeError(err[-300:])
    return Window(start_slot, d, t)


READ_TIMEOUT = 600.0            # limit for reading one window, s
SEEK_PREROLL = 1.0              # how far before the window decoding starts, s (read_window)
READ_CHUNK = 64                 # frames at a time: 64 × 320 × 180 in float32 is 15 MB


def _frame_diffs(args: list[str], timeout: float) -> tuple[int, str, np.ndarray]:
    """Runs ffmpeg with frames on stdout and computes the difference of adjacent frames in chunks of READ_CHUNK.
    A whole window in float32 with two copies would take gigabytes on a piece of a few tens of seconds. The
    result does not depend on the chunk size: the mean is computed for each frame separately."""
    import tempfile
    import threading

    size = W * H
    parts: list[np.ndarray] = []
    prev: np.ndarray | None = None
    with tempfile.TemporaryFile() as errf:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=errf)
        killed = threading.Event()

        def kill() -> None:
            killed.set()
            proc.kill()

        timer = threading.Timer(timeout, kill)
        timer.start()
        try:
            while True:
                buf = proc.stdout.read(size * READ_CHUNK)
                n = len(buf) // size
                if n:
                    f = np.frombuffer(buf, np.uint8, count=n * size).reshape(n, H, W).astype(np.float32)
                    if prev is not None:
                        f = np.concatenate([prev[None], f])
                    if len(f) > 1:
                        parts.append(np.abs(np.diff(f, axis=0)).mean(axis=(1, 2)))
                    prev = f[-1].copy()
                if len(buf) < size * READ_CHUNK:
                    break
            code = proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if killed.is_set():
            raise subprocess.TimeoutExpired(args, timeout)
        errf.seek(0)
        err = errf.read().decode(errors="replace")
    d = np.concatenate(parts) if parts else np.zeros(0, np.float32)
    return code, err, d


def lattice(fps: Fraction, real: Fraction) -> tuple[int, int, np.ndarray]:
    """All distinguishable phases. The pattern changes only when the phase crosses a point
    i - m / q, and such points lie on a lattice with a step of 1 / num slot (q = num / den).
    So there are exactly den phases, and the middle of each lattice interval gives its own pattern
    with the largest margin to the next one."""
    q = real / fps
    return q.numerator, q.denominator, (np.arange(q.denominator) + 0.5) / q.numerator


def new_mask(slots: np.ndarray, num: int, den: int, phases: np.ndarray) -> np.ndarray:
    """[phase, slot]: whether a new frame starts at the slot. Integer arithmetic, no rounding:
    floor((s - p) * num / den) with p * num = k + 1/2 equals floor((2 s num - 2k - 1) / (2 den))."""
    s = np.asarray(slots, dtype=np.int64)[None, :]
    k2 = np.round(phases * num * 2).astype(np.int64)[:, None]          # 2k + 1
    cur = np.floor_divide(2 * s * num - k2, 2 * den)
    prev = np.floor_divide(2 * (s - 1) * num - k2, 2 * den)
    return cur > prev


def moving(d: np.ndarray) -> np.ndarray:
    """Slots with movement on both sides: within STILL_REACH slots before and within STILL_REACH after, some
    difference reaches STILL_FLOOR. In a still picture (a title, black, a static shot without grain) every
    frame equals the previous one, repeat or not, so such slots say nothing about the pattern. A repeat inside
    movement has new frames on both sides."""
    n = len(d)
    pad = np.pad(np.asarray(d, dtype=np.float64), STILL_REACH)
    before = np.max([pad[STILL_REACH - j:STILL_REACH - j + n] for j in range(1, STILL_REACH + 1)], axis=0)
    after = np.max([pad[STILL_REACH + j:STILL_REACH + j + n] for j in range(1, STILL_REACH + 1)], axis=0)
    return (before >= STILL_FLOOR) & (after >= STILL_FLOOR)


# Cells of one [phase, slot] block in window_scores. A long exact cut scores the whole span at once, and
# MAX_PHASES phases times its slots would not fit in memory as one mask; blocks of rows keep the peak small.
BLOCK_CELLS = 2_000_000


def window_scores(w: Window, num: int, den: int, phases: np.ndarray, keep: np.ndarray | None = None) -> np.ndarray:
    """For each phase: mean log difference at "new" slots minus mean log difference at "repeats".
    keep: only these slots count (moving), the others are left out of both classes. Phases are scored in
    blocks of rows, so the memory stays the same for a 4-second window and a 300-second cut."""
    L = np.log(w.d.astype(np.float64) + EPS)[None, :]
    use = (np.ones(len(w.d), bool) if keep is None else keep)[None, :]
    step = max(1, BLOCK_CELLS // max(1, len(w.d)))
    out = []
    for i in range(0, len(phases), step):
        new = new_mask(w.slots, num, den, phases[i:i + step])
        rep = ~new & use
        new = new & use
        n_new = new.sum(axis=1)
        n_rep = rep.sum(axis=1)
        s_new = (L * new).sum(axis=1)
        s_rep = (L * rep).sum(axis=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            part = s_new / n_new - s_rep / n_rep
        part[(n_new == 0) | (n_rep == 0)] = -np.inf
        out.append(part)
    return np.concatenate(out) if out else np.zeros(0)


def best_phase(scores: np.ndarray) -> tuple[int, bool]:
    """Phase with the largest sum, and whether it is the only one (otherwise several phases are indistinguishable)."""
    k = int(np.argmax(scores))
    top = scores[k]
    ties = np.flatnonzero(scores >= top - 1e-9)
    return k, len(ties) == 1


@dataclass
class Detection:
    fps: Fraction
    cadence: Cadence | None         # None: no repeats or the pattern is unreliable
    verdict: str                    # repeats | none | unclear
    real_fps: Fraction | None
    phase: float | None
    windows: int
    clear: int                      # pieces with a clear picture
    agree: int                      # of them, how many gave the same phase
    separation: float               # median class difference over clear pieces
    ranking: list[tuple[str, float]] = field(default_factory=list)   # rate -> sum over pieces
    per_window: list[dict] = field(default_factory=list)
    seconds: float = 0.0
    same: int = 0                   # clear pieces whose best phase is the film phase
    phase_ok: bool = False          # one phase for the whole film; otherwise it drifts or shifts

    def summary(self) -> str:
        if self.verdict == "repeats":
            return (f"actual rate {float(self.real_fps):.3f}, file rate {float(self.fps):.3f}, pattern "
                    f"{self.cadence.pattern()}, rate agrees in {self.agree} of {self.clear} clear pieces, "
                    + ("one phase for the whole film" if self.phase_ok else
                       f"same phase in only {self.same} of {self.clear}: it drifts or shifts"))
        if self.verdict == "none":
            return "no repeats from frame rate conversion"
        return f"pattern unreliable: agrees in {self.agree} of {self.clear} clear pieces"

    def to_json(self) -> dict:
        return {"fps": str(self.fps), "verdict": self.verdict,
                "real_fps": str(self.real_fps) if self.real_fps else None,
                "phase": None if self.phase is None else round(self.phase, 6),
                "pattern": self.cadence.pattern() if self.cadence else None,
                "windows": self.windows, "clear": self.clear, "agree": self.agree, "same": self.same,
                "phase_ok": self.phase_ok,
                "separation": round(self.separation, 3), "ranking": self.ranking[:5],
                "per_window": self.per_window, "seconds": round(self.seconds, 1)}


def detect(src: Path, fps: Fraction, duration: float, video_start: float = 0.0, windows: int = WINDOWS,
           seconds: float = WINDOW_SECONDS, ffmpeg: str = "ffmpeg", read=None) -> Detection:
    """Actual rate and phase from pieces spread evenly across the film."""
    import time

    read = read or read_window
    t0 = time.monotonic()
    wins = []
    span = max(duration - video_start - seconds, seconds)
    for k in range(windows):
        t = video_start + span * (k + 0.5) / windows
        wins.append(read(src, fps, int(round(t * fps)), seconds, ffmpeg))
    wins = [w for w in wins if len(w.d) >= 10]
    det = analyze(wins, fps)
    det.seconds = time.monotonic() - t0
    return det


def analyze(wins: list[Window], fps: Fraction) -> Detection:
    """Decision from ready differences, kept apart from reading the frames."""
    best = None
    ranking = []
    fits = []
    for r in candidates(fps):
        num, den, phases = lattice(fps, r)
        per = [window_scores(w, num, den, phases) for w in wins]
        total = np.sum([np.where(np.isfinite(p), p, 0.0) for p in per], axis=0) if per else np.zeros(den)
        ranking.append((f"{r.numerator}/{r.denominator}", round(float(total.max()), 3)))
        fits.append((r, total, phases, per))
    if fits:
        top = max(float(f[1].max()) for f in fits)
        # On a short piece 24 and 23.976 cannot be told apart: among equal ones the rate with the simpler
        # pattern (fewer phases) wins. Over a whole film 23.976 gives a clearly larger sum when it is right.
        tied = [f for f in fits if float(f[1].max()) >= top - 1e-6 * max(1.0, abs(top))]
        best = min(tied, key=lambda f: (f[0] / fps).denominator)
    ranking.sort(key=lambda x: -x[1])
    if best is None or not wins:
        return Detection(fps, None, "none", None, None, len(wins), 0, 0, 0.0, ranking)
    r, total, phases, per = best
    k, unique = best_phase(total)
    phase = float(phases[k])
    # A piece is explained by this rate if its best phase for the piece is no worse than the best phase
    # of any other rate (24 and 23.976 cannot be told apart on one piece, hence the tolerance).
    best_any = [max(float(np.nanmax(np.where(np.isfinite(f[3][i]), f[3][i], np.nan))) for f in fits)
                for i in range(len(wins))]
    rows, seps, clear, agree, same = [], [], 0, 0, 0
    num, den = (r / fps).numerator, (r / fps).denominator
    for i, (w, p) in enumerate(zip(wins, per)):
        fin = np.where(np.isfinite(p), p, -1e9)
        own = int(np.argmax(fin))
        top = float(fin[own])
        # The same pattern must hold where the picture moves. A piece mixing a still picture with movement
        # can otherwise put its repeats into the still part, where every frame equals the previous one;
        # with a sparse pattern (one repeat in 25) and hundreds of phases one of them always fits.
        in_motion = float(window_scores(w, num, den, phases[own:own + 1], moving(w.d))[0])
        is_clear = top >= MIN_SEPARATION and in_motion >= MIN_SEPARATION
        ok = bool(top >= best_any[i] - 0.05)
        at_film = bool(fin[k] >= top - 0.01)      # the film phase is also the best for this piece
        rows.append({"t": round(w.t, 2), "phase": round(float(phases[own]), 5), "separation": round(top, 3),
                     "in_motion": round(in_motion, 3) if math.isfinite(in_motion) else None,
                     "at_film_phase": round(float(fin[k]), 3), "clear": bool(is_clear), "rate_ok": ok,
                     "same": at_film})
        if is_clear:
            clear += 1
            agree += ok
            same += at_film
            seps.append(top)
    separation = float(np.median(seps)) if seps else 0.0
    if clear < MIN_CLEAR:
        verdict = "none" if clear == 0 else "unclear"
    elif agree >= MIN_AGREE * clear and separation >= MIN_SEPARATION:
        verdict = "repeats"
    else:
        verdict = "unclear"
    phase_ok = verdict == "repeats" and same >= MIN_AGREE * clear and unique
    cad = Cadence(fps, r, phase) if verdict == "repeats" else None
    return Detection(fps, cad, verdict, r if cad else None, phase if cad else None, len(wins), clear, agree,
                     separation, ranking, rows, same=same, phase_ok=phase_ok)


# --- pattern for an export piece -------------------------------------------------------------
# Not every file keeps an even pattern. In some files the source timestamps were rounded, and
# where two source frames are almost equally far from a grid slot, the repeat jumps to the
# adjacent slot; besides, the phase slowly drifts and shifts in places. So in export the
# pattern serves as a guide, and the place of each repeat is chosen from the picture of the
# piece (with a margin around it):
#   1. the pattern phase is fitted over the whole piece that was read (as in detect);
#   2. dynamic programming chooses which slots are new, so that the frame difference
#      at new slots is larger than at repeats, under two limits: a source frame takes
#      no fewer and no more slots than the rate allows (1 or 2 slots for 24 in 30,
#      2 or 3 for 25 in 60), and the frame count does not move away from the pattern
#      by more than MAX_DRIFT frames. Where the picture says nothing (static shot,
#      black), the choice follows the pattern: matching it earns the bonus PRIOR.
#   3. While the number of chosen frames differs from the pattern, each slot costs
#      DRIFT_COST. A repeat that jumps to the adjacent slot puts the count off for one or two slots and
#      costs little, while an extra dropped frame would keep it off until the end of the piece.
#      This protects repeats that are part of the film itself (newsreel footage at 12 frames
#      inside a film): they stay in the file, and the length does not change.

CONTEXT_SECONDS = 2.0           # margin around the piece for fitting
WIDE_CONTEXT_SECONDS = 15.0     # used if the picture in the piece with its margin says nothing
MAX_DRIFT = 2                   # how many frames the choice may move away from the pattern
DRIFT_COST = 0.5                # cost per slot while the frame count differs from the pattern
PRIOR = 1.5                     # bonus for matching the pattern (log difference, per slot)


@dataclass(frozen=True)
class Plan:
    """What stays in the file: file grid slots lo .. hi-1, one per film frame."""
    fps: Fraction
    real_fps: Fraction
    lo: int
    hi: int
    k2: int                                  # 2k+1 of the pattern phase
    kept: tuple[int, ...]

    def pattern_new(self, slots: np.ndarray) -> np.ndarray:
        q = self.real_fps / self.fps
        s = np.asarray(slots, dtype=np.int64)
        f = lambda x: np.floor_divide(2 * x * q.numerator - self.k2, 2 * q.denominator)
        return f(s) > f(s - 1)

    def select_expr(self) -> str:
        """Expression for ffmpeg select: n is the frame number from 0 at slot lo after fps and trim.
        The pattern is one formula; departures from it are eq(n,…) corrections."""
        q = self.real_fps / self.fps
        num, den = q.numerator, q.denominator
        off = (self.lo - Fraction(self.k2, 2 * num)) % den
        cur = f"floor((n+{float(off):.9f})*{num}/{den})"
        prev = f"floor((n+{float(off - 1):.9f})*{num}/{den})"
        slots = np.arange(self.lo, self.hi, dtype=np.int64)
        pat = self.pattern_new(slots)
        pat[0] = True
        want = np.zeros(len(slots), bool)
        want[np.asarray(self.kept, dtype=np.int64) - self.lo] = True
        add = np.flatnonzero(want & ~pat)
        drop = np.flatnonzero(pat & ~want)
        expr = f"max(eq(n,0),gt({cur},{prev}))"
        expr += "".join(f"+eq(n,{int(n)})" for n in add)
        expr += "".join(f"-eq(n,{int(n)})" for n in drop)
        return expr

    def times(self) -> np.ndarray:
        """Time of each file frame in the original, from the start of the piece, s."""
        return (np.array(self.kept, dtype=np.float64) - self.lo) / float(self.fps)

    def audio_lead(self) -> float:
        """How far to shift the sound from the start of the piece so that file frame k (time k / real_fps)
        stands, on average, where it stood in the original."""
        k = np.arange(len(self.kept)) / float(self.real_fps)
        return float(np.mean(self.times() - k)) if self.kept else 0.0


def choose(d: np.ndarray, first_slot: int, fps: Fraction, real: Fraction, k2: int,
           sep_min: float = 0.3) -> np.ndarray:
    """Which slots first_slot .. first_slot+len(d)-1 are new. d[j] is the difference of slot
    first_slot + j from the previous one. When new and repeated slots of the pattern differ by less than
    sep_min (log scale), the pattern alone is the answer."""
    q = real / fps
    num, den = q.numerator, q.denominator
    n = len(d)
    s = np.arange(n, dtype=np.int64) + first_slot
    f = lambda x: np.floor_divide(2 * x * num - k2, 2 * den)
    pat = f(s) > f(s - 1)
    x = np.log(d.astype(np.float64) + EPS)
    if pat.all() or not pat.any():
        return pat
    mu_new, mu_rep = x[pat].mean(), x[~pat].mean()
    if mu_new - mu_rep < sep_min:
        return pat
    mid = (mu_new + mu_rep) / 2
    bonus = PRIOR
    e_new = (x - mid) + bonus * pat
    e_rep = (mid - x) + bonus * ~pat
    per = float(fps / real)                        # slots per frame, 2.4 for 25 in 60
    r_min = max(0, math.floor(per) - 1)            # repeats after a new frame, at least
    r_max = max(0, math.ceil(per) - 1)             # and at most
    D = MAX_DRIFT
    NEG = -1e18
    # state: (drift of the new-frame count from the pattern, how many repeats in a row before the slot)
    nd, nr = 2 * D + 1, r_max + 1
    score = np.full((nd, nr), NEG)
    # Start: drift 0, any number of repeats before the first slot.
    score[D, :] = 0.0
    back = np.zeros((n, nd, nr, 2), dtype=np.int16)
    for j in range(n):
        new = np.full((nd, nr), NEG)
        nb = np.zeros((nd, nr, 2), dtype=np.int16)
        inc = int(pat[j])
        for dv in range(nd):
            for rr in range(nr):
                v = score[dv, rr]
                if v <= NEG / 2:
                    continue
                # the slot is new: new count +1, drift += 1 - inc
                if rr >= r_min or j == 0:
                    d2 = dv + 1 - inc
                    if 0 <= d2 < nd:
                        val = v + e_new[j] - DRIFT_COST * abs(d2 - D)
                        if val > new[d2, 0]:
                            new[d2, 0] = val
                            nb[d2, 0] = (dv, rr)
                # the slot is a repeat: drift -= inc
                if rr + 1 < nr:
                    d2 = dv - inc
                    if 0 <= d2 < nd:
                        val = v + e_rep[j] - DRIFT_COST * abs(d2 - D)
                        if val > new[d2, rr + 1]:
                            new[d2, rr + 1] = val
                            nb[d2, rr + 1] = (dv, rr)
        score = new
        back[j] = nb
    dv, rr = np.unravel_index(int(np.argmax(score)), score.shape)
    out = np.zeros(n, bool)
    for j in range(n - 1, -1, -1):
        out[j] = rr == 0
        dv, rr = back[j, dv, rr]
    return out


TIE = 0.1                       # phases scoring less than this below the best count as equal


def fit_phase(d: np.ndarray, first_slot: int, fps: Fraction, real: Fraction,
              prefer: float | None = None) -> tuple[int, float]:
    """Best pattern phase (2k+1) for differences d and its class difference. prefer: the film phase;
    if it is among the nearly equal best ones, it is used. This happens when the film itself has frames
    in pairs (newsreel at 12 frames in 24): then a conversion repeat cannot be told from the film's own
    repeat by the picture of the piece, while the film phase is known from the rest of the film."""
    num, den, phases = lattice(fps, real)
    sc = window_scores(Window(first_slot - 1, d), num, den, phases)
    sc = np.where(np.isfinite(sc), sc, -1e9)
    k = int(np.argmax(sc))
    if prefer is not None:
        kp = int(round(prefer * num * 2) - 1) // 2 % den
        if sc[kp] >= sc[k] - TIE:
            k = kp
    return 2 * k + 1, float(sc[k])


def plan_span(src: Path, fps: Fraction, real: Fraction, lo: int, hi: int, film_phase: float | None = None,
              ffmpeg: str = "ffmpeg", read=None) -> Plan:
    """What to keep in the file for slots lo .. hi-1: the pattern plus a choice from the picture."""
    read = read or read_window
    num = (real / fps).numerator
    best = None
    for ctx in (CONTEXT_SECONDS, WIDE_CONTEXT_SECONDS):
        c = int(round(ctx * float(fps)))
        a = max(lo - c, 1)
        b = hi + c
        w = read(src, fps, a - 1, (b - a + 2) / float(fps), ffmpeg)
        if len(w.d) < 4:
            break
        k2, sep = fit_phase(w.d, a, fps, real, film_phase)
        best = (a, w.d, k2, sep)
        if sep >= MIN_SEPARATION:
            break
    if best is None or (best[3] < 0.3 and film_phase is not None):
        k2 = int(round(film_phase * num * 2)) if film_phase is not None else (best[2] if best else 1)
        a, d = (best[0], best[1]) if best else (lo, np.zeros(0))
    else:
        a, d, k2, _ = best
    if len(d):
        mask = choose(d, a, fps, real, k2)
        slots = np.arange(len(d), dtype=np.int64) + a
    else:
        mask, slots = np.zeros(0, bool), np.zeros(0, np.int64)
    inside = (slots >= lo) & (slots < hi)
    chosen = set(int(x) for x in slots[inside & mask])
    plan0 = Plan(fps, real, lo, hi, k2, ())
    span = np.arange(lo, hi, dtype=np.int64)
    pat = plan0.pattern_new(span)
    # Slots missing from what was read (end of file): by the pattern.
    have = set(int(x) for x in slots[inside])
    kept = [int(x) for i, x in enumerate(span) if i == 0 or (x in chosen if x in have else pat[i])]
    return Plan(fps, real, lo, hi, k2, tuple(kept))
