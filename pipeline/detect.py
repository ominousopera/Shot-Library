"""Cuts: per-frame statistics on the proxy and PySceneDetect detectors on top of them.

The proxy is decoded once. For every frame it records the ContentDetector
metrics (difference from the previous frame in hue, saturation, luma and
edges), the mean luma and a tiny 16×9 grey copy of the frame for checking
missed transitions. Everything goes into data/stats/<hash>.npz.

The content and adaptive detectors then run over these statistics without
decoding: their cut decision depends only on the frame scores. So changing
the thresholds redoes the cut in a fraction of a second.

Time. PySceneDetect and OpenCV compute time as the frame number divided by the
frame rate. Some files declare a wrong frame rate, in others the first frame is not
at 0 s. So the detector here gets only the frame's sequence number in the
stream, and the time is taken from the real proxy frame timestamps by that number.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np
from scenedetect.common import FrameTimecode
from scenedetect.detectors import AdaptiveDetector, ContentDetector
from scenedetect.scene_manager import compute_downscale_factor

from .transitions import runs

log = logging.getLogger("pipeline")

# Changes together with how the statistics are computed: old files are recomputed.
STATS_VERSION = 1
# Changes together with the cutting logic: films with an old cut are cut again.
DETECT_VERSION = 5

COMPONENTS = ("delta_hue", "delta_sat", "delta_lum", "delta_edges")
TINY = (16, 9)
# Difference between OpenCV time and the proxy timestamps (minus a constant offset)
# above which the frames are considered mixed up.
ALIGN_TOLERANCE = 0.002
# Mean hue and saturation difference between frames below which the film is black-and-white.
FILM_BW_LIMIT = 0.5

# Black frame: mean luma at most BLACK_LUM and no cell of the 16×9 copy brighter than
# BLACK_PEAK. A night scene with lights doesn't fall under this: it has bright spots.
BLACK_LUM = 6.0
BLACK_PEAK = 24
BLACK_MIN_FRAMES = 3
# A short black stretch inside one scene (someone walked past the camera) is not cut:
# it is shorter than BLACK_KEEP_SECONDS, and the frames a second before and a second after
# are almost the same (16×9 copy difference below BLACK_SAME_SCENE).
BLACK_KEEP_SECONDS = 0.5
BLACK_SAME_SCENE = 10.0


class DetectError(RuntimeError):
    pass


# --- Detector parameters -------------------------------------------------------

@dataclass(frozen=True)
class DetectorParams:
    """Cut parameters. settings.toml, [detector], sets the main ones, the rest keep the defaults below;
    [detector.films."<hash prefix>"] overrides them for a single film.

    adaptive is two AdaptiveDetector passes: a normal cut (the frame is
    adaptive_threshold times above its neighbours and content_val is at least min_content_val)
    and a strong one (a lower ratio threshold, strong_ratio, but a large frame difference,
    strong_content_val). The second pass catches cuts in fast editing, where
    neighbouring frames also change a lot. strong_ratio = 0 turns it off.
    """

    method: str = "adaptive"  # adaptive or content
    threshold: float = 27.0  # content: content_val threshold
    adaptive_threshold: float = 3.0
    min_content_val: float = 20.0
    strong_ratio: float = 2.0
    strong_content_val: float = 40.0
    window_width: int = 2  # adaptive: neighbours on each side
    luma_only: bool | str = "auto"  # auto: luma only if the film is black-and-white
    min_shot_seconds: float = 0.25  # no cuts closer than this
    black_gaps: bool = True  # black stretches become separate black gaps
    # TransNetV2: its hard cuts are added to the adaptive cuts, dissolves
    # (many above transnet_threshold for transition_min_frames frames in a row)
    # are moved out of the shots into separate pieces.
    transnet: bool = True
    transnet_threshold: float = 0.5
    transition_min_frames: int = 5
    # Chopped shots (timelapse, step printing, low frame rate):
    # a series of adaptive-only cuts closer than chop_gap seconds to each other, where
    # the picture across the cuts is the same scene with a shift, is undone. Needs TransNetV2.
    # chop_gap = 0 turns it off. Details in chopped_cuts.
    chop_gap: float = 1.0
    chop_tn: float = 0.5          # candidate cut: TransNetV2 nearby below this
    chop_diff: float = 30.0       # median 16×9 copy difference over the series below this
    chop_diff_pair: float = 15.0  # the same for a series of two cuts
    chop_corr: float = 0.5        # median picture similarity across the cuts at least this
    chop_corr_cut: float = 0.3    # a cut with similarity below this stays

    def __post_init__(self):
        if self.method not in ("adaptive", "content"):
            raise ValueError(f"[detector]: unknown method {self.method!r}, use adaptive or content")
        if self.window_width < 1:
            raise ValueError("[detector]: window_width must be at least 1")
        if self.luma_only not in (True, False, "auto"):
            raise ValueError("[detector]: luma_only must be true, false or \"auto\"")
        if not 0 < self.transnet_threshold < 1:
            raise ValueError("[detector]: transnet_threshold must be between 0 and 1")
        if self.transition_min_frames < 1:
            raise ValueError("[detector]: transition_min_frames must be at least 1")
        if self.chop_gap < 0:
            raise ValueError("[detector]: chop_gap can't be negative")

    def to_json(self) -> dict:
        return {**asdict(self), "version": DETECT_VERSION}

    def describe(self) -> str:
        if self.method == "content":
            core = f"content, threshold {self.threshold:g}"
        else:
            core = (f"adaptive, ratio {self.adaptive_threshold:g} with a difference from "
                    f"{self.min_content_val:g}")
            if self.strong_ratio:
                core += f" or {self.strong_ratio:g} with a difference from {self.strong_content_val:g}"
        luma = {True: "brightness only", False: "colour and brightness", "auto": "brightness or colour by film"}
        black = "; black stretches apart" if self.black_gaps else ""
        tn = (f"; plus TransNetV2: cuts and dissolves from {self.transition_min_frames} frames "
              f"at a probability above {self.transnet_threshold:g}") if self.transnet else ""
        if self.transnet and self.chop_gap > 0:
            tn += f"; series of false cuts closer than {self.chop_gap:g} s in chopped setups are undone"
        return f"{core}; {luma[self.luma_only]}; shots no shorter than {self.min_shot_seconds:g} s{black}{tn}"


def params_for(settings: dict, file_hash: str) -> DetectorParams:
    """Parameters for a film: the common ones from [detector] with the overrides
    from [detector.films."<hash prefix>"] on top."""
    base = {k: v for k, v in settings.items() if k != "films"}
    for prefix, override in (settings.get("films") or {}).items():
        if file_hash.startswith(str(prefix).lower()):
            base.update(override)
    known = DetectorParams.__dataclass_fields__
    unknown = set(base) - set(known)
    if unknown:
        raise ValueError(f"[detector]: unknown keys {', '.join(sorted(unknown))}")
    return DetectorParams(**base)


# --- Statistics ---------------------------------------------------------------

@dataclass
class FrameStats:
    """Per-frame proxy statistics. Array index = frame sequence number."""

    times: np.ndarray  # proxy frame timestamps, seconds (film time)
    components: np.ndarray  # (n, 4) ContentDetector metrics, zeros for the first frame
    mean_lum: np.ndarray  # mean frame luma 0..255
    tiny: np.ndarray  # (n, 9, 16) uint8, grey copy of the frame
    meta: dict = field(default_factory=dict)

    @property
    def n(self) -> int:
        return len(self.times)

    @property
    def is_bw(self) -> bool:
        """Black-and-white film: hue and saturation barely change between frames."""
        return bool(self.n > 1 and self.components[1:, 0].mean() + self.components[1:, 1].mean() < FILM_BW_LIMIT)

    def luma_only(self, params: DetectorParams) -> bool:
        return self.is_bw if params.luma_only == "auto" else bool(params.luma_only)

    def content_val(self, params: DetectorParams) -> np.ndarray:
        """Frame score as in ContentDetector: a weighted mean of the metrics.
        In a black-and-white film hue and saturation are zero and the usual score
        is three times too low, so only luma is used for it."""
        w = np.array(ContentDetector.LUMA_ONLY_WEIGHTS if self.luma_only(params)
                     else ContentDetector.DEFAULT_COMPONENT_WEIGHTS, dtype=np.float64)
        return (self.components.astype(np.float64) @ w) / np.abs(w).sum()

    def save(self, path: Path) -> None:
        tmp = path.with_suffix(".part.npz")
        np.savez_compressed(tmp, times=self.times, components=self.components,
                            mean_lum=self.mean_lum, tiny=self.tiny,
                            meta=np.array(json.dumps(self.meta)))
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: Path) -> "FrameStats":
        with np.load(path, allow_pickle=False) as z:
            return cls(times=z["times"], components=z["components"], mean_lum=z["mean_lum"],
                       tiny=z["tiny"], meta=json.loads(str(z["meta"])))


class _Recorder:
    """Stands in for StatsManager in the detector and collects the frame metrics."""

    def __init__(self):
        self.last: dict | None = None

    def set_metrics(self, timecode, metrics: dict) -> None:
        self.last = metrics


def proxy_crop(crop: dict | None, orig_w: int, orig_h: int, proxy_w: int,
               proxy_h: int) -> tuple[int, int, int, int] | None:
    """Content box from original pixels to proxy pixels: x, y, w, h.
    None if there are no bars."""
    if not crop or not crop.get("has_bars"):
        return None
    sx, sy = proxy_w / orig_w, proxy_h / orig_h
    x, y = round(crop["x"] * sx), round(crop["y"] * sy)
    w = min(proxy_w - x, round(crop["w"] * sx))
    h = min(proxy_h - y, round(crop["h"] * sy))
    return x, y, w, h


def compute_stats(proxy: Path, times: list[float], crop: tuple | None, fps: Fraction,
                  film_hash: str) -> FrameStats:
    """Decodes the proxy and computes statistics for every frame."""
    cap = cv2.VideoCapture(str(proxy), cv2.CAP_FFMPEG)
    if not cap.isOpened():
        raise DetectError(f"OpenCV could not open the proxy {proxy.name}")
    n = len(times)
    detector = ContentDetector()
    recorder = _Recorder()
    detector.stats_manager = recorder  # turns on all metrics, edges included
    components = np.zeros((n, len(COMPONENTS)), dtype=np.float32)
    mean_lum = np.zeros(n, dtype=np.float32)
    tiny = np.zeros((n, TINY[1], TINY[0]), dtype=np.uint8)
    size = None
    offset = None
    worst = 0.0
    started = time.monotonic()
    last_logged = -10
    i = 0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if i >= n:
                raise DetectError(f"the proxy has more frames than timestamps ({n})")
            # OpenCV counts time from the start of the stream. The offset from the timestamps
            # must stay constant, otherwise the sequence numbers have drifted apart.
            cv_t = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if offset is None:
                offset = times[i] - cv_t
            worst = max(worst, abs(cv_t + offset - times[i]))
            if crop:
                x, y, w, h = crop
                frame = frame[y:y + h, x:x + w]
            if size is None:
                fh, fw = frame.shape[:2]
                factor = compute_downscale_factor(fw)
                size = (max(1, int(fw / factor)), max(1, int(fh / factor)))
            small = cv2.resize(frame, size, interpolation=cv2.INTER_LINEAR) if size != frame.shape[1::-1] else frame
            recorder.last = None
            detector._calculate_frame_score(FrameTimecode(i, fps), small)
            if recorder.last is not None:
                components[i] = [recorder.last[k] for k in COMPONENTS]
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            mean_lum[i] = float(gray.mean())
            tiny[i] = cv2.resize(gray, TINY, interpolation=cv2.INTER_AREA)
            i += 1
            pct = 100 * i // n
            if pct >= last_logged + 10:
                last_logged = pct - pct % 10
                log.info("%s: statistics %d%% (%d frames in %.0f s)", film_hash[:8], pct, i,
                         time.monotonic() - started)
    finally:
        cap.release()
    if i != n:
        raise DetectError(f"OpenCV read {i} frames, the proxy has {n} timestamps")
    if worst > ALIGN_TOLERANCE:
        raise DetectError(f"OpenCV frame times differ from the proxy timestamps by {worst * 1000:.1f} ms")
    elapsed = time.monotonic() - started
    meta = dict(version=STATS_VERSION, crop=list(crop) if crop else None, size=list(size or (0, 0)),
                kernel=int(detector._kernel.shape[0]) if detector._kernel is not None else None,
                fps=str(fps), frames=n, opencv_offset=offset, align_error_ms=worst * 1000,
                seconds=round(elapsed, 1))
    log.info("%s: statistics done in %.0f s, %d frames, OpenCV offset %.3f s", film_hash[:8],
             elapsed, n, offset or 0.0)
    return FrameStats(times=np.asarray(times, dtype=np.float64), components=components,
                      mean_lum=mean_lum, tiny=tiny, meta=meta)


# --- Detectors over the statistics --------------------------------------------

class _Replay:
    """Mixed into a PySceneDetect detector: the frame score comes from the ready
    statistics instead of being computed from the picture. The cut decision is made
    by the detector's own code."""

    def __init__(self, scores: np.ndarray, **kw):
        super().__init__(**kw)
        self._scores = scores

    def _calculate_frame_score(self, timecode, frame_img):
        i = timecode.frame_num
        return 0.0 if i == 0 else float(self._scores[i])


