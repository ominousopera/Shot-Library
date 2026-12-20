"""Frame vectors: SigLIP 2 on an even time grid over the whole film.

Frames are taken from the proxy every GRID_SECONDS seconds, regardless of the cut.
A shot with no grid frame inside it (short shots) gets its middle frame added.
Vectors are cached in data/<model's embeddings_dir>/<hash>.frames.npz (data/embeddings for Base,
data/embeddings-so400m for So400m, server/models.py): proxy frame numbers and normalized
float16 vectors. A repeated run computes only the frames missing from the cache, so a recut
doesn't need a new model run. The embed command computes the vectors of the cut model (Base, recut
works on them) and, if another model is selected in [model], that one's too.

Channel mark. Before a vector is computed, the channel mark area
is filled in from neighbouring pixels (cv2.inpaint) on all frames of the film, so
search doesn't latch onto the logo. Only for films with has_watermark = 1 and only marks
that appear in a large share of shots (channel_marks). Subtitles are not filled in.
What was filled in is recorded for each frame in the cache (keys); if a frame now
needs something else, its vector is computed again. The film itself and the thumbnails don't change.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
import zipfile
import zlib
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np

from server import models
from server.encoders import pixels

from .config import disk_full

log = logging.getLogger("pipeline")

GRID_SECONDS = 0.5
BATCH = 64


def edge_frames(fps: Fraction) -> int:
    """How many frames at the shot edges to skip: about 0.08 s, but at least one.
    The edges can have cut tails and half-dark frames."""
    return max(1, round(float(fps) * 0.08))


def grid_indices(times: np.ndarray, step: float = GRID_SECONDS) -> np.ndarray:
    """The first frame no earlier than each k × step seconds from the start of the film."""
    t0 = float(times[0])
    targets = t0 + np.arange(0.0, float(times[-1]) - t0 + 1e-9, step)
    idx = np.searchsorted(times, targets - 1e-6)
    return np.unique(idx[idx < len(times)]).astype(np.int64)


def shot_frames(first: int, count: int, grid: np.ndarray, edge: int) -> np.ndarray:
    """Grid frames inside the shot without the edge frames at each end. If there are none, the middle frame."""
    lo, hi = first + edge, first + count - 1 - edge
    if hi < lo:
        lo = hi = first + count // 2
    inside = grid[(grid >= lo) & (grid <= hi)]
    return inside if len(inside) else np.array([first + count // 2], dtype=np.int64)


class DamagedCache(ValueError):
    """A frame vector cache file that can't be read: cut off or damaged on the disk."""


# What numpy raises for a cut-off or damaged .npz: a bad zip or checksum, no data, a broken array header, a lost array.
CACHE_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, ValueError, KeyError)


def damaged_cache(path: Path, err: Exception) -> DamagedCache:
    return DamagedCache(f"the frame vector cache {path} can't be read ({type(err).__name__}: {err})")


