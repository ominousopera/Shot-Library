"""Which recognized text is a watermark and which is subtitles. No video and no database, only calculation.

Input: text rectangles per proxy frame ([x, y, w, h, text, confidence] as fractions of the
full frame, origin at the top left) and the film's shots.

1. Watermark. Lines are grouped by their place in the frame. A group that stays in one
   place with the same text in a noticeable share of shots from different parts of the film
   counts as a mark. Its lines are not considered further. The "bottom centre" position
   is not checked here: a mark can be anywhere.
2. Subtitles. A candidate is a line in the lower part of the frame, centred, not part of a column of
   three or more lines (credits, intertitles, documents on screen). From the candidates
   the film's style is chosen: letter height and the line's bottom edge shared by most of them.
   The film has subtitles if lines of this style are in several shots and their text is
   different: one repeated caption is a sign or a banner, not dialogue.
   A shot gets the flag if at least one of its frames has a line of this style.
   The exception is credits: a dark frame that has two or more other lines of text besides
   the line. Such frames are typical of opening and closing credits and rare in the middle
   of a film with subtitles. If the style lines almost all
   sit on a black background, they are chapter titles or intertitles, and the film doesn't count
   as a film with subtitles.
3. Dialogue or captions. Lines in the subtitle style can also be the film's own captions:
   a place, a date, a name, a broadcast banner. The "has subtitles" flag is set on shots only
   in a film with dialogue subtitles (subs_kind = "replies"): style lines in at least
   4% of shots, at least 40 different lines and at least 4 words per line on average.
   Otherwise subs_kind = "captions" and shots get no flag. The band and the sub_frames
   remain in both cases. Before computing vectors, embed fills in only the channel mark, not these
   (pipeline/embed.py, channel_marks): subtitles stay in the frame.
"""

from __future__ import annotations

import bisect
import difflib
import json
import random
import re
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

LOGIC_VERSION = 3

# A line shorter than this (letters and digits) is recognition noise.
MIN_CHARS = 2
# Pieces of one line (Vision splits a line at large spaces) are joined
# if they are at the same height and the gap between them is at most ROW_GAP line heights.
ROW_GAP = 2.5

# Watermark.
WM_CELL = 0.025          # grid for finding places where text appears often
WM_RADIUS = 0.03         # the group's lines are no farther than this from the group centre
WM_MIN_SHARE = 0.08      # share of the film's shots with a line of the group
WM_MIN_SHOTS = 8
WM_MIN_PARTS = 4         # the group's shots are in at least this many tenths of the film
WM_TEXT_SAME = 0.6       # text similarity to the group's "average" text
WM_STABLE_SHARE = 0.5    # this share of the group's lines has the same text
WM_MARGIN = 0.01

# Subtitles.
SUB_MAX_CENTER_OFF = 0.06   # line centre no farther than this from the middle of the frame
SUB_MIN_CONF = 0.5          # Vision without language correction gives 0.3 on noise, 0.5 and 1 on text
SUB_MIN_Y = 0.6             # line centre below this share of the height
SUB_MIN_H, SUB_MAX_H = 0.018, 0.12
BLOCK_LINES = 3             # a column of this many lines is credits or a document
SUB_H_TOL = (0.7, 1.45)     # line height relative to the film's style height
SUB_BOTTOM_TOL = (0.045, 0.025)  # bottom edge above and below the style edge
SUB_MIN_SHOTS = 5
SUB_MIN_TEXTS = 5           # different lines of dialogue
SUB_TEXT_CHARS = 5          # a dialogue line counts for the film decision if at least this long
EDGE_SHARE = (0.05, 0.07)   # start and end of the film (share of shots): credits there, not evidence
SUB_MAX_SAME = 0.35         # share of lines with the same text; above it, not dialogue
CREDITS_LUM = 15            # mean frame luma below this: a credits background
CREDITS_OTHER_LINES = 2     # and at least this many other text lines on the frame
DARK_MAX_SHARE = 0.5        # style lines on black in more than this share of shots: titles, not subtitles
BAND_MARGIN = 0.012
ALL_FILM_SHARE = 0.5        # subtitles in more than half of the shots: "throughout the film"
# Dialogue or the film's own captions.
REPLIES_MIN_SHARE = 0.04    # style lines in at least this share of shots
REPLIES_MIN_TEXTS = 40      # different consecutive lines
REPLIES_MIN_WORDS = 4.0     # words per line on average
REPLIES_SAME = 0.8          # the line is similar to one of the last six: the same dialogue line


