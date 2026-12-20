"""Collection storyboard: board texts and export as a single SVG for Figma.

A collection already gathers options for script lines (the item caption, server/userdb.py). The
Storyboard view lays it out like a studio board: a header with the studio name and logo (Brand, the
[storyboard] section of settings.toml; empty by default, and then the header has neither), stages, the
project passport, a large title, the parts of the video with mood and timing, and under each line its time,
text, voice or sound, ON SCREEN, a voice link and all options as tiles (those marked Pick first).

Board texts are stored in user.db separately from the items: the passport and parts in board_story, line
texts in board_lines (schema and storage rules in server/userdb.py). A script line on the board is the item
caption without " (reserve)" (line_key): "X" and "X (reserve)" are one line, in the collection as well.
Claude fills in the texts from the script (the bridge, the board field of shots_collection_add), and the user
edits them on the page. This is foreign text: on write and on read it goes through the same check (clean_*);
the server trusts the database file no more than a request.

Export (build_svg): one SVG file that Figma opens as layers. Text stays text
(<text> and <tspan>, fonts by name: the Brand font or HEAD_FONT for headings, Geist Mono for the rest, serif
for the title over the large frame; the SVG has no font files, Figma uses the installed ones). Line breaks are
computed here from the character width (0.6 of the font size for Geist Mono, AVG_* estimates for the
grotesque and the serif), so without the fonts text may come out slightly wider or narrower. A line is laid
out like this: on the left the large frame of the first option (Pick, otherwise the first in order) with the
line text as a title over it, and under it the other options, COLS per row, captioned "N · caption · year ↗";
on the right the part label and time, the line text, style, source, the ON SCREEN, PICTURE, ANIMATION, SOUND
fields, voice and the FOOTAGE list (all options with source and address). Frames are embedded as JPEG
(data:): tiles at IMAGE_W wide, the large frame is the same picture at its own width, up to STILL_MAX. Only
the "↗" arrow is an <a> link; the addresses (FOOTAGE, voice) are plain text next to it: if Figma does not
understand <a>, only the arrow is lost. Texts on the right are output whole (whole); only the title over the
frame is cut with an ellipsis. The logo is the vector paths of the SVG file named in the settings. The
service sends the file nowhere: the page downloads it, and the user takes it to Figma and passes it on.
"""

from __future__ import annotations

import base64
import functools
import io
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from . import text
from .config import PROJECT_ROOT

RESERVE_TAIL = " (reserve)"        # caption of reserve items in the Claude skill: "<line caption> (reserve)"
LINE_MAX = 120                     # characters in an item caption and a script line: one number for the whole server
CAPTION_MAX = LINE_MAX - len(RESERVE_TAIL)    # a caption made from the words: the reserves of the line fit too
NO_LINE = "Not in a line"          # items without a caption, on the page and in the SVG

STAGES = ("Ideation", "Scripting", "Storyboarding", "Animation", "Sound design", "Virality")
STAGE_DEFAULT = 3                  # 03 Storyboarding

# Fields and limits, in characters. Multi-line fields (BLOCKS) keep line breaks, the rest are single-line.
PASSPORT_FIELDS = {"title": 200, "production": 200, "client": 200, "studio": 200, "runtime": 200,
                   "reference": 200, "draft": 200, "heading": 200, "project": 200}
PART_FIELDS = {"label": 40, "time": 60, "title": 120, "mood": 600}
# A line also has picture (what is in the frame, like on_screen), animation and sound (motion and sound,
# short, like mood) and style (the style line under the heading: "serif, types on", like voice).
LINE_FIELDS = {"time": 60, "kind": 10, "text": 1500, "source": 300, "on_screen": 2000, "voice": 200,
               "voice_url": 500, "picture": 2000, "animation": 600, "sound": 600, "style": 200}
BLOCKS = {"mood", "text", "on_screen", "picture", "animation", "sound"}
KINDS = ("voice", "sfx")
MAX_PARTS = 12
MAX_LINES = 300                    # script lines on a board: what one call accepts and a collection holds
BLOCK_LINES = 40                   # lines in a multi-line field


class StoryError(ValueError):
    """The board edit body does not fit: text for a person about what is wrong (in the story_bad message)."""


def _reserve(note) -> bool:
    """Caption of a reserve item: "X (reserve)"."""
    return text.clean(note or "").endswith(RESERVE_TAIL)


def line_key(note) -> str:
    """Script line from an item caption: "X" and "X (reserve)" are one line."""
    note = text.clean(note or "")
    return note[:-len(RESERVE_TAIL)].rstrip() if note.endswith(RESERVE_TAIL) else note


def clean_block(s, limit: int) -> str:
    """Multi-line text: each line is cleaned like a normal one (server/text.py), runs of empty lines
    collapse into one, empty lines at the edges are removed; at most BLOCK_LINES lines and limit
    characters. Anything that is not a string gives an empty one."""
    return "\n".join(_block_rows(s)[:BLOCK_LINES])[:limit].rstrip()


def _block_rows(s) -> list[str]:
    out: list[str] = []
    if not isinstance(s, str):
        return out
    for raw in s.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = text.clean(raw)
        if line or (out and out[-1]):
            out.append(line)
    while out and not out[-1]:
        out.pop()
    return out


def public_url(x) -> str:
    """Voice link: https to a public site (the same rules as for a photo link, but YouTube,
    Vimeo and the archive site are allowed) or an empty string."""
    from .links import _public_url

    return _public_url(x) or ""


def _value(name: str, value, limit: int, where: str, strict: bool) -> str:
    """One text field. strict (request): not a string, over the limit or a bad link gives StoryError
    with a clear message. Not strict (reading from the database): the same silently becomes empty or is cut."""
    if value is None:
        value = ""
    if not isinstance(value, str):
        if strict:
            raise StoryError(f"{where}{name} must be text")
        return ""
    if strict and len(value) > limit:
        raise StoryError(f"{where}{name} is longer than {limit} characters")
    if name == "voice_url":
        url = public_url(value.strip()) if value.strip() else ""
        if strict and value.strip() and not url:
            raise StoryError(f"{where}voice_url must be an https:// link to a public site")
        return url
    if name == "kind":
        kind = text.clean(value).lower()
        if kind not in KINDS:
            if strict and kind:
                raise StoryError(f"{where}kind must be voice or sfx")
            return ""
        return kind
    if strict and name in BLOCKS and len(_block_rows(value)) > BLOCK_LINES:
        raise StoryError(f"{where}{name} has more than {BLOCK_LINES} lines")
    return clean_block(value, limit) if name in BLOCKS else text.clean(value, limit)


def _fields(d, allowed: dict[str, int], where: str, strict: bool, skip: tuple[str, ...] = ()) -> dict[str, str]:
    """Text fields of an object by the allowed list. An unknown key in a request gives StoryError."""
    if not isinstance(d, dict):
        if strict:
            raise StoryError(f"{where.rstrip(': ') or 'the value'} must be an object")
        return {}
    out = {}
    for k, v in d.items():
        if k in skip:
            continue
        if k not in allowed:
            if strict:
                raise StoryError(f"{where}unknown field “{text.clean(str(k), 40)}”")
            continue
        out[k] = _value(k, v, allowed[k], where, strict)
    return out


def _stage(x, strict: bool) -> int | None:
    if isinstance(x, int) and not isinstance(x, bool) and 1 <= x <= len(STAGES):
        return x
    if strict:
        raise StoryError(f"passport: stage must be a number from 1 to {len(STAGES)}")
    return None


def clean_passport(d, strict: bool = True) -> dict:
    """Passport and header fields: the given ones (in a request) or all that passed the check (from the database)."""
    out = _fields(d, PASSPORT_FIELDS, "passport: ", strict, skip=("stage",))
    if isinstance(d, dict) and "stage" in d:
        stage = _stage(d["stage"], strict)
        if stage is not None:
            out["stage"] = stage
    return out


def _caption(x, where: str, strict: bool) -> str:
    if not isinstance(x, str):
        if strict:
            raise StoryError(f"{where}a line caption must be text")
        return ""
    if strict and len(x) > LINE_MAX + len(RESERVE_TAIL):
        raise StoryError(f"{where}a line caption is longer than {LINE_MAX} characters")
    return line_key(x)[:LINE_MAX].rstrip()