@dataclass
class FrameCache:
    indices: np.ndarray  # int64, ascending
    vectors: np.ndarray  # float16 [n, model dim], normalized
    keys: np.ndarray | None = None  # str [n]: what was filled in before computing, "" for nothing
    spec: models.ModelSpec = models.BASE  # whose vectors these are

    def __post_init__(self):
        if self.keys is None:
            self.keys = np.full(len(self.indices), "", dtype="<U1")

    @classmethod
    def empty(cls, spec: models.ModelSpec = models.BASE) -> "FrameCache":
        return cls(np.zeros(0, np.int64), np.zeros((0, spec.dim), np.float16), spec=spec)

    @classmethod
    def load(cls, path: Path, spec: models.ModelSpec = models.BASE) -> "FrameCache":
        """The cache at path, empty if there is no file or it holds another model's vectors. A file that can't be
        read raises DamagedCache with its path (load_or_redo takes it as empty)."""
        if not path.is_file():
            return cls.empty(spec)
        try:
            with np.load(path, allow_pickle=False) as z:
                if str(z["model_id"]) != spec.model_id:
                    log.info("%s: vector cache is from another model, computing again", path.name)
                    return cls.empty(spec)
                return cls(z["indices"].astype(np.int64), z["vectors"], z["keys"], spec)
        except CACHE_ERRORS as err:
            raise damaged_cache(path, err) from err

    @classmethod
    def load_or_redo(cls, path: Path, spec: models.ModelSpec, title: str) -> "FrameCache":
        """The cache at path, or an empty one if the file can't be read: the film's vectors are then computed again
        and the file is written anew, so a damaged cache doesn't keep the film out of the index for good."""
        try:
            return cls.load(path, spec)
        except DamagedCache as err:
            log.warning("%s; its vectors are computed again", err)
            print(f"{title}: {err}; its vectors are computed again", flush=True)
            return cls.empty(spec)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part.npz")
        np.savez(tmp, indices=self.indices, vectors=self.vectors, keys=self.keys,
                 model_id=np.array(self.spec.model_id))
        os.replace(tmp, path)

    def merged(self, indices: np.ndarray, vectors: np.ndarray,
               keys: np.ndarray | None = None) -> "FrameCache":
        """New vectors replace old ones for the same frames."""
        if keys is None:
            keys = np.full(len(indices), "", dtype="<U1")
        idx = np.concatenate([np.asarray(indices, np.int64), self.indices])
        vec = np.concatenate([vectors.astype(np.float16), self.vectors])
        key = np.concatenate([np.asarray(keys).astype(str), self.keys.astype(str)])
        idx, first = np.unique(idx, return_index=True)
        return FrameCache(idx, vec[first], key[first], self.spec)

    def missing(self, frames: np.ndarray, keys: np.ndarray | None = None) -> np.ndarray:
        """Frames without a vector, or with a vector computed with different filling."""
        frames = np.asarray(frames, np.int64)
        if not len(self.indices):
            return frames
        pos = np.clip(np.searchsorted(self.indices, frames), 0, len(self.indices) - 1)
        have = self.indices[pos] == frames
        if keys is not None:
            have &= self.keys[pos].astype(str) == np.asarray(keys).astype(str)
        return frames[~have]

    def rows(self, indices: np.ndarray) -> np.ndarray:
        """Cache row numbers for the frames; every frame must have a vector."""
        pos = np.searchsorted(self.indices, indices)
        if len(indices) and (pos.max() >= len(self.indices) or np.any(self.indices[pos] != indices)):
            raise KeyError("some frames have no vectors in the cache. Run embed")
        return pos


MIN_MARK_SHARE = 0.3  # a mark is filled in if it appears in at least this share of the film's shots


def channel_marks(row) -> list:
    """The film's channel marks that are covered before a vector is computed: from the watermark field
    of the subs command, only for a film with has_watermark = 1 and only marks that appear in a
    large share of shots. Text that appears in a small part of the film (for example a broadcaster's
    timecode in a few percent of the shots) is not filled in: it would cover the picture of every frame."""
    import json

    if not row["has_watermark"]:
        return []
    return [m["box"] for m in json.loads(row["watermark"] or "[]")
            if float(m.get("share") or 0) >= MIN_MARK_SHARE]


@dataclass
class TextMask:
    """What to fill in on the film's frames: the channel mark, the same on every frame. Subtitles are not
    filled in: subtitle detection confuses them with scoreboards and graphics.
    Rectangles as fractions of the full proxy frame, origin at the top left."""
    watermarks: list

    @classmethod
    def from_film(cls, row) -> "TextMask":
        """From the film's record in library.db (the has_watermark and watermark fields of the subs command)."""
        return cls(channel_marks(row))

    def boxes(self) -> list:
        return list(self.watermarks)

    def keys(self, frames: np.ndarray) -> np.ndarray:
        key = mask_key(self.watermarks)
        return np.full(len(frames), key, dtype=f"<U{max(1, len(key))}")


def mask_key(boxes: list) -> str:
    return ";".join(",".join(f"{v:.3f}" for v in b) for b in boxes)


