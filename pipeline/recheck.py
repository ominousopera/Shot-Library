"""Second check of the cut by frame vectors: proposals.

Two kinds of proposals, with contact sheets for review:

Split (two subjects in one shot). Two independent signs:
  * by meaning: the grid frame vectors before and after some point of the shot differ
    a lot, and the change takes no more than a couple of seconds. A pan also changes
    the meaning of the frame, but gradually: over a second and a half the picture is almost the same;
  * by picture: the tiny 16×9 frames from data/stats/ show the dissolve pattern:
    stable, then a frame that looks like a mix of its neighbours, then stable again.
  The kind of change is refined with the TransNetV2 probabilities below the cut threshold.

Join (false dissolve): the frames right before and right after a dissolve that was moved out
are close in meaning, and the frames inside don't look like a mix of two pictures. A dissolve
between two similar setups (clouds into clouds) isn't undone this way: its
middle is exactly a mix.

Output: data/reports/recheck.md and .json, sheets recheck-<hash>-split.jpg and
recheck-<hash>-merge.jpg. The "split" and "join" levels are applied by pipeline/recut.py.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path

import numpy as np

from . import sheets as sheetlib
from .embed import FrameCache, edge_frames, grid_indices, shot_frames

log = logging.getLogger("pipeline")

# Report labels of a split proposal, also stored in recheck.json. Tier: SPLIT is applied by recut, CHECK and KEEP
# are only shown.
SPLIT, CHECK, KEEP = "split", "check", "don't split"
TIERS = (SPLIT, CHECK, KEEP)
# Sign that found the change: frame vectors (meaning) or the 16×9 dissolve pattern (picture).
BY_MEANING, BY_PICTURE = "meaning", "picture"
# Kind of change at the proposed point.
CUT, DISSOLVE, NO_TRANSITION = "cut", "dissolve", "change without a clear transition"


@dataclass(frozen=True)
class RecheckParams:
    """Thresholds of the second check and of applying it. settings.toml, [recut], sets the main ones, the rest keep
    the defaults below; for a single film, [recut.films."<hash prefix>"]."""

    split_sem: float = 0.86      # similarity of the mean vectors of the shot's two parts at most
    split_local: float = 0.80    # similarity of the frames 1 s before and 1 s after the change point at most
    min_side: int = 2            # grid frames on each side (about a second)
    blend_diff: float = 15.0     # mean 16×9 frame difference before and after the change, 0..255, at least
    blend_ratio: float = 2.0     # the change is this many times larger than the motion before and after
    blend_res: float = 0.25      # residual after fitting the mix, as a share of the frame difference, at most
    blend_sem: float = 0.90      # meaning 1 s before and 1 s after no closer than this: otherwise light or motion
    blend_sem_max: float = 0.96  # from blend_sem up to this: "check by eye"; above it, not shown
    merge_sem: float = 0.88      # similarity of the frames before and after the dissolve at least
    merge_res: float = 0.30      # residual of the mix fit inside the dissolve at least (the middle is not a mix)
    # Applying (pipeline/recut.py): the exact frame boundary.
    search_seconds: float = 1.5  # where to look for the exact boundary around the proposed point
    change_sem: float = 0.95     # window edges closer in meaning than this: no change in the window
    cut_step: float = 0.6        # one step between frames gives this share of the drop: a hard cut
    dissolve_edge: float = 0.1   # dissolve edge: blending below this share of the drop
    margin_frames: int = 3       # margin on each side of a dissolve that is moved out
    fallback_seconds: float = 0.75  # no blending found: this much is moved out on each side
    # Joining a chopped shot by vectors (timelapses): an adaptive-only boundary between shots, at least one of
    # which is shorter than chop_short s, is undone if the vectors of the last frame before and the first frame
    # after are closer than chop_sim. 0 turns it off.
    chop_sim: float = 0.0
    chop_short: float = 0.5

    def to_json(self) -> dict:
        return asdict(self)


def params_for(settings: dict, file_hash: str) -> RecheckParams:
    """Common thresholds from [recut] with [recut.films."<hash prefix>"] on top."""
    base = {k: v for k, v in settings.items() if k != "films"}
    for prefix, override in (settings.get("films") or {}).items():
        if file_hash.startswith(str(prefix).lower()):
            base.update(override)
    unknown = set(base) - set(RecheckParams.__dataclass_fields__)
    if unknown:
        raise ValueError(f"[recut]: unknown keys {', '.join(sorted(unknown))}")
    return RecheckParams(**base)


DEFAULT = RecheckParams()


@dataclass
class Split:
    shot_no: int
    shot_start: float
    shot_end: float
    frame: int                # proxy frame before which the boundary is proposed
    time: float
    lo: int                   # proposed dissolve: frames lo..hi (for a hard change lo = hi = frame)
    hi: int
    sources: list[str] = field(default_factory=list)  # BY_MEANING, BY_PICTURE or both
    kind: str = ""            # CUT, DISSOLVE or NO_TRANSITION
    tier: str = ""            # SPLIT, CHECK or KEEP
    sem: float | None = None  # similarity of the shot's two parts
    local: float | None = None
    many: float = 0.0         # highest TransNetV2 dissolve probability nearby
    single: float = 0.0


@dataclass
class Merge:
    shot_no: int              # record number of the dissolve
    time: float
    frames: int
    tn_score: float | None
    sem: float                # similarity of the frames right before and right after
    res: float                # residual of the mix fit inside
    diff: float               # 16×9 frame difference before and after
    proposed: bool
    before: int = 0
    after: int = 0


# --- picture: fitting a mix ---------------------------------------------------------

def blend_fit(a: np.ndarray, b: np.ndarray, m: np.ndarray) -> tuple[np.ndarray, np.ndarray, float]:
    """How much the frames m look like the mix α·a + (1-α)·b. Returns α, the residual
    (as a share of the difference between a and b) and the mean difference between a and b."""
    a, b = a.astype(np.float32).ravel(), b.astype(np.float32).ravel()
    m = m.reshape(len(m), -1).astype(np.float32)
    d = a - b
    nd2 = float(d @ d) + 1e-6
    alpha = np.clip((m - b) @ d / nd2, 0, 1)
    res = np.linalg.norm(m - (alpha[:, None] * a + (1 - alpha[:, None]) * b), axis=1) / np.sqrt(nd2)
    return alpha, res, float(np.abs(d).mean())


def blend_scan(tiny: np.ndarray, allowed: np.ndarray, fps: float, p: RecheckParams = DEFAULT
               ) -> list[tuple[int, int, int]]:
    """Places with the dissolve pattern: (centre, first, last frame). allowed: where to look."""
    t2 = tiny.reshape(len(tiny), -1).astype(np.float32)
    n = len(t2)
    hits = []
    chunk = 20000  # positions at a time: at 60 fps and three hours the full array would take gigabytes
    for w in (round(fps * 0.5), round(fps * 1.0), round(fps * 1.5)):
        for c0 in range(2 * w, n - 2 * w, chunk):
            hits += _blend_hits(t2, np.arange(c0, min(c0 + chunk, n - 2 * w)), w, allowed, p)
    return _group_hits(hits, fps)


def _blend_hits(t2: np.ndarray, t: np.ndarray, w: int, allowed: np.ndarray, p: RecheckParams) -> list:
    a, b, m = t2[t - w], t2[t + w], t2[t]
    d = a - b
    nd2 = (d * d).sum(1) + 1e-6
    alpha = np.clip(((m - b) * d).sum(1) / nd2, 0, 1)
    res = np.linalg.norm(m - (alpha[:, None] * a + (1 - alpha[:, None]) * b), axis=1) / np.sqrt(nd2)
    diff = np.abs(d).mean(1)
    motion = np.maximum(np.abs(a - t2[t - 2 * w]).mean(1), np.abs(t2[t + 2 * w] - b).mean(1)) + 1
    ok = ((diff >= p.blend_diff) & (diff / motion >= p.blend_ratio) & (res <= p.blend_res)
          & (alpha > 0.25) & (alpha < 0.75) & allowed[t])
    return [(int(x), w) for x in t[ok]]


def _group_hits(hits: list, fps: float) -> list[tuple[int, int, int]]:
    hits.sort()
    groups: list[list[tuple[int, int]]] = []
    for x, w in hits:
        if groups and x - groups[-1][-1][0] <= fps:
            groups[-1].append((x, w))
        else:
            groups.append([(x, w)])
    out = []
    for g in groups:
        centre = g[len(g) // 2][0]
        out.append((centre, min(x - w for x, w in g), max(x + w for x, w in g)))
    return out


# --- meaning: the change point inside a shot ---------------------------------------------------

def semantic_split(v: np.ndarray, min_side: int = DEFAULT.min_side) -> tuple[float, int, float] | None:
    """The best point to split the shot in two by the grid frame vectors: (similarity of the parts,
    number of the first frame of the second part, similarity of the frames around the point)."""
    k = len(v)
    if k < 2 * min_side:
        return None
    v = v.astype(np.float32)
    best = None
    csum = np.cumsum(v, axis=0)
    total = csum[-1]
    for j in range(min_side, k - min_side + 1):
        left, right = csum[j - 1], total - csum[j - 1]
        s = float(left @ right / (np.linalg.norm(left) * np.linalg.norm(right) + 1e-12))
        if best is None or s < best[0]:
            best = (s, j)
    s, j = best
    a, b = v[max(0, j - 2)], v[min(k - 1, j + 1)]
    local = float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-12))
    return s, j, local


def review_film(shots: list, cache: FrameCache, stats, tn: dict, fps: Fraction,
                p: RecheckParams = DEFAULT) -> tuple[list[Split], list[Merge]]:
    """Proposals for the cut records in shots (dicts with fields as in the shots table).
    Only grid frames, middle frames of short shots and frames at dissolve edges are used,
    so the answer doesn't depend on what else is in the cache."""
    times, tiny = stats.times, stats.tiny
    n = len(times)
    grid = grid_indices(times)
    edge = edge_frames(fps)
    f = float(fps)
    margin = round(f * 0.5)
    single, many = tn["single"], tn["many"]
    content = stats.components.astype(np.float64).mean(axis=1)
    allowed = np.zeros(n, bool)
    owner = np.full(n, -1)
    normal = [s for s in shots if not s["is_black"] and not s["is_transition"]]
    for k, s in enumerate(normal):
        a, c = s["first_index"], s["first_index"] + s["frame_count"]
        owner[a:c] = k
        allowed[a + margin:c - margin] = True

    splits: list[Split] = []
    # by meaning
    for k, s in enumerate(normal):
        idx = shot_frames(s["first_index"], s["frame_count"], grid, edge)
        r = semantic_split(cache.vectors[cache.rows(idx)], p.min_side)
        if r is None:
            continue
        sem, j, local = r
        if sem > p.split_sem or local > p.split_local:
            continue
        lo, hi = int(idx[j - 1]), int(idx[j])
        # exact boundary: the frame with the largest picture change between grid frames
        frame = lo + 1 + int(np.argmax(content[lo + 1:hi + 1])) if hi > lo else hi
        splits.append(Split(s["shot_no"], s["start_time"], s["end_time"], frame, float(times[frame]),
                            frame, frame, [BY_MEANING], sem=round(sem, 3), local=round(local, 3)))
    # by picture
    def near_vec(i: int, s) -> np.ndarray:
        """Vector of the grid frame of the same shot nearest to i."""
        idx = shot_frames(s["first_index"], s["frame_count"], grid, edge)
        j = idx[np.argmin(np.abs(idx - i))]
        return cache.vectors[cache.rows(np.array([j]))[0]].astype(np.float32)

    for centre, lo, hi in blend_scan(tiny, allowed, f, p):
        k = owner[centre]
        if k < 0:
            continue
        s = normal[k]
        around = float(near_vec(centre - round(f), s) @ near_vec(centre + round(f), s))
        if around > p.blend_sem_max:
            continue
        lo = max(lo, s["first_index"] + 1)
        hi = min(hi, s["first_index"] + s["frame_count"] - 2)
        near = [x for x in splits if x.shot_no == s["shot_no"] and abs(x.frame - centre) <= f * 1.5]
        if near:
            if BY_PICTURE not in near[0].sources:
                near[0].sources.append(BY_PICTURE)
            near[0].lo, near[0].hi = min(near[0].lo, lo), max(near[0].hi, hi)
            continue
        splits.append(Split(s["shot_no"], s["start_time"], s["end_time"], centre, float(times[centre]),
                            lo, hi, [BY_PICTURE], local=round(around, 3)))
    for x in splits:
        w = slice(max(0, x.frame - round(f)), min(n, x.frame + round(f)))
        x.many, x.single = round(float(many[w].max()), 3), round(float(single[w].max()), 3)
        peak = content[max(1, x.frame - 1):x.frame + 2].max()
        base = np.median(content[max(1, x.frame - round(f)):x.frame + round(f)]) + 1e-6
        if x.single >= 0.3 or peak / base >= 4:
            x.kind = CUT
        elif BY_PICTURE in x.sources or x.many >= 0.15:
            x.kind = DISSOLVE
        else:
            x.kind = NO_TRANSITION
        if x.kind == NO_TRANSITION:
            x.tier = KEEP  # meaning changed without a transition: usually camera movement
        elif BY_MEANING in x.sources or (x.local is not None and x.local <= p.blend_sem):
            x.tier = SPLIT
        else:
            x.tier = CHECK  # dissolve pattern with similar meaning: light, motion or a dissolve
    splits.sort(key=lambda x: x.frame)

    merges: list[Merge] = []
    for i, s in enumerate(shots):
        if not s["is_transition"] or i == 0 or i + 1 >= len(shots):
            continue
        prev, nxt = shots[i - 1], shots[i + 1]
        if prev["is_black"] or nxt["is_black"] or prev["is_transition"] or nxt["is_transition"]:
            continue  # fade to black or a chain of dissolves: not a false dissolve inside a setup
        before = max(prev["first_index"], s["first_index"] - 2)
        after = min(nxt["first_index"] + nxt["frame_count"] - 1, s["first_index"] + s["frame_count"] + 1)
        va, vb = cache.vectors[cache.rows(np.array([before, after]))].astype(np.float32)
        sem = float(va @ vb / (np.linalg.norm(va) * np.linalg.norm(vb)))
        inner = tiny[s["first_index"]:s["first_index"] + s["frame_count"]]
        _, res, diff = blend_fit(tiny[before], tiny[after], inner)
        r = float(np.median(res))
        merges.append(Merge(s["shot_no"], float(s["start_time"]), s["frame_count"], s["tn_score"],
                            round(sem, 3), round(r, 3), round(diff, 1),
                            sem >= p.merge_sem and r >= p.merge_res, before, after))
    return splits, merges