def clean_part(d, n: int, strict: bool = True) -> tuple[dict, list[str]]:
    """A part of the video: its fields and the captions of its lines in order (in a request; from the database
    a part has no lines)."""
    where = f"part {n}: "
    out = _fields(d, PART_FIELDS, where, strict, skip=("lines",))
    lines: list[str] = []
    raw = d.get("lines") if isinstance(d, dict) else None
    if raw is not None:
        if not isinstance(raw, list):
            if strict:
                raise StoryError(f"{where}lines must be a list of line captions")
        elif strict and len(raw) > MAX_LINES:
            raise StoryError(f"{where}more than {MAX_LINES} lines")
        else:
            lines = [k for k in (_caption(x, where, strict) for x in raw) if k]
    return out, lines


def clean_line(d) -> tuple[str, dict]:
    """A script line of a request: the caption (without " (reserve)") and the given fields. StoryError says what
    is wrong."""
    if not isinstance(d, dict):
        raise StoryError("each item of lines must be an object")
    key = _caption(d.get("line"), "lines: ", True) if d.get("line") is not None else ""
    if not key:
        raise StoryError("each item of lines needs line: the caption of its items")
    return key, _fields(d, LINE_FIELDS, f"line “{key[:60]}”: ", True, skip=("line",))


def parse_patch(body: dict) -> dict:
    """The PATCH /api/boards/{id}/storyboard body in checked form: passport (fields), parts (list of
    part fields) and part_lines (line captions of each part) or None, lines (caption and fields pairs),
    part (number from 1 and the fields of one part), drop (captions of lines without material whose texts
    to remove: a line sent by mistake). StoryError says what is wrong."""
    if not isinstance(body, dict):
        raise StoryError("the body must be an object")
    extra = [k for k in body if k not in ("passport", "parts", "lines", "part", "drop")]
    if extra:
        raise StoryError(f"unknown field “{text.clean(str(extra[0]), 40)}”")
    out: dict = {"passport": None, "parts": None, "part_lines": None, "lines": [], "part": None, "drop": []}
    if body.get("drop") is not None:
        raw = body["drop"]
        if not isinstance(raw, list) or len(raw) > MAX_LINES:
            raise StoryError(f"drop must be a list of up to {MAX_LINES} line captions")
        out["drop"] = [k for k in dict.fromkeys(_caption(x, "drop: ", True) for x in raw) if k]
    if body.get("passport") is not None:
        out["passport"] = clean_passport(body["passport"])
    if body.get("parts") is not None:
        raw = body["parts"]
        if not isinstance(raw, list):
            raise StoryError("parts must be a list")
        if len(raw) > MAX_PARTS:
            raise StoryError(f"more than {MAX_PARTS} parts")
        parts = [clean_part(p, n) for n, p in enumerate(raw, 1)]
        out["parts"] = [p for p, _ in parts]
        out["part_lines"] = [ls for _, ls in parts]
    if body.get("lines") is not None:
        raw = body["lines"]
        if not isinstance(raw, list):
            raise StoryError("lines must be a list")
        if len(raw) > MAX_LINES:
            raise StoryError(f"more than {MAX_LINES} lines")
        out["lines"] = [clean_line(x) for x in raw]
    if body.get("part") is not None:
        p = body["part"]
        n = p.get("n") if isinstance(p, dict) else None
        if not (isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= MAX_PARTS):
            raise StoryError("part: n must be the part's number")
        fields, _ = clean_part({k: v for k, v in p.items() if k != "n"}, n)
        out["part"] = (n, fields)
    return out


# --- reading from the database ------------------------------------------------------------------

def load(s, kind: type):
    """JSON from a database string: an object (kind dict) or a list (kind list); broken or wrong gives an empty one."""
    try:
        x = json.loads(s) if isinstance(s, str) and len(s) <= 2_000_000 else None
    except (ValueError, RecursionError):
        return kind()
    return x if isinstance(x, kind) else kind()


def dump(x) -> str:
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def passport_of(raw) -> dict:
    """Passport from a database string: all fields (empty ones as an empty string) and stage (STAGE_DEFAULT
    by default)."""
    got = clean_passport(load(raw, dict), strict=False)
    return {**{k: "" for k in PASSPORT_FIELDS}, **got, "stage": got.get("stage", STAGE_DEFAULT)}


def parts_of(raw) -> list[dict]:
    """Parts from a database string: each with n (from 1) and all fields."""
    out = []
    for p in load(raw, list)[:MAX_PARTS]:
        fields, _ = clean_part(p, 0, strict=False)
        out.append({"n": len(out) + 1, **{k: "" for k in PART_FIELDS}, **fields})
    return out


def line_of(raw) -> dict:
    """Line fields from the database: all of them (empty ones as an empty string)."""
    return {**{k: "" for k in LINE_FIELDS}, **_fields(load(raw, dict), LINE_FIELDS, "", strict=False)}


def is_blank(fields: dict) -> bool:
    return not any(fields.get(k) for k in LINE_FIELDS)


def words_of(x: dict) -> str:
    """A line from compose in one row, for a list to choose from: its time and text, or its caption while it has no text."""
    d = x["data"]
    return text.clean(f"{d['time']} {d['text']}", LINE_MAX) if d["text"] else x["line"]


# --- board: lines in order ---------------------------------------------------------------------------

def compose(entries: list[dict], rows: list[dict], parts: int, blanks: bool = False) -> list[dict]:
    """Board lines in order. entries: the collection in its overall order (UserDB.entries: src, id, note,
    picked); rows: line texts from the database ({line, data, part, pos}, by pos); parts: how many parts.

    Collection lines go in the order their caption first appears (reserve items "X (reserve)" join line X
    and do not set its place if the line has main items). All items without a caption stand together at the end,
    in no part, as a line without a caption ("Not in a line" on the page). Lines that have texts but no items
    (a script line without material) go after the line that precedes them in the order Claude gave (pos), and
    if there is none, before the first line that follows them. Items of a line: first those marked Pick, then
    main items, then reserve ones, each group in collection order. A line's part is its number from the database
    (if that part exists), otherwise the part of the line above; lines before the first part have no part (None).

    A line without items and without a single filled field (is_blank: for example, a caption from a part's
    list for which Claude never sent texts) is not shown on the board; blanks keeps it, so an edit by hand
    (Draft) doesn't lose its place.

    Returns records {line, part, data (line fields), refs: [(src, id), ...], picked (how many
    are marked)}. Time is linear in the number of lines."""
    by_key = {r["line"]: r for r in rows}
    found: list[dict] = []                     # collection lines in order
    seen: dict[str, dict] = {}
    # A line's place is set by its main items: a reserve "X (reserve)" that comes in the collection before
    # the first main item X does not move the line forward; otherwise the reserves of one line would carry it
    # into another part of the board. A line made only of reserves goes by the first of them.
    mains = {k for k in (line_key(e.get("note")) for e in entries if not _reserve(e.get("note"))) if k}
    order_of = {id(e): i for i, e in enumerate(entries)}
    early: dict[str, list[dict]] = {}
    loose: list[dict] = []
    for e in entries:
        key = line_key(e.get("note"))
        if not key:
            loose.append(e)
            continue
        if key not in seen:
            if key in mains and _reserve(e.get("note")):
                early.setdefault(key, []).append(e)
                continue
            seen[key] = {"line": key, "refs": []}
            found.append(seen[key])
        seen[key]["refs"].append(e)
    for key, refs in early.items():
        seen[key]["refs"].extend(refs)
    # Text-only lines: in pos order, each right after the nearest earlier line by pos that is already
    # on the board (after), and if there is none, before the first following collection line by pos (before).
    order = [r["line"] for r in rows]
    nxt: list[str | None] = [None] * len(order)
    ahead = None
    for k in range(len(order) - 1, -1, -1):
        nxt[k] = ahead
        if order[k] in seen:
            ahead = order[k]
    after: dict[str, list[str]] = {}
    before: dict[str | None, list[str]] = {}
    last = None
    for k, key in enumerate(order):
        if key in seen:
            last = key
            continue
        if not blanks and is_blank(line_of(by_key[key]["data"])):
            continue
        (after.setdefault(last, []) if last is not None else before.setdefault(nxt[k], [])).append(key)
        last = key
    lines: list[dict] = []

    def put(x: dict) -> None:
        stack = [x]
        while stack:
            y = stack.pop()
            lines.append(y)
            stack.extend({"line": f, "refs": []} for f in reversed(after.get(y["line"], ())))

    for x in found:
        for key in before.get(x["line"], ()):
            put({"line": key, "refs": []})
        put(x)
    for key in before.get(None, ()):
        put({"line": key, "refs": []})
    if loose:
        lines.append({"line": "", "refs": loose})
    out = []
    part = None
    for x in lines:
        r = by_key.get(x["line"]) if x["line"] else None
        n = r.get("part") if r else None
        if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= parts:
            part = n
        elif not x["line"]:
            part = None
        # Pick first, then main items, then reserve ones; within each group, collection order.
        refs = sorted(x["refs"], key=lambda e: (not e.get("picked"),
                                               not e.get("picked") and _reserve(e.get("note")),
                                               order_of[id(e)]))
        out.append({"line": x["line"], "part": part, "data": line_of(r["data"]) if r else line_of(None),
                    "refs": [(e["src"], int(e["id"])) for e in refs],
                    "picked": sum(bool(e.get("picked")) for e in refs)})
    return out


