"""Second cut pass on saved data: false boundary, dissolve window, edges.

Runs after recut on the finished layout and only on what is already in data/:
16×9 grey frame copies and TransNetV2 probabilities (data/stats), frame vectors on the
0.5 s grid (data/embeddings). The film is not read again, no models are used. Candidates come
from two observations:

  * on a missed transition TransNetV2 gives a hump below the 0.5 cut threshold, much more
    often in shots with two setups inside than in clean ones. The hump gives the place;
  * a pan, a flash and someone walking past the camera are told apart from a real change together:
    the picture before and after is different (16×9 copies: difference, shifted similarity) and stays
    different, the change is concentrated in the hump (before and after it the picture changes less), and
    the grid frame vectors across the hump diverge more than the neighbouring frames on either side.

Three mechanisms, each turned on by its own key in [repair]:

  joins      false boundary on the same picture: only adaptive set the boundary (a colour
             jump in dark areas on a compression keyframe, in some files exactly once a
             second), TransNetV2 doesn't see it, and the 16×9 copies before and after are almost the same.
             The neighbouring shots are joined. Done first: the others then look at whole shots;

  dissolves  dissolve window: a long hump inside a shot is moved out as a separate dissolve record
             with a margin, as recut does; a dissolve tail at the edge of a shot (a many hump
             touching the boundary) is cut off and goes to the neighbouring dissolve;
  edges      shot edges: if in the first or last edge_frames frames the picture changes
             in a jump and is calm further inside the shot, the frames before the jump don't belong
             to the shot. If they look like the neighbouring shot, the boundary moves; if not (a flash,
             a broken frame, a blended frame), they are moved out as a short record, like one or two
             black frames at an edge.

Nothing is hidden or deleted: shots are joined or split into shots, and the frames moved out are
transition frames, like the dissolves of the first cut.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

import numpy as np

from .detect import shift_corr
from .recheck import blend_fit
from .transitions import Piece

FIX_DISSOLVE = "fix_dissolve"  # cut_source of the edge of a moved-out dissolve or of edge frames


@dataclass(frozen=True)
class RepairParams:
    """Second pass thresholds. settings.toml, [repair], sets the main ones, the rest keep the defaults below."""

    dissolves: bool = True
    edges: bool = True
    joins: bool = True
    # False boundary: only adaptive set it, TransNetV2 nearby is below join_tn, and the picture across
    # it is the same: 16×9 copy difference at most join_diff and similarity at least join_corr.
    join_diff: float = 5.0
    join_corr: float = 0.9
    join_tn: float = 0.5
    # TransNetV2 hump inside a shot: the larger of single and many is at least tn_min; the hump edges are
    # where it falls below tn_floor. guard_seconds at the shot edges are skipped: the edges are handled separately.
    tn_min: float = 0.05
    tn_floor: float = 0.02
    guard_seconds: float = 0.25
    # Confirming the change: the picture before and after the hump.
    diff: float = 4.0        # mean 16×9 copy difference, 0..255, at least
    corr: float = 0.8        # shifted similarity at most (a flash or a light change gives about 1)
    ratio: float = 1.0       # the change across the hump is at least the motion over the same span before and after
    vdrop: float = 0.03      # vector similarity across the hump is this much below that of neighbouring frames
    vs_alone: float = 0.88   # no neighbours on the grid: similarity across the hump at most this
    # Window: a long hump (at least window_frames frames, without one decisive step: the largest step is below
    # cut_step of the whole change) whose frames look like a mix of the pictures before and after is a dissolve
    # and is moved out. Other humps leave the shot alone.
    window_frames: int = 5
    cut_step: float = 0.5
    blend_res: float = 0.35  # dissolve window and tail: residual of the mix fit in their frames at most
    margin_frames: int = 2   # margin on each side of a moved-out dissolve
    # Dissolve tail at a shot edge: many of at least tail_floor in a row from the boundary itself for at least
    # tail_frames frames, the largest at least tail_peak, and the tail frames are a mix of the shot's picture and
    # the picture on the other side of the transition (residual at most blend_res).
    tail_floor: float = 0.1
    tail_peak: float = 0.25
    tail_frames: int = 3
    tail_seconds: float = 1.0   # a longer tail is left alone
    tail_alpha: float = 0.05  # the first tail frame still shows the picture on the other side of the transition
    # Shot edges.
    edge_frames: int = 3     # how many frames at the edge are checked and how far the boundary can move
    edge_diff: float = 8.0   # picture step at the edge, 0..255, at least
    edge_ratio: float = 3.0  # and this many times larger than any step over the half second further inside the shot
    edge_side: float = 0.35  # frames "like the neighbouring shot": edge-frame difference at most this share of the step
    edge_corr: float = 0.8   # a foreign frame is moved out if its pattern doesn't match the shot (similarity below)
    edge_flash: float = 40.0  # or if the step is at least this: a flash on the same pattern

    def __post_init__(self):
        for key in ("tail_frames", "edge_frames"):
            if getattr(self, key) < 1:
                raise ValueError(f"[repair]: {key} must be at least 1")

    def to_json(self) -> dict:
        return asdict(self)


def params_for(settings: dict | None) -> RepairParams:
    """Thresholds from [repair]. An unknown key is an error, so a typo doesn't turn a mechanism off silently."""
    base = dict(settings or {})
    unknown = set(base) - set(RepairParams.__dataclass_fields__)
    if unknown:
        raise ValueError(f"[repair]: unknown keys {', '.join(sorted(unknown))}")
    for key in ("dissolves", "edges", "joins"):
        if key in base and not isinstance(base[key], bool):
            raise ValueError(f"[repair]: {key} must be true or false")
    return RepairParams(**base)


