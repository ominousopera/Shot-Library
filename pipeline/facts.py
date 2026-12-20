"""Facts about a shot from its pixels, without a model.

  * b/w: the chroma spread of the middle thumbnail is below BW_LIMIT (toning is subtracted);
    a frame that is too dark doesn't count as b/w: its colour can't be told. Between BW_LIMIT and BW_BAND
    the model decides when the index is built (pipeline/attrs.py, BwRule);
  * narrow frame: dark bars on the left and right of about equal width, together at least
    PILLAR_MIN of the width, and the picture between them is not dark (4:3 footage inside a wide frame);
  * motion: the median luma change between neighbouring proxy frames (no filter of its own);
  * brightness: the mean luma of the shot's frames from the per-frame statistics (brightness);
  * detail: the most noticeable small thing on the shot's thumbnail (detail): the result order uses it
    to push down empty frames, such as flat grey, white or single-colour ones;
  * black share: how much of the shot's thumbnails is dark and without detail (black_share): the result
    order uses it to push down nearly black frames with a small light spot;
  * inner jump: how much the mean 16×9 grey copies differ before and after the best split
    point of the shot (inner_jump).
The film's frame proportions are computed from the box without bars and the pixel shape (film_aspect).
"""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path

import numpy as np

from server.blackshare import BLACK_WIDTH
from server.blackshare import share as black_of

BW_LIMIT = 1.2       # chroma spread below this: b/w
# Up to this, digitized b/w newsreel (colour noise of the source) and colour frames in one tone have the same
# chroma spread; the model tells them apart.
BW_BAND = 2.5
BAR_LUM = 14         # a column darker than this counts as a bar
PILLAR_MIN = 0.08    # left and right bars together are at least this share of the width


def pixel_facts(path: Path) -> tuple[float, float, float, float]:
    """(chroma spread, mean luma, share of the width under side bars, share of the frame that is nearly black)."""
    from PIL import Image

    with Image.open(path) as im:
        im.draft("RGB", (160, 90))
        a = np.asarray(im.convert("YCbCr").resize((96, 54), Image.Resampling.BILINEAR), dtype=np.float32)
    y, cb, cr = a[..., 0], a[..., 1], a[..., 2]
    lit = y > 24  # chroma is noisy in the shadows
    if lit.sum() < 250:
        chroma = float("nan")
    else:
        # Toning (sepia) shifts chroma together with luma: subtract this linear relation.
        yy = y[lit] - y[lit].mean()
        res = []
        for ch in (cb[lit], cr[lit]):
            c0 = ch - ch.mean()
            k = float((c0 * yy).sum() / max(1e-6, (yy * yy).sum()))
            res.append(float(np.std(c0 - k * yy)))
        chroma = float(np.hypot(*res))
    cols = y.max(axis=0) < BAR_LUM + 6
    left = int(np.argmax(~cols)) if not cols.all() else 0
    right = int(np.argmax(~cols[::-1])) if not cols.all() else 0
    pillar = 0.0
    if left >= 3 and right >= 3 and abs(left - right) <= max(2, 0.35 * max(left, right)):
        inner = y[:, left:len(cols) - right]
        if inner.mean() > 30 and inner[:, :2].mean() > 20 and inner[:, -2:].mean() > 20:
            pillar = (left + right) / len(cols)
    return chroma, float(y.mean()), float(pillar), float((y < BAR_LUM).mean())


def is_bw(chroma: float) -> bool:
    return bool(np.isfinite(chroma) and chroma < BW_LIMIT)


def is_narrow(pillar: float) -> bool:
    return pillar >= PILLAR_MIN


