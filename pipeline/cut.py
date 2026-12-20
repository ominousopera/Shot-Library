"""Cutting into shots and thumbnails. A repeated run skips what is done.

For each film:
1. proxy frame statistics (data/stats/<hash>.npz) and TransNetV2 transition
   probabilities (data/stats/<hash>.transnet.npz), computed once;
2. layout into shots, black gaps and dissolves with the parameters from settings.toml;
3. shot thumbnails (data/thumbs/<hash>/) and frames for the contact sheets in one pass over the proxy;
4. shots into library.db in one transaction;
5. report and contact sheets in data/reports/.

The cut counts as done if the database has shots made with the same
parameters and all thumbnails are in place. Changing the parameters for a film
redoes steps 2–5 for that film only; the statistics are not recomputed.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np

from . import db
from .config import Config, disk_full
from .detect import (STATS_VERSION, DetectError, FrameStats, compute_stats,
                     black_mask, detect_layout, params_for, proxy_crop)
from .films import FilmEntry
from .prepare import now, setup_logging
from .proxy import proxy_times
from .shots import Shot, build_pieces, shots_word, summary, suspicious, thumb_indices
from .thumbs import thumb_name, write_thumbs
from .transnet_onnx import MODEL_PATH, RESTORE, read_probabilities, run_film
from . import sheets as sheetlib
from . import shots_report
from .transitions import Piece

log = logging.getLogger("pipeline")


@dataclass
class CutResult:
    title: str
    status: str  # done, skipped, missing, error
    line: str


def _fmt_num(x: float, digits: int = 1) -> str:
    return f"{x:.{digits}f}"


def _dur(seconds: float) -> str:
    m, s = divmod(round(seconds), 60)
    return f"{m} min {s} s" if m else f"{s} s"


def stats_valid(path: Path, frames: int, crop, proxy_size: int) -> bool:
    if not path.is_file():
        return False
    try:
        with np.load(path, allow_pickle=False) as z:
            meta = json.loads(str(z["meta"]))
    except Exception:
        return False
    return (meta.get("version") == STATS_VERSION and meta.get("frames") == frames
            and meta.get("crop") == (list(crop) if crop else None)
            and meta.get("proxy_size") == proxy_size)


def proxy_size_px(proxy: Path) -> tuple[int, int]:
    cap = cv2.VideoCapture(str(proxy), cv2.CAP_FFMPEG)
    try:
        return int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    finally:
        cap.release()


def thumbs_complete(cfg: Config, rows) -> bool:
    for r in rows:
        paths = json.loads(r["thumb_paths"] or "[]")
        if len(paths) != 3 or not all((cfg.data_dir / p).is_file() for p in paths):
            return False
    return True


def tn_scores(pieces: list[Piece], tn) -> dict[int, float | None]:
    """tn_score for each record: for a dissolve the highest many inside it, for the rest
    the highest single within two frames of the start."""
    out: dict[int, float | None] = {}
    if tn is None:
        return out
    single, many = tn
    for p in pieces:
        if p.kind == "transition":
            out[p.first] = round(float(many[p.first:p.end].max()), 3)
        elif p.first > 0:
            out[p.first] = round(float(single[max(0, p.first - 2):p.first + 3].max()), 3)
    return out


def shot_rows(shots: list[Shot], times, film_hash: str, cv: np.ndarray,
              black: np.ndarray | None = None) -> tuple[list[dict], set[int]]:
    rows, wanted = [], set()
    for s in shots:
        idx = thumb_indices(s, times, black)
        wanted.update(idx)
        rows.append(dict(
            shot_no=s.shot_no, start_time=s.start_time, end_time=s.end_time,
            start_frame=s.start_frame, end_frame=s.end_frame, first_index=s.first_index,
            frame_count=s.frame_count,
            cut_score=round(float(cv[s.first_index]), 2) if s.first_index > 0 else None,
            thumb_paths=json.dumps([f"thumbs/{film_hash}/{thumb_name(i)}" for i in idx]),
            is_black=int(s.is_black), is_transition=int(s.is_transition),
            cut_source=s.source or None, tn_score=s.tn_score,
        ))
    return rows, wanted


def shots_from_rows(rows, times, fps: Fraction) -> list[Shot]:
    """Shots from database records, to redo the report and sheets without cutting."""
    kind = {True: "black", False: "shot"}
    pieces = [Piece(r["first_index"], r["first_index"] + r["frame_count"],
                    "transition" if r["is_transition"] else kind[bool(r["is_black"])],
                    r["cut_source"] or "") for r in rows]
    score = {r["first_index"]: r["tn_score"] for r in rows}
    return [replace(s, tn_score=score.get(s.first_index)) for s in build_pieces(pieces, times, fps)]


def transnet_path(cfg: Config, file_hash: str) -> Path:
    return cfg.stats_dir / f"{file_hash}.transnet.npz"


def load_transnet(cfg: Config, row, proxy: Path) -> tuple[tuple[np.ndarray, np.ndarray], float, bool]:
    """TransNetV2 probabilities per proxy frame: from the cache, or computed (the model checksum
    is checked first). Returns (single, many), the network's run time and whether
    the result came from the cache."""
    out = transnet_path(cfg, row["file_hash"])
    model = MODEL_PATH
    if not model.is_file() and not out.is_file():
        raise DetectError(f"model file {model} not found. It comes with the project. {RESTORE}.")
    computed = run_film(proxy, row["frame_count"], out, model, row["file_hash"])
    single, many, _, seconds = read_probabilities(out)
    return (single, many), seconds, not computed


def process_film(cfg: Config, conn, entry: FilmEntry) -> CutResult:
    title = entry.short_title
    h = entry.file_hash
    row = db.get_film(conn, h)
    proxy = cfg.proxies_dir / f"{h}.mp4"
    if not (row and row["proxy_time_check"] and proxy.is_file()
            and proxy.stat().st_size == row["proxy_size"]):
        return CutResult(title, "missing", f"{title}: no proxy yet or it isn't finished. "
                                         "Run uv run python -m pipeline all first.")
    fps = Fraction(row["fps"])
    params = params_for(cfg.detector, h)
    params_json = json.dumps(params.to_json(), sort_keys=True, ensure_ascii=False)
    pw, ph = proxy_size_px(proxy)
    crop = proxy_crop(json.loads(row["crop"]) if row["crop"] else None,
                      row["width"], row["height"], pw, ph)
    stats_path = cfg.stats_dir / f"{h}.npz"
    have_stats = stats_valid(stats_path, row["frame_count"], crop, row["proxy_size"])

    existing = db.get_shots(conn, h)
    if (have_stats and existing and row["detector_params"] == params_json
            and thumbs_complete(cfg, existing)):
        info = json.loads(row["shots_info"] or "{}")
        if params.transnet and read_probabilities(transnet_path(cfg, h)) is None:
            # recut and index read this file too. The shots stay: they were cut with the same probabilities.
            log.info("%s: no readable TransNetV2 probabilities, computing again", h[:8])
            try:
                load_transnet(cfg, row, proxy)
            except (DetectError, RuntimeError) as e:
                return CutResult(title, "error", f"{title}: TransNetV2 failed to run: {e}")
        missing = shots_report.missing_outputs(cfg, h)
        if missing:
            log.info("%s: %s missing, making again", h[:8], ", ".join(p.name for p in missing))
            stats = FrameStats.load(stats_path)
            shots = shots_from_rows(existing, list(stats.times), fps)
            make_outputs(cfg, row, entry, stats, params, shots, proxy, crop)
        return CutResult(title, "skipped",
                         f"{title}: already cut, skipping ({shots_word(info.get('count', len(existing)))})")

    started = time.monotonic()
    if row["detector_params"] and existing:
        log.info("%s: detector settings changed, cutting again", h[:8])

    # 1. Statistics.
    if have_stats:
        stats = FrameStats.load(stats_path)
        stats_seconds = 0.0
    else:
        log.info("%s: computing proxy frame statistics", h[:8])
        t0 = time.monotonic()
        times = proxy_times(proxy)
        if len(times) != row["frame_count"]:
            return CutResult(title, "error", f"{title}: the proxy has {len(times)} frames, the original has "
                                             f"{row['frame_count']}. Delete {proxy} and run uv run python -m "
                                             "pipeline all again.")
        try:
            stats = compute_stats(proxy, times, crop, fps, h)
        except DetectError as e:
            return CutResult(title, "error", f"{title}: {e}")
        stats.meta["proxy_size"] = row["proxy_size"]
        stats.save(stats_path)
        stats_seconds = time.monotonic() - t0

    # 2. TransNetV2 probabilities.
    tn, tn_seconds, tn_reused = None, 0.0, False
    if params.transnet:
        if not transnet_path(cfg, h).is_file():
            log.info("%s: running TransNetV2", h[:8])
        try:
            tn, tn_seconds, tn_reused = load_transnet(cfg, row, proxy)
        except (DetectError, RuntimeError) as e:
            return CutResult(title, "error", f"{title}: TransNetV2 failed to run: {e}")

    # 3. Layout into shots, black gaps and dissolves.
    t0 = time.monotonic()
    times = list(stats.times)
    try:
        pieces = detect_layout(stats, params, fps, tn)
    except DetectError as e:
        return CutResult(title, "error", f"{title}: {e}")
    score = tn_scores(pieces, tn)
    shots = [replace(s, tn_score=score.get(s.first_index)) for s in build_pieces(pieces, times, fps)]
    cv = stats.content_val(params)
    rows, wanted = shot_rows(shots, times, h, cv, black_mask(stats))
    detect_seconds = time.monotonic() - t0
    gaps = [s for s in shots if s.is_black]
    trans = [s for s in shots if s.is_transition]
    log.info("%s: %d pieces, %d black gaps, %d dissolves (%s)", h[:8], len(shots),
             len(gaps), len(trans), params.describe())

    # 4. Thumbnails and sheet frames in one pass.
    plan = shots_report.sheet_plan(row, stats, params, shots, fps, h)
    frames: dict = {}
    thumbs_seconds = write_thumbs(
        proxy, wanted, crop, cfg.thumbs_dir / h, stats.n, extra=sheetlib.needed_all(plan),
        on_extra=lambda i, fr: frames.__setitem__(i, sheetlib.to_tile(fr, crop)), film_hash=h)
    thumbs_bytes = sum(p.stat().st_size for p in (cfg.thumbs_dir / h).iterdir())

    # 5. Database.
    sm = summary(shots)
    short, long = suspicious(shots)
    sources: dict[str, int] = {}
    for s in shots:
        sources[s.source] = sources.get(s.source, 0) + 1
    info = dict(
        count=sm["count"], mean=sm["mean"], median=sm["median"], short=len(short), long=len(long),
        black=len(gaps), black_seconds=round(sum(s.duration for s in gaps), 1),
        transitions=len(trans), transition_seconds=round(sum(s.duration for s in trans), 1),
        sources=sources, under_second=sum(s.is_shot and s.duration < 1.0 for s in shots),
        luma_only=stats.luma_only(params), is_bw=stats.is_bw,
        stats_seconds=round(stats_seconds or stats.meta.get("seconds", 0.0), 1),
        stats_reused=have_stats, transnet_seconds=round(tn_seconds, 1), transnet_reused=tn_reused,
        detect_seconds=round(detect_seconds, 2),
        thumbs_seconds=round(thumbs_seconds, 1), thumbs=len(wanted), thumbs_bytes=thumbs_bytes,
    )
    db.replace_shots(conn, h, rows, detector_params=params_json,
                     shots_info=json.dumps(info, ensure_ascii=False), shots_at=now())

    # 6. Report and sheets.
    row = db.get_film(conn, h)
    t0 = time.monotonic()
    make_outputs(cfg, row, entry, stats, params, shots, proxy, crop, plan, frames)
    total = time.monotonic() - started
    info["sheets_seconds"] = round(time.monotonic() - t0, 1)
    info["total_seconds"] = round(total, 1)
    db.upsert_film(conn, h, shots_info=json.dumps(info, ensure_ascii=False))
    # The report is written once more, now with the full run time.
    shots_report.write_report(cfg, db.get_film(conn, h), entry, stats, params, shots, fps)
    return CutResult(title, "done",
                     f"{title}: {shots_word(sm['count'])}, mean {_fmt_num(sm['mean'])} s, "
                     f"median {_fmt_num(sm['median'])} s, black gaps: {len(gaps)}, "
                     f"dissolves: {len(trans)}, "
                     f"under 0.4 s: {len(short)}, "
                     f"over a minute: {len(long)}; {_dur(total)}")


def make_outputs(cfg, row, entry, stats, params, shots, proxy, crop, plan=None, frames=None) -> None:
    fps = Fraction(row["fps"])
    h = row["file_hash"]
    if plan is None:
        plan = shots_report.sheet_plan(row, stats, params, shots, fps, h)
    if frames is None:
        frames = sheetlib.grab(proxy, sheetlib.needed_all(plan), crop, stats.n)
    for name, (title, subtitle, sections) in plan.items():
        sheetlib.render(title, subtitle, sections, frames, cfg.reports_dir / name)
    shots_report.write_report(cfg, row, entry, stats, params, shots, fps)


def run(cfg: Config, entries: list[FilmEntry]) -> list[CutResult]:
    cfg.ensure_dirs()
    log_path = setup_logging(cfg)
    log.info("cut started: %d films", len(entries))
    conn = db.connect(cfg.db_path)
    results = []
    try:
        for entry in entries:
            try:
                res = process_film(cfg, conn, entry)
            except Exception as e:
                if disk_full(e):        # every next film would fail the same way: __main__ says it once
                    raise
                log.exception("%s: unexpected error", entry.file_hash[:8])
                res = CutResult(entry.short_title, "error",
                                f"{entry.short_title}: unexpected error, details in {log_path}.")
            log.info(res.line)
            print(res.line, flush=True)
            results.append(res)
        if any(r.status == "done" for r in results):
            shots_report.write_summary(cfg, conn)
    finally:
        conn.close()
    return results
