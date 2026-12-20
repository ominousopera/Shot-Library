"""Exporting TransNetV2 to ONNX and running it with onnxruntime.

The model file is checked by SHA-256 before every use: the network runs
only with the weights whose origin is recorded in pipeline/weights/README.md.

PyTorch is imported only by export_onnx: cut uses the rest of this file and doesn't need it.
"""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from server.encoders import sha256

from .embed import CACHE_ERRORS

if TYPE_CHECKING:
    from .transnet import TransNetV2

WINDOW = 100  # frames in the network window
STEP = 50  # window step; from each window the answers for frames 25..74 are taken
EDGE = 25
FRAME_H, FRAME_W = 27, 48
OPSET = 18

log = logging.getLogger("pipeline")

# The authors' weights converted to ONNX are in the repository (MIT License, authors and
# origin in pipeline/weights/README.md): a new install doesn't need to download or copy them.
MODEL_NAME = "transnetv2.onnx"
MODEL_PATH = Path(__file__).resolve().parent / "weights" / MODEL_NAME
MODEL_SHA256 = "78b4252cec6baafad1e11a712188fd8e55cec22bb2b66c61deb777ee0fec744c"
# How to get the file back: it comes with the project, in a clone of the repository and in its ZIP.
RESTORE = ("Restore it with git checkout -- pipeline/weights in the project folder; if the project came as a ZIP, "
           f"download the ZIP again and copy pipeline/weights/{MODEL_NAME} from it")


def export_onnx(model: TransNetV2, path: Path) -> Path:
    """Input frames: uint8 [B, 100, 27, 48, 3]; outputs single and many: float [B, 100]."""
    import torch

    model.eval()
    dummy = torch.zeros(1, WINDOW, FRAME_H, FRAME_W, 3, dtype=torch.uint8)
    path.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(
        model, (dummy,), str(path), input_names=["frames"], output_names=["single", "many"],
        dynamic_axes={"frames": {0: "batch"}, "single": {0: "batch"}, "many": {0: "batch"}},
        opset_version=OPSET, dynamo=False,
    )
    return path


def open_session(path: Path, expected_sha256: str, providers: list[str] | None = None):
    import onnxruntime as ort

    if not path.is_file():
        raise RuntimeError(f"model file {path} not found. {RESTORE}, then run the command again.")
    if sha256(path) != expected_sha256:
        raise RuntimeError(f"model file {path} doesn't match its checksum: it is damaged or was replaced. {RESTORE}, "
                           "then run the command again.")
    return ort.InferenceSession(str(path), providers=providers or ["CPUExecutionProvider"])


def read_small_frames(proxy: Path, expected: int) -> np.ndarray:
    """All proxy frames in order, scaled down to 48×27 RGB, as the authors do
    (ffmpeg, rgb24). No frames are added or dropped: the index in the array
    equals the frame's sequence number in the proxy stream. ffmpeg's output is read straight into the array:
    a film of several hours takes gigabytes, and a second copy would double that."""
    args = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(proxy), "-map", "0:v:0",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{FRAME_W}x{FRAME_H}",
            "-fps_mode", "passthrough", "-"]
    frame = FRAME_W * FRAME_H * 3
    frames = np.empty((expected, FRAME_H, FRAME_W, 3), dtype=np.uint8)
    space = memoryview(frames).cast("B")
    got = 0
    with tempfile.TemporaryFile() as err, subprocess.Popen(args, stdout=subprocess.PIPE, stderr=err) as proc:
        try:
            while got < len(space) and (n := proc.stdout.readinto(space[got:])):
                got += n
            while extra := proc.stdout.read(1 << 20):     # more frames than expected: only counted
                got += len(extra)
        except BaseException:
            proc.kill()
            raise
        code = proc.wait()
        err.seek(0)
        message = err.read().decode("utf-8", "replace").strip()
    if code != 0:
        raise RuntimeError(f"{proxy.name}: ffmpeg failed with code {code}: {message[:300]}")
    if got != len(space):
        raise RuntimeError(f"{proxy.name}: ffmpeg returned {got // frame} frames, expected {expected}")
    return frames


def windows(n: int) -> list[int]:
    """Starts of 100-frame windows with step 50 in the sequence padded with
    25 copies of the first frame at the start and copies of the last one at the end, as the authors do."""
    padded = EDGE + n + (STEP - n % STEP) % STEP + EDGE
    return list(range(0, padded - WINDOW + 1, STEP))


def predict(session, frames: np.ndarray, batch: int = 8) -> tuple[np.ndarray, np.ndarray]:
    """frames uint8 [N, 27, 48, 3] -> single and many probabilities for each frame [N].
    From each window the answers for its frames 25..74 are taken, as the authors do. The padding of windows()
    is done by index (a place before the first frame takes the first one, after the last the last one), so the
    frames are not copied as a whole."""
    n = len(frames)
    starts = np.asarray(windows(n))
    single, many = [], []
    for i in range(0, len(starts), batch):
        places = starts[i:i + batch, None] + np.arange(WINDOW) - EDGE
        chunk = frames[np.clip(places, 0, n - 1)]
        s, m = session.run(["single", "many"], {"frames": chunk})
        single.append(s[:, EDGE:EDGE + STEP].reshape(-1))
        many.append(m[:, EDGE:EDGE + STEP].reshape(-1))
    return np.concatenate(single)[:n], np.concatenate(many)[:n]


def read_probabilities(path: Path) -> tuple[np.ndarray, np.ndarray, str, float] | None:
    """A film's saved probabilities: (single, many, SHA-256 of the model, run time in seconds). None if there is no
    file or it can't be read (cut off or damaged on the disk): it has to be computed again."""
    if not path.is_file():
        return None
    try:
        with np.load(path, allow_pickle=False) as z:
            return z["single"], z["many"], str(z["model_sha256"]), float(z["seconds"])
    except CACHE_ERRORS as err:
        log.warning("%s can't be read (%s: %s)", path, type(err).__name__, err)
        return None


def run_film(proxy: Path, frames_expected: int, out: Path, model: Path, film_hash: str = "") -> bool:
    """Transition probabilities for each proxy frame, written to out (.npz: single, many).
    A finished file with the same model hash and frame count is not recomputed.
    Returns True if it computed."""
    ready = read_probabilities(out)
    if ready and ready[2] == MODEL_SHA256 and len(ready[0]) == frames_expected:
        return False
    session = open_session(model, MODEL_SHA256)
    t0 = time.monotonic()
    frames = read_small_frames(proxy, frames_expected)
    log.info("%s: 48×27 frames in %.0f s", film_hash[:8], time.monotonic() - t0)
    single, many = predict(session, frames)
    seconds = time.monotonic() - t0
    log.info("%s: TransNetV2 %d frames in %.0f s", film_hash[:8], frames_expected, seconds)
    tmp = out.with_suffix(".part.npz")
    np.savez_compressed(tmp, single=single.astype(np.float32), many=many.astype(np.float32),
                        model_sha256=np.array(MODEL_SHA256), seconds=np.array(seconds))
    os.replace(tmp, out)
    return True
