"""Burned-in subtitles and watermarks. Command: uv run python -m pipeline subs

Two passes. The first recognizes text on proxy frames (textscan.py, several
processes, finished work is skipped). The second decides from what was recognized which text is
the film's watermark and which is subtitles, and writes the result to library.db: the shot gets the
has_subs flag and the text area subs_box, the film gets the watermark and a summary. The decision
logic is in textlogic.py; here there is only reading, writing and the order of work.
"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from fractions import Fraction

from .config import disk_full
from .guard import swap_used_mb

log = logging.getLogger("pipeline")

WORKERS = 4


def _film_jobs(cfg, conn, entries):
    from . import db
    from .detect import FrameStats
    from .textscan import cache_path, wanted_frames

    jobs, skipped = [], []
    for e in entries:
        h = e.file_hash
        row = db.get_film(conn, h)
        shots = db.get_shots(conn, h)
        stats = cfg.stats_dir / f"{h}.npz"
        proxy = cfg.proxies_dir / f"{h}.mp4"
        if not row or not shots or not stats.is_file() or not proxy.is_file():
            skipped.append(e)
            continue
        times = FrameStats.load(stats).times
        frames = wanted_frames(times, shots, Fraction(row["fps"]))
        jobs.append((e, str(proxy), frames.tolist(), int(row["frame_count"]), str(cache_path(cfg, h))))
    return jobs, skipped


class ScanStopped(RuntimeError):
    """The recognition run is stopped as a whole: a Vision error, memory or swap."""


MONITOR_SECONDS = 60
SWAP_LIMIT_MB = 4096  # stop if swap grew by more than this since the start of the run
# A recognition process above this is leaking memory in Vision: stop the run. Only the pool's processes
# count: under pipeline all the main process also holds the earlier steps and may be larger, and the swap
# limit covers it.
WORKER_LIMIT_MB = 4096


def process_rss_mb(pids) -> dict[int, float]:
    """Current memory of the processes from ps, MB."""
    import subprocess

    pids = [int(p) for p in pids]
    if not pids:
        return {}
    out = subprocess.run(["ps", "-o", "pid=,rss=", "-p", ",".join(map(str, pids))],
                         capture_output=True, text=True).stdout
    res = {}
    for line in out.split("\n"):
        parts = line.split()
        if len(parts) == 2:
            res[int(parts[0])] = int(parts[1]) / 1024
    return res


def check_memory(worker_pids, swap0: float, swap_limit_mb: float = SWAP_LIMIT_MB) -> str | None:
    """One look at memory during recognition: logs the recognition processes, the main process and swap.
    Returns why the run must stop, or None."""
    import os

    me = os.getpid()
    mem = process_rss_mb(worker_pids)
    main = process_rss_mb([me]).get(me, 0.0)
    swap = swap_used_mb()
    log.info("memory: %s MB; main process %.0f MB; swap %.0f MB (at start %.0f)",
             ", ".join(f"{pid}:{mb:.0f}" for pid, mb in sorted(mem.items())) or "none", main, swap, swap0)
    if swap - swap0 > swap_limit_mb:
        return f"swap grew by {swap - swap0:.0f} MB (limit {swap_limit_mb:.0f})"
    big = [mb for mb in mem.values() if mb > WORKER_LIMIT_MB]
    if big:
        return f"a text recognition process uses more than 4 GB: {max(big):.0f} MB"
    return None


def scan(cfg, conn, entries, workers: int = WORKERS, swap_limit_mb: float = SWAP_LIMIT_MB) -> tuple[list, list]:
    """First pass. Returns (results per film, films without a cut).
    Each film runs in a fresh process. The very first error (Vision, a recognition
    process over 4 GB, swap growth) stops the whole run: ScanStopped."""
    import multiprocessing as mp
    from concurrent.futures import FIRST_COMPLETED, wait

    from .textscan import scan_film

    jobs, skipped = _film_jobs(cfg, conn, entries)
    for e in skipped:
        log.info("%s: not cut yet or no proxy, skipping", e.file_hash[:8])
    # Long films first, so the processes finish at about the same time.
    jobs.sort(key=lambda j: -len(j[2]))
    total = sum(len(j[2]) for j in jobs)
    swap0 = swap_used_mb()
    log.info("text recognition: %d films, %d frames, %d processes, swap at start %.0f MB",
             len(jobs), total, workers, swap0)
    results, t0 = [], time.monotonic()
    last_mon = 0.0
    stop: str | None = None
    pool = ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn"),
                               max_tasks_per_child=1)
    try:
        futs = {pool.submit(scan_film, proxy, frames, n, out, e.file_hash): e
                for e, proxy, frames, n, out in jobs}
        pending = set(futs)
        while pending and stop is None:
            done, pending = wait(pending, timeout=5, return_when=FIRST_COMPLETED)
            for fut in done:
                e = futs[fut]
                try:
                    r = fut.result()
                except Exception as exc:  # noqa: BLE001 — stop the whole run
                    log.exception("%s: recognition failed", e.file_hash[:8])
                    stop = f"{e.short_title} ({e.file_hash[:8]}): {exc}"
                    break
                results.append(r)
                log.info("%s: recognized %s frames in %s s, peak memory %s MB (%d of %d, %.0f min so far)",
                         e.file_hash[:8], r["computed"], r["seconds"], r.get("peak_mb"),
                         len(results), len(jobs), (time.monotonic() - t0) / 60)
            if stop is None and time.monotonic() - last_mon >= MONITOR_SECONDS:
                last_mon = time.monotonic()
                procs = getattr(pool, "_processes", None) or {}
                stop = check_memory(list(procs.keys()), swap0, swap_limit_mb)
    finally:
        if stop is not None:
            # The remaining films don't start and the started ones are interrupted: their work so far
            # is already written to files and continues on the next run.
            for fut in futs:
                fut.cancel()
            for p in (getattr(pool, "_processes", None) or {}).values():
                p.terminate()
        pool.shutdown(wait=True, cancel_futures=True)
    if stop is not None:
        raise ScanStopped(stop)
    return results, skipped


def run(cfg, entries, workers: int = WORKERS, scan_frames: bool = True) -> int:
    """Both passes. Prints one summary line, returns the number of errors.
    scan_frames=False: no recognition, only the second pass over the finished files in
    data/text/ (after a new cut, frames missing from the file are not recognized)."""
    from . import db
    from .prepare import setup_logging

    cfg.ensure_dirs()
    setup_logging(cfg)
    conn = db.connect(cfg.db_path)
    t0 = time.monotonic()
    try:
        results, skipped = scan(cfg, conn, entries, workers) if scan_frames else ([], [])
    except ScanStopped as exc:
        if disk_full(exc):
            raise
        line = (f"subtitles and watermarks: recognition stopped: {exc}. Work so far is saved in "
                f"{cfg.data_dir / 'text'}. Run the same command again: finished frames are skipped. If it stops "
                f"again, the details are in {cfg.logs_dir / 'pipeline.log'}.")
        log.error(line)
        print(line, flush=True)
        return 1
    computed = sum(r.get("computed", 0) for r in results)
    summary = classify_all(cfg, conn, entries)
    minutes = (time.monotonic() - t0) / 60
    line = (f"subtitles and watermarks: films {summary['films']}, with dialog subtitles {summary['with_subs']}, "
            f"with a watermark {summary['with_watermark']}, shots with subtitles {summary['shots_with_subs']}; "
            f"recognized {computed} frames in {minutes:.0f} min"
            + (f", not cut yet {len(skipped)}" if skipped else ""))
    log.info(line)
    print(line, flush=True)
    return 0


def frame_lum(cfg, file_hash: str):
    """Mean luma of the proxy frames from the cut statistics, or None."""
    from .detect import FrameStats
    path = cfg.stats_dir / f"{file_hash}.npz"
    return FrameStats.load(path).mean_lum if path.is_file() else None


def classify_all(cfg, conn, entries) -> dict:
    """Second pass over the finished recognition files: the decision and writing to the database."""
    from . import db
    from .textlogic import analyze_film
    from .textscan import TextCache, cache_path, engine_params

    params = engine_params()
    out = {"films": 0, "with_subs": 0, "with_watermark": 0, "shots_with_subs": 0}
    for e in entries:
        h = e.file_hash
        path = cache_path(cfg, h)
        shots = db.get_shots(conn, h)
        if not shots or not path.is_file():
            continue
        cache = TextCache.load(path, params, "run uv run python -m pipeline subs to recognize the film's text again")
        if not cache.checked:       # nothing readable: what is in the database stays until the text is recognized again
            continue
        res = analyze_film(cache.boxes, cache.checked, [dict(s) for s in shots], frame_lum(cfg, h))
        res.info["at"] = datetime.now().isoformat(timespec="seconds")
        db.save_text_results(conn, h, res.shot_flags, watermark=res.watermark_json(),
                             subs_info=json.dumps(res.info, ensure_ascii=False))
        out["films"] += 1
        out["with_subs"] += res.info.get("subs_kind") == "replies"
        out["with_watermark"] += bool(res.watermarks)
        out["shots_with_subs"] += sum(1 for v in res.shot_flags.values() if v[0])
        log.info("%s: subtitles in %d shots, %d watermarks", h[:8],
                 sum(1 for v in res.shot_flags.values() if v[0]), len(res.watermarks))
    return out


def refresh_film(cfg, conn, file_hash: str) -> None:
    """After a new cut (recut): shot flags again from the finished recognition.
    Frames missing from the file are not recognized: that is what the subs command is for."""
    from .films import FilmEntry
    classify_all(cfg, conn, [FilmEntry(file_hash, "", "", "", "", "", "", "")])
