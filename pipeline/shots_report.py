"""Cut report and contact sheet plan for a film, and the combined report of step 2 (cut)."""

from __future__ import annotations

import json
import random
from fractions import Fraction
from pathlib import Path

import numpy as np

from . import db
from .config import Config
from .detect import DetectorParams, FrameStats
from .films import FilmEntry, read_films_csv
from .report import flag_text
from .review import (adaptive_ratio, dark_runs, evenly, lag_frames, margin, near_misses,
                     random_cuts, slow_change, slow_change_candidates, weakest_cuts)
from .sheets import BAD, Group, Section, hms
from .shots import LONG_SHOT, SHORT_SHOT, Shot, summary, suspicious

SHEETS = ("cuts", "misses", "transitions", "long", "dissolves")
DISSOLVES_MAX = 60  # dissolves per sheet
SOURCE_NAMES = {"adaptive": "adaptive", "transnet": "TransNetV2 only", "both": "both detectors",
                "black": "edge of a black gap", "transition": "edge of a dissolve"}
LONG_LOOK = 30.0  # seconds: shots this long are shown whole on a separate sheet
LONG_MAX = 40


def md_cell(text: str) -> str:
    """Text for a Markdown table cell: one line, with "|" escaped so it doesn't split the cell."""
    return " ".join(str(text).split()).replace("|", "\\|")


def short_hash(h: str) -> str:
    return h[:8]


def report_path(cfg: Config, h: str) -> Path:
    return cfg.reports_dir / f"cut-{short_hash(h)}.md"


def sheet_path(cfg: Config, h: str, kind: str) -> Path:
    return cfg.reports_dir / f"cut-{short_hash(h)}-{kind}.jpg"


def missing_outputs(cfg: Config, h: str) -> list[Path]:
    paths = [report_path(cfg, h), *(sheet_path(cfg, h, k) for k in SHEETS)]
    return [p for p in paths if not p.is_file()]


def _n(x: float, d: int = 1) -> str:
    return f"{x:.{d}f}"


def _t(stats: FrameStats, i: int) -> str:
    """Frame time as HH:MM:SS.cc: hours are kept, the last millisecond digit is dropped."""
    return hms(float(stats.times[min(i, stats.n - 1)]))[:-1]


def _cut_label(stats, cv, ratio, c) -> str:
    return f"{_t(stats, c)}  difference {cv[c]:.0f}, ×{ratio[c]:.1f}"