# --- a storyboard by hand ----------------------------------------------------------------------------
# The Storyboard view builds and rearranges the board without Claude: POST /api/boards/{id}/storyboard/edit, one
# step a request (parse_edit, Draft). It is the same board as the one the bridge fills: the same tables, fields and
# limits, and a line is still named by its caption.

SCRIPT_MAX = 200_000               # characters of a pasted script: far more than the words of 300 lines

_TIME = r"\d{1,3}:[0-5]\d(?::[0-5]\d(?::\d{2})?)?(?:[.,]\d{1,3})?"
# "0:14", "0:14-0:20", "00:00:14", "[0:14]" at the start of a row, then a space or a dash, and the times of a subtitle
# file, "00:00:14,500 --> 00:00:16,000". "7:30 am" is words.
_STAMP = re.compile(rf"[\[(]?\s*({_TIME}(?:\s*(?:-->|[-–—])\s*{_TIME})?)\s*[\])]?(?=\s|[-–—|]|:\s|$)(?!\s*[ap]\.?m\b)", re.I)
_HEADING = re.compile(r"(?:part|act|scene|chapter)\s+(?:\d{1,3}|[ivx]{1,6}|one|two|three|four|five|six|seven|eight|nine|ten)"
                      r"\s*(?:[.:]?$|[:–—]\s*\S|-\s+\S)", re.I)


def split_time(row: str) -> tuple[str, str]:
    """The time at the start of a row and the rest of it: "0:14 - Night streets" gives ("0:14", "Night streets").
    Only the dash, colon or bar between them is left out. No time: ("", row)."""
    m = _STAMP.match(row)
    return (text.clean(m.group(1)), re.sub(r"^[\s:|–—-]+", "", row[m.end():])) if m else ("", row)


def split_script(script: str) -> list[tuple[str, dict]]:
    """A pasted script as ("part", fields) and ("line", fields) in order. The rules, all of them:
      - every row with words is one line of the storyboard, and its words are its text;
      - a row that starts with "#", or is a heading like "PART 1", "ACT II" or "SCENE 3: The bridge", starts a part;
        the row without "#" is the part's title, and the lines under it belong to the part;
      - a time at the start of a row (split_time) is the time of that line or part;
      - a time alone on its row is the time of the next row that has none; with no such row it is a line without text;
      - the number above the times of a subtitle file is left out.
    No word is added, dropped or changed (only invisible characters go, text.clean). What doesn't fit a field is not
    cut: StoryError names the row, and nothing is saved."""
    out: list[tuple[str, dict]] = []
    waiting = ""                       # a time alone on its row

    def flush() -> None:
        nonlocal waiting
        if waiting:
            out.append(("line", {"time": waiting, "text": ""}))
            waiting = ""

    rows = [(n, row) for n, raw in enumerate(script.splitlines(), 1) if (row := text.clean(raw))]
    for (n, row), (_, below) in zip(rows, [*rows[1:], (0, "")]):
        if row.isdigit() and "-->" in below and split_time(below)[0]:
            continue
        marked = row.startswith("#")
        at, words = split_time(row.lstrip("#").strip() if marked else row)
        if at and not words and not marked:
            flush()
            waiting = at
            continue
        part = marked or (_HEADING.match(words) is not None and len(words) <= PART_FIELDS["title"])
        if at:
            flush()
        elif waiting:
            at, waiting = waiting, ""
        if marked and not words:
            at, words = "", at         # "# 0:14": the row holds nothing else, so it is the title
            if not words:
                continue
        field, limit = ("title", PART_FIELDS["title"]) if part else ("text", LINE_FIELDS["text"])
        if len(words) > limit:
            what = "a part title can be" if part else "a line can be"
            raise StoryError(f"row {n} (“{words[:40]}…”) is too long, {what} up to {limit} characters")
        out.append(("part" if part else "line", {"time": at, field: words}))
    flush()
    return out


def _cut(s: str, limit: int) -> str:
    """The first words of s within limit characters; a first word longer than that is cut."""
    if len(s) <= limit:
        return s
    head = s[:limit + 1]
    return (head[:head.rindex(" ")] if " " in head.strip() else s[:limit]).rstrip()


def _named(time: str, words: str, limit: int) -> str:
    """The time and the first words as a caption. Words that end with "(reserve)" lose it here: in a caption it would mean
    a reserve of another line."""
    key = _cut(text.clean(f"{time} {words}"), limit)
    while line_key(key) != key:
        key = line_key(key)
    return key


def caption_of(time: str, words: str, taken=()) -> str:
    """A caption for a line made by hand, as Claude's skill writes it: the time and the first words. Two lines with the
    same words get " (2)", " (3)": the caption is the line's name."""
    key, n = _named(time, words, CAPTION_MAX), 1
    while key in taken:
        n += 1
        tail = f" ({n})"
        key = _named(time, words, CAPTION_MAX - len(tail)) + tail
    return key


def is_caption_of(key: str, time: str, words: str) -> bool:
    """key is what caption_of gives for these words, with or without a number at the end."""
    m = re.search(r" \(\d{1,3}\)$", key)
    tails = ["", m.group(0)] if m else [""]
    return any(key == _named(time, words, CAPTION_MAX - len(t)) + t for t in tails)


class StoryGone(LookupError):
    """The line, part or item of an edit is no longer in the collection (it was changed in another window or by Claude)."""


# Fields of each step: name -> required. line and after are captions, part and to are part numbers (part 0: before the
# first part), title and time, text are words.
EDITS = {
    "script": {"text": True, "after": False, "part": False},                  # add a script at a place (Draft.place)
    "line": {"line": True, "time": False, "text": False},                     # the time or text of a line
    "line_move": {"line": True, "after": False, "part": False},
    "line_delete": {"line": True},
    "part_add": {"title": True, "after": False, "part": False},               # the lines after the place go to the new part
    "part_move": {"part": True, "to": True},
    "part_delete": {"part": True},
    "item": {"src": True, "id": True, "line": True},                          # a shot or an external item to a line; "" for none
}
MOVES = ("line_move", "part_move", "item")             # the steps that put the collection in the order of the lines


def parse_edit(body: dict) -> dict:
    """One step of an edit by hand in checked form. StoryError says what is wrong."""
    if not isinstance(body, dict) or body.get("op") not in EDITS:
        raise StoryError(f"op must be one of {', '.join(EDITS)}")
    op = body["op"]
    allowed = EDITS[op]
    given = {k: v for k, v in body.items() if k != "op" and v is not None}
    for k in given:
        if k not in allowed:
            raise StoryError(f"{op}: unknown field “{text.clean(str(k), 40)}”")
    for k, required in allowed.items():
        if required and k not in given:
            raise StoryError(f"{op} needs {k}")
    out: dict = {"op": op}
    for k, v in given.items():
        if k in ("line", "after"):
            out[k] = _caption(v, f"{op}: ", True)
            if not out[k] and (k == "after" or op != "item"):
                raise StoryError(f"{op}: {k} must be a line's caption")
        elif k in ("part", "to"):
            low = 0 if k == "part" and op in ("script", "line_move", "part_add") else 1
            if not (isinstance(v, int) and not isinstance(v, bool) and low <= v <= MAX_PARTS):
                raise StoryError(f"{op}: {k} must be a part's number")
            out[k] = v
        elif k == "src":
            if v not in ("item", "link"):
                raise StoryError("item: src must be item or link")
            out[k] = v
        elif k == "id":
            if not (isinstance(v, int) and not isinstance(v, bool) and v >= 1):
                raise StoryError("item: id must be the item's number")
            out[k] = v
        elif op == "script":
            if not isinstance(v, str) or len(v) > SCRIPT_MAX:
                raise StoryError(f"a script must be text of up to {SCRIPT_MAX} characters")
            out["blocks"] = split_script(v)
            if not out["blocks"]:
                raise StoryError("there is no text in it")
        else:
            out[k] = _value(k, v, PART_FIELDS["title"] if op == "part_add" else LINE_FIELDS[k], f"{op}: ", True)
    if op == "line" and "time" not in out and "text" not in out:
        raise StoryError("line needs time or text")
    return out


