"""Text recognition on proxy frames: raw material for finding subtitles and watermarks.

The frames are the same ones the vectors are computed for (the 0.5 s grid and the middle frames of short
shots, see embed.wanted_frames), plus the thumbnail frames. The full proxy frame is recognized,
black bars included: a watermark and subtitles often sit right in the bars, and
thumbnails crop them off. On a proxy frame Vision finds most of the text lines it finds on a 1080p
original frame, and clearly more than on a thumbnail, especially small text.

The result for a film is in data/text/<hash>.ocr.json.gz: which frames were checked and
the text rectangles as fractions of the full frame (origin at the top left).
A repeated run recognizes only the frames missing from the file; the file is
rewritten every two minutes as work goes on, so an interrupted run loses only minutes.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

log = logging.getLogger("pipeline")

CACHE_VERSION = 1
SAVE_EVERY_SECONDS = 120
# Safety limit: a worker process above this memory saves its work and
# stops. A normal process stays at a few hundred MB.
WORKER_MAX_MB = 2048
CHECK_EVERY = 50  # frames between memory checks


# What a cut-off or damaged .json.gz raises: gzip (a bad header or checksum, the end of the file, broken data inside),
# a broken JSON or UTF-8, and a file of another shape.
DAMAGED = (gzip.BadGzipFile, EOFError, zlib.error, ValueError, KeyError, TypeError, AttributeError)


class MemoryGuardError(RuntimeError):
    """A recognition worker process went over the memory limit."""


def cache_path(cfg, file_hash: str) -> Path:
    return cfg.data_dir / "text" / f"{file_hash}.ocr.json.gz"


def engine_params() -> dict:
    from .ocr import LANGUAGES, MIN_TEXT_HEIGHT
    return {"version": CACHE_VERSION, "engine": "vision-accurate", "languages": LANGUAGES,
            "min_text_height": MIN_TEXT_HEIGHT}


@dataclass
class TextCache:
    params: dict
    checked: set[int] = field(default_factory=set)
    boxes: dict[int, list] = field(default_factory=dict)  # frame -> [[x, y, w, h, text, confidence], ...]
    frame_size: tuple[int, int] | None = None

    @classmethod
    def load(cls, path: Path, params: dict, damaged_note: str = "its text is recognized again now") -> "TextCache":
        """The film's cache, empty if there is no file, it was made with other settings or it can't be read (cut off
        or damaged on the disk): the film's text is then recognized again and the file is written anew.
        damaged_note ends the line printed for a file that can't be read: what happens next."""
        if path.is_file():
            try:
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    d = json.load(f)
                if d.get("params") == params:
                    return cls(params, set(d["checked"]), {int(k): v for k, v in d["boxes"].items()},
                               tuple(d["frame_size"]) if d.get("frame_size") else None)
                log.info("%s: recognized with other settings, doing it again", path.name)
            except DAMAGED as err:
                # Printed, not logged: in the recognition process the log isn't set up.
                print(f"The text file {path.name} can't be read ({type(err).__name__}): {damaged_note}.",
                      flush=True)
        return cls(params)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        d = {"params": self.params, "frame_size": self.frame_size, "checked": sorted(self.checked),
             "boxes": {str(k): v for k, v in sorted(self.boxes.items())}}
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)


def wanted_frames(times: np.ndarray, shots, fps) -> np.ndarray:
    """Vector frames plus the thumbnail frames of all shots."""
    from .embed import wanted_frames as embed_frames

    thumbs = []
    for s in shots:
        for p in json.loads(s["thumb_paths"] or "[]"):
            thumbs.append(int(Path(p).stem))
    return np.unique(np.concatenate([embed_frames(times, shots, fps),
                                     np.asarray(thumbs, dtype=np.int64)])).astype(np.int64)


def scan_film(proxy: str, frames: list[int], expected: int, out: str, film_hash: str,
              max_mb: float = WORKER_MAX_MB) -> dict:
    """Recognizes the frames and appends to the file. Runs in a separate process, one film
    per process. On a Vision error or memory overflow it saves the work so far and fails."""
    from .ocr import Recognizer, rss_mb
    from .thumbs import read_frames

    params = engine_params()
    path = Path(out)
    cache = TextCache.load(path, params)
    todo = sorted(set(frames) - cache.checked)
    if not todo:
        return {"film": film_hash, "computed": 0, "seconds": 0.0, "frames": len(cache.checked)}
    rec = Recognizer(accurate=True)
    t0 = last = time.monotonic()
    done = 0

    def on_frame(i: int, frame) -> None:
        nonlocal last, done
        if cache.frame_size is None:
            cache.frame_size = (int(frame.shape[1]), int(frame.shape[0]))
        try:
            found = rec.boxes(frame)
        except Exception:
            cache.save(path)  # work done before the error is not lost
            raise
        if found:
            cache.boxes[i] = [b.as_list() for b in found]
        cache.checked.add(i)
        done += 1
        if done % CHECK_EVERY == 0:
            mb = rss_mb()
            if mb > max_mb:
                cache.save(path)
                raise MemoryGuardError(
                    f"the recognition process uses {mb:.0f} MB (limit {max_mb}) after {done} frames")
        if time.monotonic() - last > SAVE_EVERY_SECONDS:
            last = time.monotonic()
            cache.save(path)

    read_frames(Path(proxy), set(todo), on_frame, expected)
    cache.save(path)
    sec = time.monotonic() - t0
    return {"film": film_hash, "computed": len(todo), "seconds": round(sec, 1),
            "frames": len(cache.checked), "with_text": len(cache.boxes), "peak_mb": round(rss_mb())}