@dataclass
class Signals:
    """Saved per-frame data of the film. tiny: (n, 9, 16) uint8; grid is the frame numbers of the
    vector grid, ascending, gv their normalized vectors."""

    tiny: np.ndarray
    single: np.ndarray
    many: np.ndarray
    fps: float
    grid: np.ndarray = field(default_factory=lambda: np.zeros(0, np.int64))
    gv: np.ndarray = field(default_factory=lambda: np.zeros((0, 1), np.float32))
    black: np.ndarray | None = None

    def __post_init__(self):
        self.n = len(self.tiny)
        self.flat = self.tiny.reshape(self.n, -1)
        self.ev = np.maximum(self.single, self.many)
        d1 = np.zeros(self.n, np.float32)
        for lo in range(1, self.n, 50000):  # in chunks: a three-hour film at 60 fps has about 650 thousand frames
            hi = min(self.n, lo + 50000)
            d1[lo:hi] = np.abs(self.flat[lo:hi].astype(np.int16) - self.flat[lo - 1:hi - 1].astype(np.int16)).mean(1)
        self.d1 = d1  # step: difference between a frame copy and the previous one

    def mean(self, lo: int, hi: int) -> np.ndarray:
        return self.flat[lo:hi].astype(np.float32).mean(0)


@dataclass
class Hump:
    """TransNetV2 hump inside a shot and what the picture and vectors say about it."""
    r0: int            # hump frames [r0, r1)
    r1: int
    peak: float
    diff: float        # picture difference before and after the hump
    motion: float      # largest picture change over the same span before and after
    corr: float
    step: float        # largest step between neighbouring frames in the hump
    res: float         # how unlike a mix of "before" and "after" the hump frames are (share of their difference)
    vs: float | None   # similarity of grid frame vectors across the hump
    vin: float | None  # lowest similarity of neighbouring grid frames on either side

    @property
    def ratio(self) -> float:
        return self.diff / (self.motion + 1.0)