class _ReplayContent(_Replay, ContentDetector):
    pass


class _ReplayAdaptive(_Replay, AdaptiveDetector):
    pass


def _run(det, n: int, fps: Fraction) -> list[int]:
    dummy = np.zeros((1, 1, 3), dtype=np.uint8)
    cuts: list[int] = []
    for i in range(n):
        cuts.extend(tc.frame_num for tc in det.process_frame(FrameTimecode(i, fps), dummy))
    cuts.extend(tc.frame_num for tc in det.post_process(FrameTimecode(n - 1, fps)))
    return cuts


def merge_cuts(cuts: list[int], n: int, min_len: int, score: np.ndarray | None = None) -> list[int]:
    """Cuts in order without repeats, no closer than min_len frames to each other and to
    the start of the film. Of two close ones, the one where the frame changed more stays
    (without scores, the earlier one)."""
    out: list[int] = []
    for c in sorted(set(cuts)):
        if c < min_len or c >= n:
            continue
        if out and c - out[-1] < min_len:
            if score is not None and score[c] > score[out[-1]] and (
                    len(out) < 2 or c - out[-2] >= min_len):
                out[-1] = c
            continue
        out.append(c)
    return out


def detect_cuts(stats: FrameStats, params: DetectorParams, fps: Fraction) -> list[int]:
    """Frame sequence numbers where new shots start (without zero)."""
    scores = stats.content_val(params)
    # Minimum shot length in frames at the frame rate we consider real.
    min_len = max(1, round(params.min_shot_seconds * float(fps)))
    if params.method == "content":
        det = _ReplayContent(scores, threshold=params.threshold, min_scene_len=min_len)
        return merge_cuts(_run(det, stats.n, fps), stats.n, min_len)
    cuts = _run(_ReplayAdaptive(scores, adaptive_threshold=params.adaptive_threshold,
                                min_scene_len=min_len, window_width=params.window_width,
                                min_content_val=params.min_content_val), stats.n, fps)
    if params.strong_ratio:
        cuts += _run(_ReplayAdaptive(scores, adaptive_threshold=params.strong_ratio,
                                     min_scene_len=min_len, window_width=params.window_width,
                                     min_content_val=params.strong_content_val), stats.n, fps)
    return merge_cuts(cuts, stats.n, min_len, scores)