def merge_frames(shots: list) -> np.ndarray:
    """Frames right before and after each dissolve: their vectors are needed to undo it."""
    out = []
    for i, s in enumerate(shots):
        if s["is_transition"] and 0 < i < len(shots) - 1:
            out += [max(shots[i - 1]["first_index"], s["first_index"] - 2),
                    min(shots[i + 1]["first_index"] + shots[i + 1]["frame_count"] - 1,
                        s["first_index"] + s["frame_count"] + 1)]
    return np.unique(np.array(out, dtype=np.int64))


# --- sheets ---------------------------------------------------------------------------

def plan_sheets(title: str, splits: list[Split], merges: list[Merge], times: np.ndarray,
                fps: float, p: RecheckParams = DEFAULT) -> dict:
    step = max(1, round(fps * 0.5))
    by_tier: dict[str, list] = {t: [] for t in TIERS}
    for x in splits:
        idx = [x.frame + d * step for d in (-3, -2, -1, 0, 1, 2, 3)]
        idx = [i for i in idx if 0 <= i < len(times)]
        src = "+".join(x.sources)
        extra = (f", parts {x.sem:.2f}" if x.sem is not None else "") + \
            (f", around {x.local:.2f}" if x.local is not None else "")
        by_tier[x.tier].append(sheetlib.Group(
            f"{sheetlib.tc(times, x.frame)} shot {x.shot_no}: {x.kind} ({src}{extra}, dissolve prob. {x.many:.2f})",
            idx, [f"{(i - x.frame) / fps:+.1f} s" for i in idx], {x.frame}))
    notes = {
        SPLIT: "A cut or a dissolve inside the shot, the meaning before and after differs. Applied "
               "automatically. Frames 0.5 s apart, the red line is the proposed point (the exact boundary "
               "is found from the frames, see the sheet recut-<hash>-applied.jpg).",
        CHECK: "The dissolve pattern on the 16×9 frames, but the meaning before and after is similar ("
               f"{p.blend_sem} to {p.blend_sem_max}). These are dissolves between similar setups as well as "
               "light changes within one setup. Not applied automatically.",
        KEEP: "The meaning of the frame changed with no sign of a transition: usually a pan or a handheld camera. "
              "It is one setup, shown for reference.",
    }
    split_secs = [sheetlib.Section(f"{t.capitalize()}: {len(g)}", notes[t], g)
                  for t, g in by_tier.items() if g]
    mg, kept = [], []
    for m in merges:
        idx = [m.before, (m.before + m.after) // 2, m.after]
        g = sheetlib.Group(f"{sheetlib.tc(times, m.before)} dissolve {m.frames} fr.: meaning {m.sem:.2f}, "
                           f"mix {m.res:.2f}", idx, ["before", "middle", "after"],
                           color=sheetlib.ACCENT if m.proposed else sheetlib.FG)
        (mg if m.proposed else kept).append(g)
    merge_secs = [sheetlib.Section(
        f"Proposed to join: {len(mg)}",
        f"The frames before and after the dissolve are close in meaning (from {p.merge_sem}), and the middle "
        f"doesn't look like their mix (residual from {p.merge_res}). Then the dissolve is false: the shot before, "
        "the dissolve and the shot after become one shot.", mg),
        sheetlib.Section(f"Kept as dissolves: {len(kept)}",
                         "For comparison: real dissolves, by these signs they stay.", kept)]
    return {"split": (f"{title}: proposed splits", "", split_secs or [
                sheetlib.Section("No proposals", "", [])]),
            "merge": (f"{title}: false dissolves", "", merge_secs)}


def _tc(t: float) -> str:
    t = round(t, 2)        # rounded first: 59.999 s is 0:01:00.00, not 0:00:60.00
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def write_md(path: Path, r: dict) -> None:
    """recheck.md from recheck.json. Proposals are grouped by tier; a tier stored in the file that isn't in TIERS
    gets its own group after them, under its own name. The header shows the common thresholds; a film with its
    own thresholds ([recut.films."<hash prefix>"]) lists those that differ under its heading."""
    th = r["thresholds"]
    lines = ["# Second check of the cut by frame vectors: proposals\n",
             "Proposals are computed on the original cut (adaptive + TransNetV2, black gaps, dissolves). "
             f"The `recut` command applies the \"{SPLIT}\" and \"join\" levels, `recheck` only shows them. "
             "Sheets: `recheck-<hash>-split.jpg` (what to split) and `recheck-<hash>-merge.jpg` (what to join), "
             "what was applied is on `recut-<hash>-applied.jpg`.\n",
             "Thresholds: " + ", ".join(f"{k} = {v}" for k, v in th.items()) + ".\n"]
    for h, f in r["films"].items():
        lines.append(f"## {' '.join(str(f['title']).split())} ({h})\n")
        own = {k: v for k, v in (f.get("thresholds") or {}).items() if th.get(k) != v}
        if own:
            lines.append("Own thresholds for this film: " + ", ".join(f"{k} = {v}" for k, v in own.items()) + ".\n")
        tiers = list(TIERS) + sorted({x["tier"] for x in f["splits"]} - set(TIERS))
        for tier in tiers:
            xs = [x for x in f["splits"] if x["tier"] == tier]
            lines.append(f"**{tier.capitalize()}: {len(xs)}**\n")
            if xs:
                lines += ["| Time | Shot | What | Signs | Parts | Around | Dissolve prob. |",
                          "|---|---|---|---|---|---|---|"]
                for x in xs:
                    sem = f"{x['sem']:.2f}" if x["sem"] is not None else ""
                    loc = f"{x['local']:.2f}" if x["local"] is not None else ""
                    lines.append(f"| {_tc(x['time'])} | {x['shot_no']} | {x['kind']} | {'+'.join(x['sources'])} | "
                                 f"{sem} | {loc} | {x['many']:.2f} |")
                lines.append("")
        ms = [m for m in f["merges"] if m["proposed"]]
        lines.append(f"**Join (false dissolve): {len(ms)} of {len(f['merges'])}**\n")
        for m in ms:
            lines.append(f"- {_tc(m['time'])}, dissolve {m['frames']} fr.: meaning {m['sem']:.2f}, mix {m['res']:.2f}")
        lines.append("")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
