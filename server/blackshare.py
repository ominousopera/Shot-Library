"""Black share of a picture: how much of it is dark and without fine detail, 0–1.

The result order uses it to push down nearly black frames with a small light spot (a flame, a spark, lightning,
the moon on a black sky), whose mean brightness a dark scene can reach too. The pipeline measures it on the
previews of library shots (pipeline/facts.py, black_share column of the index); the bridge's archive sheet
measures it on the archive previews the server has just fetched for the sheet (server/app.py, /api/archive/sheet).

A point is black when the strongly blurred picture (BLACK_BG) is darker than BLACK_LEVEL and the slightly blurred
one (BLACK_FINE) differs from it by at most BLACK_DETAIL: dark and without fine detail. In a dark scene the
shadows still hold faces, walls and streets, so they are not black; in a nearly black frame only the spot is.
Brightness is the brightest of R, G and B, so a deep blue or red frame is not black. The share is over the
picture without BLACK_EDGE pixels at the edge, read at BLACK_WIDTH.
"""

from __future__ import annotations

import numpy as np
from PIL import Image, ImageFilter

BLACK_WIDTH = 240    # pictures are read at this width
BLACK_LEVEL = 32     # 0–255
BLACK_DETAIL = 2.5   # 0–255
BLACK_FINE = 0.6     # light blur radius, pixels
BLACK_BG = 3         # background blur radius, pixels
BLACK_EDGE = 4       # pixels


def share(rgb: Image.Image) -> float | None:
    """Share of the picture that is black, 0–1 (see above). None: the picture is too small to measure."""
    rgb = rgb.convert("RGB")
    if rgb.width != BLACK_WIDTH:
        rgb = rgb.resize((BLACK_WIDTH, max(1, round(BLACK_WIDTH * rgb.height / rgb.width))), Image.Resampling.BOX)
    g = Image.fromarray(np.asarray(rgb, np.uint8).max(axis=2))
    e = BLACK_EDGE
    fine = np.asarray(g.filter(ImageFilter.GaussianBlur(BLACK_FINE)), np.float32)[e:-e, e:-e]
    bg = np.asarray(g.filter(ImageFilter.GaussianBlur(BLACK_BG)), np.float32)[e:-e, e:-e]
    if not bg.size:
        return None
    return float(((bg < BLACK_LEVEL) & (np.abs(fine - bg) <= BLACK_DETAIL)).mean())
