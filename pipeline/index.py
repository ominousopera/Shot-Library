"""Building the search index: shot vectors from the frame vector cache.

The index is built whole in a new folder, which then takes the place of the model's index folder (the old folder
is moved aside and deleted): data/index/ for Base, data/index-so400m/ for So400m ([model] name, server/models.py).
The other model's index stays as it is, so switching the model back is one line.
Folder contents (read by server/search.py):
  index.db      SQLite: meta (model, dimension, date), films, shots
  vectors.npy   float16 [shots, dim] (768 for Base, 1152 for So400m), shot vector: the mean of the normalized
                vectors of its frames, normalized again
  frames.npy    float16 [frames, dim], frame vectors of the shots in sequence
                (a shot's frames: shots.frame_lo .. frame_hi - 1, their times in shots.frame_times).
                Search runs over vectors.npy; only the frames of found shots are read
                from here: on which frame the shot matched the query best.
  attrs.npy     float16 [shots, attributes], frame attribute scores (pipeline/attrs.py),
                column order and thresholds in meta under the attrs key
Black gaps and dissolves don't go into the index.

Facts (pipeline/facts.py): a film has kind, era, channel mark, subtitle kind,
frame proportions and real frame rate; a shot has b/w, narrow frame, dialogue subtitles and motion.
A shot also has: inner_jump, the jump of the mean picture inside the shot from the 16×9 copies
in data/stats (the result order pushes down shots with a cut or dissolve inside); mean_norm (length of the mean
frame vector) and defect (defect probability from its own model, pipeline/defect.py), which defect.annotate
writes into the finished folder; brightness, the mean luma of the shot's frames from data/stats (the result
order pushes down nearly black shots); detail, from the thumbnails (pipeline/facts.py; the result order pushes
down empty frames: flat grey, white, single-colour); black_share, from the thumbnails (pipeline/facts.py; the result
order pushes down nearly black frames with a small light spot).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

import numpy as np

from server import models
from server.search import INDEX_SCHEMA, INDEX_VERSION

from .embed import CACHE_ERRORS, DamagedCache, FrameCache, cache_path, damaged_cache, edge_frames, grid_indices, shot_frames
from .films import names

log = logging.getLogger("pipeline")


def shot_vector(frames: np.ndarray) -> np.ndarray:
    """Mean of the normalized frame vectors, normalized again."""
    f = frames.astype(np.float32)
    f /= np.maximum(np.linalg.norm(f, axis=1, keepdims=True), 1e-12)
    m = f.mean(axis=0)
    return m / max(float(np.linalg.norm(m)), 1e-12)


def film_indices(shots: list, times: np.ndarray, fps: Fraction):
    """For the film's normal shots: (shot, frame numbers of its vectors)."""
    grid = grid_indices(times)
    edge = edge_frames(fps)
    for s in shots:
        if s["is_black"] or s["is_transition"]:
            continue
        yield s, shot_frames(s["first_index"], s["frame_count"], grid, edge)


ATTR_CHUNK = 8192   # shots per chunk when frame attribute scores are computed: the scores need float32 copies


