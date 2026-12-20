"""Applying the second check of the cut: splits and joins by frame vectors.

Pipeline order: prepare -> cut -> subs -> embed -> recut -> index.

recut takes the original layout afresh every time (detect_layout on the statistics
and TransNetV2 probabilities with the parameters from [detector]), not the shots from the database.
The proposals are built on it (pipeline/recheck.py), the "split" and "join" levels
are applied, and the result replaces the film's shots in the database. So a
repeated run gives the same result, and cut from scratch followed by recut leave
no traces of a previous run.

The exact boundary is found not on the vector grid (0.5 s) but from the vectors of every
frame in a search_seconds window around the proposed point (they are computed and
go into the same cache):
  * a hard change: a jump between two neighbouring frames from "like before" to "like after";
  * a dissolve: frames whose meaning is between "before" and "after"; they are moved out
    as a separate is_transition = 1 record with a margin of margin_frames frames;
  * if the meaning in the window doesn't change: the stretch where TransNetV2 sees a transition
    below the cut threshold, otherwise fallback_seconds of margin on both sides:
    better to lose a second than to leave blended frames in the shot.
A false dissolve is joined: the shot before, the dissolve and the shot after become one shot.

After that comes a second pass on saved data (pipeline/repair.py, section
[repair]): false boundaries, dissolve windows and tails, edges. The edges of the frames it moves out
are marked fix_dissolve.

cut_source of new boundaries: vec_cut (hard change), vec_dissolve (edge of a
dissolve that was moved out). Output: data/reports/recut.json, recheck.json, recheck.md, sheets
recheck-<hash>-split/merge.jpg (proposals) and recut-<hash>-applied.jpg (what was
applied: frames at the edges of each new boundary).
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from pathlib import Path

import numpy as np

from . import sheets as sheetlib
from .config import disk_full
from .recheck import SPLIT, RecheckParams, merge_frames, params_for, plan_sheets, review_film, write_md
from .transitions import Piece

log = logging.getLogger("pipeline")

VEC_CUT = "vec_cut"
VEC_DISSOLVE = "vec_dissolve"

# How the exact boundary of a proposal was found (Op.method, a report label stored in recut.json).
BY_CUT = "cut"
BY_FRAMES = "dissolve by frames"
BY_TRANSNET = "dissolve by TransNetV2"
WITH_MARGIN = "with margin"


@dataclass
class Op:
    """How to apply one "split" proposal: a hard boundary (first == end)
    or a dissolve moved out [first, end)."""
    anchor: int        # proposed point, proxy frame
    first: int
    end: int
    method: str        # BY_CUT, BY_FRAMES, BY_TRANSNET or WITH_MARGIN
    shot_no: int = -1  # shot number in the original cut
    applied: bool = True
    note: str = ""

    @property
    def is_cut(self) -> bool:
        return self.first == self.end


# --- exact boundary ------------------------------------------------------------------

def _runs(mask: np.ndarray, max_gap: int = 1) -> list[tuple[int, int]]:
    """Stretches of True [start, end); gaps no longer than max_gap are joined."""
    idx = np.flatnonzero(mask)
    if not len(idx):
        return []
    out = [[int(idx[0]), int(idx[0]) + 1]]
    for i in idx[1:]:
        if i - out[-1][1] <= max_gap:
            out[-1][1] = int(i) + 1
        else:
            out.append([int(i), int(i) + 1])
    return [(a, b) for a, b in out]


def _nearest(runs: list[tuple[int, int]], c: int) -> tuple[int, int] | None:
    if not runs:
        return None
    return min(runs, key=lambda r: 0 if r[0] <= c < r[1] else min(abs(c - r[0]), abs(c - r[1] + 1)))


def window(a: int, e: int, c: int, fps: float, p: RecheckParams) -> np.ndarray:
    """Frames whose vectors refine the boundary of proposal c in the shot [a, e)."""
    r = max(2, round(fps * p.search_seconds))
    return np.arange(max(a, c - r), min(e, c + r + 1), dtype=np.int64)


def refine(a: int, e: int, c: int, frames: np.ndarray, vectors: np.ndarray, many: np.ndarray,
           fps: float, p: RecheckParams) -> Op:
    """Exact boundary for the proposal at point c inside the shot [a, e).

    frames and vectors are the window frames around c in sequence and their vectors. Each frame
    is decomposed as α·"before" + (1-α)·"after", where "before" and "after" are the mean
    vectors of the three outermost frames of the window. Within one setup the vector barely
    changes even with motion, so α stays high before the change and low
    after it. If one step gives at least cut_step of the whole drop, it is a hard
    cut. Otherwise a dissolve: the frames between the "before" and "after" levels (with a margin of
    dissolve_edge of the drop) are moved out with a margin of margin_frames."""
    m = p.margin_frames
    if len(frames) >= 8:
        v = vectors.astype(np.float32)
        v /= np.linalg.norm(v, axis=1, keepdims=True)
        ref_a, ref_b = v[:3].mean(0), v[-3:].mean(0)
        d = ref_a - ref_b
        if float(ref_a @ ref_b) / (np.linalg.norm(ref_a) * np.linalg.norm(ref_b)) < p.change_sem:
            alpha = np.clip((v - ref_b) @ d / float(d @ d), 0, 1)
            step = alpha[:-1] - alpha[1:]
            j = int(np.argmax(step))  # the steepest descent: between j and j + 1
            # The "before" and "after" levels from the window itself: after a cut α doesn't always fall to zero.
            top = float(np.quantile(alpha[:j + 1], 0.9))
            bottom = float(np.quantile(alpha[j + 1:], 0.1))
            span = top - bottom
            if span > 0 and step[j] >= p.cut_step * span:
                return Op(c, int(frames[j + 1]), int(frames[j + 1]), BY_CUT)
            # Dissolve edges from a smoothed curve: noise inside a setup doesn't stretch the dissolve,
            # and a weak overlay (more than dissolve_edge of the drop) doesn't end up in the shot.
            smooth = np.array([np.median(alpha[max(0, i - 1):i + 2]) for i in range(len(alpha))])
            upper, lower = top - p.dissolve_edge * span, bottom + p.dissolve_edge * span
            lo = j
            while lo > 0 and smooth[lo] < upper:
                lo -= 1
            hi = j + 1
            while hi < len(alpha) - 1 and smooth[hi] > lower:
                hi += 1
            if hi - lo == 1:
                return Op(c, int(frames[hi]), int(frames[hi]), BY_CUT)
            return Op(c, max(a, int(frames[lo + 1]) - m), min(e, int(frames[hi - 1]) + 1 + m),
                      BY_FRAMES)
    # The meaning in the window barely changes: the transition is looked for with TransNetV2 below the cut threshold.
    if len(frames):
        w0 = int(frames[0])
        run = _nearest([x for x in _runs(many[w0:int(frames[-1]) + 1] >= 0.1) if x[1] - x[0] >= 3], c - w0)
        if run is not None:
            return Op(c, max(a, w0 + run[0] - m), min(e, w0 + run[1] + m), BY_TRANSNET)
    f = max(1, round(fps * p.fallback_seconds))
    return Op(c, max(a, c - f), min(e, c + f), WITH_MARGIN)


# --- joining a chopped shot by vectors -------------------------------------------

def chop_candidates(pieces: list[Piece], fps: float, p: RecheckParams) -> list[int]:
    """Numbers of the pieces whose leading boundary is a candidate for joining: both neighbours are shots,
    only adaptive set the boundary, at least one neighbour is shorter than chop_short."""
    short = max(1, round(fps * p.chop_short))
    out = []
    for i in range(1, len(pieces)):
        a, b = pieces[i - 1], pieces[i]
        if a.kind == "shot" and b.kind == "shot" and b.source == "adaptive" and \
                min(a.end - a.first, b.end - b.first) < short:
            out.append(i)
    return out


def boundary_frames(pieces: list[Piece], cand: list[int]) -> np.ndarray:
    """Frames whose vectors are needed: the last one before the boundary and the first one after."""
    fr = [x for i in cand for x in (pieces[i].first - 1, pieces[i].first)]
    return np.unique(np.array(fr, dtype=np.int64))


def chop_merge(pieces: list[Piece], sims: dict[int, float], p: RecheckParams) -> tuple[list[Piece], list[int]]:
    """Joins neighbouring shots if the similarity of the frames across the boundary (sims: first frame of the shot
    on the right -> similarity) is at least chop_sim. Returns the layout and the joined boundaries."""
    if p.chop_sim <= 0:
        return pieces, []
    out, done = [], []
    for pc in pieces:
        if out and pc.kind == "shot" and out[-1].kind == "shot" and sims.get(pc.first, -1.0) >= p.chop_sim:
            out[-1] = Piece(out[-1].first, pc.end, "shot", out[-1].source)
            done.append(pc.first)
        else:
            out.append(pc)
    return out, done


# --- applying to the layout ----------------------------------------------------------

def merge_pieces(pieces: list[Piece], merge_at: set[int]) -> tuple[list[Piece], list[int]]:
    """False dissolves (by first frame) are merged with the shots before and after."""
    out: list[Piece] = []
    done = []
    i = 0
    while i < len(pieces):
        pc = pieces[i]
        if (pc.kind == "transition" and pc.first in merge_at and out and out[-1].kind == "shot"
                and i + 1 < len(pieces) and pieces[i + 1].kind == "shot"):
            prev = out.pop()
            out.append(Piece(prev.first, pieces[i + 1].end, "shot", prev.source))
            done.append(pc.first)
            i += 2
            continue
        out.append(pc)
        i += 1
    return out, done


def split_piece(pc: Piece, ops: list[Op], min_len: int, dissolve_source: str = VEC_DISSOLVE) -> list[Piece]:
    """The shot pc with splits and dissolves applied. No shots shorter than min_len
    remain: a hard boundary is not set at the edge of a shot, a dissolve at an edge is extended
    to the edge, close boundaries merge into one dissolve. If a dissolve would take the whole
    shot, the whole shot becomes a dissolve: it is all a blend. dissolve_source is the source of the
    boundaries after a dissolve moved out (the second pass, pipeline/repair.py, passes its own)."""
    ivs = []
    for o in sorted(ops, key=lambda o: (o.first, o.end)):
        lo, hi = max(o.first, pc.first), min(o.end, pc.end)
        if ivs and lo - ivs[-1][1] < min_len:
            ivs[-1] = [ivs[-1][0], max(ivs[-1][1], hi), ivs[-1][2] + [o]]
        else:
            ivs.append([lo, hi, [o]])
    kept = []
    for lo, hi, os_ in ivs:
        if lo - pc.first < min_len:
            if lo == hi:
                for o in os_:
                    o.applied, o.note = False, "too close to the start of the shot"
                continue
            lo = pc.first
        if pc.end - hi < min_len:
            if lo == hi:
                for o in os_:
                    o.applied, o.note = False, "too close to the end of the shot"
                continue
            hi = pc.end
        kept.append((lo, hi, os_))
    if any(lo == pc.first and hi == pc.end for lo, hi, _ in kept):
        # The shot is shorter than its transition: it is all a blend and doesn't go into search.
        for _, _, os_ in kept:
            for o in os_:
                o.note = "the whole shot split out as a dissolve"
        return [Piece(pc.first, pc.end, "transition", pc.source)]
    out, cur, src = [], pc.first, pc.source
    for lo, hi, _ in kept:
        if lo > cur:
            out.append(Piece(cur, lo, "shot", src))
        if hi > lo:
            out.append(Piece(lo, hi, "transition", src if lo == pc.first else dissolve_source))
            src = dissolve_source
        else:
            src = VEC_CUT
        cur = hi
    if cur < pc.end:
        out.append(Piece(cur, pc.end, "shot", src))
    return out


def apply_layout(pieces: list[Piece], merge_at: set[int], ops: list[Op], min_len: int
                 ) -> tuple[list[Piece], list[int]]:
    merged, done = merge_pieces(pieces, merge_at)
    out: list[Piece] = []
    for pc in merged:
        mine = [o for o in ops if pc.kind == "shot" and pc.first <= o.anchor < pc.end]
        out += split_piece(pc, mine, min_len) if mine else [pc]
    # Neighbouring dissolves are one dissolve.
    joined: list[Piece] = []
    for pc in out:
        if joined and pc.kind == "transition" and joined[-1].kind == "transition":
            joined[-1] = Piece(joined[-1].first, pc.end, "transition", joined[-1].source)
        else:
            joined.append(pc)
    return joined, done


def coverage_problems(pieces: list[Piece], n: int, min_len: int) -> list[str]:
    """Coverage of the film without gaps or overlaps, shots no shorter than min_len."""
    out = []
    if not pieces or pieces[0].first != 0 or pieces[-1].end != n:
        out.append("the layout does not cover the film from start to end")
    for x, y in zip(pieces, pieces[1:]):
        if x.end != y.first:
            out.append(f"gap or overlap at frame {x.end}")
    for pc in pieces:
        if pc.end <= pc.first:
            out.append(f"empty piece at frame {pc.first}")
        if pc.kind == "shot" and pc.end - pc.first < min_len:
            out.append(f"shot shorter than the minimum at frame {pc.first}")
    return out


# --- thumbnails --------------------------------------------------------------------------

def add_thumbs(proxy: Path, wanted: set[int], crop, out_dir: Path, expected: int) -> int:
    """Writes the missing thumbnails. Returns how many."""
    from .thumbs import JPEG_QUALITY, THUMB_WIDTH, read_frames, thumb_name, to_image

    out_dir.mkdir(parents=True, exist_ok=True)
    missing = set(wanted) - thumbs_in(out_dir)

    def save(i: int, frame: np.ndarray) -> None:
        tmp = out_dir / f"{thumb_name(i)}.part"
        to_image(frame, crop, THUMB_WIDTH).save(tmp, "JPEG", quality=JPEG_QUALITY, optimize=True)
        os.replace(tmp, out_dir / thumb_name(i))

    read_frames(proxy, missing, save, expected)
    return len(missing)


def drop_thumbs(wanted: set[int], out_dir: Path) -> int:
    """Deletes the thumbnails that no shot refers to. Returns how many. Only after the new cut is in the database:
    until then the old shots still refer to them."""
    from .thumbs import thumb_name

    extra = thumbs_in(out_dir) - set(wanted)
    for i in extra:
        (out_dir / thumb_name(i)).unlink(missing_ok=True)
    for part in out_dir.glob("*.jpg.part"):     # left by a write that was cut off (add_thumbs)
        part.unlink(missing_ok=True)
    return len(extra)


def thumbs_in(folder: Path) -> set[int]:
    return {int(p.stem) for p in folder.glob("*.jpg") if p.stem.isdigit()}


# --- the "applied" sheet ----------------------------------------------------------------

NOTHING_APPLIED = "Nothing applied"


def in_film(indices: list[int], marks: list[str], n: int) -> tuple[list[int], list[str]]:
    """The frames of a sheet group that exist (0 .. n - 1) with their notes: a dissolve that runs to the end of the
    film has no frame after it."""
    keep = [(i, m) for i, m in zip(indices, marks) if 0 <= i < n]
    return [i for i, _ in keep], [m for _, m in keep]


def applied_sheet(ops: list[Op], merged: list[tuple[int, int]], times: np.ndarray,
                  fps: float) -> list[sheetlib.Section]:
    n = len(times)
    cuts, dis = [], []
    for o in ops:
        if not o.applied:
            continue
        shift = (o.first - o.anchor) / fps if o.is_cut else ((o.first + o.end) / 2 - o.anchor) / fps
        if o.is_cut:
            cuts.append(sheetlib.Group(
                f"{sheetlib.tc(times, o.first)} shot {o.shot_no}: cut ({shift:+.1f} s from the point)",
                *in_film([o.first - 1, o.first], ["end of the shot", "start of the next"], n), {o.first}))
        else:
            mid = (o.first + o.end) // 2
            dis.append(sheetlib.Group(
                f"{sheetlib.tc(times, o.first)} shot {o.shot_no}: {o.method}, {o.end - o.first} fr.",
                *in_film([o.first - 1, mid, o.end], ["end of the shot", "middle of the dissolve", "start of the next"],
                         n), {mid, o.end}))
    mg = [sheetlib.Group(f"{sheetlib.tc(times, first)} joined: was a dissolve of {end - first} fr.",
                         *in_film([first - 1, (first + end) // 2, end], ["before", "was a dissolve", "after"], n))
          for first, end in merged]
    secs = [sheetlib.Section(f"New hard boundaries: {len(cuts)}",
                             "The last frame of the shot before and the first frame of the shot after.", cuts),
            sheetlib.Section(f"Dissolves split out: {len(dis)}",
                             "The last frame of the shot before, the middle of the dissolve split out, the first "
                             "frame of the shot after.", dis),
            sheetlib.Section(f"False dissolves joined: {len(mg)}",
                             "The frame before the former dissolve, its middle and the frame after: now it is one "
                             "shot.", mg)]
    return [s for s in secs if s.groups]


def repair_sheet(fixes: list, times: np.ndarray) -> list[sheetlib.Section]:
    """What the second pass did (pipeline/repair.py): frames around each applied fix."""
    names = {"join": "False boundaries on the same picture: shots joined",
             "dissolve": "Dissolve windows inside a shot: split out",
             "tail": "Dissolve tails at the edge of a shot: split out", "junk": "Frames at the edge: split out",
             "shift": "Boundaries moved"}
    n = len(times)
    out = []
    for kind, heading in names.items():
        groups = []
        for x in fixes:
            if not x.applied or x.kind != kind:
                continue
            if kind == "join":
                idx, cut = [x.first - 2, x.first - 1, x.first, x.first + 1], set()
            elif kind == "shift":
                lo, hi = min(x.first, x.end), max(x.first, x.end)
                idx, cut = list(range(lo - 1, hi + 2)), {x.end}
            else:
                idx, cut = sorted({x.first - 1, x.first, (x.first + x.end) // 2, x.end - 1, x.end}), {x.first, x.end}
            idx = [i for i in idx if 0 <= i < n]
            groups.append(sheetlib.Group(f"{sheetlib.tc(times, min(x.first, n - 1))} {x.note}", idx, [], cut))
        if groups:
            out.append(sheetlib.Section(f"{heading}: {len(groups)}", "The red line is the new boundary or the edge "
                                        "of the frames split out.", groups))
    return out


# --- command -------------------------------------------------------------------------

def shot_dicts(shots) -> list[dict]:
    return [dict(shot_no=s.shot_no, first_index=s.first_index, frame_count=s.frame_count,
                 is_black=int(s.is_black), is_transition=int(s.is_transition), start_time=s.start_time,
                 end_time=s.end_time, tn_score=s.tn_score) for s in shots]


def _row_key(r) -> tuple:
    from .db import SHOT_COLUMNS

    return tuple(r[c] for c in SHOT_COLUMNS)


def run(cfg, entries, apply: bool = True) -> dict:
    """apply=False (the recheck command): only proposals and sheets, the database doesn't change."""
    import torch

    from . import db, repair
    from .cut import load_transnet, proxy_size_px, shot_rows, tn_scores, transnet_path
    from .detect import FrameStats, black_mask, detect_layout, min_frames, params_for as detector_params
    from .embed import FrameCache, TextMask, cache_path, embed_frames, wanted_frames
    from .prepare import now, setup_logging
    from .shots import build_pieces, summary, suspicious
    from .siglip import load_torch
    from .transnet_onnx import read_probabilities
    from server.models import CUT_MODEL

    cfg.ensure_dirs()
    log_path = setup_logging(cfg)
    model = None
    if any(cache_path(cfg, e.file_hash, CUT_MODEL).is_file()
           and transnet_path(cfg, e.file_hash).is_file() for e in entries):
        # Once, before the films and outside the per-film guard, as in embed: a model that doesn't load would fail
        # every film the same way, each with its own error line, and the run would go on to the index. Films
        # without the cache and the TransNet file are skipped in the loop, so they need no model.
        try:
            model = load_torch(cfg.data_dir / CUT_MODEL.source_dir,
                               "mps" if torch.backends.mps.is_available() else "cpu", spec=CUT_MODEL)
        except Exception as err:  # noqa: BLE001 — any load failure stops the command with one line
            log.exception("recut: %s didn't load", CUT_MODEL.name)
            raise SystemExit(f"recut didn't run: the {CUT_MODEL.name} model didn't load: {str(err).rstrip('.')}. "
                             f"Details in {log_path}.") from None
    conn = db.connect(cfg.db_path)
    # Reports are updated in place: a film computed by a separate run (--only) replaces its own record,
    # the rest stay. So the whole folder can be processed one film at a time, each in a fresh process.
    def _load(name: str) -> dict:
        p = cfg.reports_dir / name
        try:
            d = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        except ValueError:
            d = {}
        return d if isinstance(d, dict) and isinstance(d.get("films"), dict) else {"films": {}}

    def _save(name: str, d: dict) -> None:
        """Through a temporary file: a write cut off halfway would lose the records of the other films."""
        p = cfg.reports_dir / name
        tmp = p.with_name(p.name + ".part")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)

    report = _load("recut.json")
    proposals = _load("recheck.json")

    def ensure(cache: FrameCache, frames: np.ndarray, proxy, crop, n, path) -> FrameCache:
        """Computes missing vectors with the same text filling as embed (tmask comes from the
        current film of the loop)."""
        missing = cache.missing(frames, tmask.keys(frames))
        if not len(missing):
            return cache
        vec = embed_frames(proxy, missing, crop, n, model,
                           boxes=lambda i: tmask.boxes(), dim=CUT_MODEL.dim)
        cache = cache.merged(missing, vec, tmask.keys(missing))
        cache.save(path)
        return cache

    errors: list[str] = []
    for e in entries:
        try:
            h = e.file_hash
            row = db.get_film(conn, h)
            path = cache_path(cfg, h, CUT_MODEL)   # the cut always uses Base vectors (server/models.py)
            tn_path = transnet_path(cfg, h)
            if not row or not db.get_shots(conn, h) or not path.is_file() or not tn_path.is_file():
                if row and db.get_shots(conn, h) and not detector_params(cfg.detector, h).transnet:
                    why = "recut needs the TransNetV2 probabilities, and transnet is off in [detector]"
                elif not row or not db.get_shots(conn, h) or not tn_path.is_file():
                    why = "not cut into shots yet. Run uv run python -m pipeline all"
                else:
                    why = "no frame vectors yet. Run uv run python -m pipeline all"
                print(f"{e.short_title}: skipped, {why}.", flush=True)
                continue
            t0 = time.monotonic()
            fps = Fraction(row["fps"])
            f = float(fps)
            dparams = detector_params(cfg.detector, h)
            p = params_for(cfg.recut, h)
            rp = repair.params_for(cfg.repair)
            min_len = min_frames(dparams, fps)
            stats = FrameStats.load(cfg.stats_dir / f"{h}.npz")
            tmask = TextMask.from_film(row)
            times = list(stats.times)
            n = stats.n
            proxy = cfg.proxies_dir / f"{h}.mp4"
            saved = read_probabilities(tn_path)        # a file that can't be read is computed again
            single, many = saved[:2] if saved else load_transnet(cfg, row, proxy)[0]
            pw, ph = proxy_size_px(proxy)
            from .detect import proxy_crop
            crop = proxy_crop(json.loads(row["crop"]) if row["crop"] else None, row["width"], row["height"], pw, ph)

            # 1. The original layout and the proposals on it.
            base = detect_layout(stats, dparams, fps, (single, many))
            raw_count = sum(pc.kind == "shot" for pc in base)
            cache = FrameCache.load_or_redo(path, CUT_MODEL, e.short_title)
            # Chopped shots that the 16×9 statistics didn't recognize are joined by vectors first.
            chopped: list[int] = []
            chop_sims: dict[int, float] = {}
            if p.chop_sim > 0:
                cand = chop_candidates(base, f, p)
                if cand:
                    bf = boundary_frames(base, cand)
                    cache = ensure(cache, bf, proxy, crop, n, path)
                    v = cache.vectors[cache.rows(bf)].astype(np.float32)
                    pos = {int(x): k for k, x in enumerate(bf)}
                    chop_sims = {base[i].first: float(v[pos[base[i].first - 1]] @ v[pos[base[i].first]]) for i in cand}
                    base, chopped = chop_merge(base, chop_sims, p)
            base_score = tn_scores(base, (single, many))
            base_shots = shot_dicts([replace(s, tn_score=base_score.get(s.first_index))
                                     for s in build_pieces(base, times, fps)])
            cache = ensure(cache, np.union1d(wanted_frames(stats.times, base_shots, fps), merge_frames(base_shots)),
                           proxy, crop, n, path)
            splits, merges = review_film(base_shots, cache, stats, {"single": single, "many": many}, fps, p)

            # 2. Exact boundaries from the vectors of every frame around a proposal, and applying them.
            owner = {s["shot_no"]: s for s in base_shots}
            todo = []
            for x in splits:
                if x.tier != SPLIT:
                    continue
                s = owner[x.shot_no]
                a, end = s["first_index"], s["first_index"] + s["frame_count"]
                todo.append((x, a, end, window(a, end, x.frame, f, p)))
            if todo:
                cache = ensure(cache, np.unique(np.concatenate([w for *_, w in todo])), proxy, crop, n, path)
            ops = []
            for x, a, end, w in todo:
                op = refine(a, end, x.frame, w, cache.vectors[cache.rows(w)], many, f, p)
                op.shot_no = x.shot_no
                ops.append(op)
            merge_at = {base_shots[i]["first_index"] for i, s in enumerate(base_shots)
                        if s["is_transition"] and any(m.proposed and m.shot_no == s["shot_no"] for m in merges)}
            final, merged_at = apply_layout(base, merge_at, ops, min_len)
            # 2b. Second pass on saved data: false boundaries, dissolve windows, edges (pipeline/repair.py).
            fixes: list = []
            if rp.dissolves or rp.edges or rp.joins:
                final, fixes = repair.run(final, repair.signals(stats, single, many, cache, f), rp, min_len)
            fixed: dict[str, int] = {}
            for x in fixes:
                if x.applied:
                    fixed[x.kind] = fixed.get(x.kind, 0) + 1
            problems = coverage_problems(final, n, min_len)
            if problems:
                raise RuntimeError(f"{h[:8]}: the layout is broken after applying changes: {problems[:3]}")
            tn_score = tn_scores(final, (single, many))
            shots = [replace(s, tn_score=tn_score.get(s.first_index)) for s in build_pieces(final, times, fps)]
            rows, wanted = shot_rows(shots, times, h, stats.content_val(dparams), black_mask(stats))
            cache = ensure(cache, wanted_frames(stats.times, shot_dicts(shots), fps), proxy, crop, n, path)

            # 3. Database and thumbnails.
            existing = db.get_shots(conn, h)
            changed = [_row_key(r) for r in existing] != [_row_key(r) for r in rows]
            thumbs = (0, 0)
            if apply:
                written = add_thumbs(proxy, wanted, crop, cfg.thumbs_dir / h, n)
                if changed:
                    info = json.loads(row["shots_info"] or "{}")
                    sm = summary(shots)
                    short, long = suspicious(shots)
                    sources: dict[str, int] = {}
                    for s in shots:
                        sources[s.source] = sources.get(s.source, 0) + 1
                    info.update(count=sm["count"], mean=sm["mean"], median=sm["median"], short=len(short),
                                long=len(long), transitions=sum(s.is_transition for s in shots),
                                transition_seconds=round(sum(s.duration for s in shots if s.is_transition), 1),
                                sources=sources, under_second=sum(s.is_shot and s.duration < 1.0 for s in shots),
                                recut=dict(params=p.to_json(), cuts=sum(o.applied and o.is_cut for o in ops),
                                           dissolves=sum(o.applied and not o.is_cut for o in ops),
                                           merges=len(merged_at), chopped=len(chopped), at=now()),
                                repair=dict(params=rp.to_json(), **fixed))
                    db.replace_shots(conn, h, rows, shots_info=json.dumps(info, ensure_ascii=False))
                    # The new cut reset the subtitle flags: set them again from the finished recognition.
                    from .subs import refresh_film
                    refresh_film(cfg, conn, h)
                thumbs = (written, drop_thumbs(wanted, cfg.thumbs_dir / h))

            # 4. Reports and sheets.
            merged_spans = [(pc.first, pc.end) for pc in base if pc.first in set(merged_at)]
            plan = plan_sheets(e.short_title, splits, merges, stats.times, f, p)
            applied_secs = applied_sheet(ops, merged_spans, stats.times, f) + repair_sheet(fixes, stats.times)
            applied_secs = applied_secs or [sheetlib.Section(NOTHING_APPLIED, "", [])]
            try:
                frames = sheetlib.grab(proxy, sheetlib.needed_all(plan) | sheetlib.needed(applied_secs), crop, n)
                for key, (t, sub, secs) in plan.items():
                    sheetlib.render(t, sub, secs, frames, cfg.reports_dir / f"recheck-{h[:8]}-{key}.jpg")
                sheetlib.render(f"{e.short_title}: {'applied' if apply else 'to be applied'}",
                                f"{raw_count} shots before, {sum(s.is_shot for s in shots)} after", applied_secs,
                                frames, cfg.reports_dir / f"recut-{h[:8]}-applied.jpg")
            except Exception as err:  # noqa: BLE001 — the sheets are for checking by eye: the result stands
                if disk_full(err):
                    raise
                log.exception("%s: recut: contact sheet not written", h[:8])
                print(f"{e.short_title}: the contact sheets weren't written, details in {log_path}.", flush=True)
            proposals["films"][h[:8]] = {"title": e.short_title, "splits": [asdict(x) for x in splits],
                                         "merges": [asdict(x) for x in merges], "thresholds": p.to_json()}
            proposals["thresholds"] = params_for(cfg.recut, "").to_json()   # common, without a film's own
            methods: dict[str, int] = {}
            for o in ops:
                if o.applied:
                    methods[o.method] = methods.get(o.method, 0) + 1
            res = {"title": e.short_title, "shots_before": raw_count, "shots_after": sum(s.is_shot for s in shots),
                   "cuts": sum(o.applied and o.is_cut for o in ops),
                   "dissolves": sum(o.applied and not o.is_cut for o in ops), "merges": len(merged_at),
                   "chopped": len(chopped), "chopped_at": [round(float(stats.times[x]), 3) for x in chopped],
                   "methods": methods, "not_applied": [asdict(o) for o in ops if not o.applied],
                   "ops": [{**asdict(o), "time": round(float(stats.times[o.first]), 3),
                            "shift_s": round(((o.first + o.end) / 2 - o.anchor) / f, 2)} for o in ops if o.applied],
                   "repair": fixed, "repair_fixes": [{**asdict(x), "time": round(float(stats.times[min(x.first, n - 1)]), 3)}
                                                     for x in fixes],
                   "changed": changed, "thumbs_written": thumbs[0], "thumbs_removed": thumbs[1],
                   "seconds": round(time.monotonic() - t0, 1)}
            report["films"][h[:8]] = res
            log.info("%s: recut %s", h[:8], {k: v for k, v in res.items()
                                               if k not in ("ops", "not_applied", "repair_fixes")})
            state = ("no changes" if not changed else "saved") if apply else "database unchanged"
            print(f"{e.short_title}: shots {raw_count} -> {res['shots_after']}, {res['cuts']} splits, "
                  f"{res['dissolves']} dissolves split out, {res['merges']} dissolves joined, "
                  f"{res['chopped']} false cuts in chopped shots removed; second pass: {fixed.get('join', 0)} false "
                  f"cuts joined, {fixed.get('dissolve', 0)} dissolve windows and {fixed.get('tail', 0)} dissolve "
                  f"tails split out, {fixed.get('shift', 0) + fixed.get('junk', 0)} shot edges cleaned; {state}.",
                  flush=True)
        except Exception as err:  # noqa: BLE001 — one film's damaged data doesn't stop the others
            if disk_full(err):          # every next film would fail the same way: __main__ says it once
                raise
            log.exception("%s: recut: unexpected error", e.file_hash[:8])
            print(f"{e.short_title}: unexpected error, details in {log_path}.", flush=True)
            errors.append(e.short_title)
        if model is not None and torch.backends.mps.is_available():
            torch.mps.empty_cache()     # as in embed.run_model: the cache would otherwise grow film after film

    _save("recheck.json", proposals)
    if proposals["films"]:
        write_md(cfg.reports_dir / "recheck.md", proposals)
    report["applied"] = apply
    _save("recut.json", report)
    conn.close()
    model = None
    from .embed import release_torch

    release_torch()
    report["errors"] = errors
    return report