def humps(sig: Signals, a: int, e: int, p: RepairParams) -> list[Hump]:
    """Humps inside the shot [a, e) with their signs. The "before" picture is the mean of three frames before
    the hump (one frame away from it), "after" is the mean of three frames after it."""
    g = max(3, round(sig.fps * p.guard_seconds))
    lo, hi = a + g, e - g
    if hi - lo < 2:
        return []
    idx = np.flatnonzero(sig.ev[lo:hi] >= p.tn_min) + lo
    runs: list[list[int]] = []
    for i in idx:
        if runs and i - runs[-1][1] <= 3:
            runs[-1][1] = int(i) + 1
        else:
            runs.append([int(i), int(i) + 1])
    out, k = [], 3
    for r0, r1 in runs:
        while r0 > a + 1 and sig.ev[r0 - 1] >= p.tn_floor:
            r0 -= 1
        while r1 < e - 1 and sig.ev[r1] >= p.tn_floor:
            r1 += 1
        l0, l1 = max(a, r0 - 1 - k), max(a + 1, r0 - 1)
        q0, q1 = min(e - 1, r1 + 1), min(e, r1 + 1 + k)
        before, after = sig.mean(l0, l1), sig.mean(q0, q1)
        span = q0 - l1 + k
        before2 = sig.mean(max(a, l0 - span), max(a + 1, l1 - span))
        after2 = sig.mean(min(e - 1, q0 + span), min(e, q1 + span))
        vs = vin = None
        lg, rg = int(np.searchsorted(sig.grid, l1)) - 1, int(np.searchsorted(sig.grid, q0))
        if 0 <= lg and rg < len(sig.grid) and sig.grid[lg] >= a and sig.grid[rg] < e:
            vs = float(sig.gv[lg] @ sig.gv[rg])
            ins = []
            if lg >= 1 and sig.grid[lg - 1] >= a:
                ins.append(float(sig.gv[lg - 1] @ sig.gv[lg]))
            if rg + 1 < len(sig.grid) and sig.grid[rg + 1] < e:
                ins.append(float(sig.gv[rg] @ sig.gv[rg + 1]))
            vin = min(ins) if ins else None
        steps = sig.d1[r0:r1 + 1]
        # Hump frames as a mix α·"before" + (1-α)·"after": for a dissolve the residual is small; for a pan,
        # an explosion or someone passing the camera it is large: the picture in the middle is its own, not a mix.
        _, res, _ = blend_fit(before, after, sig.flat[l1:q0])
        out.append(Hump(r0, r1, float(sig.ev[r0:r1].max()),
                        float(np.abs(before - after).mean()),
                        max(float(np.abs(before - before2).mean()), float(np.abs(after - after2).mean())),
                        shift_corr(before, after), float(steps.max()), float(np.median(res)), vs, vin))
    return out


def confirmed(h: Hump, p: RepairParams) -> bool:
    """The hump is a real change of setup, not motion, a flash or a light change."""
    if h.peak < p.tn_min or h.diff < p.diff or h.corr > p.corr or h.ratio < p.ratio or h.vs is None:
        return False
    return h.vs <= p.vs_alone if h.vin is None else h.vin - h.vs >= p.vdrop


@dataclass
class Fix:
    """One shot fix. kind: dissolve (frames [first, end) are moved out), tail (dissolve tail at an
    edge), junk (frames at an edge: flash, blend, black), shift (the boundary moves from first
    to end), join (the boundary at frame first is removed, the neighbouring shots become one)."""
    kind: str
    first: int
    end: int
    note: str = ""
    applied: bool = True


def shot_fixes(sig: Signals, a: int, e: int, p: RepairParams) -> list[Fix]:
    """Dissolve windows inside the shot [a, e)."""
    out = []
    for h in humps(sig, a, e, p):
        if not confirmed(h, p):
            continue
        long = h.r1 - h.r0 >= p.window_frames and h.step < p.cut_step * h.diff
        note = f"peak {h.peak:.2f}, diff {h.diff:.0f}, corr {h.corr:.2f}, ratio {h.ratio:.1f}, blend {h.res:.2f}"
        if long and h.res <= p.blend_res and p.dissolves:
            out.append(Fix("dissolve", max(a, h.r0 - p.margin_frames), min(e, h.r1 + p.margin_frames), note))
    return out


