"""Inspecting films and making proxies. A repeated run skips what is done."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

from . import db
from .analyze import Crop, Interlace, crop_from_frames, interlace_from_frames, parse_lavfi_metadata
from .config import Config, disk_full
from server.sources import sha256_file

from .films import FilmEntry, locate, missing_reason
from .probe import (ProbeError, ProbeInfo, cut_off, parse_probe, premiere_compatible, read_video_pts, run_ffprobe,
                    too_few_frames)
from .proxy import ProxyError, film_times, make_proxy
from .timing import ANALYSIS_VERSION, FrameTiming, analyze_frame_times, format_rate

log = logging.getLogger("pipeline")

# Below this many bits per frame pixel the picture gets noticeably soft.
LOW_BITS_PER_PIXEL = 0.05


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class FilmResult:
    title: str
    status: str  # done, updated, skipped, error, missing
    line: str


def build_flags(info: ProbeInfo, timing: FrameTiming, crop: Crop | None,
                interlace: Interlace | None) -> list[str]:
    flags = list(info.flags)
    if timing.vfr_kind == "vfr":
        flags.append("vfr")
    elif timing.vfr_kind == "jitter":
        flags.append("timestamp_jitter")
    if timing.drifts:
        flags.append("timestamp_drift")
    if timing.declared_mismatch:
        flags.append("fps_declared_wrong")
    if timing.slot_gaps:
        flags.append(f"frames_missing:{timing.slot_gaps}")
    if info.video_start > 0.01:
        flags.append("video_starts_late")
    if crop and crop.has_bars:
        flags.append("black_bars")
    if info.interlaced_by_header:
        flags.append("interlaced")
    elif interlace and interlace.interlaced:
        flags.append("interlace_suspected")
    if info.is_hdr:
        flags.append("hdr")
    if not info.square_pixels:
        flags.append("non_square_pixels")
    if info.subtitle_streams:
        flags.append("subtitle_streams")
    if info.bit_rate:
        bpp = info.bit_rate / (info.width * info.height * timing.fps_avg)
        if bpp < LOW_BITS_PER_PIXEL:
            flags.append("low_bitrate")
    return flags


def describe(row) -> str:
    """One line about the film for the terminal."""
    parts = [f"{row['width']}×{row['height']}", f"{_rate(row['fps'])} fps"]
    if row["vfr_kind"] == "jitter":
        parts.append(f"declared {_rate(row['fps_declared'])}, timestamps jitter")
    elif row["vfr_kind"] == "vfr":
        parts.append("variable frame rate")
    crop = json.loads(row["crop"]) if row["crop"] else None
    if crop is None:
        parts.append("black bars unknown")
    elif crop["has_bars"]:
        parts.append(f"black bars, picture {crop['w']}×{crop['h']}")
    else:
        parts.append("no black bars")
    parts.append("interlaced" if row["interlaced"] else "progressive")
    if not row["premiere_compatible"]:
        parts.append(_premiere_note(row))  # the note already starts with Premiere
    return ", ".join(parts)


def _rate(text) -> str:
    """Frame rate for the terminal, such as 23.976."""
    return format_rate(_frac(text))


def _premiere_note(row) -> str:
    """Premiere note computed from probe_json with the current wording of premiere_compatible; premiere_note keeps
    the note as it was written when the film was probed."""
    try:
        return premiere_compatible(parse_probe(json.loads(row["probe_json"])))[1]
    except Exception:  # noqa: BLE001 — only for a terminal line
        return row["premiere_note"] or ""


def _frac(text):
    return Fraction(text) if text else None


def _mb(n: int | None) -> str:
    return f"{(n or 0) / 1e6:.0f} MB"


def _dur(seconds: float) -> str:
    m, s = divmod(round(seconds), 60)
    return f"{m} min {s} s" if m else f"{s} s"


def cadence_film(conn, file_hash: str, path: Path, row) -> None:
    """Detects the real frame rate (server/cadence.py) and writes it to the database. With the verdict
    repeats, real_fps and the phase are written, otherwise they are empty; the details go into cadence_json."""
    from server import cadence

    det = cadence.detect(path, Fraction(row["fps"]), row["duration"] or 0.0, row["video_start"] or 0.0)
    ok = det.verdict == "repeats"
    db.upsert_film(conn, file_hash, real_fps=str(det.real_fps) if ok else None,
                   cadence_phase=det.phase if ok else None,
                   cadence_json=json.dumps(det.to_json(), ensure_ascii=False))
    log.info("%s: frame rate from the picture: %s (%.1f s)", file_hash[:8], det.summary(), det.seconds)


def process_film(cfg: Config, conn, entry: FilmEntry) -> FilmResult:
    title = entry.short_title
    h = entry.file_hash
    path = locate(cfg.films_dir, entry.filename)
    if path is None:
        what, todo = missing_reason(cfg.films_dir, entry.filename)
        db.upsert_film(conn, h, title=entry.title, is_available=0, last_checked_at=now(), error=what)
        todo = todo or ("If the file was renamed, run uv run python -m pipeline catalog: it finds the film by its "
                        "hash and puts the new name in films.csv")
        return FilmResult(title, "missing", f"{title}: {what}, skipping. {todo}.")

    st = path.stat()
    row = db.get_film(conn, h)
    same_file = bool(row and row["file_size"] == st.st_size and row["file_mtime_ns"] == st.st_mtime_ns)
    base = dict(
        path=str(path.relative_to(cfg.films_dir)), title=entry.title,
        year=int(entry.year) if entry.year.isdigit() else None, director=entry.director or None,
        rights=entry.rights or None, attribution=entry.attribution or None,
        kind=entry.kind or None, era=entry.era or None,
        is_available=1, last_checked_at=now(),
    )

    # 1. Hash. If the size and modification time are the same, the file is not read again.
    if not (same_file and row["hash_checked_at"]):
        t0 = time.monotonic()
        actual = sha256_file(path)
        log.info("%s: hash computed in %.1f s", h[:8], time.monotonic() - t0)
        if actual != h:
            db.upsert_film(conn, h, **base, error=f"file hash doesn't match films.csv: {actual}")
            return FilmResult(title, "error", f"{title}: the file has changed, its hash doesn't match films.csv. "
                                              "If the file was replaced on purpose, delete its row in films.csv and "
                                              "run uv run python -m pipeline catalog.")
        db.upsert_film(conn, h, **base, file_size=st.st_size, file_mtime_ns=st.st_mtime_ns,
                       hash_checked_at=now(), error=None)
        row = db.get_film(conn, h)
        same_file = True
    else:
        db.upsert_film(conn, h, **base)

    # 2. ffprobe data and frame timestamps.
    try:
        cached = json.loads(row["timing"]) if row["timing"] else {}
        if row["probe_json"] and cached.get("version") == ANALYSIS_VERSION:
            info = parse_probe(json.loads(row["probe_json"]))
            timing = FrameTiming.from_json(cached)
        else:
            if row["timing"]:
                log.info("%s: timestamp analysis is outdated, redoing it", h[:8])
            raw = run_ffprobe(path)
            info = parse_probe(raw)
            pts = read_video_pts(path, info.video_index)
            broken = too_few_frames(pts) or cut_off(raw, info.video_index, pts, info.time_base)
            if broken:
                raise ProbeError(broken)
            timing = analyze_frame_times(pts, info.time_base, info.fps_declared)
            ok, note = premiere_compatible(info)
            db.upsert_film(
                conn, h, probe_json=json.dumps(raw, ensure_ascii=False),
                duration=info.duration, video_start=info.video_start,
                width=info.width, height=info.height, sar=info.sar, dar=info.dar,
                fps=str(timing.fps), fps_declared=str(info.fps_declared) if info.fps_declared else None,
                fps_avg=timing.fps_avg, frame_count=timing.frame_count,
                is_vfr=int(timing.is_vfr), vfr_kind=timing.vfr_kind,
                codec=info.codec, profile=info.profile, pix_fmt=info.pix_fmt,
                bit_depth=info.bit_depth, bit_rate=info.bit_rate, is_hdr=int(info.is_hdr),
                field_order=info.field_order, premiere_compatible=int(ok), premiere_note=note,
                timing=json.dumps(timing.to_json(), ensure_ascii=False),
            )
            row = db.get_film(conn, h)
    except ProbeError as e:
        db.upsert_film(conn, h, error=str(e))
        return FilmResult(title, "error", f"{title}: {e}")

    # 3. Proxy. Ready only if the file is in place, the size matches and the timestamps were checked.
    proxy = cfg.proxies_dir / f"{h}.mp4"
    ready = bool(row["proxy_path"] and proxy.is_file() and proxy.stat().st_size == row["proxy_size"]
                 and row["proxy_time_check"])
    elapsed = None
    if not ready:
        log.info("%s: making proxy for %s", h[:8], path.name)
        try:
            original = film_times(path, info)
            meta, check, elapsed = make_proxy(path, proxy, cfg.tmp_dir, info, h, original)
        except (ProxyError, ProbeError) as e:
            db.upsert_film(conn, h, error=str(e))
            return FilmResult(title, "error", f"{title}: {e}")
        frames = parse_lavfi_metadata(meta.read_text(errors="replace")) if meta.is_file() else []
        meta.unlink(missing_ok=True)
        crop = crop_from_frames(frames, info.width, info.height)
        interlace = interlace_from_frames(frames)
        db.upsert_film(
            conn, h,
            crop=json.dumps(asdict(crop)) if crop else None,
            interlaced=int(info.interlaced_by_header or interlace.interlaced),
            flags=json.dumps({"flags": [], "idet": asdict(interlace)}, ensure_ascii=False),
            proxy_path=str(proxy.relative_to(cfg.data_dir)), proxy_size=proxy.stat().st_size,
            proxy_seconds=round(elapsed, 1),
            proxy_time_check=json.dumps(asdict(check), ensure_ascii=False),
            processed_at=now(), error=None,
        )
        row = db.get_film(conn, h)

    # 4. Flags are built from what is stored; the video is not read.
    crop = Crop(**json.loads(row["crop"])) if row["crop"] else None
    stored = json.loads(row["flags"]) if row["flags"] else {}
    interlace = Interlace(**stored["idet"]) if stored.get("idet") else None
    flags = build_flags(info, timing, crop, interlace)
    changed = flags != stored.get("flags")
    if changed:
        db.upsert_film(conn, h, flags=json.dumps({"flags": flags, "idet": stored.get("idet")},
                                                 ensure_ascii=False))
    row = db.get_film(conn, h)

    # 5. Real frame rate from the picture (repeated frames), once per file: a few seconds.
    # A file with frames missing from its grid (a phone, see timing.nominal_rate) is not checked: the decoder fills
    # the gaps with repeats of the frame before, and they would read as a frame rate conversion.
    if not row["cadence_json"] and row["fps_avg"] < float(Fraction(row["fps"])) * 0.99:
        db.upsert_film(conn, h, cadence_json=json.dumps(
            {"fps": row["fps"], "verdict": "none", "skipped": "frames missing from the grid (variable frame rate)"}))
        row = db.get_film(conn, h)
    if not row["cadence_json"]:
        try:
            cadence_film(conn, h, path, row)
        except Exception as e:  # noqa: BLE001 — without the rate the film still works, repeats are not removed
            log.warning("%s: could not measure the frame rate from the picture: %s", h[:8], e)
        row = db.get_film(conn, h)
    if elapsed is not None:
        return FilmResult(title, "done", f"{title}: proxy done in {_dur(elapsed)}, "
                                         f"{_mb(row['proxy_size'])}; {describe(row)}")
    if changed:
        return FilmResult(title, "updated", f"{title}: proxy already done, flags updated ({describe(row)})")
    return FilmResult(title, "skipped", f"{title}: already done, skipping ({describe(row)})")


def setup_logging(cfg: Config) -> Path:
    log_path = cfg.logs_dir / "pipeline.log"
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger = logging.getLogger("pipeline")
    logger.handlers[:] = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return log_path


def folder_gone(films_dir: Path) -> str | None:
    """What to say if the films folder is no longer there (most often the drive was disconnected during the run),
    or None if it is in place."""
    from server.config import films_folder_problem

    problem = films_folder_problem(films_dir)
    if problem is None:
        return None
    what, todo = problem
    return f"{what[0].upper()}{what[1:]}. {todo} and run the same command again: finished films are skipped."


def run(cfg: Config, entries: list[FilmEntry]) -> list[FilmResult]:
    """Raises SystemExit if the films folder disappears during the run: the films after it can't be read."""
    cfg.ensure_dirs()
    log_path = setup_logging(cfg)
    log.info("prepare started: %d films", len(entries))
    conn = db.connect(cfg.db_path)
    results = []
    try:
        for entry in entries:
            if stop := folder_gone(cfg.films_dir):
                log.error(stop)
                raise SystemExit(stop)
            try:
                res = process_film(cfg, conn, entry)
            except Exception as e:
                if disk_full(e):        # every next film would fail the same way: __main__ says it once
                    raise
                log.exception("%s: unexpected error", entry.file_hash[:8])
                if stop := folder_gone(cfg.films_dir):
                    log.error(stop)
                    raise SystemExit(stop) from None
                res = FilmResult(entry.short_title, "error",
                                 f"{entry.short_title}: unexpected error, details in {log_path}")
            log.info(res.line)
            print(res.line, flush=True)
            results.append(res)
    finally:
        conn.close()
    return results