class Draft:
    """A board while one step of an edit by hand is applied: parts (their fields), lines (captions in order for every
    part; lines[0] are the lines before the first part), data (caption -> fields), notes (old caption -> new caption
    of the items) and added (the lines the step added or renamed). It reads like a script: a part starts at its
    heading and goes on to the next one, so a line has no part only above the first heading. What it holds is
    written back whole (UserDB.edit_story)."""

    def __init__(self, entries: list[dict], rows: list[dict], parts: list[dict]):
        self.parts = [{k: p.get(k, "") for k in PART_FIELDS} for p in parts]
        self.lines: list[list[str]] = [[] for _ in range(len(parts) + 1)]
        self.data = {r["line"]: line_of(r["data"]) for r in rows}
        self.used = {line_key(e.get("note")) for e in entries} - {""}
        self.notes: dict[str, str] = {}
        self.added: list[str] = []
        for x in compose(entries, rows, len(parts), blanks=True):
            if x["line"]:
                self.lines[x["part"] or 0].append(x["line"])
                self.data.setdefault(x["line"], line_of(None))

    def order(self) -> list[str]:
        return [key for keys in self.lines for key in keys]

    def find(self, key: str) -> tuple[int, int]:
        for n, keys in enumerate(self.lines):
            if key in keys:
                return n, keys.index(key)
        raise StoryGone(key)

    def place(self, edit: dict) -> tuple[int, int]:
        """Where a step puts something: right after the line after, else at the start of part, else at the end."""
        if edit.get("after"):
            n, k = self.find(edit["after"])
            return n, k + 1
        n = edit.get("part")
        if n is None:
            return len(self.parts), len(self.lines[-1])
        if n > len(self.parts):
            raise StoryGone(n)
        return n, 0

    def insert(self, blocks: list[tuple[str, dict]], at: tuple[int, int]) -> None:
        """Parts and lines at a place, as if typed into the script there: after a new heading, the lines that followed the place
        belong to the new part."""
        n, k = at
        rest = self.lines[n][k:]
        del self.lines[n][k:]
        for kind, fields in blocks:
            if kind == "part":
                self.parts.insert(n, {**{f: "" for f in PART_FIELDS}, **fields})
                n += 1
                self.lines.insert(n, [])
            else:
                key = caption_of(fields["time"], fields["text"], self.data)
                self.data[key] = {**line_of(None), **fields}
                self.lines[n].append(key)
                self.added.append(key)
        self.lines[n].extend(rest)

    def apply(self, edit: dict) -> None:
        """One step. A board already over a limit, through captions given to items elsewhere, can still be edited."""
        parts, lines = len(self.parts), len(self.order())
        getattr(self, f"_{edit['op']}")(edit)
        if len(self.parts) > max(MAX_PARTS, parts):
            raise StoryError(f"more than {MAX_PARTS} parts")
        if len(self.order()) > max(MAX_LINES, lines):
            raise StoryError(f"a board holds up to {MAX_LINES} lines")

    def _script(self, edit: dict) -> None:
        self.insert(edit["blocks"], self.place(edit))

    def _part_add(self, edit: dict) -> None:
        self.insert([("part", {"title": edit["title"]})], self.place(edit))

    def _line(self, edit: dict) -> None:
        key = edit["line"]
        n, k = self.find(key)
        was = self.data[key]
        now = {**was, **{f: edit[f] for f in ("time", "text") if f in edit}}
        self.data[key] = now
        if key in self.used:
            return                     # its items are found by the caption, and Claude may still add to it
        if is_blank(now):
            del self.lines[n][k], self.data[key]
        elif is_caption_of(key, was["time"], was["text"]) and (now["time"] or now["text"]):
            del self.data[key]
            new = caption_of(now["time"], now["text"], self.data)
            self.data[new] = now
            self.lines[n][k] = new
            self.added = [new]

    def _line_move(self, edit: dict) -> None:
        key = edit["line"]
        if edit.get("after") == key:
            return
        n, k = self.find(key)
        if edit.get("after") is None and edit.get("part") is None:
            raise StoryError("line_move needs after or part")
        self.place(edit)               # the place is there: otherwise nothing changes
        del self.lines[n][k]
        n, k = self.place(edit)
        self.lines[n].insert(k, key)

    def _line_delete(self, edit: dict) -> None:
        n, k = self.find(edit["line"])
        del self.lines[n][k], self.data[edit["line"]]
        self.notes[edit["line"]] = ""

    def _part_move(self, edit: dict) -> None:
        n, to = edit["part"], edit["to"]
        if max(n, to) > len(self.parts):
            raise StoryGone(n)
        self.parts.insert(to - 1, self.parts.pop(n - 1))
        self.lines.insert(to, self.lines.pop(n))

    def _part_delete(self, edit: dict) -> None:
        n = edit["part"]
        if n > len(self.parts):
            raise StoryGone(n)
        del self.parts[n - 1]
        self.lines[n - 1].extend(self.lines.pop(n))

    def _item(self, edit: dict) -> None:
        if edit["line"]:
            self.find(edit["line"])

    def keep_words(self, used: set[str]) -> None:
        """A line known only by its caption that has just lost its last item: the caption's own time and words become its
        texts. Otherwise the line would leave the board (is_blank) together with the item."""
        for key in self.used - used:
            if key in self.data and is_blank(self.data[key]):
                at, words = split_time(key)
                self.data[key] = {**line_of(None), "time": at, "text": words}


def story_json(passport: dict, parts: list[dict], lines: list[dict]) -> dict:
    """The board for the collection response (GET /api/boards/{id}, story field)."""
    return {"passport": passport, "stages": list(STAGES), "parts": parts,
            "lines": [{"line": x["line"], "part": x["part"], **x["data"], "items": [list(r) for r in x["refs"]],
                       "picked": x["picked"]} for x in lines]}


def sections(lines: list[dict]) -> list[tuple[int | None, list[dict]]]:
    """Consecutive lines of one part: [(part number or None, lines), ...]."""
    out: list[tuple[int | None, list[dict]]] = []
    for x in lines:
        if out and out[-1][0] == x["part"]:
            out[-1][1].append(x)
        else:
            out.append((x["part"], [x]))
    return out


# --- pictures for the SVG --------------------------------------------------------------------------

IMAGE_W, IMAGE_H = 320, 180        # frame in the SVG: a 16:9 JPEG about 320 pixels wide
IMAGE_QUALITY = 72
SMALL_W, SMALL_H, SMALL_QUALITY = 240, 135, 60    # if the file comes out larger than SVG_SOFT_MAX
# The large frame of a line (still): the same picture at its own width, but not wider than the frame column
# (STILL_W pixels in the SVG); shot thumbnails are 480 and video stills 640, so usually that is the width.
STILL_MAX = 832
STILL_SMALL = 480                  # the large frame if the file comes out larger than SVG_SOFT_MAX
SVG_SOFT_MAX = 40 * 2**20          # above this, pictures are shrunk once more (Figma opens it more slowly)
MAX_PIXELS = 4000 * 4000           # a foreign picture larger than this is not decoded (as for bridge sheets)
FORMATS = ("JPEG", "PNG", "WEBP")