def mask_rects(boxes: list, crop, frame_w: int, frame_h: int) -> list[tuple[int, int, int, int]]:
    """Rectangles from fractions of the full frame to pixels of the frame after cropping the bars:
    x0, y0, x1, y1. Parts outside the box are dropped."""
    cx, cy, cw, ch = crop if crop else (0, 0, frame_w, frame_h)
    out = []
    for x, y, w, h in boxes:
        x0 = max(0, int(np.floor(x * frame_w)) - cx)
        y0 = max(0, int(np.floor(y * frame_h)) - cy)
        x1 = min(cw, int(np.ceil((x + w) * frame_w)) - cx)
        y1 = min(ch, int(np.ceil((y + h) * frame_h)) - cy)
        if x1 > x0 and y1 > y0:
            out.append((x0, y0, x1, y1))
    return out


def hide_text(frame: np.ndarray, rects: list[tuple[int, int, int, int]]) -> np.ndarray:
    """Fills in the rectangles from neighbouring pixels. Returns a new frame."""
    if not rects:
        return frame
    import cv2

    out = frame.copy()
    h, w = frame.shape[:2]
    for x0, y0, x1, y1 in rects:
        pad = 6
        a0, b0, a1, b1 = max(0, x0 - pad), max(0, y0 - pad), min(w, x1 + pad), min(h, y1 + pad)
        roi = np.ascontiguousarray(out[b0:b1, a0:a1])
        mask = np.zeros(roi.shape[:2], np.uint8)
        mask[y0 - b0:y1 - b0, x0 - a0:x1 - a0] = 255
        out[b0:b1, a0:a1] = cv2.inpaint(roi, mask, 5, cv2.INPAINT_TELEA)
    return out


def wanted_frames(times: np.ndarray, shots: list, fps: Fraction) -> np.ndarray:
    grid = grid_indices(times)
    edge = edge_frames(fps)
    extra = [shot_frames(s["first_index"], s["frame_count"], grid, edge) for s in shots
             if not s["is_black"] and not s["is_transition"]]
    return np.unique(np.concatenate([grid, *extra])) if extra else grid


class Stopped(Exception):
    """Raised in the frame reading thread of embed_frames when the main thread has stopped taking batches."""


def embed_frames(proxy: Path, indices: np.ndarray, crop, expected: int, model,
                 on_progress=None, boxes=None, dim: int = models.BASE.dim) -> np.ndarray:
    """Vectors of proxy frames (by number) from the PyTorch model. The proxy is read
    in one pass in a separate thread, the model works in batches. boxes(frame) gives
    the text rectangles that are filled in before computing (TextMask). If the model fails, the reading
    thread is stopped and has closed the proxy before the error goes on to the caller."""
    import cv2
    from PIL import Image

    from .siglip import image_torch
    from .thumbs import read_frames

    q: queue.Queue = queue.Queue(maxsize=8)
    err: list[BaseException] = []
    stop = threading.Event()

    def produce():
        buf = []

        def on_frame(i, frame):
            if stop.is_set():
                raise Stopped
            fh, fw = frame.shape[:2]
            if crop:
                x, y, w, h = crop
                frame = frame[y:y + h, x:x + w]
            if boxes is not None:
                frame = hide_text(frame, mask_rects(boxes(i), crop, fw, fh))
            buf.append(pixels(Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))))
            if len(buf) == BATCH:
                q.put(np.stack(buf))
                buf.clear()

        try:
            read_frames(proxy, set(indices.tolist()), on_frame, expected)
            if buf:
                q.put(np.stack(buf))
        except Stopped:
            pass
        except BaseException as e:  # noqa: BLE001 — passed to the main thread
            err.append(e)
        finally:
            q.put(None)

    t = threading.Thread(target=produce, daemon=True)
    t.start()
    out, done = [], 0
    try:
        while (batch := q.get()) is not None:
            v = image_torch(model, batch, batch=BATCH)
            out.append((v / np.linalg.norm(v, axis=1, keepdims=True)).astype(np.float16))
            done += len(batch)
            if on_progress:
                on_progress(done)
    except BaseException:
        # The model failed (or Ctrl+C): without this the reading thread would wait forever on the full queue with
        # the proxy open and its batches in memory, one such thread for every film that fails. It stops at its
        # next frame; the queue is emptied until its end mark so that its last put doesn't block. Ctrl+C may come
        # just after the loop took the end mark, so the emptying also ends once the thread is gone.
        stop.set()
        while True:
            try:
                if q.get(timeout=0.2) is None:
                    break
            except queue.Empty:
                if not t.is_alive():
                    break
        t.join()
        raise
    t.join()
    if err:
        raise err[0]
    vec = np.concatenate(out) if out else np.zeros((0, dim), np.float16)
    if len(vec) != len(indices):
        raise RuntimeError(f"computed {len(vec)} vectors, expected {len(indices)}")
    return vec