# --- Fades to black ----------------------------------------------------------------

def black_mask(stats: FrameStats) -> np.ndarray:
    """Nearly black frames."""
    peak = stats.tiny.reshape(stats.n, -1).max(axis=1)
    return (stats.mean_lum <= BLACK_LUM) & (peak <= BLACK_PEAK)


def black_gaps(stats: FrameStats, fps: Fraction, min_len: int) -> list[tuple[int, int]]:
    """Black gaps between shots: (first black frame, first frame after).

    A stretch of at least BLACK_MIN_FRAMES black frames. A short stretch followed by
    the same picture doesn't count as a gap. Gaps with fewer than min_len frames
    between them merge into one: it is one fade with a flash in between."""
    lag = max(2, round(float(fps)))
    tiny = stats.tiny.reshape(stats.n, -1).astype(np.int16)
    keep = round(BLACK_KEEP_SECONDS * float(fps))
    gaps: list[tuple[int, int]] = []
    for a, b in runs(black_mask(stats)):
        if b - a < BLACK_MIN_FRAMES:
            continue
        if gaps and a - gaps[-1][1] < min_len:
            gaps[-1] = (gaps[-1][0], b)
            continue
        if b - a < keep and a > 0 and b < stats.n:
            before, after = tiny[max(0, a - lag)], tiny[min(stats.n - 1, b - 1 + lag)]
            if np.abs(before - after).mean() < BLACK_SAME_SCENE:
                continue
        gaps.append((a, b))
    return gaps