def jpeg(src, w: int = IMAGE_W, h: int = IMAGE_H, quality: int = IMAGE_QUALITY, upto: int | None = None) -> bytes | None:
    """Frame for the SVG: a file or picture bytes -> JPEG w×h, cropped to 16:9 at the center, like a tile on
    the page (object-fit: cover). A broken picture, a foreign format or a decompression bomb gives None (a plate).
    upto (the large frame of a line, still): the picture's own width after cropping to 16:9, but at most
    upto; w and h are not needed then, and a narrow picture is not stretched (the SVG layer stretches it)."""
    if src is None:
        return None
    try:
        data = io.BytesIO(src) if isinstance(src, bytes) else src
        with Image.open(data, formats=FORMATS) as im:
            if im.width * im.height > MAX_PIXELS:
                return None
            if upto:
                w = max(16, min(upto, im.width, im.height * 16 // 9))
                h = max(9, round(w * 9 / 16))
            im = im.convert("RGB")
            scale = max(w / im.width, h / im.height)
            sw, sh = max(w, round(im.width * scale)), max(h, round(im.height * scale))
            im = im.resize((sw, sh), Image.Resampling.LANCZOS)
            x, y = (sw - w) // 2, (sh - h) // 2
            im = im.crop((x, y, x + w, y + h))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=quality, optimize=True, progressive=False)
            return buf.getvalue()
    except Exception:      # noqa: BLE001 — foreign picture: any parse error (bad WebP raises EOFError) gives a plate
        return None


def still(src, upto: int = STILL_MAX, quality: int = IMAGE_QUALITY) -> bytes | None:
    """The large frame of a line: the same picture (shot thumbnail, video still, cover), 16:9 at the center,
    width as is, but at most upto. None gives a plate."""
    return jpeg(src, quality=quality, upto=upto)


def stills(lines: list[dict], tiles: dict) -> set:
    """Which items are shown as the large frame: the first option of each line (Pick, otherwise the first in
    order; compose already put the marked ones first), among those in tiles."""
    out = set()
    for x in lines:
        ref = next((r for r in x["refs"] if r in tiles), None)
        if ref is not None:
            out.add(ref)
    return out


# --- SVG ---------------------------------------------------------------------------------------------

W = 1920                           # board width: a 1920 Figma frame
M = 64                             # margins
# A board line: frames on the left (the large frame with the title across the whole column and under it
# the other options, COLS per row), the line text and the FOOTAGE list on the right.
FRAMES_W = 832                     # frame column: 46% of the width between the margins
GUTTER = 64
TEXT_X = M + FRAMES_W + GUTTER     # 960: the text column starts in the middle of the board
TEXT_W = W - M - TEXT_X            # 896
STILL_W, STILL_H = FRAMES_W, round(FRAMES_W * 9 / 16)                 # 832×468
STILL_CAP = 34                     # caption under the large frame
COLS = 4                           # tiles per row under the large frame
GAP = 16
TILE_W = (FRAMES_W - (COLS - 1) * GAP) // COLS                         # 196
TILE_H = round(TILE_W * 9 / 16)                                       # 110
CAP_H = 26                         # one line under a tile: "N · caption · year ↗"
ROW_GAP = 14
TITLE_PAD = 56                     # title margins inside the large frame
TITLE_SIZES = (44, 38, 32, 27, 23, 20)    # title font size: the largest at which the text fits
DIM = "0.38"                       # dimming of the frame under the title (black at this opacity)
MONO = "Geist Mono"
# Headings when [storyboard] font is empty: Figma ships Inter to everyone, so the file opens without a missing font.
HEAD_FONT = "Inter"
# The title over the large frame uses a serif font, like a title in a video. One name, so Figma surely matches it:
# Playfair Display is in Figma for everyone (Google Fonts); the user can change the layer font as they like. The page
# asks for the same font (web/app.css).
SERIF = "Playfair Display"
AVG_HEAD = 0.54                    # average heading font character width in font sizes: an estimate for line breaks
AVG_SERIF = 0.5                    # the same for the serif font
C = {"bg": "#0A0A0A", "surface": "#141414", "raised": "#1E1E1E", "line": "#2B2B2B", "muted": "#8C8C8C",
     "text": "#C6C6C6", "light": "#EDEDED", "strong": "#FFFFFF", "accent": "#FF4200"}
KIND_LABELS = {"voice": "Voice snippet", "sfx": "SFX"}
# Plate instead of a frame: photos, Internet Archive films and NASA videos have their own plate until the server
# fetches their picture or cover (server/frames.py); the rest show "No cover": the frame did not arrive.
PLATES = {"photo": "Photo", "ia": "Internet Archive", "nasa": "NASA"}
SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
ID_BAD = re.compile(r"[^A-Za-z0-9_-]+")

# The studio mark on the board: the [storyboard] section of settings.toml.
BRAND_KEYS = ("studio", "logo", "font")
STUDIO_MAX = 60                    # characters of the studio name in the header
LOGO_MAX = 1_000_000               # bytes of the logo file
LOGO_URL = "/media/storyboard-logo.svg"     # the page takes the logo here (server/app.py)
# A font name goes into a CSS font-family list on the page and into the SVG: Latin letters, digits, spaces, dots,
# hyphens and underscores, so it needs no escaping in either.
FONT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,59}")
PATH_D = re.compile(r"[MmLlHhVvCcSsQqTtAaZz0-9.,\s+eE-]+")
HEX_FILL = re.compile(r"#[0-9A-Fa-f]{3,8}")


@dataclass(frozen=True)
class Brand:
    """The [storyboard] section: studio (the name in the board header), logo (an SVG file for the header of the
    page and of the Figma export) and font (the heading font). All empty by default: the header has no name and
    no logo, headings use HEAD_FONT in the SVG and the system font on the page. A relative logo path is counted
    from the project folder, "~" is the home folder."""
    studio: str = ""
    logo: Path | None = None
    font: str = ""

    @classmethod
    def from_toml(cls, t: dict) -> "Brand":
        unknown = set(t) - set(BRAND_KEYS)
        if unknown:
            raise ValueError(f"[storyboard]: unknown keys {', '.join(sorted(unknown))}; the keys are studio, logo and font")
        studio = t.get("studio", "")
        if not isinstance(studio, str):
            raise ValueError(f'[storyboard] studio: needs a name in quotes, for example "Studio", got {studio!r}')
        studio = text.clean(studio)
        if len(studio) > STUDIO_MAX:
            raise ValueError(f"[storyboard] studio: the name is longer than {STUDIO_MAX} characters, shorten it")
        font = t.get("font", "")
        if not isinstance(font, str):
            raise ValueError(f'[storyboard] font: needs a font name in quotes, for example "Inter", got {font!r}')
        font = " ".join(font.split())
        if font and not FONT_NAME.fullmatch(font):
            raise ValueError(f'[storyboard] font: "{font}" won\'t work, use the font name as Figma and macOS show it: '
                             "Latin letters, digits, spaces and hyphens, up to 60 characters")
        logo = t.get("logo", "")
        if not isinstance(logo, str):
            raise ValueError(f'[storyboard] logo: needs the path to an SVG file in quotes, got {logo!r}')
        path = None
        if logo.strip():
            path = Path(logo.strip()).expanduser()
            if not path.is_absolute():
                path = PROJECT_ROOT / path
            if path.suffix.lower() != ".svg":
                raise ValueError(f'[storyboard] logo: "{logo}" isn\'t an SVG file, give the path to an .svg logo')
            if not path.is_file():
                raise ValueError(f"[storyboard] logo: there is no file {path}. Give the path to an SVG logo, absolute "
                                 "or from the project folder, or leave the line empty")
        return cls(studio=studio, logo=path, font=font)

    def page(self) -> dict:
        """For the page, in the collection answer: the name, the font and the logo address (None without a logo or
        when the file has no outlines to show)."""
        return {"studio": self.studio, "font": self.font, "logo": LOGO_URL if logo_shape(self.logo) else None}


def logo_shape(path: Path | None) -> tuple[tuple[float, float, float, float], tuple[tuple[str, str], ...]] | None:
    """The logo as viewBox and (d, fill) of its paths: only <path> outlines with plain path data and a #hex fill (any
    other fill becomes white, fill="none" is left out). Text, pictures, styles, scripts and links in the file are
    dropped, so the page and the Figma file get the same clean outlines. None if there is no logo, the file is too
    big or unreadable, or it has no paths.
    The page asks for it with every collection answer, so the file is parsed once per version: a changed file has
    another modification time or size and is parsed again."""
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size > LOGO_MAX:
        return None
    try:
        return _parse_logo(path, st.st_mtime_ns, st.st_size)
    except OSError:          # not cached: the file may be readable on the next ask
        return None


