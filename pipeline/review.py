"""What to show on the contact sheets and in the report: weak cuts, places that look
like missed transitions, fades to black inside shots. Everything is computed from the frame
statistics; the video is not read."""

from __future__ import annotations

import random
from dataclasses import dataclass
from fractions import Fraction

import numpy as np

from .detect import DetectorParams, FrameStats
from .shots import Shot

DARK_MEAN = 12.0  # mean luma below which a frame is nearly black
DARK_PEAK = 40  # and the brightest spot on the 16×9 copy is no brighter than this
DARK_MIN_FRAMES = 3


def adaptive_ratio(scores: np.ndarray, window: int, min_content_val: float) -> np.ndarray:
    """adaptive_ratio from AdaptiveDetector for all frames at once: the frame score
    divided by the mean score of its neighbours."""
    n = len(scores)
    ratio = np.zeros(n)
    if n < 2 * window + 1:
        return ratio
    kernel = np.ones(2 * window + 1)
    sums = np.convolve(scores, kernel, mode="same") - scores
    avg = sums / (2 * window)
    inner = slice(window, n - window)
    a, s = avg[inner], scores[inner]
    r = np.where(np.abs(a) >= 1e-5, np.minimum(s / np.where(np.abs(a) < 1e-5, 1, a), 255.0),
                 np.where(s >= min_content_val, 255.0, 0.0))
    ratio[inner] = r
    return ratio


def margin(stats: FrameStats, params: DetectorParams) -> np.ndarray:
    """How far the frame is above the detector threshold: 1 means exactly at the threshold."""
    cv = stats.content_val(params)
    if params.method == "content":
        return cv / params.threshold
    ratio = adaptive_ratio(cv, params.window_width, params.min_content_val)
    m = np.minimum(ratio / params.adaptive_threshold, cv / params.min_content_val)
    if params.strong_ratio:
        m = np.maximum(m, np.minimum(ratio / params.strong_ratio, cv / params.strong_content_val))
    return m


def weakest_cuts(cuts: list[int], m: np.ndarray, k: int) -> list[int]:
    """Cuts that barely passed the threshold: false ones are most common among them."""
    return sorted(sorted(cuts, key=lambda c: m[c])[:k])


def random_cuts(cuts: list[int], k: int, seed: str, exclude: set[int] = frozenset()) -> list[int]:
    pool = [c for c in cuts if c not in exclude]
    rnd = random.Random(seed)
    return sorted(rnd.sample(pool, min(k, len(pool))))


def _far_from_cuts(n: int, cuts: list[int], radius: int) -> np.ndarray:
    ok = np.ones(n, dtype=bool)
    for c in cuts:
        ok[max(0, c - radius):c + radius + 1] = False
    return ok


def _top_spaced(values: np.ndarray, mask: np.ndarray, k: int, spacing: int) -> list[int]:
    """The k best frames by values within mask, no closer than spacing to each other."""
    order = np.argsort(-np.where(mask, values, -np.inf))
    chosen: list[int] = []
    for i in order:
        if not mask[i] or len(chosen) >= k:
            break
        if all(abs(int(i) - c) > spacing for c in chosen):
            chosen.append(int(i))
    return sorted(chosen)


def near_misses(m: np.ndarray, cuts: list[int], fps: Fraction, k: int) -> list[int]:
    """Frames with the highest score where the detector didn't place a cut."""
    r = max(2, round(float(fps) / 2))
    return _top_spaced(m, _far_from_cuts(len(m), cuts, r), k, round(float(fps) * 3))


def lag_frames(fps: Fraction, seconds: float = 1.0) -> int:
    return max(2, round(float(fps) * seconds))


def slow_change(stats: FrameStats, fps: Fraction) -> np.ndarray:
    """Difference between the frames a second before and a second after (from the 16×9 copies).
    A dissolve or a fade gives a large difference with a small difference between neighbouring frames."""
    lag = lag_frames(fps)
    tiny = stats.tiny.astype(np.int16).reshape(stats.n, -1)
    out = np.zeros(stats.n)
    if stats.n > 2 * lag:
        out[lag:stats.n - lag] = np.abs(tiny[2 * lag:] - tiny[:-2 * lag]).mean(axis=1)
    return out


def slow_change_candidates(stats: FrameStats, cuts: list[int], fps: Fraction, k: int) -> list[int]:
    """Places inside shots where the picture changed the most over two seconds:
    candidates for missed dissolves and fades."""
    lag = lag_frames(fps)
    d = slow_change(stats, fps)
    return _top_spaced(d, _far_from_cuts(stats.n, cuts, lag) & (d > 0), k, 4 * lag)


@dataclass(frozen=True)
class DarkRun:
    first: int
    last: int
    has_cut: bool  # the detector placed a cut inside the fade or within a second of it


def dark_runs(stats: FrameStats, cuts: list[int], fps: Fraction) -> list[DarkRun]:
    """Nearly black stretches of three or more frames, except the very start and end of the film."""
    dark = (stats.mean_lum < DARK_MEAN) & (stats.tiny.reshape(stats.n, -1).max(axis=1) <= DARK_PEAK)
    runs = []
    i, n = 0, stats.n
    lag = lag_frames(fps)
    cut_arr = np.array(cuts, dtype=np.int64)
    while i < n:
        if not dark[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and dark[j + 1]:
            j += 1
        if j - i + 1 >= DARK_MIN_FRAMES and i > 0 and j < n - 1:
            near = bool(((cut_arr >= i - lag) & (cut_arr <= j + 1 + lag)).any()) if len(cut_arr) else False
            runs.append(DarkRun(i, j, near))
        i = j + 1
    return runs


def evenly(shot: Shot, k: int) -> list[int]:
    """k frames of the shot at equal intervals, the first and last included."""
    if shot.frame_count <= k:
        return list(range(shot.first_index, shot.end_index))
    step = (shot.frame_count - 1) / (k - 1)
    return [shot.first_index + round(j * step) for j in range(k)]