def min_frames(params: DetectorParams, fps: Fraction) -> int:
    """Minimum shot length in frames at the frame rate we consider real."""
    return max(1, round(params.min_shot_seconds * float(fps)))


# --- Chopped shots ------------------------------------------------------------------

CHOP_OUTLIER = 2.5   # a series cut with a difference this many times above the series median stays
CHOP_DIFF_CUT = 5.0  # a low-similarity cut stays if the frame difference is at least this
_SHIFTS = [(dx, dy) for dx in (-2, -1, 0, 1, 2) for dy in (-1, 0, 1)]


def tiny_diff(stats: FrameStats, c: int) -> float:
    """Mean difference of the 16×9 grey copies of the frame before the cut and the cut frame (0..255)."""
    return float(np.abs(stats.tiny[c - 1].astype(np.int16) - stats.tiny[c].astype(np.int16)).mean())


def tiny_corr(stats: FrameStats, c: int) -> float:
    """Picture similarity across a cut: shift_corr of the frame before the cut and the cut frame."""
    return shift_corr(stats.tiny[c - 1], stats.tiny[c])


def shift_corr(a: np.ndarray, b: np.ndarray) -> float:
    """Similarity of two 16×9 grey copies that doesn't depend on brightness: normalized
    correlation, the best over shifts of ±2 cells horizontally and ±1 vertically.
    The same scene with a shift is about 1, a different composition about 0 even in a dark
    scene. Flat frames give 1. The copies can be passed flat (144 numbers)."""
    a = np.asarray(a, np.float32).reshape(TINY[1], TINY[0])
    b = np.asarray(b, np.float32).reshape(TINY[1], TINY[0])
    h, w = a.shape
    best = -1.0
    for dx, dy in _SHIFTS:
        aa = a[max(0, dy):h + min(0, dy), max(0, dx):w + min(0, dx)]
        bb = b[max(0, -dy):h + min(0, -dy), max(0, -dx):w + min(0, -dx)]
        aa = aa - aa.mean()
        bb = bb - bb.mean()
        den = float(np.sqrt((aa * aa).sum() * (bb * bb).sum()))
        best = max(best, float((aa * bb).sum()) / den if den > 1e-6 else 1.0)
    return best