def film_part(f: dict, rows: list, spec: models.ModelSpec, dialog, bw) -> tuple[tuple, list]:
    """Everything build writes for one film, computed before any of it is written: the values of its films row
    (without id) and, for each normal shot, (shot, frame numbers, frame vectors, shot vector, dialogue score,
    dialogue flag, b/w flag, b/w by the model). The frame vector cache is read only here."""
    film = f["film"]
    video_end = max((s["end_time"] for s in f["shots"]), default=film["duration"])
    values = (film["file_hash"], film["title"], film["year"], film["duration"],
              film["fps"], film["width"], film["height"], film.get("path"), film.get("file_size"),
              film.get("file_mtime_ns"), film.get("video_start") or 0.0, video_end,
              film.get("format_start") or 0.0, int(bool(film.get("has_audio"))),
              film.get("director"), film.get("rights"), film.get("attribution"),
              film.get("kind") or None, film.get("era") or None, int(bool(film.get("has_watermark"))),
              film.get("subs_kind") or None, film.get("aspect"), film.get("real_fps") or None,
              film.get("cadence_phase"))
    if not rows:
        return values, []
    cache = f["cache"] if "cache" in f else FrameCache.load(f["cache_path"], spec)
    if cache.vectors.shape[1] != spec.dim:
        raise ValueError(f"frame vectors have length {cache.vectors.shape[1]}, {spec.name} gives {spec.dim}")
    shots = []
    for s, idx in rows:
        fv = cache.vectors[cache.rows(idx)]
        v = shot_vector(fv)
        score = dialog.score(v) if dialog is not None else 0.0
        is_dialog = int(dialog is not None and dialog.is_dialog(score, film.get("kind")))
        is_bw = int(bool(s.get("is_bw")))
        by_model = int(not is_bw and bw is not None and bw.is_bw(s.get("chroma"), v))
        shots.append((s, idx, fv, v, score, is_dialog, is_bw or by_model, by_model))
    return values, shots


def write_header(fh, rows: int, dim: int) -> None:
    """The .npy header of a table of frame vectors, at the start of the file. numpy pads it so that another number of
    rows takes the same space (numpy.lib.format), so it can be written over once the number is known."""
    fh.seek(0)
    np.lib.format.write_array_header_1_0(
        fh, {"descr": np.lib.format.dtype_to_descr(np.dtype(np.float16)), "fortran_order": False, "shape": (rows, dim)})