def tail_fix(sig: Signals, a: int, e: int, at_start: bool, p: RepairParams) -> Fix | None:
    """Dissolve tail at an edge of the shot [a, e): many stays at tail_floor or above in a row from the boundary,
    and the tail frames are a mix of the shot's picture and the picture on the other side of the transition. An
    explosion flash, a car passing the camera and an exposure change don't look like a mix and stay in the shot.
    at_start: the edge at the start of the shot, otherwise at the end."""
    limit = min(e - a - 1, round(sig.fps * p.tail_seconds))
    m = sig.many[a:e] if at_start else sig.many[a:e][::-1]
    k = 0
    while k < limit and m[k] >= p.tail_floor:
        k += 1
    if k < p.tail_frames or k >= limit or float(m[:k].max()) < p.tail_peak:
        return None  # a tail longer than tail_seconds is left alone: it may be the frame itself (a flash, lights on)
    # Where the transition started on the other side of the boundary: until many falls below tail_floor.
    reach = round(sig.fps * 3.0)
    if at_start:
        o = a
        while o > max(3, a - reach) and sig.many[o - 1] >= p.tail_floor:
            o -= 1
        if o < 3:
            return None
        outer, body = sig.mean(o - 3, o), sig.mean(min(e - 1, a + k), min(e, a + k + 3))
        x = sig.flat[a:a + k].astype(np.float32)
    else:
        o = e
        while o < min(sig.n - 3, e + reach) and sig.many[o] >= p.tail_floor:
            o += 1
        if o > sig.n - 3:
            return None
        outer, body = sig.mean(o, o + 3), sig.mean(max(a, e - k - 3), max(a + 1, e - k))
        x = sig.flat[e - k:e].astype(np.float32)[::-1]
    if float(np.abs(outer - body).mean()) < p.diff:
        return None
    alpha, res, _ = blend_fit(outer, body, x)   # x runs from the boundary into the shot
    if float(np.median(res)) > p.blend_res or float(alpha[0]) < p.tail_alpha:
        return None
    k = min(e - a, k + p.margin_frames)
    first, end = (a, a + k) if at_start else (e - k, e)
    return Fix("tail", first, end, f"many {float(m[:k].max()):.2f}, {k} frames, blend {float(np.median(res)):.2f}")


def edge_fix(sig: Signals, a: int, e: int, at_start: bool, other_is_shot: bool, p: RepairParams) -> Fix | None:
    """Edge of the shot [a, e). Among the first (last) edge_frames frames, look for a step after
    which the picture calms down: it is at least edge_diff and edge_ratio times larger than any
    step over the next half second inside the shot. Then the frames before it don't belong to the shot. If
    beyond the edge there is a shot and these frames look like its edge frame, the boundary moves; otherwise,
    if their pattern is different or the step is very large, it is a flash, a broken frame or a blended frame,
    and they are moved out."""
    r, w = p.edge_frames, max(4, round(sig.fps * 0.5))
    if e - a < 2 * r + 4:
        return None
    if at_start:
        steps = sig.d1[a + 1:a + r + 1]              # step j: between frames a+j-1 and a+j
        j = int(np.argmax(steps)) + 1
        calm = sig.d1[a + j + 1:min(e, a + j + 1 + w)]
        first, end, inner, outer, moved = a, a + j, a + j - 1, a - 1, a + j
    else:
        steps = sig.d1[e - r:e][::-1]                # step j: between frames e-j-1 and e-j
        j = int(np.argmax(steps)) + 1
        calm = sig.d1[max(a + 1, e - j - w):e - j]
        first, end, inner, outer, moved = e - j, e, e - j, e, e - j
    s = float(steps[j - 1])
    if len(calm) < 3 or s < p.edge_diff or s < p.edge_ratio * (float(calm.max()) + 1.0):
        return None
    if other_is_shot and 0 <= outer < sig.n:
        same = float(np.abs(sig.flat[inner].astype(np.float32) - sig.flat[outer].astype(np.float32)).mean())
        if same <= p.edge_side * s:
            b = a if at_start else e
            return Fix("shift", b, moved, f"{moved - b:+d} frames, step {s:.0f}")
    # A brightness jump on the same pattern (old film flicker near a splice) is not a defect: move frames out
    # only if the frame pattern is different or it is a strong flash.
    body = inner + 1 if at_start else inner - 1
    corr = shift_corr(sig.flat[inner], sig.flat[body])
    if corr >= p.edge_corr and s < p.edge_flash:
        return None
    return Fix("junk", first, end, f"{end - first} frames, step {s:.0f}, corr {corr:.2f}")