def chopped_cuts(pieces: list, stats: FrameStats, single: np.ndarray, params: DetectorParams) -> set[int]:
    """Adaptive cuts inside a chopped shot that should be undone.

    In timelapse, step printing and low frame rate footage a frame repeats,
    and every picture change looks like a cut to adaptive: the frame difference
    alternates between zero and a large value, so adaptive chops the shot into pieces a fraction of a second long.
    TransNetV2 doesn't treat such places as cuts.

    A candidate is a cut from adaptive only (source adaptive, TransNetV2 within two
    frames around it below chop_tn). A series is consecutive candidates in the layout, neighbours
    closer than chop_gap seconds, two or more. A series is undone if the picture in it
    essentially doesn't change: the median copy difference across the cuts is below chop_diff (for a pair
    below chop_diff_pair) and the median similarity is at least chop_corr. Inside an undone
    series a cut that stands out stays: difference at least chop_diff and
    CHOP_OUTLIER times above the median, or similarity below chop_corr_cut with a difference of at least
    CHOP_DIFF_CUT. Fast editing in a dark scene gives a small difference but low
    similarity, so it is left alone."""
    if params.chop_gap <= 0:
        return set()
    t = stats.times
    cand = {p.first for p in pieces if p.source == "adaptive" and p.first > 0
            and float(single[max(0, p.first - 2):p.first + 3].max()) < params.chop_tn}
    chains: list[list[int]] = []
    cur: list[int] = []
    for p in pieces:
        c = p.first
        if c in cand and cur and t[c] - t[cur[-1]] < params.chop_gap:
            cur.append(c)
            continue
        if len(cur) >= 2:
            chains.append(cur)
        cur = [c] if c in cand else []
    if len(cur) >= 2:
        chains.append(cur)
    out: set[int] = set()
    for ch in chains:
        d = np.array([tiny_diff(stats, c) for c in ch])
        med = float(np.median(d))
        if med >= (params.chop_diff if len(ch) >= 3 else params.chop_diff_pair):
            continue
        r = np.array([tiny_corr(stats, c) for c in ch])
        if float(np.median(r)) < params.chop_corr:
            continue
        for c, dc, rc in zip(ch, d, r):
            if dc >= params.chop_diff and dc >= CHOP_OUTLIER * max(med, 1.0):
                continue
            if rc < params.chop_corr_cut and dc >= CHOP_DIFF_CUT:
                continue
            out.add(c)
    return out


