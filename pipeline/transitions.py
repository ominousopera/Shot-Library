"""Transitions from TransNetV2 probabilities and the film layout together with the adaptive cuts.

For each frame TransNetV2 gives single (a transition is on this frame) and many (the frame
is inside a transition). As the authors do, a transition is a run of frames where single
is above the threshold. Then:
- a run of 1-2 frames is a plain cut; the exact cut frame is taken from the largest
  difference between neighbouring frames (content_val) near the run, so that no
  frame of a shot is lost;
- a longer run is a gradual transition (dissolve, fade, wipe). Its edges are
  widened by many: all frames next to the run where many is above the threshold.
  Transition frames are taken out of the shots into a separate transition piece, like black
  gaps.
With use_many (the cut command cuts this way) a run where many is above the threshold for
min_frames frames in a row also counts as a gradual transition: the authors' rule (single only)
misses most dissolves.

layout() builds the final film layout from this and the adaptive cuts.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

THRESHOLD = 0.5
HARD_MAX = 2  # a single run up to this many frames is a hard cut
# A many run from this many frames is a gradual transition (with use_many). Shorter runs
# are mostly flicker and motion, longer ones are mostly real dissolves.
SOFT_MIN = 5
MATCH = 2  # frames: cuts closer than this count as the same cut


@dataclass(frozen=True)
class Transition:
    first: int  # first frame of the transition (for a hard cut, the first frame of the new shot)
    end: int  # first frame after the transition; for a hard cut end == first
    peak: float

    @property
    def hard(self) -> bool:
        return self.end == self.first

    @property
    def frames(self) -> int:
        return self.end - self.first


def runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """Runs of consecutive True values: (first, the one after the last)."""
    out, i, n = [], 0, len(mask)
    while i < n:
        if not mask[i]:
            i += 1
            continue
        j = i
        while j < n and mask[j]:
            j += 1
        out.append((i, j))
        i = j
    return out


def find_transitions(single: np.ndarray, many: np.ndarray, content_val: np.ndarray,
                     threshold: float = THRESHOLD, use_many: bool = False,
                     min_frames: int = SOFT_MIN) -> list[Transition]:
    """use_many: a run of min_frames frames where many is above the threshold also counts as
    a gradual transition, even if single didn't reach the threshold (the authors don't do this)."""
    n = len(single)
    out: list[Transition] = []
    soft_many = [(a, b) for a, b in runs(many > threshold) if b - a >= min_frames] if use_many else []
    for a, b in soft_many:
        if 0 < a < b < n:
            out.append(Transition(a, b, float(many[a:b].max())))
    for a, b in runs(single > threshold):
        peak = float(single[a:b].max())
        if any(sa <= a < sb or sa < b <= sb for sa, sb in soft_many):
            continue  # already inside a gradual transition found by many
        if b - a <= HARD_MAX:
            # Cut frame: where a frame differs most from the previous one,
            # within the run and one frame around it.
            lo, hi = max(1, a - 1), min(n, b + 2)
            if lo >= hi:
                continue
            c = lo + int(np.argmax(content_val[lo:hi]))
            out.append(Transition(c, c, peak))
            continue
        while a > 1 and many[a - 1] > threshold:
            a -= 1
        while b < n - 1 and many[b] > threshold:
            b += 1
        if a <= 0 or b >= n:
            # Transition at the very edge of the film: there is no shot on that side.
            a, b = max(a, 1), min(b, n - 1)
            if a >= b:
                continue
        out.append(Transition(a, b, peak))
    # Transitions that overlap after widening are merged.
    merged: list[Transition] = []
    for t in sorted(out, key=lambda t: t.first):
        if merged and t.first <= merged[-1].end and not (t.hard and merged[-1].hard):
            last = merged[-1]
            merged[-1] = Transition(last.first, max(last.end, t.end), max(last.peak, t.peak))
        elif merged and t.hard and merged[-1].hard and t.first == merged[-1].first:
            continue
        else:
            merged.append(t)
    return merged


@dataclass(frozen=True)
class Piece:
    """A piece of the film in the layout: a shot, a black gap or a dissolve. source is where the boundary at
    its start came from: the values are under cut_source in pipeline/db.py."""

    first: int
    end: int
    kind: str  # shot, black, transition
    source: str


def merge_hard(adaptive: list[int], tn_hard: list[int], score: np.ndarray, n: int,
               min_len: int) -> dict[int, str]:
    """Hard cuts of both detectors: frame -> source. Cuts closer than MATCH frames
    count as one (the frame where the picture changed more is kept); cuts closer than
    min_len to each other, to the start or to the end of the film are not placed."""
    from bisect import bisect_left

    from .detect import merge_cuts

    src = {c: "adaptive" for c in adaptive}
    ad = sorted(set(adaptive))
    for t in sorted(set(tn_hard)):
        k = bisect_left(ad, t - MATCH)
        near = [c for c in ad[k:k + 2 * MATCH + 1] if abs(c - t) <= MATCH and src.get(c) == "adaptive"]
        if not near:
            src.setdefault(t, "transnet")
            continue
        c = min(near, key=lambda c: abs(c - t))
        del src[c]
        src[t if score[t] > score[c] else c] = "both"
    kept = merge_cuts(list(src), n, min_len, score)
    return {c: src[c] for c in kept if c <= n - min_len}


def _subtract(a: int, b: int, holes: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out, cur = [], a
    for ha, hb in holes:
        if hb <= cur or ha >= b:
            continue
        if ha > cur:
            out.append((cur, ha))
        cur = max(cur, hb)
    if cur < b:
        out.append((cur, b))
    return out


def spans(gaps: list[tuple[int, int]], soft: list[tuple[int, int]], n: int, min_len: int,
          min_frames: int = SOFT_MIN) -> list[tuple[int, int, str]]:
    """Pieces that aren't shots: black gaps and dissolves, in order, without overlaps.

    A dissolve that touches a black gap (a fade through a dissolve) is split: the black
    frames stay a gap, the rest is a dissolve; a remainder shorter than min_frames
    goes to the gap. No shots shorter than min_len are left between pieces or at the film's
    edges: close dissolves are merged, a dissolve is stretched to the neighbouring gap,
    a piece at the film's edge is stretched to the edge."""
    black = [list(g) for g in sorted(gaps)]
    trans: list[list[int]] = []
    for a, b in sorted(soft):
        for pa, pb in _subtract(a, b, [tuple(g) for g in black]):
            if pb - pa >= min_frames:
                trans.append([pa, pb])
                continue
            # A short remainder at the edge of a black gap goes to the gap.
            for g in black:
                if g[0] == pb:
                    g[0] = pa
                    break
                if g[1] == pa:
                    g[1] = pb
                    break
    items = sorted([[a, b, "black"] for a, b in black] + [[a, b, "transition"] for a, b in trans])
    out: list[list] = []
    for it in items:
        if out and it[0] - out[-1][1] < min_len:
            last = out[-1]
            if last[2] == it[2]:
                last[1] = max(last[1], it[1])
                continue
            # Different kinds: the frames between them go to the dissolve.
            if last[2] == "transition":
                last[1] = it[0]
            else:
                it[0] = last[1]
        out.append(it)
    if out and out[0][0] < min_len:
        out[0][0] = 0
    if out and out[-1][1] > n - min_len:
        out[-1][1] = n
    return [(a, b, k) for a, b, k in out if b > a]