@functools.lru_cache(maxsize=8)
def _parse_logo(path: Path, mtime_ns: int, size: int):
    """logo_shape after the size check; mtime_ns and size only make the cache key."""
    try:
        src = ET.parse(path).getroot()
    except ET.ParseError:
        return None
    try:
        box = [float(x) for x in (src.get("viewBox") or "").replace(",", " ").split()]
        if len(box) != 4:
            box = [0.0, 0.0, float(re.sub(r"px$", "", src.get("width") or "")),
                   float(re.sub(r"px$", "", src.get("height") or ""))]
    except ValueError:
        return None
    if box[2] <= 0 or box[3] <= 0:
        return None
    paths = []
    for p in src.iter(f"{{{SVG_NS}}}path"):
        d, fill = p.get("d"), (p.get("fill") or "").strip()
        if not d or not PATH_D.fullmatch(d) or fill == "none":
            continue
        paths.append((d, fill if HEX_FILL.fullmatch(fill) else C["strong"]))
    return ((box[0], box[1], box[2], box[3]), tuple(paths)) if paths else None


def logo_svg(shape) -> bytes:
    """The logo outlines from logo_shape as a standalone SVG for the page header."""
    (x, y, w, h), paths = shape
    root = ET.Element("svg", {"xmlns": SVG_NS, "viewBox": " ".join(_n(v) for v in (x, y, w, h)),
                              "width": _n(w), "height": _n(h)})
    for d, fill in paths:
        ET.SubElement(root, "path", {"d": d, "fill": fill})
    return ET.tostring(root, encoding="utf-8", xml_declaration=False)


def char_w(size: float, mono: bool = True, avg: float | None = None) -> float:
    """Character width estimate: 0.6 of the font size for Geist Mono, AVG_HEAD for the heading font, avg is a custom
    one (the title, serif)."""
    return size * (avg or (0.6 if mono else AVG_HEAD))


