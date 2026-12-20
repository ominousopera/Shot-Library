"""Cut contact sheets: frames from the proxy with captions, put together into one image."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .thumbs import read_frames, to_image

FONTS = [
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
]


def font(size: int):
    for p in FONTS:
        if Path(p).is_file():
            return ImageFont.truetype(p, size)
    return ImageFont.load_default(size=size)


def hms(t: float) -> str:
    h, rem = divmod(round(t, 3), 3600)     # rounded first: 59.9996 s is 00:01:00.000, not 00:00:60.000
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


TILE_W = 160
GAP = 4
GROUP_GAP = 18
MARGIN = 16
BG = (24, 24, 24)
FG = (230, 230, 230)
DIM = (150, 150, 150)
ACCENT = (255, 196, 0)
BAD = (235, 80, 70)
SHEET_W = 1720
MAX_H = 65500      # JPEG can't store a taller image


@dataclass
class Group:
    """Several frames in a row with one caption above. marks are the notes under the frames,
    cut_before the frame numbers before which a cut line is drawn."""
    label: str
    indices: list[int]
    marks: list[str] = field(default_factory=list)
    cut_before: set[int] = field(default_factory=set)
    color: tuple = FG


@dataclass
class Section:
    heading: str
    note: str
    groups: list[Group]


def needed(sections: list[Section]) -> set[int]:
    return {i for s in sections for g in s.groups for i in g.indices}


def render(title: str, subtitle: str, sections: list[Section], frames: dict[int, Image.Image],
           out: Path) -> Path:
    f_title, f_head, f_text, f_small = font(26), font(20), font(15), font(13)
    tile_h = next(iter(frames.values())).height if frames else 112
    label_h, mark_h = 20, 18
    group_h = label_h + tile_h + mark_h

    def place(max_rows: int | None) -> tuple[list, int]:
        """Groups go left to right and wrap to a new line; a section shows at most max_rows lines of them.
        Returns [(section, heading y, [(x, y, group)])] and the sheet height."""
        layout = []
        y = MARGIN + 34 + 26 + 12
        for sec in sections:
            head_y = y
            y += 30 + (22 if sec.note else 0)
            x, rows = MARGIN, 1
            placed = []
            for g in sec.groups:
                w = len(g.indices) * TILE_W + (len(g.indices) - 1) * GAP
                w = max(w, int(f_small.getlength(g.label)) + 8)  # the caption doesn't run into the neighbour
                if x > MARGIN and x + w > SHEET_W - MARGIN:
                    if max_rows is not None and rows >= max_rows:
                        break
                    x, rows = MARGIN, rows + 1
                    y += group_h + 10
                placed.append((x, y, g))
                x += w + GROUP_GAP
            y += (group_h if placed else 0) + 22
            layout.append((sec, head_y, placed))
        return layout, y + MARGIN

    layout, height = place(None)
    if height > MAX_H:
        # Too many groups for one image: each section keeps its first lines, as many as fit, the same number for all.
        lo, hi = 1, max(1, (height - MARGIN) // (group_h + 10))
        while lo < hi:
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if place(mid)[1] <= MAX_H else (lo, mid - 1)
        layout, height = place(lo)
    sheet = Image.new("RGB", (SHEET_W, height), BG)
    d = ImageDraw.Draw(sheet)
    d.text((MARGIN, MARGIN), title, font=f_title, fill=FG)
    d.text((MARGIN, MARGIN + 36), subtitle, font=f_text, fill=DIM)
    for sec, hy, placed in layout:
        heading = sec.heading if len(placed) == len(sec.groups) else f"{sec.heading}, the first {len(placed)} shown"
        d.text((MARGIN, hy), heading, font=f_head, fill=ACCENT)
        if sec.note:
            d.text((MARGIN, hy + 26), sec.note, font=f_small, fill=DIM)
        for x, gy, g in placed:
            d.text((x, gy), g.label, font=f_small, fill=g.color)
            for j, i in enumerate(g.indices):
                tx = x + j * (TILE_W + GAP)
                im = frames.get(i)
                if im is not None:
                    sheet.paste(im, (tx, gy + label_h))
                if i in g.cut_before:
                    d.rectangle([tx - GAP + 1, gy + label_h - 4, tx - 1, gy + label_h + tile_h + 4],
                                fill=BAD)
                if j < len(g.marks) and g.marks[j]:
                    d.text((tx, gy + label_h + tile_h + 2), g.marks[j], font=f_small, fill=DIM)
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, "JPEG", quality=82, optimize=True)
    return out


def needed_all(plan: dict) -> set[int]:
    """All frames needed by the sheets of the plan {file: (title, subtitle, sections)}."""
    return {i for _, _, sections in plan.values() for i in needed(sections)}


def to_tile(frame, crop) -> Image.Image:
    return to_image(frame, crop, TILE_W)


def grab(proxy: Path, indices: set[int], crop, expected: int) -> dict[int, Image.Image]:
    frames: dict[int, Image.Image] = {}
    read_frames(proxy, indices, lambda i, fr: frames.__setitem__(i, to_image(fr, crop, TILE_W)),
                expected)
    return frames


def tc(times: np.ndarray, i: int) -> str:
    return hms(float(times[i]))