def layout(n: int, min_len: int, adaptive: list[int], gaps: list[tuple[int, int]],
           transitions: list[Transition], score: np.ndarray,
           min_frames: int = SOFT_MIN) -> list[Piece]:
    """Layout of a film of n frames: shots, black gaps and dissolves in a row, without holes
    or overlaps. Hard cuts are the union of adaptive and the TransNetV2 hard cuts;
    cuts inside a dissolve or a gap, and closer than min_len to their edges, are dropped."""
    sp = spans(gaps, [(t.first, t.end) for t in transitions if not t.hard], n, min_len, min_frames)
    hard = merge_hard(adaptive, [t.first for t in transitions if t.hard], score, n, min_len)
    edges = {e for a, b, _ in sp for e in (a, b) if 0 < e < n}
    source: dict[int, str] = {}
    for c, s in hard.items():
        if any(a < c < b for a, b, _ in sp) or any(abs(c - e) < min_len for e in edges):
            continue
        source[c] = s
    for a, b, k in sp:  # a gap's start matters more: the piece after a dissolve can be black
        source[b] = k
    for a, b, k in sp:
        source[a] = k
    source[0] = "start"
    kind = {(a, b): k for a, b, k in sp}
    bounds = sorted(c for c in source if c < n)
    return [Piece(a, b, kind.get((a, b), "shot"), source[a])
            for a, b in zip(bounds, [*bounds[1:], n])]