def shot_facts(data_dir: Path, thumb_paths: str | None) -> tuple[int, int, float | None]:
    """(b/w, narrow frame, chroma spread) from the shot's middle thumbnail; no thumbnail or one that can't be read
    gives (0, 0, None), a frame too dark for colour a chroma of None."""
    paths = json.loads(thumb_paths or "[]")
    p = data_dir / paths[len(paths) // 2] if paths else None
    if not p or not p.is_file():
        return 0, 0, None
    try:
        chroma, _, pillar, _ = pixel_facts(p)
    except (OSError, ValueError):      # a damaged thumbnail costs this shot its facts, not the film its place
        return 0, 0, None
    return int(is_bw(chroma)), int(is_narrow(pillar)), (round(chroma, 3) if np.isfinite(chroma) else None)


def motion(lum_delta: np.ndarray, first_index: int, frame_count: int) -> float:
    """Median luma change between neighbouring frames of the shot (components[:, 2] of the statistics)."""
    part = lum_delta[first_index + 1:first_index + frame_count]
    return float(np.median(part)) if len(part) else 0.0


def brightness(mean_lum: np.ndarray, first_index: int, frame_count: int) -> float | None:
    """Mean luma of the shot, 0–255: the mean of mean_lum from the per-frame statistics over all of the shot's
    frames. The result order uses it to push down nearly black shots. None: no frames or the statistics are
    shorter than the shot."""
    if frame_count <= 0 or first_index < 0 or first_index + frame_count > len(mean_lum):
        return None
    return float(np.mean(mean_lum[first_index:first_index + frame_count], dtype=np.float64))


# Shot detail: the result order uses it to push down empty
# frames, such as flat grey, white or single-colour ones. A greyscale thumbnail DETAIL_WIDTH wide: slightly blurred
# (DETAIL_FINE, damps grain and compression noise) is compared with a strongly blurred one (DETAIL_BG, smooth
# background and gradient). The difference at a point is divided by the background luma plus DETAIL_DARK: in shadow
# the same difference is more visible, and noise in a nearly black frame isn't blown up. A thumbnail's detail is
# the largest such ratio over the frame, in percent; a shot's is the largest of its thumbnails. One small thing
# (a satellite in the sky, text on white, a silhouette in fog) already gives high detail, so a shot counts as flat
# only if all its thumbnails are flat.
DETAIL_WIDTH = 480   # pipeline thumbnail width (pipeline/thumbs.py)
DETAIL_FINE = 0.7    # light blur radius, pixels
DETAIL_BG = 4        # background blur radius, pixels
DETAIL_DARK = 32     # added to the background luma in the denominator, 0–255
DETAIL_EDGE = 8      # this many pixels at the thumbnail edge are skipped (blur is wrong at the edge)
DETAIL_CAP = 20.0    # not refined above this: the shot's other thumbnails are not read, 20 goes into the index


def thumb_detail(path: Path) -> float | None:
    """Detail of one thumbnail, percent (see above). None: no thumbnail or it can't be read."""
    from PIL import Image, ImageFilter

    try:
        with Image.open(path) as im:
            im.draft("L", im.size)  # luma only, no colour conversion: faster
            g = im.convert("L")
    except (OSError, ValueError):
        return None
    if g.width != DETAIL_WIDTH:
        g = g.resize((DETAIL_WIDTH, max(1, round(DETAIL_WIDTH * g.height / g.width))), Image.Resampling.BOX)
    e = DETAIL_EDGE
    fine = np.asarray(g.filter(ImageFilter.GaussianBlur(DETAIL_FINE)), np.float32)[e:-e, e:-e]
    bg = np.asarray(g.filter(ImageFilter.GaussianBlur(DETAIL_BG)), np.float32)[e:-e, e:-e]
    if not fine.size:
        return None
    return float((np.abs(fine - bg) / (bg + DETAIL_DARK)).max() * 100)


def detail(data_dir: Path, thumb_paths: str | None) -> float | None:
    """Shot detail: the largest of its thumbnails, no higher than DETAIL_CAP, to hundredths. Thumbnails are read
    starting from the middle one; as soon as one reaches DETAIL_CAP, the rest are not read. None: no thumbnails."""
    paths = json.loads(thumb_paths or "[]")
    order = paths[len(paths) // 2:len(paths) // 2 + 1] + paths[:len(paths) // 2] + paths[len(paths) // 2 + 1:]
    best = None
    for p in order:
        v = thumb_detail(data_dir / p)
        if v is None:
            continue
        best = v if best is None else max(best, v)
        if best >= DETAIL_CAP:
            break
    return None if best is None else round(min(best, DETAIL_CAP), 2)


# Black share: the result order uses it to push down nearly black frames with a small light spot (server/blackshare.py
# has the measure). A shot's share is the mean over its thumbnails: a shot whose thumbnails are all mostly black is
# nearly black even when one of them catches a flash (lightning, an explosion), and one thumbnail with a real
# picture (share well below 1) brings the mean under the threshold, so a shot that fades in from black stays out.


def thumb_black(path: Path) -> float | None:
    """Share of one thumbnail that is black, 0–1 (server/blackshare.py). None: no thumbnail or it can't be read."""
    from PIL import Image

    try:
        with Image.open(path) as im:
            im.draft("RGB", (BLACK_WIDTH, max(1, BLACK_WIDTH * im.height // im.width)))
            rgb = im.convert("RGB")
    except (OSError, ValueError):
        return None
    return black_of(rgb)


def black_share(data_dir: Path, thumb_paths: str | None) -> float | None:
    """Shot black share: the mean of its thumbnails, to thousandths. None: no thumbnails."""
    vals = [v for p in json.loads(thumb_paths or "[]") if (v := thumb_black(data_dir / p)) is not None]
    return round(sum(vals) / len(vals), 3) if vals else None


JUMP_EDGE = 3        # inner jump: this many frames at each shot edge are skipped (tail of the neighbouring setup)
JUMP_MIN_FRAMES = 6  # and this many frames must remain, otherwise no jump is computed (shots shorter than ~0.5 s)


def inner_jump(tiny: np.ndarray, first_index: int, frame_count: int) -> float | None:
    """Jump of the mean picture inside the shot, luma 0–255: a cut or a dissolve gives a large one.

    tiny: grey copies of the proxy frames (n, 9, 16) from data/stats. The shot's frames are taken without
    JUMP_EDGE at each edge; for each split point, the mean difference of the mean copies before and after it
    with the weight 4k(t−k)/t² (a split at the very edge gives a noisy mean), the largest of all.
    Shots with two setups score far higher than clean ones. None: too few frames."""
    lo, hi = first_index + JUMP_EDGE, first_index + frame_count - JUMP_EDGE
    if hi - lo < JUMP_MIN_FRAMES or hi > len(tiny):
        return None
    x = tiny[lo:hi].reshape(hi - lo, -1).astype(np.float32)
    t = len(x)
    cs = np.cumsum(x, 0)
    k = np.arange(2, t - 1)
    m1 = cs[k - 1] / k[:, None]
    m2 = (cs[-1] - cs[k - 1]) / (t - k)[:, None]
    w = 4 * k * (t - k) / t ** 2
    return float((np.abs(m1 - m2).mean(1) * w).max())


def film_aspect(width, height, sar, crop) -> float | None:
    """Width to height of the displayed frame after cropping the bars. crop: {x, y, w, h} in file pixels."""
    if not width or not height:
        return None
    w, h = width, height
    if crop:
        c = json.loads(crop) if isinstance(crop, str) else crop
        w, h = c.get("w") or w, c.get("h") or h
    k = 1.0
    if sar and ":" in str(sar):
        a, b = str(sar).split(":")
        if a.isdigit() and b.isdigit() and int(a) and int(b):
            k = float(Fraction(int(a), int(b)))
    return round(w * k / h, 4)