def build(out: Path, films: list[dict], dialog=None, attrs=None, stats_dir: Path | None = None,
          defect_model=None, spec: models.ModelSpec = models.BASE, bw=None, on_film_error=None) -> dict:
    """films: [{film: films row, shots: [...], times, cache}] -> index folder out. Instead of cache a film can give
    cache_path: then its frame vector cache is read only while that film is written, so memory holds one film's
    vectors at a time, not the whole library's.
    dialog: DialogRule (pipeline/dialog.py) for the "dialogue" score; None: no shot is dialogue.
    attrs: frame attributes (pipeline/attrs.py) for attrs.npy; None: no attributes.
    Shot facts (is_bw, narrow, has_subs, motion, inner_jump, brightness, detail, black_share) and film facts (kind, era,
    has_watermark, subs_kind, aspect, real_fps, cadence_phase) are taken from the dicts if they are there.
    stats_dir: data/stats for the defect score features (TransNetV2 probabilities); defect_model: the defect
    model (pipeline/defect.py), None leaves the defect column empty. mean_norm is always computed.
    spec: the frame vector model in films[...]["cache"]; its model_id and vector length go into meta.
    bw: BwRule (pipeline/attrs.py): b/w by the model for shots whose chroma ("chroma" in the shot dict) is in the
    band where chroma can't tell; None: is_bw as given.
    on_film_error(film): called inside the except block when a film's data fails (a damaged frame vector cache, for
    one); the film is left out and the others go on. None: the error stops the build."""
    out.mkdir(parents=True)
    # Frame numbers come from the shots alone, so the size of vectors.npy is known before any vector is read.
    # frames.npy is written film by film straight into the file, with plain writes: on a full disk a file mapped into
    # memory (np.memmap) loses what didn't fit without an error.
    plan = [list(film_indices(f["shots"], f["times"], Fraction(f["film"]["fps"]))) for f in films]
    n_shots = sum(len(rows) for rows in plan)
    vec = np.zeros((n_shots, spec.dim), np.float16)
    dialog_scores = np.zeros(n_shots, np.float32)
    frm = open(out / "frames.npy", "wb")
    write_header(frm, 0, spec.dim)
    conn = sqlite3.connect(out / "index.db")
    conn.executescript(INDEX_SCHEMA)
    row = done = fid = 0
    dialog_shots = bw_by_model = 0
    for f, rows in zip(films, plan):
        try:
            values, shots = film_part(f, rows, spec, dialog, bw)
        except Exception:  # noqa: BLE001 — with on_film_error, one film's damaged data doesn't stop the others
            if on_film_error is None:
                raise
            on_film_error(f["film"])
            continue
        conn.execute("INSERT INTO films (id, file_hash, title, year, duration, fps, width, height, path, "
                     "file_size, file_mtime_ns, video_start, video_end, format_start, has_audio, director, rights, "
                     "attribution, kind, era, has_watermark, subs_kind, aspect, real_fps, cadence_phase) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (fid, *values))
        shot_rows = []
        for s, idx, fv, v, score, is_dialog, is_bw, by_model in shots:
            vec[row] = v
            frm.write(np.ascontiguousarray(fv, np.float16).data)
            dialog_scores[row] = round(score, 5)
            dialog_shots += is_dialog
            bw_by_model += by_model
            shot_rows.append((row, s["id"], fid, s["shot_no"], s["start_time"], s["end_time"],
                              s["start_frame"], s["end_frame"], s["first_index"], s["frame_count"],
                              s["thumb_paths"], done, done + len(idx),
                              json.dumps([round(float(f["times"][i]), 4) for i in idx]),
                              round(score, 5), is_dialog, is_bw, int(bool(s.get("narrow"))),
                              int(bool(s.get("has_subs"))), s.get("motion"), s.get("inner_jump"),
                              s.get("brightness"), s.get("detail"), s.get("black_share")))
            row += 1
            done += len(idx)
        fid += 1
        if not shot_rows:
            continue
        conn.executemany(
            "INSERT INTO shots (row, shot_id, film_id, shot_no, start_time, end_time, start_frame, "
            "end_frame, first_index, frame_count, thumb_paths, frame_lo, frame_hi, frame_times, "
            "dialog_score, is_dialog, is_bw, narrow, has_subs, motion, inner_jump, brightness, detail, black_share) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", shot_rows)
        del shots, shot_rows
    write_header(frm, done, spec.dim)
    frm.close()
    if row < n_shots:              # films were left out: the arrays were sized for them
        vec, dialog_scores, n_shots = vec[:row], dialog_scores[:row], row
    np.save(out / "vectors.npy", vec)
    from .attrs import scores as attr_scores

    attrs = list(attrs or [])
    table = np.zeros((n_shots, len(attrs)), np.float16)
    for i in range(0, n_shots, ATTR_CHUNK):
        table[i:i + ATTR_CHUNK] = attr_scores(attrs, vec[i:i + ATTR_CHUNK], dialog_scores[i:i + ATTR_CHUNK])
    np.save(out / "attrs.npy", table)
    del table
    meta = {"index_version": str(INDEX_VERSION), "model_id": spec.model_id, "dim": str(spec.dim),
            "shot_vector": "mean", "shots": str(n_shots), "frames": str(done),
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "dialog_threshold": str(dialog.threshold) if dialog else "",
            "dialog_prompts": dialog.prompts_id if dialog else "",
            "dialog_shots": str(dialog_shots),
            "attrs": json.dumps([a.spec() for a in attrs], ensure_ascii=False),
            # Checksum of attrs.npy: otherwise the server can't tell a foreign file of the same shape (another model).
            "attrs_sha256": hashlib.sha256((out / "attrs.npy").read_bytes()).hexdigest(),
            "bw_rule": json.dumps(bw.spec()) if bw is not None else "",
            "bw_by_model": str(bw_by_model)}
    conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta.items())
    conn.commit()
    conn.close()
    # The frame vectors are already on disk; the defect features read them from there, no copy in memory needed.
    del vec, dialog_scores
    from .defect import annotate

    meta.update(annotate(out, stats_dir, defect_model))
    return meta


def vectors_ready(path: Path, spec: models.ModelSpec, shots: list, times: np.ndarray, fps: Fraction) -> bool:
    """Whether the film's cache has the search model's vector for every frame the index takes. Only the frame
    numbers are read from the cache, not the vectors. A file that can't be read raises DamagedCache."""
    try:
        with np.load(path, allow_pickle=False) as z:
            if str(z["model_id"]) != spec.model_id:
                return False
            have = z["indices"].astype(np.int64)
    except CACHE_ERRORS as err:
        raise damaged_cache(path, err) from err
    need = [idx for _, idx in film_indices(shots, times, fps)]
    return not need or bool(np.isin(np.concatenate(need), have).all())