def black_fix(sig: Signals, a: int, e: int, at_start: bool, min_step: float, max_frames: int = 2) -> Fix | None:
    """One or two black frames at a shot edge (three or more were already moved out by the first cut)."""
    if sig.black is None or e - a <= 2 * max_frames + 2:
        return None
    m = sig.black[a:e] if at_start else sig.black[a:e][::-1]
    k = 0
    while k <= max_frames and m[k]:
        k += 1
    if not 0 < k <= max_frames:
        return None
    # In a dark shot single frames are black on their own: cut them only if a picture follows.
    step = float(sig.d1[a + k] if at_start else sig.d1[e - k])
    if step < min_step:
        return None
    return Fix("junk", a, a + k, "black frames") if at_start else Fix("junk", e - k, e, "black frames")


def find_joins(pieces: list[Piece], sig: Signals, p: RepairParams) -> list[Fix]:
    """False boundaries between two shots: source adaptive, TransNetV2 is silent, the picture is the same
    (both the neighbouring frames and the means of three frames before and after)."""
    out = []
    for prev, pc in zip(pieces, pieces[1:]):
        c = pc.first
        if prev.kind != "shot" or pc.kind != "shot" or pc.source != "adaptive":
            continue
        if float(sig.single[max(0, c - 2):c + 3].max()) >= p.join_tn or float(sig.d1[c]) > p.join_diff:
            continue
        before, after = sig.mean(max(prev.first, c - 3), c), sig.mean(c, min(pc.end, c + 3))
        diff = float(np.abs(before - after).mean())
        if diff > p.join_diff:
            continue
        corr = shift_corr(sig.flat[c - 1], sig.flat[c])
        if corr >= p.join_corr:
            out.append(Fix("join", c, c, f"diff {diff:.1f}, corr {corr:.2f}"))
    return out


def apply_joins(pieces: list[Piece], joins: list[Fix]) -> list[Piece]:
    drop = {f.first for f in joins}
    out: list[Piece] = []
    for pc in pieces:
        if out and pc.first in drop and pc.kind == "shot" and out[-1].kind == "shot":
            out[-1] = Piece(out[-1].first, pc.end, "shot", out[-1].source)
        else:
            out.append(pc)
    return out


def run(pieces: list[Piece], sig: Signals, p: RepairParams, min_len: int) -> tuple[list[Piece], list[Fix]]:
    """The whole second pass: joining false boundaries, then the other fixes on whole shots.
    Returns the new layout and all fixes."""
    joins = find_joins(pieces, sig, p) if p.joins else []
    pieces = apply_joins(pieces, joins)
    fixes = plan(pieces, sig, p, min_len)
    return apply(pieces, fixes, min_len), joins + fixes