def cache_path(cfg, file_hash: str, spec: models.ModelSpec | None = None) -> Path:
    """Cache of the film's frame vectors for the model spec (by default the search model from the settings)."""
    spec = spec or cfg.model
    return cfg.data_dir / spec.embeddings_dir / f"{file_hash}.frames.npz"


def run(cfg, entries, on_film=None) -> dict[str, list[str]]:
    """Frame vectors of all models needed (cfg.models_needed): the cut model first, then the search model.
    Each model is loaded once for all films. Returns {hash: [status per model]}, see run_model."""
    out: dict[str, list[str]] = {}
    for spec in cfg.models_needed:
        for h, status in run_model(cfg, entries, spec, on_film).items():
            out.setdefault(h, []).append(status)
    return out


def release_torch() -> None:
    """Gives the memory of a model that is no longer referenced back to the system. PyTorch keeps freed GPU memory
    in its own cache on a Mac (mps), so without this the next model of the same run is loaded on top of it."""
    import gc

    import torch

    gc.collect()
    if torch.backends.mps.is_available():
        torch.mps.empty_cache()


def run_model(cfg, entries, spec: models.ModelSpec, on_film=None) -> dict[str, str]:
    """Frame vectors of one model for the films, with one model load for all of them.
    on_film(i, entry) is called before each film (1-based i). An error in one film is written to the log with a
    one-line note, and the other films go on. Returns {hash: status}: done, skipped (all vectors there),
    not_cut or error."""
    import torch

    from . import db
    from .prepare import setup_logging

    cfg.ensure_dirs()
    log_path = setup_logging(cfg)
    conn = db.connect(cfg.db_path)
    device = "mps" if torch.backends.mps.is_available() else "cpu"
    model = None
    label = "" if len(cfg.models_needed) == 1 else f" [{spec.name}]"
    results: dict[str, str] = {}
    try:
        for i, e in enumerate(entries, 1):
            if on_film is not None:
                on_film(i, e)
            try:
                job = _film_job(cfg, conn, e, spec)
            except Exception:  # noqa: BLE001 — one film's damaged data doesn't stop the others
                results[e.file_hash] = _film_error(e, label, log_path)
                continue
            if job is None:
                print(f"{e.short_title}: not cut into shots yet. Run uv run python -m pipeline all first.", flush=True)
                results[e.file_hash] = "not_cut"
                continue
            if not len(job["missing"]):
                print(f"{e.short_title}{label}: vectors for all {len(job['wanted'])} frames already done", flush=True)
                results[e.file_hash] = "skipped"
                continue
            if model is None:
                # Outside the per-film guard: a model that doesn't load would fail every film the same way.
                try:
                    model = load_model(cfg, spec, device)
                except Exception as err:  # noqa: BLE001 — any load failure stops the command with one line
                    log.exception("vectors: %s didn't load", spec.name)
                    raise SystemExit(f"Frame vectors weren't made: the {spec.name} model didn't load: "
                                     f"{str(err).rstrip('.')}. Details in {log_path}") from None
            try:
                _embed_film(cfg, e, spec, job, model, device, label)
                results[e.file_hash] = "done"
            except Exception as err:  # noqa: BLE001
                if disk_full(err):      # every next film would fail the same way: __main__ says it once
                    raise
                results[e.file_hash] = _film_error(e, label, log_path)
            if device == "mps":
                # PyTorch keeps the film's freed batches in its cache, and over many films the cache grows by
                # gigabytes. Emptying it after each film costs a fraction of a second.
                torch.mps.empty_cache()
    finally:
        conn.close()
        model = None
        release_torch()
    return results


