"""Frames from the proxy by sequence number: shot thumbnails and contact sheet frames.

The proxy is read in one sequential pass; frames that aren't needed are skipped without
converting them to an image. The frame number here is the same as the detector's: the frame's position
in the proxy stream.
"""

from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path
from typing import Callable

import cv2
import numpy as np
from PIL import Image

log = logging.getLogger("pipeline")

THUMB_WIDTH = 480
JPEG_QUALITY = 85


def read_frames(proxy: Path, wanted: set[int], on_frame: Callable[[int, np.ndarray], None],
                expected: int) -> None:
    """Calls on_frame(number, BGR frame) for each wanted frame, in order."""
    if not wanted:
        return
    last = max(wanted)
    cap = cv2.VideoCapture(str(proxy), cv2.CAP_FFMPEG)
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV could not open the proxy {proxy.name}")
    try:
        for i in range(last + 1):
            if not cap.grab():
                raise RuntimeError(f"the proxy ended at frame {i}, expected {expected}")
            if i in wanted:
                ok, frame = cap.retrieve()
                if not ok:
                    raise RuntimeError(f"could not read frame {i}")
                on_frame(i, frame)
    finally:
        cap.release()


def to_image(frame: np.ndarray, crop: tuple | None, width: int) -> Image.Image:
    """BGR frame to an image of the given width, cropped to the content box without bars."""
    if crop:
        x, y, w, h = crop
        frame = frame[y:y + h, x:x + w]
    h, w = frame.shape[:2]
    height = max(2, round(h * width / w))
    resized = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
    return Image.fromarray(cv2.cvtColor(resized, cv2.COLOR_BGR2RGB))


def thumb_name(index: int) -> str:
    return f"{index:07d}.jpg"


def write_thumbs(proxy: Path, indices: set[int], crop: tuple | None, out_dir: Path,
                 expected: int, extra: set[int] = frozenset(),
                 on_extra: Callable[[int, np.ndarray], None] | None = None,
                 film_hash: str = "") -> float:
    """Writes the thumbnails to out_dir from scratch: first into a temporary folder next to it,
    then swaps out the old one. Along the way it hands over the extra frames (for contact sheets).
    Returns the run time."""
    started = time.monotonic()
    part = out_dir.with_name(out_dir.name + ".part")
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    done = 0

    def handle(i: int, frame: np.ndarray) -> None:
        nonlocal done
        if i in indices:
            to_image(frame, crop, THUMB_WIDTH).save(part / thumb_name(i), "JPEG",
                                                    quality=JPEG_QUALITY, optimize=True)
            done += 1
            if done % 1000 == 0:
                log.info("%s: thumbnails %d of %d", film_hash[:8], done, len(indices))
        if on_extra and i in extra:
            on_extra(i, frame)

    read_frames(proxy, set(indices) | set(extra), handle, expected)
    old = out_dir.with_name(out_dir.name + ".old")
    shutil.rmtree(old, ignore_errors=True)
    if out_dir.exists():
        os.replace(out_dir, old)
    os.replace(part, out_dir)
    shutil.rmtree(old, ignore_errors=True)
    return time.monotonic() - started