def norm_text(s: str) -> str:
    return "".join(ch.lower() for ch in s if ch.isalnum())


def similar(a: str, b: str) -> float:
    m = difflib.SequenceMatcher(None, a, b)
    return m.ratio() if m.quick_ratio() >= 0.3 else 0.0


@dataclass
class Line:
    frame: int
    shot: int | None  # shot number (shot_no) or None for a black gap or a dissolve
    x: float
    y: float
    w: float
    h: float
    text: str  # normalized: lowercase letters and digits
    conf: float
    raw: str = ""  # as recognized, for the report

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    @property
    def bottom(self) -> float:
        return self.y + self.h

    def box(self) -> list[float]:
        return [self.x, self.y, self.w, self.h]


def union_box(lines, lo: float = 0.0, hi: float = 100.0, margin: float = 0.0) -> list[float]:
    """Rectangle covering the lines; lo and hi are percentiles of the edges (trimming outliers)."""
    x0 = np.percentile([l.x for l in lines], lo) - margin
    y0 = np.percentile([l.y for l in lines], lo) - margin
    x1 = np.percentile([l.x + l.w for l in lines], hi) + margin
    y1 = np.percentile([l.y + l.h for l in lines], hi) + margin
    x0, y0, x1, y1 = max(0.0, x0), max(0.0, y0), min(1.0, x1), min(1.0, y1)
    return [round(float(x0), 4), round(float(y0), 4), round(float(x1 - x0), 4), round(float(y1 - y0), 4)]


def inside(px: float, py: float, box: list[float]) -> bool:
    return box[0] <= px <= box[0] + box[2] and box[1] <= py <= box[1] + box[3]


def medoid_text(texts: list[str], sample: int = 150, seed: int = 0) -> tuple[str, float]:
    """The text similar to the largest number of others, and the share similar to it."""
    if not texts:
        return "", 0.0
    rnd = random.Random(seed)
    pick = texts if len(texts) <= sample else rnd.sample(texts, sample)
    best, best_n = pick[0], -1
    for a in pick:
        n = sum(1 for b in pick if similar(a, b) >= WM_TEXT_SAME)
        if n > best_n:
            best, best_n = a, n
    return best, best_n / len(pick)


def distinct_texts(texts: list[str], sample: int = 400, seed: int = 0) -> int:
    """How many different texts (allowing for recognition errors) are in the sample."""
    rnd = random.Random(seed)
    pick = texts if len(texts) <= sample else rnd.sample(texts, sample)
    reps: list[str] = []
    for t in pick:
        if not any(similar(t, r) >= 0.6 for r in reps):
            reps.append(t)
    return len(reps)