def sheet_plan(row, stats: FrameStats, params: DetectorParams, shots: list[Shot], fps: Fraction,
               h: str) -> dict:
    """Which frames go on which sheets and how. The key is the file name in data/reports."""
    title = (row["title"] or "").split(" / ")[0]
    cuts = [s.first_index for s in shots[1:]]  # all boundaries, edges of gaps and dissolves included
    cv = stats.content_val(params)
    ratio = adaptive_ratio(cv, params.window_width, params.min_content_val)
    m = margin(stats, params)
    lag = lag_frames(fps)
    half = max(1, lag // 2)
    n = stats.n
    clamp = lambda i: min(max(i, 0), n - 1)  # noqa: E731

    def pair(c: int, color=None) -> Group:
        g = Group(_cut_label(stats, cv, ratio, c), [c - 1, c], ["end of A", "start of B"], {c})
        if color:
            g.color = color
        return g

    def span(center: int, offsets: list[int], label: str) -> Group:
        idx = sorted({clamp(center + o) for o in offsets})
        cut_in = [c for c in cuts if idx[0] < c <= idx[-1]]
        marks = []
        for i in idx:
            d = (float(stats.times[i]) - float(stats.times[center]))
            marks.append(f"{d:+.1f} s" if i != center else "")
        g = Group(label + ("  cut found" if cut_in else "  no cut"), idx, marks,
                  {c for c in cut_in if c in idx})
        if not cut_in:
            g.color = BAD
        # A cut between the frames shown: a line before the nearest following frame.
        for c in cut_in:
            nxt = next((i for i in idx if i >= c), None)
            if nxt is not None:
                g.cut_before.add(nxt)
        return g

    sub = f"{params.describe()}. Times are from the start of the film."

    # Sheet 1: hard cuts from the detectors. The edges of black gaps and dissolves
    # are checked by the transitions and dissolves sheets.
    adaptive_cuts = [s.first_index for s in shots if s.source in ("adaptive", "both")]
    tn_only = [s.first_index for s in shots if s.source == "transnet"]
    weak = weakest_cuts(adaptive_cuts, m, 12)
    rnd = random_cuts(adaptive_cuts + tn_only, 12, seed=h, exclude=set(weak))
    tn_sample = random_cuts(tn_only, 12, seed="tn" + h)
    tn_score = {s.first_index: s.tn_score for s in shots}
    short, _ = suspicious(shots)
    shortest = sorted(short, key=lambda s: s.duration)[:10]
    sections1 = [
        Section("Weakest adaptive cuts", "they barely passed the threshold, look for false ones among them. "
                "Left: the last frame of the shot, right: the first frame of the next",
                [pair(c) for c in weak]),
        Section(f"Cuts found only by TransNetV2: {len(tn_only)}",
                "a sample; p is the TransNetV2 cut probability",
                [Group(f"{_t(stats, c)}  p={tn_score.get(c) or 0:.2f}", [c - 1, c],
                       ["end of A", "start of B"], {c}) for c in tn_sample]),
        Section("Random cuts", "a plain sample to judge the overall accuracy",
                [pair(c) for c in rnd]),
    ]
    if shortest:
        groups = []
        for s in shortest:
            inner = list(range(s.first_index, s.end_index))[:4]
            idx = [clamp(s.first_index - 1), *inner, clamp(s.end_index)]
            groups.append(Group(f"{_t(stats, s.first_index)}  {_n(s.duration, 2)} s, "
                                f"{s.frame_count} fr.", idx, [], {s.first_index, s.end_index}))
        sections1.append(Section(f"Shots shorter than {_n(SHORT_SHOT)} s",
                                 "the frame before, the frames of the shot, the frame after; a flash or a real shot?",
                                 groups))
    quick = [s for s in shots if s.is_shot and s.duration < 1.0]
    quick_sample = sorted(random.Random("quick" + h).sample(quick, min(12, len(quick))),
                          key=lambda s: s.first_index)
    if quick_sample:
        sections1.append(Section(
            f"Shots shorter than a second: {len(quick)}, a sample",
            "fast editing: the frame before, the first, middle and last frame of the shot, the frame after",
            [Group(f"{_t(stats, s.first_index)}  {_n(s.duration, 2)} s",
                   sorted({clamp(s.first_index - 1), s.first_index, (s.first_index + s.end_index) // 2,
                           s.end_index - 1, clamp(s.end_index)}), [],
                   {s.first_index, clamp(s.end_index)}) for s in quick_sample]))

    # Sheet 2: where the detector may have missed a cut.
    longest = sorted((s for s in shots if s.is_shot), key=lambda s: -s.duration)[:6]
    sections2 = [Section(
        "Longest shots", "8 frames at equal intervals. If the picture changes sharply between "
        "neighbouring frames, a cut was missed there",
        [Group(f"shot {s.shot_no + 1}, {_t(stats, s.first_index)}–{_t(stats, s.end_index - 1)}, "
               f"{_n(s.duration, 0)} s", evenly(s, 8)) for s in longest])]
    misses = near_misses(m, cuts, fps, 12)
    sections2.append(Section(
        "Near cuts", "the strongest changes that the detector didn't take for a cut",
        [Group(_cut_label(stats, cv, ratio, i), [i - 1, i], ["", ""], set()) for i in misses]))
    slow = slow_change_candidates(stats, cuts, fps, 10)
    sections2.append(Section(
        "Picture changed without a cut", "the frame changed a lot within two seconds and there is no cut "
        "nearby: possibly a missed dissolve or fade (or just motion)",
        [span(i, [-lag, -half, 0, half, lag], _t(stats, i)) for i in slow]))

    # Sheet 3: transitions, fades to black and gradual picture changes.
    runs = dark_runs(stats, cuts, fps)
    dark_groups = [span(r.first, [-lag, 0, r.last - r.first, r.last - r.first + lag],
                        f"{_t(stats, r.first)}, dark frames {r.last - r.first + 1}")
                   for r in runs[:20]]
    d = slow_change(stats, fps)
    peaks = _peaks(d, 16, 4 * lag)
    slow_groups = [span(i, [-lag, -half, 0, half, lag], f"{_t(stats, i)}  change {d[i]:.0f}")
                   for i in peaks]
    nocut_dark = sum(not r.has_cut for r in runs)
    gaps = [s for s in shots if s.is_black]
    gap_groups = [Group(f"{_t(stats, g.first_index)}, black frames {g.frame_count}",
                        [clamp(g.first_index - 1), g.first_index, g.end_index - 1, clamp(g.end_index)],
                        ["end of the shot", "first black", "last black", "start of the shot"],
                        {g.first_index, clamp(g.end_index)}) for g in gaps[:24]]
    sections3 = [
        Section(f"Black gaps between shots: {len(gaps)}",
                "black frames are moved out of the shots into a gap of their own. Left: the last frame "
                "of the shot before the fade, right: the first frame of the shot after", gap_groups),
        Section(f"Dark stretches (brightness below 12): {len(runs)}, with no shot boundary nearby: {nocut_dark}",
                "a second before, the first and last dark frame, a second after. A red caption: there is no "
                "boundary nearby, the dark stretch is inside a shot. Usually it is a night scene", dark_groups),
        Section("Strongest gradual picture changes",
                "±1 s around the places where the frame changed most within two seconds. "
                "A dissolve looks like two pictures seen through each other", slow_groups),
    ]
    long_all = [s for s in shots if s.is_shot and s.duration > LONG_LOOK]
    long_ones = long_all[:LONG_MAX]
    sections4 = [Section(
        f"All shots longer than {LONG_LOOK:.0f} s: {len(long_all)}"
        + (f", the first {LONG_MAX} shown" if len(long_all) > LONG_MAX else ""),
        "5 frames at equal intervals, the first and last frame of the shot at the edges. "
        "Different scenes in one row mean a dissolve, fade or cut was missed inside the shot",
        [Group(f"shot {s.shot_no + 1}, {_t(stats, s.first_index)}, {_n(s.duration, 0)} s",
               evenly(s, 5)) for s in long_ones])]
    # Sheet 5: dissolves moved out of shots.
    trans = [s for s in shots if s.is_transition]
    shown = trans if len(trans) <= DISSOLVES_MAX else [trans[round(k * (len(trans) - 1) / (DISSOLVES_MAX - 1))]
                                                       for k in range(DISSOLVES_MAX)]
    sections5 = [Section(
        f"Dissolves: {len(trans)}, {_n(sum(s.duration for s in trans))} s in total"
        + (f", {DISSOLVES_MAX} shown at equal intervals" if len(trans) > DISSOLVES_MAX else ""),
        "these frames are moved out of the shots and don't go into search. Left: the last frame of the shot "
        "before the dissolve, middle: the middle frame of the dissolve, right: the first frame of the shot after. "
        "If left and right show the same scene, the dissolve is false and has split a real shot",
        [Group(f"{_t(stats, s.first_index)}  {s.frame_count} fr., p={s.tn_score or 0:.2f}",
               [clamp(s.first_index - 1), (s.first_index + s.end_index) // 2, clamp(s.end_index)],
               ["before", "middle", "after"], {s.first_index, clamp(s.end_index)}) for s in shown])]
    return {
        sheet_path_name(h, "dissolves"): (f"{title}: dissolves", sub, sections5),
        sheet_path_name(h, "cuts"): (f"{title}: cuts", sub, sections1),
        sheet_path_name(h, "misses"): (f"{title}: possible misses", sub, sections2),
        sheet_path_name(h, "transitions"): (f"{title}: fades and dissolves", sub, sections3),
        sheet_path_name(h, "long"): (f"{title}: long shots in full", sub, sections4),
    }


def sheet_path_name(h: str, kind: str) -> str:
    return f"cut-{short_hash(h)}-{kind}.jpg"


def _peaks(values: np.ndarray, k: int, spacing: int) -> list[int]:
    order = np.argsort(-values)
    chosen: list[int] = []
    for i in order:
        if values[i] <= 0 or len(chosen) >= k:
            break
        if all(abs(int(i) - c) > spacing for c in chosen):
            chosen.append(int(i))
    return sorted(chosen)


def _work(info: dict) -> float:
    """Time spent on the film, as if everything were computed again."""
    return sum(info.get(k, 0) for k in ("stats_seconds", "transnet_seconds", "detect_seconds",
                                        "thumbs_seconds", "sheets_seconds"))


def _mb(n: int) -> str:
    return f"{n / 1e6:.0f} MB"


def write_report(cfg: Config, row, entry: FilmEntry, stats: FrameStats, params: DetectorParams,
                 shots: list[Shot], fps: Fraction) -> Path:
    h = row["file_hash"]
    cuts = [s.first_index for s in shots[1:]]
    info = json.loads(row["shots_info"] or "{}")
    sm = summary(shots)
    short, long = suspicious(shots)
    runs = dark_runs(stats, cuts, fps)
    duration = float(row["duration"])
    lines = [
        f"# Cut: {entry.title}",
        "",
        f"Hash `{short_hash(h)}`, {row['width']}×{row['height']}, {_n(duration / 60, 0)} min, "
        f"{stats.n} frames. Made {(row['shots_at'] or '')[:16].replace('T', ' ')} UTC.",
        "",
        f"Detector: {params.describe()}."
        + (" The film is black and white, cuts are found by brightness." if info.get("luma_only") else ""),
        "",
        "## Summary",
        "",
        f"- Shots: {sm['count']}. Mean length {_n(sm['mean'])} s, median {_n(sm['median'])} s, "
        f"shortest {_n(sm['min'], 2)} s, longest {_n(sm['max'])} s.",
        f"- Shorter than {_n(SHORT_SHOT)} s: {len(short)}. Longer than {LONG_SHOT:.0f} s: {len(long)}.",
        f"- Black gaps between shots: {info.get('black', 0)}, "
        f"{_n(info.get('black_seconds', 0))} s in total. These frames are not in the shots or the thumbnails.",
        f"- Dissolves moved out of the shots: {info.get('transitions', 0)}, "
        f"{_n(info.get('transition_seconds', 0))} s in total. They don't go into search; the dissolves sheet "
        "shows each one.",
        "- Where shot boundaries come from: " + ", ".join(
            f"{SOURCE_NAMES[k]} {v}" for k, v in sorted(info.get("sources", {}).items(),
                                                       key=lambda kv: -kv[1]) if k in SOURCE_NAMES) + ".",
        f"- Shots shorter than a second (fast editing): {info.get('under_second', 0)}.",
        f"- Dark stretches (brightness below 12) with no shot boundary nearby: "
        f"{sum(not r.has_cut for r in runs)} of {len(runs)}. Usually night scenes, check them on the transitions "
        "sheet.",
    ]
    flags = json.loads(row["flags"])["flags"] if row["flags"] else []
    if flags:
        lines.append("- Source file quirks: " + "; ".join(flag_text(f) for f in flags) + ".")
    lines += ["", "## Time and space", ""]
    stats_s = info.get("stats_seconds", 0.0)
    work = _work(info)
    lines += [
        f"- Proxy frame statistics: {_n(stats_s, 0)} s"
        + (" (reused, computed earlier)" if info.get("stats_reused") else "") + ".",
        f"- TransNetV2 (onnxruntime on the CPU): {_n(info.get('transnet_seconds', 0), 0)} s"
        + (" (probabilities reused, computed earlier)" if info.get("transnet_reused") else "") + ".",
        f"- Finding cuts in the statistics: {_n(info.get('detect_seconds', 0), 1)} s.",
        f"- Thumbnails and sheet frames: {_n(info.get('thumbs_seconds', 0), 0)} s, "
        f"sheets {_n(info.get('sheets_seconds', 0), 1)} s.",
        f"- Total per film: {_n(work, 0)} s, that is {_n(work / (duration / 3600), 0)} s per hour of film.",
        f"- Thumbnail files: {info.get('thumbs', 0)}, {_mb(info.get('thumbs_bytes', 0))}.",
    ]

    def table(items: list[Shot], title: str) -> list[str]:
        out = ["", f"## {title}", ""]
        if not items:
            return out + ["None."]
        out += ["| Shot | Start | Frame | Length, s | Frames |", "|---|---|---|---|---|"]
        for s in items:
            out.append(f"| {s.shot_no + 1} | {hms(s.start_time)} | {s.start_frame} | "
                       f"{_n(s.duration, 2)} | {s.frame_count} |")
        return out

    lines += table(short, f"Shots shorter than {_n(SHORT_SHOT)} s")
    lines += table(long, f"Shots longer than {LONG_SHOT:.0f} s")
    lines += ["", "## Contact sheets", ""]
    for kind, text in (("cuts", "cuts: weak, random, very short shots"),
                       ("misses", "possible misses: long shots, near cuts, a change without a cut"),
                       ("transitions", "fades and dissolves"),
                       ("long", f"all shots longer than {LONG_LOOK:.0f} s, missed dissolves show up on them")):
        lines.append(f"- `{sheet_path_name(h, kind)}`: {text}.")
    lines.append(f"- `{sheet_path_name(h, 'dissolves')}`: dissolves moved out of the shots.")
    lines.append("")
    path = report_path(cfg, h)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_summary(cfg: Config, conn) -> Path:
    """Summary of every film in films.csv that has been cut, in step2-report.md. The file is written anew each
    time from the whole catalog, so a run on some of the films (--only) keeps the others in it."""
    rows = []
    for e in read_films_csv(cfg.films_csv):
        r = db.get_film(conn, e.file_hash)
        if r and r["shots_info"]:
            rows.append((e, r, json.loads(r["shots_info"])))
    lines = ["# Step 2: cutting into shots", "", "| Film | Length | Shots | Mean, s | Median, s | "
             f"Black gaps | Dissolves | < 1 s | < {_n(SHORT_SHOT)} s | > {LONG_SHOT:.0f} s | Time, s | "
             "Thumbnails, MB |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for e, r, i in rows:
        lines.append(f"| {md_cell(e.short_title)} | {r['duration'] / 60:.0f} min | {i['count']} | {_n(i['mean'])} | "
                     f"{_n(i['median'])} | {i.get('black', 0)} | {i.get('transitions', 0)} | {i.get('under_second', 0)} | "
                     f"{i['short']} | {i['long']} | {_work(i):.0f} | "
                     f"{i.get('thumbs_bytes', 0) / 1e6:.0f} |")
    if rows:
        lines += ["", "Film reports: `cut-<hash>.md`, contact sheets: `cut-<hash>-*.jpg`.", ""]
    path = cfg.reports_dir / "step2-report.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
