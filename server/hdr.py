"""HDR (PQ, HLG) to ordinary BT.709 video: proxies, cuts and downloads.

ffmpeg's scale filter converts HDR to BT.709 with the reference white at white, but it clips everything brighter:
skies, lamps and reflections turn into flat white. Here the conversion is a 3D LUT built once per curve:

- PQ is decoded to display light in nits; HLG is decoded with the BT.2100 reference display of 1000 nits;
- BT.2020 primaries go to BT.709, colours outside BT.709 are clipped;
- light is counted from the HDR reference white of 203 nits (ITU-R BT.2408) and coded for an SDR display
  (gamma 2.4), as ffmpeg's own conversion does;
- up to KNEE of the SDR signal (about 100 nits) nothing changes, so faces, shadows and mid tones look as in ordinary
  video. Brighter light up to PEAK is compressed smoothly into the rest of the range instead of being clipped: the
  reference white lands at about 89 % and 600 nits still differ from white. The brightest channel sets the
  compression and all three are scaled by it, so the hue stays.

The LUT input is the HDR signal as full-range R'G'B' (scale to gbrp16le without changing the curve), and its output
is BT.709 R'G'B'; to_bt709() tags the frame so, drops the HDR metadata the frames carry (HDR_SIDE_DATA) and leaves
the conversion to YCbCr to the caller.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

import numpy as np

HDR_TRANSFERS = ("smpte2084", "arib-std-b67")   # PQ and HLG as ffmpeg names them
LUT_VERSION = 1           # bump when the curve changes: the file name changes with it
SIZE = 33                 # points per axis
REFERENCE_WHITE = 203.0   # nits, becomes SDR white
KNEE = 0.75               # SDR signal level below which nothing changes
PEAK = 1000.0             # nits that reach SDR white; brighter light clips
HLG_DISPLAY = 1000.0      # nits of the HLG reference display (BT.2100)

# Linear BT.2020 RGB -> linear BT.709 RGB
BT2020_TO_BT709 = np.array([[1.660491, -0.587641, -0.072850],
                            [-0.124550, 1.132900, -0.008349],
                            [-0.018151, -0.100579, 1.118730]])


def pq_to_nits(e: np.ndarray) -> np.ndarray:
    m1, m2, c1, c2, c3 = 0.1593017578125, 78.84375, 0.8359375, 18.8515625, 18.6875
    p = np.power(np.clip(e, 0.0, 1.0), 1 / m2)
    return 10000.0 * np.power(np.maximum(p - c1, 0.0) / (c2 - c3 * p), 1 / m1)


def hlg_to_nits(rgb: np.ndarray) -> np.ndarray:
    """HLG signal (..., 3) -> display light in nits on the reference display (inverse OETF, then the OOTF)."""
    a, b, c = 0.17883277, 0.28466892, 0.55991073
    e = np.clip(rgb, 0.0, 1.0)
    scene = np.where(e <= 0.5, e * e / 3.0, (np.exp((e - c) / a) + b) / 12.0)
    ys = scene @ np.array([0.2627, 0.6780, 0.0593])
    gamma = 1.2
    return HLG_DISPLAY * np.power(np.maximum(ys, 1e-12), gamma - 1.0)[..., None] * scene


def compress(x: np.ndarray, knee: float = KNEE, peak: float = (PEAK / REFERENCE_WHITE) ** (1 / 2.4)) -> np.ndarray:
    """SDR signal that may run above 1 -> 0..1: unchanged below knee, then a smooth curve that reaches 1 at peak with
    the same slope at the knee (the Möbius curve of ffmpeg's tonemap filter)."""
    j = knee
    a = -j * j * (peak - 1.0) / (j * j - 2.0 * j + peak)
    b = (j * j - 2.0 * j * peak + peak) / (peak - 1.0)
    curve = (b * b + 2.0 * b * j + j * j) / (b - a) * (x + a) / (x + b)
    return np.clip(np.where(x <= j, x, curve), 0.0, 1.0)


def table(transfer: str, size: int = SIZE) -> np.ndarray:
    """The LUT as (size, size, size, 3) indexed [b][g][r], values 0..1."""
    axis = np.linspace(0.0, 1.0, size)
    b, g, r = np.meshgrid(axis, axis, axis, indexing="ij")
    signal = np.stack([r, g, b], axis=-1)
    nits = pq_to_nits(signal) if transfer == "smpte2084" else hlg_to_nits(signal)
    signal = np.power(np.maximum(nits @ BT2020_TO_BT709.T, 0.0) / REFERENCE_WHITE, 1 / 2.4)
    top = signal.max(axis=-1, keepdims=True)
    return np.clip(signal * np.where(top > 0, compress(top) / np.maximum(top, 1e-12), 0.0), 0.0, 1.0)


def lut_file(transfer: str, folder: Path) -> Path:
    """The .cube file for the curve, written into folder once."""
    name = {"smpte2084": "pq", "arib-std-b67": "hlg"}[transfer]
    path = folder / f"hdr-{name}-to-bt709-v{LUT_VERSION}-{SIZE}.cube"
    if path.is_file():
        return path
    folder.mkdir(parents=True, exist_ok=True)
    rows = table(transfer).reshape(-1, 3)
    # A file of its own for every writer (cuts run in threads), then an atomic rename: a reader never sees half a LUT.
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=f"{path.name}.", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(f"TITLE \"HDR {name.upper()} to BT.709\"\nLUT_3D_SIZE {SIZE}\n")
            np.savetxt(f, rows, fmt="%.6f")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def escape(path: Path) -> str:
    """A path as a filter option inside a filter graph: escaped once for the option, once for the graph."""
    once = re.sub(r"([\\':])", r"\\\1", str(path))
    return re.sub(r"([\\'\[\],;])", r"\\\1", once)


# HDR metadata a decoder attaches to frames (HDR10 mastering display and light level, HDR10+, Dolby Vision, HDR
# Vivid). Left on the frames, the encoder and the MOV/MP4 muxer write it into the file, and the file says HDR again.
HDR_SIDE_DATA = ("MASTERING_DISPLAY_METADATA", "CONTENT_LIGHT_LEVEL", "DYNAMIC_HDR_PLUS", "DOVI_METADATA",
                 "DOVI_RPU_BUFFER", "DYNAMIC_HDR_VIVID")


def to_bt709(lut: Path, size: str = "") -> str:
    """Filter chain from an HDR frame to BT.709 R'G'B' tagged as such, without the HDR metadata. size: scale options
    to resize in the same step, e.g. "w=640:h=360:flags=bicubic". The caller converts to YCbCr:
    scale=out_color_matrix=bt709:..."""
    drop = "".join(f"sidedata=mode=delete:type={t}," for t in HDR_SIDE_DATA)
    head = f"scale={size}," if size else ""
    return (f"{drop}{head}format=gbrp16le,lut3d=file={escape(lut)}:interp=tetrahedral,"
            "setparams=color_primaries=bt709:color_trc=bt709:colorspace=gbr:range=pc")