def load_model(cfg, spec: models.ModelSpec, device: str):
    from .siglip import load_torch

    model = load_torch(cfg.data_dir / spec.source_dir, device, spec=spec)
    log.info("%s loaded, device %s", spec.name, device)
    return model


def _film_error(e, label: str, log_path: Path) -> str:
    log.exception("%s: vectors: unexpected error", e.file_hash[:8])
    print(f"{e.short_title}{label}: unexpected error, details in {log_path}", flush=True)
    return "error"


def _film_job(cfg, conn, e, spec: models.ModelSpec) -> dict | None:
    """What the film needs: the frames wanted and those without a vector yet. None: the film isn't cut."""
    from . import db
    from .detect import FrameStats

    h = e.file_hash
    row = db.get_film(conn, h)
    stats_path = cfg.stats_dir / f"{h}.npz"
    shots = db.get_shots(conn, h)
    if not row or not shots or not stats_path.is_file():
        return None
    times = FrameStats.load(stats_path).times
    wanted = wanted_frames(times, shots, Fraction(row["fps"]))
    path = cache_path(cfg, h, spec)
    cache = FrameCache.load_or_redo(path, spec, e.short_title)
    tmask = TextMask.from_film(row)
    return {"row": row, "wanted": wanted, "path": path, "cache": cache, "tmask": tmask,
            "missing": cache.missing(wanted, tmask.keys(wanted))}


def _embed_film(cfg, e, spec: models.ModelSpec, job: dict, model, device: str, label: str) -> None:
    import json

    from .cut import proxy_size_px
    from .detect import proxy_crop

    h = e.file_hash
    row, missing, tmask = job["row"], job["missing"], job["tmask"]
    proxy = cfg.proxies_dir / f"{h}.mp4"
    pw, ph = proxy_size_px(proxy)
    crop = proxy_crop(json.loads(row["crop"]) if row["crop"] else None,
                      row["width"], row["height"], pw, ph)
    t0 = time.monotonic()
    last = [t0]

    def progress(done, n=len(missing)):
        if time.monotonic() - last[0] > 30:
            last[0] = time.monotonic()
            log.info("%s: %d of %d frames, %.0f frames/s", h[:8], done, n,
                     done / (last[0] - t0))

    vec = embed_frames(proxy, missing, crop, row["frame_count"], model, progress,
                       boxes=lambda i: tmask.boxes(), dim=spec.dim)
    seconds = time.monotonic() - t0
    cache = job["cache"].merged(missing, vec, tmask.keys(missing))
    cache.save(job["path"])
    info = {"frames": len(cache.indices), "computed": len(missing), "seconds": round(seconds, 1),
            "fps": round(len(missing) / seconds, 1), "device": device}
    log.info("%s: vectors %s %s", h[:8], spec.name, info)
    _save_info(cfg, h, info, spec)
    print(f"{e.short_title}{label}: {len(missing)} frames in {seconds:.0f} s "
          f"({len(missing) / seconds:.0f} frames/s), {len(cache.indices)} in the cache", flush=True)


def _save_info(cfg, file_hash: str, info: dict, spec: models.ModelSpec = models.BASE) -> None:
    """Adds the film's timing to timing.json next to the vectors. The file only describes past runs, so a damaged
    one is started again rather than stopping the run; it is replaced in one rename, never left half-written."""
    import json

    p = cfg.data_dir / spec.embeddings_dir / "timing.json"
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[file_hash] = info
    tmp = p.with_name(p.name + ".part")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    os.replace(tmp, p)