def detect_layout(stats: FrameStats, params: DetectorParams, fps: Fraction,
                  tn: tuple[np.ndarray, np.ndarray] | None = None) -> list:
    """Layout of the film into shots, black gaps and dissolves (transitions.Piece).
    tn is the TransNetV2 probabilities (single, many) per proxy frame; needed if
    params.transnet."""
    from .transitions import find_transitions, layout

    min_len = min_frames(params, fps)
    cuts = detect_cuts(stats, params, fps)
    gaps = black_gaps(stats, fps, min_len) if params.black_gaps else []
    score = stats.content_val(params)
    trans = []
    if params.transnet:
        if tn is None:
            raise DetectError("no TransNetV2 scores")
        single, many = tn
        if len(single) != stats.n or len(many) != stats.n:
            raise DetectError(f"{len(single)} TransNetV2 scores for {stats.n} frames")
        trans = find_transitions(single, many, score, params.transnet_threshold, use_many=True,
                                 min_frames=params.transition_min_frames)
    pieces = layout(stats.n, min_len, cuts, gaps, trans, score, params.transition_min_frames)
    if params.transnet and params.chop_gap > 0:
        drop = chopped_cuts(pieces, stats, tn[0], params)
        if drop:
            log.info("cuts undone in chopped shots: %d", len(drop))
            cuts = [c for c in cuts if c not in drop]
            pieces = layout(stats.n, min_len, cuts, gaps, trans, score, params.transition_min_frames)
    return pieces