def plan(pieces: list[Piece], sig: Signals, p: RepairParams, min_len: int) -> list[Fix]:
    """Fixes inside shots and at their edges (without joining false boundaries). The order of applying is in apply."""
    fixes: list[Fix] = []
    for i, pc in enumerate(pieces):
        if pc.kind != "shot":
            continue
        a, e = pc.first, pc.end
        if p.dissolves:
            fixes += shot_fixes(sig, a, e, p)
        prev = pieces[i - 1] if i else None
        nxt = pieces[i + 1] if i + 1 < len(pieces) else None
        if p.dissolves and e - a > 2 * min_len:
            for at_start in (True, False):
                f = tail_fix(sig, a, e, at_start, p)
                if f is not None:
                    fixes.append(f)
        if p.edges:
            for at_start, other in ((True, prev), (False, nxt)):
                if other is None:
                    continue  # edge of the film
                f = black_fix(sig, a, e, at_start, p.edge_diff) or edge_fix(sig, a, e, at_start, other.kind == "shot", p)
                if f is not None:
                    fixes.append(f)
    return fixes


def apply(pieces: list[Piece], fixes: list[Fix], min_len: int) -> list[Piece]:
    """Layout with the fixes applied: boundary shifts first, then splits and moved-out
    frames. No shots shorter than min_len remain: a fix that would leave one is not
    applied (applied = False and the reason in note), except frames moved out at an edge: they
    are extended to the edge, as in recut. Coverage of the film without gaps or overlaps is kept."""
    from .recut import Op, split_piece

    out = list(pieces)
    index = {pc.first: i for i, pc in enumerate(out)}
    moved: dict[int, int] = {}   # boundary -> where a shift put it
    for f in fixes:
        if f.kind != "shift":
            continue
        if f.first in moved:
            # Both shots at a boundary can ask to move it; the first shift stands.
            f.applied, f.note = False, f"boundary already moved to frame {moved[f.first]} by another fix"
            continue
        i = index.get(f.first)
        if i is None or i == 0:
            f.applied, f.note = False, "boundary not found"
            continue
        left, right = out[i - 1], out[i]
        if f.end - left.first < min_len or right.end - f.end < min_len:
            f.applied, f.note = False, "would leave a shot shorter than the minimum"
            continue
        out[i - 1] = Piece(left.first, f.end, left.kind, left.source)
        out[i] = Piece(f.end, right.end, right.kind, right.source)
        del index[f.first]
        index[f.end] = i
        moved[f.first] = f.end
    done: list[Piece] = []
    rest = [f for f in fixes if f.kind != "shift"]
    for pc in out:
        mine, ops = [], []
        for f in rest if pc.kind == "shot" else []:
            lo, hi = max(f.first, pc.first), min(f.end, pc.end)   # frames at a boundary lie in two shots
            if lo < hi:
                mine.append(f)
                ops.append(Op(lo, lo, hi, f.kind))
        if not mine:
            done.append(pc)
            continue
        parts = split_piece(pc, ops, min_len, dissolve_source=FIX_DISSOLVE)
        if len(parts) == 1 and parts[0].kind != "shot":
            # The fix would take the whole shot. This pass doesn't remove shots: the shot stays as it was.
            for f in mine:
                f.applied, f.note = False, "would take the whole shot"
            done.append(pc)
            continue
        for f, o in zip(mine, ops):
            f.applied = f.applied and o.applied
            if not o.applied and o.note:
                f.note = o.note
        done += parts
    joined: list[Piece] = []
    for pc in done:
        if joined and pc.kind == "transition" and joined[-1].kind == "transition":
            joined[-1] = Piece(joined[-1].first, pc.end, "transition", joined[-1].source)
        else:
            joined.append(pc)
    return joined


def signals(stats, single: np.ndarray, many: np.ndarray, cache, fps: float) -> Signals:
    """Signals from the film's statistics and the vector cache: only grid frames are used, so the answer
    doesn't depend on what else is in the cache."""
    from .detect import black_mask
    from .embed import grid_indices

    grid = grid_indices(stats.times)
    have = np.isin(grid, cache.indices)
    grid = grid[have]
    gv = cache.vectors[cache.rows(grid)].astype(np.float32) if len(grid) else np.zeros((0, 1), np.float32)
    if len(gv):
        gv /= np.maximum(np.linalg.norm(gv, axis=1, keepdims=True), 1e-12)
    return Signals(stats.tiny, single, many, fps, grid, gv, black_mask(stats))
