"""SigLIP 2 encoders for the server: onnxruntime on the CPU, without PyTorch.

Text: tokenizer (server/tokenizer.py) -> rows of the token table -> network in ONNX.
The token table (256k rows, each as long as the model's vector) is a separate float16 file read
through memory-map: only the rows of tokens that occur end up in memory. Without the table the
network is much smaller (Base: about 86 million parameters instead of 282 million).

Image: pixels() resizes a frame to 256×256 without cropping (as in model training), values in [-1, 1].
It prepares frames for the pipeline, which computes frame vectors for the index in PyTorch; the server has
no search by image.

Each model file is checked by SHA-256 against the value recorded in server/models.py for that model (spec).
"""

from __future__ import annotations

import os
from pathlib import Path

# onnxruntime sends telemetry to Microsoft by default, and only this variable turns it off. Nothing may
# leave this machine, so the variable is set here, before the server first imports onnxruntime (only in
# session() below), and does not depend on how the server is started: the value is overwritten even if
# the environment sets ORT_DISABLE_TELEMETRY=0.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"

import numpy as np

from . import models
from .sources import sha256_file as sha256   # the only file-hash function; pipeline and tools import it as sha256
from .tokenizer import MAX_LEN, Tokenizer

IMAGE_SIZE = 256


class ModelFileError(RuntimeError):
    pass


def checked(model_dir: Path, name: str, spec: models.ModelSpec = models.BASE) -> Path:
    """Path to a model file of spec, if its checksum matches the recorded one."""
    expected = spec.files.get(name)
    path = model_dir / name
    if expected is None:
        raise ModelFileError(f"the file {name} is not listed for {spec.name} in server/models.py")
    if not path.is_file():
        raise ModelFileError(f"model file {path} is missing. Install the model files with: "
                             f"{models.install_command(spec)}")
    actual = sha256(path)
    if actual != expected:
        raise ModelFileError(f"model file {path} doesn't match the checksum recorded for {spec.name} "
                             f"({actual[:12]}…). Run {models.install_command(spec)}: it makes the file again")
    return path


def session(path: Path):
    import onnxruntime as ort

    opts = ort.SessionOptions()
    # No memory arena and no memory patterns: a fraction of a millisecond slower, but process
    # memory does not grow to the peak of the heaviest request.
    opts.enable_cpu_mem_arena = False
    opts.enable_mem_pattern = False
    return ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])


def input_dtype(sess) -> type:
    """float16 if the network expects float16 input, otherwise float32."""
    return np.float16 if "float16" in sess.get_inputs()[0].type else np.float32


def l2norm(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float32)
    n = np.linalg.norm(x, axis=-1, keepdims=True)
    return x / np.maximum(n, 1e-12)


class TextEncoder:
    def __init__(self, model_dir: Path, spec: models.ModelSpec = models.BASE):
        """model_dir: the ONNX folder of model spec (data/<spec.onnx_dir>)."""
        self.tokenizer = Tokenizer(checked(model_dir, models.TOKENIZER, spec))
        self.table = np.load(checked(model_dir, models.TOKEN_TABLE, spec), mmap_mode="r")
        self.session = session(checked(model_dir, f"text.{spec.text_variant}.onnx", spec))
        self.dtype = input_dtype(self.session)
        self.spec = spec

    @classmethod
    def for_model(cls, data: Path, spec: models.ModelSpec) -> "TextEncoder":
        """Text encoder of model spec from its folder in data."""
        return cls(data / spec.onnx_dir, spec=spec)

    def ids(self, texts: list[str]) -> np.ndarray:
        return self.tokenizer(texts)

    def embed_ids(self, ids: np.ndarray) -> np.ndarray:
        x = np.asarray(self.table[ids.reshape(-1)], dtype=self.dtype).reshape(len(ids), MAX_LEN, -1)
        (out,) = self.session.run(None, {"inputs_embeds": x})
        return l2norm(out)

    def __call__(self, texts: list[str]) -> np.ndarray:
        """Texts -> normalized float32 vectors [n, dim]."""
        return self.embed_ids(self.ids(texts))


def pixels(img: "Image.Image") -> np.ndarray:
    """Image -> float32 [3, 256, 256] in [-1, 1]. No cropping: the frame is squeezed
    to a square, the way SigLIP prepared images in training."""
    from PIL import Image  # images are encoded by the pipeline only

    img = img.convert("RGB").resize((IMAGE_SIZE, IMAGE_SIZE), Image.Resampling.BILINEAR)
    a = np.asarray(img, dtype=np.float32) / 127.5 - 1.0
    return a.transpose(2, 0, 1)