def film_facts(film: dict) -> dict:
    """A library.db film record with the fields the index adds: watermark flag, subtitle kind, frame aspect."""
    from .embed import channel_marks
    from .facts import film_aspect

    info = json.loads(film.get("subs_info") or "{}")
    film["has_watermark"] = int(bool(channel_marks(film)))
    film["subs_kind"] = info.get("subs_kind") if info.get("has_subs") else None
    film["aspect"] = film_aspect(film.get("width"), film.get("height"), film.get("sar"), film.get("crop"))
    return film


DETAIL_THREADS = 8  # thumbnail detail is computed in this many threads: Pillow decodes and blurs without the GIL


def shot_facts(cfg, film: dict, shots: list, stats) -> list[dict]:
    """Shots with pixel facts: b/w and narrow frame from the middle thumbnail, detail and black share from all
    thumbnails, motion, inner jump and brightness from the statistics. The subtitle flag is carried over only for
    films with dialogue subtitles."""
    from concurrent.futures import ThreadPoolExecutor

    from .facts import black_share, brightness, detail, inner_jump, motion, shot_facts as thumb_facts

    lum = stats.components[:, 2]
    replies = film.get("subs_kind") == "replies"
    out = []
    for s in shots:
        d = dict(s)
        if not d["is_black"] and not d["is_transition"]:
            d["is_bw"], d["narrow"], d["chroma"] = thumb_facts(cfg.data_dir, d["thumb_paths"])
            d["motion"] = round(motion(lum, d["first_index"], d["frame_count"]), 3)
            jump = inner_jump(stats.tiny, d["first_index"], d["frame_count"])
            d["inner_jump"] = None if jump is None else round(jump, 2)
            # Not rounded, so the result order matches a mean computed from data/stats directly.
            d["brightness"] = brightness(stats.mean_lum, d["first_index"], d["frame_count"])
        d["has_subs"] = int(bool(d.get("has_subs")) and replies)
        out.append(d)
    # Detail and black share read up to three thumbnails per shot, which is slow for a whole library in one thread.
    todo = [d for d in out if not d["is_black"] and not d["is_transition"]]
    with ThreadPoolExecutor(DETAIL_THREADS) as ex:
        for d, v in zip(todo, ex.map(lambda x: detail(cfg.data_dir, x["thumb_paths"]), todo)):
            d["detail"] = v
        for d, v in zip(todo, ex.map(lambda x: black_share(cfg.data_dir, x["thumb_paths"]), todo)):
            d["black_share"] = v
    return out


def remove_leftovers(target: Path) -> list[str]:
    """Removes leftovers of interrupted builds of this index: target.new-<pid> folders from processes that
    no longer exist (kill -9, a Mac shut down; each one can take gigabytes).
    Doesn't touch the folder of a live build. Returns the names removed."""
    gone = []
    for p in target.parent.glob(f"{target.name}.new-*"):
        pid = p.name.rsplit("-", 1)[-1]
        if not pid.isdigit() or not p.is_dir() or p.is_symlink() or int(pid) == os.getpid():
            continue
        try:
            os.kill(int(pid), 0)
            continue                      # the process is alive: its build is still running
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        shutil.rmtree(p, ignore_errors=True)
        gone.append(p.name)
    return gone


def replace_dir(new: Path, target: Path) -> None:
    """Replaces target with the folder new. The previous index is deleted after the swap;
    a process already reading its files will finish reading them (the files stay while open)."""
    old = target.with_name(target.name + ".old")
    if old.exists():
        shutil.rmtree(old)
    if target.exists():
        os.replace(target, old)
    os.replace(new, target)
    if old.exists():
        shutil.rmtree(old)