def wrap(s: str, width: float, size: float, mono: bool = True, max_lines: int = 60, avg: float | None = None) -> list[str]:
    """Text as lines no wider than width: by words, a long word is cut. Line breaks in the text
    are kept. More than max_lines lines: the last one gets an ellipsis."""
    per = max(4, int(width // char_w(size, mono, avg)))
    out: list[str] = []
    for para in (s or "").split("\n"):
        if not para.strip():
            out.append("")
            continue
        line = ""
        for word in para.split(" "):
            while len(word) > per:
                if line:
                    out.append(line)
                    line = ""
                out.append(word[:per])
                word = word[per:]
            if not line:
                line = word
            elif len(line) + 1 + len(word) <= per:
                line += " " + word
            else:
                out.append(line)
                line = word
        if line:
            out.append(line)
    if len(out) > max_lines:
        out = out[:max_lines]
        out[-1] = (out[-1][:per - 1] + "…") if len(out[-1]) >= per else out[-1] + "…"
    return out


def whole(s: str, width: float, size: float, mono: bool = True) -> list[str]:
    """All of the text as lines no wider than width, without an ellipsis: wrap gives at most as many lines as
    there are characters, plus one (empty lines are line breaks), so the limit never triggers. The field length
    is already limited on write."""
    return wrap(s, width, size, mono, max_lines=len(s or "") + 1)


def fit(s: str, width: float, size: float) -> str:
    """One line in the mono font no wider than width; the rest becomes an ellipsis. Line breaks become spaces."""
    s = " ".join((s or "").split())
    per = max(2, int(width // char_w(size)))
    return s if len(s) <= per else s[:per - 1].rstrip() + "…"


class Svg:
    """Builds the SVG tree. ElementTree escapes text and attributes; characters forbidden in XML 1.0
    never get here (server/text.py removes them)."""

    def __init__(self, head_font: str = HEAD_FONT):
        self.root = ET.Element("svg", {"xmlns": SVG_NS, "xmlns:xlink": XLINK_NS, "version": "1.1"})
        self.ids: set[str] = set()
        self.head_font = head_font or HEAD_FONT

    def uid(self, name: str) -> str:
        """Layer name for Figma: Latin letters, digits, hyphen; a repeat gets a number."""
        base = ID_BAD.sub("-", name).strip("-")[:60] or "layer"
        if not base[0].isalpha():
            base = "l-" + base
        out, n = base, 1
        while out in self.ids:
            n += 1
            out = f"{base}-{n}"
        self.ids.add(out)
        return out

    @staticmethod
    def group(parent, name: str | None = None, **attrs) -> ET.Element:
        g = ET.SubElement(parent, "g", {k.replace("_", "-"): str(v) for k, v in attrs.items()})
        if name:
            g.set("id", name)
        return g

    @staticmethod
    def rect(parent, x, y, w, h, fill, **attrs) -> ET.Element:
        return ET.SubElement(parent, "rect", {"x": _n(x), "y": _n(y), "width": _n(w), "height": _n(h), "fill": fill,
                                              **{k.replace("_", "-"): str(v) for k, v in attrs.items()}})

    def text(self, parent, x, y, lines: list[str] | str, size: float, fill: str, mono: bool = True, weight: int = 400,
             upper: bool = False, anchor: str = "start", leading: float = 1.4, name: str | None = None,
             family: str | None = None, track: float = -0.03) -> float:
        """Text layer: lines as tspans one under another. y is the baseline of the first line. Returns the
        baseline of the next line after the text. mono=False: the heading font (head_font). family: a custom
        font (the title, serif), track: tracking in font sizes."""
        if isinstance(lines, str):
            lines = [lines]
        if upper:
            lines = [s.upper() for s in lines]
        attrs = {"x": _n(x), "y": _n(y), "font-family": family or (MONO if mono else self.head_font), "font-size": _n(size),
                 "font-weight": str(weight), "fill": fill, "letter-spacing": _n(track * size)}
        if anchor != "start":
            attrs["text-anchor"] = anchor
        t = ET.SubElement(parent, "text", attrs)
        if name:
            t.set("id", name)
        step = size * leading
        for k, s in enumerate(lines):
            span = ET.SubElement(t, "tspan", {"x": _n(x), "y": _n(y + k * step)})
            span.text = s if s else " "
        return y + len(lines) * step

    @staticmethod
    def image(parent, x, y, w, h, body: bytes) -> ET.Element:
        return ET.SubElement(parent, "image", {"x": _n(x), "y": _n(y), "width": _n(w), "height": _n(h),
                                               "preserveAspectRatio": "xMidYMid slice",
                                               "xlink:href": "data:image/jpeg;base64," + base64.b64encode(body).decode("ascii")})

    def bytes(self, height: float) -> bytes:
        self.root.set("width", str(W))
        self.root.set("height", _n(height))
        self.root.set("viewBox", f"0 0 {W} {_n(height)}")
        return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(self.root, encoding="utf-8", xml_declaration=False)


def _n(x) -> str:
    """Number for an attribute, without extra zeros."""
    x = round(float(x), 2)
    return str(int(x)) if x == int(x) else f"{x:g}"


def logo(svg: Svg, parent, shape, cx: float, y: float, width: float, height: float) -> None:
    """Studio logo as vector outlines (logo_shape, only scaled): centred on cx, its top at y, inside width × height."""
    if shape is None:
        return
    (bx, by, bw, bh), paths = shape
    scale = min(width / bw, height / bh)
    x = cx - bw * scale / 2
    g = svg.group(parent, svg.uid("logo"),
                  transform=f"translate({_n(x - bx * scale)} {_n(y - by * scale)}) scale({scale:.5f})")
    for d, fill in paths:
        ET.SubElement(g, "path", {"d": d, "fill": fill})


def build_svg(name: str, passport: dict, parts: list[dict], lines: list[dict], tiles: dict, images: dict,
              brand: Brand | None = None) -> tuple[bytes, dict]:
    """The board as one SVG. name: the collection name; passport, parts: as in story_json; lines: from compose;
    tiles: (src, id) -> {title, year, source, url, kind, picked, flag}; images: (src, id) -> JPEG or
    None (for the first option of a line, the large frame, stills/still); brand: the studio name, logo and heading
    font (none by default). Returns the bytes and a summary (lines, tiles, pictures, plates). The collection name
    lies in the database next to the texts and is cleaned here the same way as the board texts (anyone could have
    put it there)."""
    brand = brand or Brand()
    name = text.clean(name, 80) or "Collection"
    svg = Svg(brand.font)
    root = svg.root
    body = svg.group(root, svg.uid("board"))
    y = 48
    head = svg.group(body, svg.uid("header"))
    # The studio name on top on the left with the heading under it; without a name the heading moves up.
    if brand.studio:
        svg.text(head, M, y + 14, fit(brand.studio, 640, 14), 14, C["muted"], upper=True)
    if passport.get("heading"):
        svg.text(head, M, y + (36 if brand.studio else 14), fit(passport["heading"], 640, 14), 14, C["strong"], upper=True)
    logo(svg, head, logo_shape(brand.logo), W / 2, y, 150, 40)
    right = [x for x in (passport.get("project"), f"Draft {passport['draft']}" if passport.get("draft") else "") if x]
    for k, s in enumerate(right):
        svg.text(head, W - M, y + 14 + 22 * k, fit(s, 640, 14), 14, C["strong"] if k == 0 else C["muted"], upper=True,
                 anchor="end")
    y += 96
    # Studio stages: the current one in white with an orange dot, the rest muted.
    stages = svg.group(body, svg.uid("stages"))
    svg.rect(stages, M, y, W - 2 * M, 1, C["line"])
    step = (W - 2 * M) / len(STAGES)
    cur = passport.get("stage") or STAGE_DEFAULT
    for k, s in enumerate(STAGES, 1):
        x = M + (k - 1) * step
        on = k == cur
        if on:
            ET.SubElement(stages, "circle", {"cx": _n(x + 4), "cy": _n(y + 27), "r": "4", "fill": C["accent"]})
        svg.text(stages, x + (16 if on else 0), y + 32, f"{k:02d} {s}", 14, C["strong"] if on else C["muted"], upper=True)
    y += 56
    svg.rect(stages, M, y, W - 2 * M, 1, C["line"])
    y += 32
    # Passport: six labels with their values in a row.
    pp = svg.group(body, svg.uid("passport"))
    fields = [("Production", "production"), ("Client", "client"), ("Studio", "studio"), ("Runtime", "runtime"),
              ("Reference", "reference"), ("Draft", "draft")]
    col = (W - 2 * M) / len(fields)
    bottom = y
    for k, (label, key) in enumerate(fields):
        x = M + k * col
        svg.text(pp, x, y + 13, label, 13, C["muted"], upper=True)
        bottom = max(bottom, svg.text(pp, x, y + 40, wrap(passport.get(key) or "—", col - 24, 16, max_lines=4), 16,
                                      C["strong"] if passport.get(key) else C["muted"]))
    y = bottom + 40
    title = passport.get("title") or name
    # text() returns the baseline of the next line: only the title's descender is left under it.
    y = svg.text(svg.group(body, svg.uid("title")), M, y + 60, wrap(title, W - 2 * M, 67, mono=False, max_lines=4), 67,
                 C["strong"], mono=False, weight=500, leading=1.1) - 67 * 1.1 + 40
    by_n = {p["n"]: p for p in parts}
    stats = {"lines": 0, "tiles": 0, "images": 0, "plates": 0}
    for k, (n, group_lines) in enumerate(sections(lines), 1):
        sec = svg.group(body, svg.uid(f"part-{k}"))
        part = by_n.get(n)
        if part:
            y += 32
            svg.rect(sec, M, y, W - 2 * M, 1, C["line"])
            head_line = " · ".join(x for x in (part["label"], part["time"]) if x)
            if head_line:
                svg.text(sec, M, y + 36, fit(head_line, W - 2 * M, 14), 14, C["strong"], upper=True)
            y += 48
            if part["title"]:
                y = svg.text(sec, M, y + 40, wrap(part["title"], W - 2 * M, 40, mono=False, max_lines=3), 40, C["strong"],
                             mono=False, weight=500, leading=1.15) - 40 * 1.15 + 16
            if part["mood"]:
                svg.text(sec, M, y + 22, "Mood", 13, C["muted"], upper=True)
                y = svg.text(sec, M + 90, y + 22, wrap(part["mood"], 1100, 16, max_lines=12), 16, C["text"]) - 16 * 1.4 + 8
        for x in group_lines:
            y = _line(svg, sec, y, x, part, tiles, images, stats)
    y += 48
    svg.text(body, M, y, f"Shot Library · {name}", 13, C["muted"], upper=False, name=svg.uid("footer"))
    height = y + 48
    root.insert(0, ET.Element("rect", {"id": svg.uid("background"), "x": "0", "y": "0", "width": str(W),
                                       "height": _n(height), "fill": C["bg"]}))     # background as the first layer
    return svg.bytes(height), stats


def _line(svg: Svg, parent, y: float, x: dict, part: dict | None, tiles: dict, images: dict, stats: dict) -> float:
    """A script line: on the left the large frame of the first option (Pick, otherwise the first in order)
    with the line text as a title over it, and under it the other options, COLS per row; on the right the part
    label and time, the line text, style, source, the ON SCREEN, PICTURE, ANIMATION, SOUND fields, voice and
    the FOOTAGE list. Option numbers run through the line, the large frame is 1. Returns y under the line."""
    stats["lines"] += 1
    nn = stats["lines"]
    d = x["data"]
    g = svg.group(parent, svg.uid(f"line-{nn:02d}"))
    y += 24
    svg.rect(g, M, y, W - 2 * M, 1, C["line"])
    y += 32
    opts = [(n, ref, tiles[ref]) for n, ref in enumerate((r for r in x["refs"] if r in tiles), 1)]
    if not opts:
        left = _block(svg, g, M, y, "No options yet", 14, C["muted"])
    else:
        _n1, ref, t = opts[0]
        left = _still(svg, g, M, y, nn, t, images.get(ref), d["text"], stats)
        rest = opts[1:]
        for k, (n, ref, t) in enumerate(rest):
            col, row = k % COLS, k // COLS
            _tile(svg, g, M + col * (TILE_W + GAP), left + row * (TILE_H + CAP_H + ROW_GAP), nn, n, t, images.get(ref),
                  stats)
        if rest:
            left += ((len(rest) + COLS - 1) // COLS) * (TILE_H + CAP_H + ROW_GAP) - ROW_GAP
    return max(left, _texts(svg, g, y, nn, x, part, opts))


def _block(svg: Svg, g, x: float, top: float, lines: list[str] | str, size: float, fill: str, leading: float = 1.4,
           **kw) -> float:
    """Text layer with its top at top (the first baseline a little lower); returns its bottom."""
    svg.text(g, x, top + size * 0.95, lines, size, fill, leading=leading, **kw)
    return top + (1 if isinstance(lines, str) else len(lines)) * size * leading


def _texts(svg: Svg, g, top: float, nn: int, x: dict, part: dict | None, opts: list) -> float:
    """Right column of a line. Empty fields are not shown. Returns its bottom."""
    d = x["data"]
    X = TEXT_X
    # Part label in orange, then the line time and its kind: "PART A  0:05.5 – 0:08.5 · SFX".
    label = fit(part["label"], TEXT_W / 2, 14) if part and part["label"] else ""
    rest = " · ".join(s for s in (d["time"] or _time_of(x["line"]), KIND_LABELS.get(d["kind"], "")) if s)
    if label or rest:
        bottom = top
        if label:
            bottom = _block(svg, g, X, top, label, 14, C["accent"], upper=True, weight=500)
        if rest:
            dx = (len(label) + 2) * char_w(14) if label else 0
            bottom = _block(svg, g, X + dx, top, fit(rest, TEXT_W - dx, 14), 14, C["strong"], upper=True)
        top = bottom + 10
    # Heading: the line text in quotes, in the grotesque; without text, the line caption in a quiet style.
    if d["text"]:
        top = _block(svg, g, X, top, whole(f"“{d['text']}”", TEXT_W, 28, mono=False), 28, C["strong"],
                     leading=1.2, mono=False, weight=500) + 6
    else:
        top = _block(svg, g, X, top, whole(x["line"] or NO_LINE, TEXT_W, 22, mono=False), 22, C["text"],
                     leading=1.25, mono=False, weight=500) + 6
    if d["style"]:
        top = _block(svg, g, X, top, whole(d["style"], TEXT_W, 13), 13, C["muted"]) + 2
    if d["source"]:
        top = _block(svg, g, X, top, whole("— " + d["source"], TEXT_W, 13), 13, C["muted"]) + 2
    for name, key in (("On screen", "on_screen"), ("Picture", "picture"), ("Animation", "animation"), ("Sound", "sound")):
        if d[key]:
            top = _block(svg, g, X, top + 14, name, 12, C["muted"], upper=True)
            top = _block(svg, g, X, top, whole(d[key], TEXT_W, 15), 15, C["text"])
    if d["voice"] or d["voice_url"]:
        top = _block(svg, g, X, top + 14, "Voice", 12, C["muted"], upper=True)
        if d["voice"]:
            top = _block(svg, g, X, top, whole(d["voice"], TEXT_W, 15), 15, C["text"])
        url = _https({"url": d["voice_url"]})
        if url:
            top = _address(svg, g, X, top, url, 13, C["light"])
    if opts:
        top = _footage(svg, g, X, top + 14, nn, opts)
    return top


def _footage(svg: Svg, parent, X: float, top: float, nn: int, opts: list) -> float:
    """FOOTAGE: all options of the line by number, "N · caption · year · source", and under it the address
    (only https://, already checked by link_json and links) as plain text, whole; the <a> link is the "↗" arrow
    before it (_address). Returns the bottom of the list."""
    g = svg.group(parent, svg.uid(f"footage-{nn:02d}"))
    top = _block(svg, g, X, top, "Footage", 12, C["muted"], upper=True)
    for n, _ref, t in opts:
        head = " · ".join(s for s in (str(n), _name(t), str(t["year"]) if t.get("year") else "", t.get("source") or "") if s)
        top = _block(svg, g, X, top + 2, whole(head, TEXT_W, 13), 13, C["text"])
        url = _https(t)
        if url:
            top = _address(svg, g, X, top, url, 12, C["muted"])
    return top


def _address(svg: Svg, g, X: float, top: float, url: str, size: float, fill: str) -> float:
    """Source address: the "↗" arrow is the <a> link, the address itself is plain text to its right, whole. If
    Figma drops <a> (with or without its content), the address stays visible and can be copied. Returns the bottom."""
    a = ET.SubElement(g, "a", {"xlink:href": url, "target": "_blank"})
    svg.text(a, X, top + size * 0.95, "↗", size, C["light"])
    return _block(svg, g, X + 24, top, whole(url, TEXT_W - 24, size), size, fill)


def _https(t: dict) -> str | None:
    """Source address for the link and FOOTAGE: only https:// without spaces and control characters
    (links.link_json and board_svg already checked it; checked again here so nothing else gets into the file)."""
    url = t.get("url")
    ok = isinstance(url, str) and url.startswith("https://") and len(url) <= 2000 and not re.search(r"[\s\x00-\x1f\x7f]", url)
    return url if ok else None


def _name(t: dict) -> str:
    """Option caption on one line: the film title for a library shot, the title for a video, clip or photo."""
    return " ".join((t.get("title") or "Untitled").split())


def _opt_caption(svg: Svg, g, x: float, base: float, width: float, n: int, t: dict, size: float) -> None:
    """Caption under a frame on one line: "N · caption · year"; a long caption is cut, the number and year stay.
    On the right, "↗" is a link to the source inside <a> (if Figma drops it, only the arrow is lost; the address
    is in FOOTAGE). A library shot has no address and no arrow."""
    year = f" · {t['year']}" if t.get("year") else ""
    head = f"{n} · "
    url = _https(t)
    per = max(2, int((width - (2 * char_w(size) if url else 0)) // char_w(size)))
    name = _name(t)
    keep = max(1, per - len(head) - len(year))
    if len(name) > keep:
        name = name[:max(1, keep - 1)].rstrip() + "…"
    svg.text(g, x, base, head + name + year, size, C["text"])
    if url:
        a = ET.SubElement(g, "a", {"xlink:href": url, "target": "_blank"})
        svg.text(a, x + width, base, "↗", size, C["light"], anchor="end")


def _title(svg: Svg, g, x: float, y: float, w: float, h: float, words: str, name: str) -> None:
    """The line text as a title over the large frame: white, in a serif font, centered, line breaks
    kept. The font size is the largest of TITLE_SIZES at which the text fits into the frame with margins of
    TITLE_PAD; if it does not fit even at the smallest, the last line gets an ellipsis. This is a text layer:
    the user edits it in Figma."""
    room_w, room_h = w - 2 * TITLE_PAD, h - 2 * TITLE_PAD
    for size in TITLE_SIZES:
        lines = wrap(words, room_w, size, avg=AVG_SERIF, max_lines=200)
        if len(lines) * size * 1.2 <= room_h:
            break
    else:
        lines = wrap(words, room_w, size, avg=AVG_SERIF, max_lines=max(1, int(room_h // (size * 1.2))))
    first = y + (h - len(lines) * size * 1.2) / 2 + size * 0.95      # the block of lines centered in the frame
    svg.text(g, x + w / 2, first, lines, size, C["strong"], anchor="middle", leading=1.2, name=name, family=SERIF,
             track=0)


def _pick(svg: Svg, g, x: float, y: float, w: float, h: float) -> None:
    """Pick mark: a white frame and a badge in the top left corner."""
    svg.rect(g, x, y, w, h, "none", stroke=C["strong"], stroke_width=2)
    svg.rect(g, x + 8, y + 8, 46, 20, C["strong"], rx=10)
    svg.text(g, x + 31, y + 22, "Pick", 10, C["bg"], upper=True, weight=500, anchor="middle")


def _still(svg: Svg, parent, x: float, y: float, nn: int, t: dict, body: bytes | None, words: str, stats: dict) -> float:
    """The large frame of a line (option 1) across the whole frame column: a picture or a plate; if the line has
    text, DIM dimming and the title; the Pick mark; under the frame "1 · caption · year ↗". Returns the bottom
    of the caption."""
    stats["tiles"] += 1
    g = svg.group(parent, svg.uid(f"still-{nn:02d}"))
    if body:
        stats["images"] += 1
        svg.image(g, x, y, STILL_W, STILL_H, body)
    else:
        stats["plates"] += 1
        svg.rect(g, x, y, STILL_W, STILL_H, C["raised"] if t["kind"] in PLATES else C["surface"])
        plate = fit(t.get("flag") or PLATES.get(t["kind"], "No cover"), STILL_W - 48, 13)
        if words:       # the middle is taken by the title: the plate is labelled in the corner
            svg.text(g, x + 16, y + STILL_H - 16, plate, 13, C["muted"], upper=True)
        else:
            svg.text(g, x + STILL_W / 2, y + STILL_H / 2 + 5, plate, 13, C["muted"], upper=True, anchor="middle")
    if words:
        dim = svg.rect(g, x, y, STILL_W, STILL_H, "#000000", fill_opacity=DIM)
        dim.set("id", svg.uid(f"still-{nn:02d}-dim"))
        _title(svg, g, x, y, STILL_W, STILL_H, words, svg.uid(f"still-{nn:02d}-title"))
    if t.get("picked"):
        _pick(svg, g, x, y, STILL_W, STILL_H)
    _opt_caption(svg, g, x, y + STILL_H + 21, STILL_W, 1, t, 13)
    return y + STILL_H + STILL_CAP


def _time_of(caption: str) -> str:
    """Time at the start of a line caption ("0:14 Night streets" -> 0:14), if it is there."""
    m = re.match(r"^\d{1,2}:\d{2}(?:[.,]\d+)?(?:\s*[–-]\s*\d{1,2}:\d{2}(?:[.,]\d+)?)?", caption or "")
    return m.group(0) if m else ""


def _tile(svg: Svg, parent, x: float, y: float, nn: int, n: int, t: dict, body: bytes | None, stats: dict) -> None:
    """Option tile under the large frame: frame (or plate), Pick mark, under the frame "N · caption · year ↗"."""
    stats["tiles"] += 1
    g = svg.group(parent, svg.uid(f"tile-{nn:02d}-{n:02d}"))
    if body:
        stats["images"] += 1
        svg.image(g, x, y, TILE_W, TILE_H, body)
    else:
        stats["plates"] += 1
        svg.rect(g, x, y, TILE_W, TILE_H, C["raised"] if t["kind"] in PLATES else C["surface"])
        plate = t.get("flag") or PLATES.get(t["kind"], "No cover")
        svg.text(g, x + TILE_W / 2, y + TILE_H / 2 + 4, fit(plate, TILE_W - 16, 11), 11, C["muted"], upper=True,
                 anchor="middle")
    if t.get("picked"):
        _pick(svg, g, x, y, TILE_W, TILE_H)
    _opt_caption(svg, g, x, y + TILE_H + 17, TILE_W, n, t, 11)