def parts(shot_nos, order: dict[int, int], n_shots: int) -> int:
    """In how many tenths of the film (by shot order) there are shots from the list.
    order is the shot's place among the film's normal shots."""
    if not n_shots:
        return 0
    return len({min(9, order[s] * 10 // n_shots) for s in shot_nos if s in order})


@dataclass
class FilmText:
    shot_flags: dict[int, tuple[bool, str | None]]
    watermarks: list[dict]
    info: dict = field(default_factory=dict)

    def watermark_json(self) -> str:
        return json.dumps(self.watermarks, ensure_ascii=False)


def merge_row(items: list[Line]) -> list[Line]:
    """Joins pieces of one line of a frame: the same height, a small gap."""
    items = sorted(items, key=lambda l: (round(l.cy / 0.01), l.x))
    out: list[Line] = []
    for l in sorted(items, key=lambda l: l.x):
        for k, o in enumerate(out):
            same_row = abs(o.cy - l.cy) < 0.5 * min(o.h, l.h) and 0.7 <= l.h / o.h <= 1.43
            gap = l.x - (o.x + o.w)
            if same_row and -0.5 * o.h <= gap <= ROW_GAP * max(o.h, l.h):
                x0, y0 = min(o.x, l.x), min(o.y, l.y)
                x1, y1 = max(o.x + o.w, l.x + l.w), max(o.bottom, l.bottom)
                out[k] = Line(o.frame, o.shot, x0, y0, x1 - x0, y1 - y0, o.text + l.text,
                              min(o.conf, l.conf), (o.raw + " " + l.raw).strip())
                break
        else:
            out.append(l)
    return out


def build_lines(boxes: dict[int, list], shots: list[dict]) -> list[Line]:
    regular = sorted((s["first_index"], s["first_index"] + s["frame_count"], s["shot_no"],
                      not s["is_black"] and not s["is_transition"]) for s in shots)
    starts = [r[0] for r in regular]
    out = []
    for f, items in boxes.items():
        k = bisect.bisect_right(starts, f) - 1
        shot = None
        if k >= 0 and f < regular[k][1] and regular[k][3]:
            shot = regular[k][2]
        frame_lines = []
        for x, y, w, h, text, conf in items:
            t = norm_text(text)
            if len(t) >= MIN_CHARS and h > 0:
                frame_lines.append(Line(int(f), shot, x, y, w, h, t, conf, str(text).strip()))
        out.extend(merge_row(frame_lines))
    return out


def find_watermarks(lines: list[Line], order: dict[int, int]) -> list[dict]:
    """Groups of lines in one place with one text in a large share of shots from different
    parts of the film."""
    n_shots = len(order)
    if n_shots == 0:
        return []
    cells: dict[tuple[int, int], set[int]] = {}
    for l in lines:
        if l.shot is not None:
            cells.setdefault((int(l.cx / WM_CELL), int(l.cy / WM_CELL)), set()).add(l.shot)
    need = max(WM_MIN_SHOTS, WM_MIN_SHARE * n_shots)
    used: set[int] = set()  # indexes of lines already assigned to a mark
    found = []
    for cell, shots_in in sorted(cells.items(), key=lambda kv: -len(kv[1])):
        if len(shots_in) < need * 0.5:
            break
        cx, cy = (cell[0] + 0.5) * WM_CELL, (cell[1] + 0.5) * WM_CELL
        if any(inside(cx, cy, w["box"]) for w in found):
            continue
        members = [i for i, l in enumerate(lines)
                   if i not in used and abs(l.cx - cx) <= WM_RADIUS and abs(l.cy - cy) <= WM_RADIUS]
        if not members:
            continue
        hs = np.median([lines[i].h for i in members])
        members = [i for i in members if 0.6 * hs <= lines[i].h <= 1.6 * hs]
        texts = [lines[i].text for i in members]
        med, _ = medoid_text(texts)
        same = [i for i in members if similar(lines[i].text, med) >= WM_TEXT_SAME]
        if len(same) < WM_STABLE_SHARE * len(members):
            continue
        shot_set = {lines[i].shot for i in same if lines[i].shot is not None}
        n_parts = parts(shot_set, order, n_shots)
        if len(shot_set) < need or n_parts < WM_MIN_PARTS:
            continue
        sel = [lines[i] for i in same]
        box = union_box(sel, 5, 95, WM_MARGIN)
        used.update(same)
        raws = Counter(l.raw for l in sel if l.raw and similar(l.text, med) >= 0.9)
        shown = raws.most_common(1)[0][0] if raws else med
        found.append({"box": box, "text": shown, "share": round(len(shot_set) / n_shots, 3),
                      "shots": len(shot_set), "parts": n_parts})
    return found


def in_watermark(l: Line, marks: list[dict]) -> bool:
    return any(inside(l.cx, l.cy, m["box"]) for m in marks)


def text_blocks(frame_lines: list[Line]) -> set[int]:
    """Indexes of the frame's lines that belong to a column of BLOCK_LINES or more lines
    in the centre of the frame: credits, intertitles, documents."""
    centered = [i for i, l in enumerate(frame_lines) if abs(l.cx - 0.5) < 0.25]
    centered.sort(key=lambda i: frame_lines[i].y)
    out: set[int] = set()
    chain: list[int] = []

    def flush():
        if len(chain) >= BLOCK_LINES:
            out.update(chain)

    for i in centered:
        if chain:
            prev = frame_lines[chain[-1]]
            l = frame_lines[i]
            gap = l.y - prev.bottom
            if gap <= 1.6 * max(l.h, prev.h):
                chain.append(i)
                continue
            flush()
        chain = [i]
    flush()
    return out


def sub_candidates(lines: list[Line], marks: list[dict]) -> tuple[list[Line], int]:
    """Lines at the bottom centre, not a mark and not part of a text column. The second number is
    how many bottom lines were dropped as part of a column."""
    by_frame: dict[int, list[Line]] = {}
    for l in lines:
        if not in_watermark(l, marks):
            by_frame.setdefault(l.frame, []).append(l)
    out, blocked = [], 0
    for fl in by_frame.values():
        block = text_blocks(fl)
        for i, l in enumerate(fl):
            if (abs(l.cx - 0.5) <= SUB_MAX_CENTER_OFF and l.cy >= SUB_MIN_Y
                    and SUB_MIN_H <= l.h <= SUB_MAX_H and l.w < 0.96 and l.conf >= SUB_MIN_CONF
                    and len(l.text) >= 3):
                if i in block:
                    blocked += 1
                else:
                    out.append(l)
    return out, blocked


def film_style(cands: list[Line]) -> dict | None:
    """Height and bottom edge of the most common bottom line (by the number of different shots)."""
    if not cands:
        return None
    bins: dict[int, set] = {}
    for l in cands:
        bins.setdefault(round(l.bottom / 0.01), set()).add(l.shot)
    # A window of three neighbouring bins, so edge jitter doesn't split the style in two.
    best = max(bins, key=lambda b: sum(len(bins.get(b + d, ())) for d in (-1, 0, 1)))
    near = [l for l in cands if abs(l.bottom - best * 0.01) <= 0.02]
    return {"h": round(float(np.median([l.h for l in near])), 4), "bottom": round(best * 0.01, 3)}


def matches_style(l: Line, style: dict, lowest_bottom: float) -> bool:
    """A line of the same size, and the bottom line of its group sits on the style edge.
    lowest_bottom is the bottom edge of the lowest candidate line of this frame (in a
    two-line subtitle the upper line is above the style edge)."""
    lo, hi = SUB_H_TOL
    if not (lo * style["h"] <= l.h <= hi * style["h"]):
        return False
    up, down = SUB_BOTTOM_TOL
    if not (style["bottom"] - up <= lowest_bottom <= style["bottom"] + down):
        return False
    # The line is no more than two lines above the bottom one.
    return lowest_bottom - l.bottom <= 2.6 * style["h"]


def credits_frames(lines: list[Line], styled: list[Line], lum) -> set[int]:
    """Credits frames: dark, and besides the subtitle style lines they have several more lines."""
    if lum is None:
        return set()
    total: dict[int, int] = {}
    for l in lines:
        total[l.frame] = total.get(l.frame, 0) + 1
    own: dict[int, int] = {}
    for c in styled:
        own[c.frame] = own.get(c.frame, 0) + 1
    return {f for f, k in own.items()
            if f < len(lum) and lum[f] < CREDITS_LUM and total.get(f, 0) - k >= CREDITS_OTHER_LINES}


def reply_texts(matched: list[Line]) -> list[str]:
    """Different consecutive style lines by frame: one dialogue line stays on many frames."""
    out: list[str] = []
    for m in sorted(matched, key=lambda m: m.frame):
        raw = (m.raw or m.text).strip()
        if raw and not any(similar(raw.lower(), o.lower()) > REPLIES_SAME for o in out[-6:]):
            out.append(raw)
    return out


def subs_kind(matched: list[Line], style_share: float) -> tuple[str, int, float]:
    """"replies" (dialogue subtitles) or "captions" (the film's own captions), the number of different lines
    and the mean number of words per line."""
    texts = reply_texts(matched)
    words = float(np.mean([len(re.findall(r"\w+", t)) for t in texts])) if texts else 0.0
    replies = (style_share >= REPLIES_MIN_SHARE and len(texts) >= REPLIES_MIN_TEXTS
               and words >= REPLIES_MIN_WORDS)
    return ("replies" if replies else "captions"), len(texts), words


def analyze_film(boxes: dict[int, list], checked: set[int], shots: list[dict], lum=None) -> FilmText:
    """lum is the mean luma of the proxy frames (FrameStats.mean_lum), for filtering out credits."""
    regular = sorted((s for s in shots if not s["is_black"] and not s["is_transition"]),
                     key=lambda s: s["first_index"])
    n_shots = len(regular)
    order = {s["shot_no"]: k for k, s in enumerate(regular)}
    lines = build_lines(boxes, shots)
    marks = find_watermarks(lines, order)
    cands, blocked = sub_candidates(lines, marks)
    style = film_style([c for c in cands if c.shot is not None])
    matched: list[Line] = []
    styled: list[Line] = []
    if style:
        lowest: dict[int, float] = {}
        for c in cands:
            if abs(c.h - style["h"]) <= (SUB_H_TOL[1] - 1) * style["h"]:
                lowest[c.frame] = max(lowest.get(c.frame, 0.0), c.bottom)
        styled = [c for c in cands if c.frame in lowest and matches_style(c, style, lowest[c.frame])]
        credits = credits_frames(lines, styled, lum)
        styled = [c for c in styled if c.frame not in credits]
        matched = [c for c in styled if c.shot is not None]
    # The film decision uses the middle of the film: credits run at the start and the end.
    lo = int(EDGE_SHARE[0] * n_shots)
    hi = n_shots - int(EDGE_SHARE[1] * n_shots)
    middle = [m for m in matched if lo <= order[m.shot] < hi]
    texts = [m.text for m in middle if len(m.text) >= SUB_TEXT_CHARS]
    shot_set = {m.shot for m in middle}
    n_distinct = distinct_texts(texts) if texts else 0
    _, same_share = medoid_text(texts) if texts else ("", 0.0)
    # Shots where the style line sits on a nearly black frame: chapter titles, intertitles.
    dark_share = 0.0
    if lum is not None and shot_set:
        by_shot: dict[int, list[float]] = {}
        for m in middle:
            if m.frame < len(lum):
                by_shot.setdefault(m.shot, []).append(float(lum[m.frame]))
        dark_share = sum(1 for v in by_shot.values() if np.median(v) < CREDITS_LUM) / len(shot_set)
    has_subs = (len(shot_set) >= SUB_MIN_SHOTS and n_distinct >= SUB_MIN_TEXTS
                and same_share <= SUB_MAX_SAME and dark_share <= DARK_MAX_SHARE)
    flags: dict[int, tuple[bool, str | None]] = {}
    band = None
    if has_subs:
        per_shot: dict[int, list[Line]] = {}
        for m in matched:
            per_shot.setdefault(m.shot, []).append(m)
        for no, ls in per_shot.items():
            flags[no] = (True, json.dumps(union_box(ls)))
        band = union_box(matched, 1, 99, BAND_MARGIN)
    n_style = len(flags)
    style_share = n_style / n_shots if n_shots else 0.0
    kind, n_texts, words = subs_kind(matched, style_share) if has_subs else (None, 0, 0.0)
    if kind != "replies":
        flags = {}  # the film's own captions: shots without the "has subtitles" flag
    n_sub = len(flags)
    share = n_sub / n_shots if n_shots else 0.0
    doubts = []
    if kind == "replies" and share >= ALL_FILM_SHARE:
        doubts.append("subtitles are burned in across almost the whole film, a cleaner source is worth finding")
    if kind == "replies" and n_sub < 20:
        doubts.append(f"subtitles in only {n_sub} shots: check that they aren't captions")
    if kind == "captions":
        doubts.append(f"lines at the bottom centre in {n_style} shots taken for the film's own captions "
                      f"({n_texts} different lines, {words:.1f} words per line): shots not flagged")
    if not has_subs and dark_share > DARK_MAX_SHARE and len(shot_set) >= 3:
        doubts.append(f"lines at the bottom centre in {len(shot_set)} shots, nearly all on a black background: "
                      "titles or intertitles, not taken for subtitles")
    elif not has_subs and len(shot_set) >= 3:
        doubts.append(f"lines at the bottom centre in {len(shot_set)} shots, {n_distinct} different texts: "
                      "not taken for subtitles")
    for m in marks:
        if m["share"] < 0.5:
            doubts.append(f"mark \"{m['text']}\" not in the whole film, in {m['share']:.0%} of shots")
    info = {
        "version": LOGIC_VERSION, "has_subs": has_subs, "subs_kind": kind,
        "shots": n_shots, "subs_shots": n_sub, "share": round(share, 4),
        "style_shots": n_style, "style_share": round(style_share, 4),
        "reply_texts": n_texts, "reply_words": round(words, 2),
        "band": band, "style": style,
        "matched_lines": len(matched), "distinct_texts": n_distinct,
        "same_text_share": round(same_share, 3), "dark_share": round(dark_share, 3),
        "blocked_lines": blocked,
        "frames_checked": len(checked), "frames_with_text": len(boxes),
        "watermarks": len(marks), "doubts": doubts,
        # Frames with a subtitle (dissolves included), stored for reference: embed doesn't fill them in.
        "sub_frames": sorted({c.frame for c in styled}) if has_subs else [],
    }
    return FilmText(flags, marks, info)