def run(cfg, entries) -> list[str]:
    """Builds the index from the films that are ready. Returns the titles of the films left out after an
    unexpected error in their data (details in pipeline.log); the others go into the index."""
    from . import db
    from .detect import FrameStats
    from .prepare import setup_logging

    cfg.ensure_dirs()
    log_path = setup_logging(cfg)
    conn = db.connect(cfg.db_path)
    films, no_shots, no_vectors, failed, broken, damaged = [], [], [], [], [], []
    for e in entries:
        try:
            film = db.get_film(conn, e.file_hash)
            shots = db.get_shots(conn, e.file_hash)
            path = cache_path(cfg, e.file_hash, cfg.model)
            if not film or not shots:
                # Prepare stopped on this file (damaged, cut off, unreadable, not found): the reason is in its output.
                stopped = bool(film and film["error"] and not film["proxy_time_check"])
                (failed if stopped else no_shots).append(e.short_title)
                continue
            if not path.is_file():
                no_vectors.append(e.short_title)
                continue
            film = film_facts(dict(film))
            if film.get("probe_json"):
                from .probe import parse_probe

                info = parse_probe(json.loads(film["probe_json"]))
                film["format_start"], film["has_audio"] = info.format_start, info.audio_streams > 0
            stats = FrameStats.load(cfg.stats_dir / f"{e.file_hash}.npz")
            facts = shot_facts(cfg, film, shots, stats)
            if not vectors_ready(path, cfg.model, facts, stats.times, Fraction(film["fps"])):
                no_vectors.append(e.short_title)
                continue
            films.append({"film": film, "shots": facts, "cache_path": path, "times": stats.times})
        except DamagedCache as err:
            log.warning("%s: index: %s", e.file_hash[:8], err)
            damaged.append(e.short_title)
        except Exception:  # noqa: BLE001 — one film's damaged data doesn't stop the index of the others
            log.exception("%s: index: unexpected error", e.file_hash[:8])
            broken.append(e.short_title)
    # What didn't go into the index is printed again at the end, after the summary: a line at the start gets lost
    # in the output, and a film without vectors of the selected model would drop out of search silently.
    left_out = []
    if failed:
        left_out.append(f"Not in the index, prepare stopped on the file ({len(failed)}): {names(failed).rstrip(".")}. "
                        f"The reason is in the prepare output and in {cfg.logs_dir / 'pipeline.log'}.")
    if no_shots:
        left_out.append(f"Not in the index, not cut into shots yet ({len(no_shots)}): {names(no_shots).rstrip(".")}. "
                        "Run uv run python -m pipeline all.")
    if no_vectors:
        left_out.append(f"Not in the index, no frame vectors for {cfg.model.name} yet ({len(no_vectors)}): "
                        f"{names(no_vectors).rstrip(".")}. Run uv run python -m pipeline embed, then index again.")

    def broken_line() -> str:
        return (f"Not in the index, unexpected error in the film's data ({len(broken)}): "
                f"{names(broken).rstrip(".")}. Details in {log_path}.")

    def damaged_line() -> str:
        # embed takes a cache it can't read as empty and writes it anew (FrameCache.load_or_redo).
        return (f"Not in the index, the frame vector cache can't be read ({len(damaged)}): "
                f"{names(damaged).rstrip(".")}. Run uv run python -m pipeline all: embed computes the vectors again.")

    if broken:
        left_out.append(broken_line())
    if damaged:
        left_out.append(damaged_line())
    for line in left_out:
        print(line)
    if len(no_shots) > 5 or len(no_vectors) > 5 or len(failed) > 5:
        log.info("not in the index, not cut yet: %s; no frame vectors: %s; prepare stopped: %s",
                 ", ".join(no_shots), ", ".join(no_vectors), ", ".join(failed))
    if not films:
        if not entries:
            raise SystemExit(f"Index not built: {cfg.films_csv.name} has no films. Add the films of the films folder "
                             "to it with uv run python -m pipeline catalog, then run uv run python -m pipeline all.")
        raise SystemExit("Index not built: none of the films is ready for it. The lines above say why and what to "
                         "run.")
    t0 = time.monotonic()
    from .dialog import load_rule

    from .attrs import bw_rule, learned_for_other_model, load_attrs

    from .defect import load_model

    from server.encoders import ModelFileError

    try:
        rule = load_rule(cfg)
        attrs = load_attrs(cfg, rule)
        bw = bw_rule(cfg)
        model = load_model(cfg)
    except (ValueError, ModelFileError) as err:     # a rule file or the text model that can't be read
        raise SystemExit(f"Index not built: {err}") from None
    problem = learned_for_other_model(cfg, rule, attrs)
    if problem:                 # every film would fail on it: said once, before any film
        from .config import settings_message

        raise SystemExit(f"Index not built. {settings_message(ValueError(problem))}")
    target = cfg.index_dir
    old = target.with_name(target.name + ".old")
    if not target.exists() and old.is_dir():      # a build stopped between the two renames of replace_dir
        os.replace(old, target)
    for name in remove_leftovers(target):
        print(f"Removed {name}: left over from an index build that was interrupted.", flush=True)
    tmp = target.with_name(f"{target.name}.new-{os.getpid()}")
    titles = {e.file_hash: e.short_title for e in entries}
    lost: list[str] = []
    damaged_now: list[str] = []

    def left_out_now(film: dict) -> None:
        """A film whose data fails while the index is written (a damaged frame vector cache, for one) is left out,
        and the others go on, as with an error while the films are read above."""
        import sys

        title = titles.get(film["file_hash"]) or film["title"]
        err = sys.exc_info()[1]
        (damaged_now if isinstance(err, DamagedCache) else lost).append(title)
        if isinstance(err, DamagedCache):
            log.warning("%s: index: %s", film["file_hash"][:8], err)
            print(f"{title}: left out of the index: {err}.", flush=True)
            return
        log.exception("%s: index: unexpected error", film["file_hash"][:8])
        print(f"{title}: left out of the index, unexpected error in its frame vectors. Details in {log_path}.",
              flush=True)

    try:
        meta = build(tmp, films, rule, attrs, cfg.stats_dir, model, cfg.model, bw, on_film_error=left_out_now)
    except (KeyError, ValueError) as err:
        shutil.rmtree(tmp, ignore_errors=True)
        raise SystemExit(f"Index not built: {err.args[0]}") from None
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    if lost or damaged_now:
        broken += lost
        damaged += damaged_now
        left_out = [line for line in left_out
                    if not line.startswith(("Not in the index, unexpected error", "Not in the index, the frame vector"))]
        left_out += ([broken_line()] if broken else []) + ([damaged_line()] if damaged else [])
        if len(lost) + len(damaged_now) == len(films):   # an empty index would replace the one in use
            shutil.rmtree(tmp, ignore_errors=True)
            why = (f"unexpected error in the frame vectors of every film ({len(films)}). Details in {log_path}" if lost
                   else f"the frame vector cache of every film can't be read ({len(films)}). Run uv run python -m "
                        "pipeline all: embed computes the vectors again")
            raise SystemExit(f"Index not built: {why}. The index in use is unchanged.")
    if meta["shots"] == "0":       # an index without shots would replace the one in use and leave search empty
        shutil.rmtree(tmp, ignore_errors=True)
        why = ("the films left out above were the only ones with shots to search" if lost or damaged_now
               else "the films have no shots to search, only black frames and dissolves")
        kept = " The index in use is unchanged." if target.exists() else ""
        raise SystemExit(f"Index not built: {why}.{kept}")
    replace_dir(tmp, target)
    size = sum(p.stat().st_size for p in target.iterdir())
    log.info("index built: %s, %.1f s", meta, time.monotonic() - t0)
    shots = int(meta["shots"])
    print(f"Index built ({cfg.model.name}): {shots} shot{'' if shots == 1 else 's'}, {size / 2**20:.1f} MB, "
          f"{time.monotonic() - t0:.1f} s. If Shot Library is open, quit it and open it again: it still uses the old "
          "index.")
    for line in left_out:
        print(f"Warning: {line}")
    return broken + damaged
