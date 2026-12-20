"""User data: data/user.db. The index is rebuilt from scratch, this file is not.

It holds hidden shots (the "Hide shot" button), collections, captions of their items (board_notes), external
collection items (board_links: Moving Image Archive clips, Internet Archive films, NASA, YouTube and Vimeo videos,
photo links), pick marks (board_picks) and storyboard texts (board_story, board_lines; server/storyboard.py).

The order of a collection comes from the time items were added; reordering and changing captions on the page
rewrite that time for every item of the collection in the new order (UserDB._restamp), there are no order columns.
The schema changes only by adding tables, so an existing file opens without losing data. If the file lacks tables,
a copy is saved next to it before they are created: user.backup-<date>-<time>.db. Tables the code does not know
are left untouched.

A hidden shot is tied to the film hash and to times, not to the shot number: numbers
change when a film is recut. A shot of the current index counts as the same if it comes from
the same film and both its edges are within SAME_SHOT_TOLERANCE seconds of the recorded
ones. If several shots fall within the tolerance (neighbouring shots shorter than the
tolerance), the mark applies to one, the closest by edges (server/library.py). If a recut splits the shot or
merges it with a neighbour, the edges move and the mark no longer applies:
it is a different shot. Such marks stay in the list of hidden shots and can be deleted.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import storyboard as sb
from . import text

SAME_SHOT_TOLERANCE = 0.25  # seconds

SCHEMA = """
CREATE TABLE IF NOT EXISTS hidden_shots (
    id INTEGER PRIMARY KEY,
    film_hash TEXT NOT NULL,
    start_time REAL NOT NULL,
    end_time REAL NOT NULL,
    hidden_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS hidden_shots_film ON hidden_shots (film_hash);

-- Collections. A collection item is tied to a film by hash and to a segment on the film's
-- frame grid, not to a shot number: numbers change when the index is rebuilt, grid positions
-- do not. first_slot is the first frame, end_slot the one after the last (as for shots).
-- Time in seconds is stored next to them for people and in case the film's grid changes.
CREATE TABLE IF NOT EXISTS boards (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS board_items (
    id INTEGER PRIMARY KEY,
    board_id TEXT NOT NULL,
    film_hash TEXT NOT NULL,
    fps TEXT NOT NULL,
    first_slot INTEGER NOT NULL,
    end_slot INTEGER NOT NULL,
    start_time REAL NOT NULL,
    end_time REAL NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    year INTEGER,
    added_at TEXT NOT NULL,
    UNIQUE (board_id, film_hash, first_slot, end_slot)
);
CREATE INDEX IF NOT EXISTS board_items_board ON board_items (board_id);
-- Captions of collection items: the beat and script line under which the shot stands in the collection.
-- A separate table, not a board_items column: the schema changes only by adding tables, so code that does
-- not know this table still opens the file (it simply does not see the captions). item_id is board_items.id.
CREATE TABLE IF NOT EXISTS board_notes (
    item_id INTEGER PRIMARY KEY,
    note TEXT NOT NULL
);
-- External collection items: a Moving Image Archive clip, an Internet Archive film, a YouTube or Vimeo video
-- or a photo link. No files or pictures stand behind them, only what is needed to show and open them. kind: archive,
-- ia, youtube, vimeo or photo (a new kind needs no schema change). key tells items of one kind apart within
-- a collection: the clip number, "video@second" of the start, the photo link. ref: the clip or video number
-- (empty for photos). source: source, channel or author. thumb: thumbnail address for archive clips, cover for Vimeo.
-- note: the script line caption, as for shots in board_notes. Everything except the photo link and title and
-- the Vimeo answer the server takes from its own memory of results (server/links.py), and checks it again on
-- reading: it trusts a row in the file no more than an answer from another site.
CREATE TABLE IF NOT EXISTS board_links (
    id INTEGER PRIMARY KEY,
    board_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    ref TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    year INTEGER,
    start_time REAL,
    end_time REAL,
    thumb TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL,
    UNIQUE (board_id, kind, key)
);
CREATE INDEX IF NOT EXISTS board_links_board ON board_links (board_id);
-- Pick mark: src = item (item_id is board_items.id) or link (board_links.id).
-- A mark counts only if picked_at is stored as text and is not earlier than its item's added_at: a mark
-- left on a deleted shot whose number SQLite gave to a new one does not count (PICK_OK).
CREATE TABLE IF NOT EXISTS board_picks (
    src TEXT NOT NULL,
    item_id INTEGER NOT NULL,
    picked_at TEXT NOT NULL,
    PRIMARY KEY (src, item_id)
);
-- Collection storyboard (server/storyboard.py): the board passport and header (passport, a JSON object)
-- and the video parts in order (parts, a JSON list), one row per collection. JSON, not columns: new board
-- fields need no schema change. The server checks both fields again on reading (storyboard.passport_of,
-- parts_of). A row whose collection no longer exists is removed by the cleanup on open (_ORPHANS).
CREATE TABLE IF NOT EXISTS board_story (
    board_id TEXT PRIMARY KEY,
    passport TEXT NOT NULL DEFAULT '{}',
    parts TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
-- Script line texts on the board. line is the line caption without " (reserve)" (storyboard.line_key):
-- "X" and "X (reserve)" are one line. Changing the caption of a whole group on the page moves the texts to
-- the new caption in the same transaction (UserDB.rename_group). data: a JSON object with the line fields (time,
-- voice or sound, text, source, ON SCREEN, voice and a link to it); part: the part number from 1 or NULL (then the
-- part of the line above); pos: the order in which Claude gave the lines, used to place lines without material.
CREATE TABLE IF NOT EXISTS board_lines (
    board_id TEXT NOT NULL,
    line TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}',
    part INTEGER,
    pos INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (board_id, line)
);
"""

TABLES = tuple(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA))

# Link kinds the code knows; rows of other kinds are not shown and get no place. ia is an Internet Archive film,
# nasa a NASA video.
LINK_KINDS = ("archive", "ia", "nasa", "youtube", "vimeo", "photo")
_KINDS_SQL = ", ".join(f"'{k}'" for k in LINK_KINDS)

# The server does not trust a board_links row (anyone could have edited it): the caption and the time added
# feed the collection order, so the query casts them to text. A number or a blob there breaks neither
# the collection, nor adding a shot, nor building the archive; links.link_json checks the other fields.
_LINK_COLUMNS = ("id, board_id, kind, key, ref, url, title, source, year, start_time, end_time, thumb, "
                 "COALESCE(CAST(note AS TEXT), '') AS note, COALESCE(CAST(added_at AS TEXT), '') AS added_at")

# Dangling rows: rows whose collection or item no longer exists. They appear when the file is changed by code
# that does not know all the tables: a collection deleted that way leaves its shots and external items behind
# (with material titles in them), a shot deleted that way leaves its caption and mark.
# Order matters: first the items of missing collections, then captions and pick marks, including those on the
# items just deleted.
_ORPHANS = ("board_links WHERE board_id NOT IN (SELECT id FROM boards)",
            "board_items WHERE board_id NOT IN (SELECT id FROM boards)",
            "board_notes WHERE item_id NOT IN (SELECT id FROM board_items)",
            "board_picks WHERE src = 'item' AND item_id NOT IN (SELECT id FROM board_items)",
            "board_picks WHERE src = 'link' AND item_id NOT IN (SELECT id FROM board_links)",
            "board_story WHERE board_id NOT IN (SELECT id FROM boards)",
            "board_lines WHERE board_id NOT IN (SELECT id FROM boards)")


def _at(row: dict) -> str:
    """Time added as a string; anything else (a damaged row) becomes empty, and such a row goes first."""
    x = row.get("added_at")
    return x if isinstance(x, str) else ""


def board_order(items: list[dict], links: list[dict]) -> list[dict]:
    """Overall order of a collection. items are shots, links are external items; both lists are already
    sorted by (added_at, id), as the database returns them. First the sequence by time and captions
    (merge_by_time), then the page rule (display_order): in each group (consecutive items with
    the same caption or without a caption) shots come first, then external items, each in their own
    order. This way the place in the API, the numbers in the ZIP and the position on the page agree.
    Returns new records, each with src (item or link) and place (position, from 1). Without external
    items the order is just the shots' own order (time added and the caption rule); the page rule never
    changes the order of shots among themselves."""
    return [{**r, "place": n} for n, r in enumerate(display_order(merge_by_time(items, links)), 1)]


def merge_by_time(items: list[dict], links: list[dict]) -> list[dict]:
    """Collection sequence before the page rule. The lists are merged by time added; at equal times
    the shot goes before the link. Then the caption rule: items with the same caption stand together,
    where the caption first appeared; items without a caption stay in place. Records get
    src (item or link), not place.

    Times are compared as strings. A row may be stored to the second (…T10:00:05+00:00) or with
    milliseconds (…T10:00:05.123+00:00, what now() writes), a sequence rewritten after a manual change with
    microseconds inside one millisecond (…T10:00:05.123004+00:00, UserDB._restamp), and now() gives each new
    row a time strictly greater than the previous one. "+" sorts before digits and ".", so within one second rows stored
    to the second come before rows with fractions, and those keep the order in which they were added. The
    "shot before link" rule only matters for rows with the same time."""
    rows: list[dict] = []
    i = j = 0
    while i < len(items) or j < len(links):
        # A link goes first only if it was added strictly before the next shot.
        if j < len(links) and (i == len(items) or _at(links[j]) < _at(items[i])):
            rows.append({**links[j], "src": "link"})
            j += 1
        else:
            rows.append({**items[i], "src": "item"})
            i += 1
    first: dict[str, int] = {}
    for k, r in enumerate(rows):
        if r["note"]:
            first.setdefault(r["note"], k)
    order = sorted(range(len(rows)), key=lambda k: (first.get(rows[k]["note"], k), k))
    return [rows[k] for k in order]


# --- pick marks and manual order ----------------------------------------------------------------------
# When a pick mark counts (why: the comment at board_picks in the schema above).
# The string goes into queries: x is the item, p the mark.
PICK_OK = "typeof(p.picked_at) = 'text' AND typeof(x.added_at) = 'text' AND p.picked_at >= x.added_at"


def _runs(seq: list[dict]) -> list[list[dict]]:
    """Collection groups: consecutive records with the same caption (no caption counts as the empty one)."""
    runs: list[list[dict]] = []
    for e in seq:
        if runs and runs[-1][0]["note"] == e["note"]:
            runs[-1].append(e)
        else:
            runs.append([e])
    return runs


def display_order(entries: list[dict]) -> list[dict]:
    """The page rule (web/app.js, boardParts) and the overall order (board_order): groups stay as they
    are, and inside a group shots come first, then external items, each in their own order. It does not
    change a sequence from board_order. Manual changes of order and captions (plan_move, plan_note, plan_rename)
    work on this sequence and write it to the database (UserDB._restamp)."""
    return [e for run in _runs(entries) for e in (*(x for x in run if x["src"] == "item"),
                                                  *(x for x in run if x["src"] == "link"))]


def _same(a: list[dict], b: list[dict]) -> bool:
    """Two sequences with the same items in the same order and with the same captions."""
    return [(e["src"], e["id"], e["note"]) for e in a] == [(e["src"], e["id"], e["note"]) for e in b]


def _find(seq: list[dict], src: str, ref: int) -> int:
    k = next((k for k, e in enumerate(seq) if e["src"] == src and e["id"] == ref), None)
    if k is None:
        raise LookupError((src, ref))
    return k


def plan_move(entries: list[dict], src: str, ref, step: int) -> list[dict] | None:
    """New collection sequence after "up" (step = -1) or "down" (+1). src item or link: the item with
    id ref swaps places with the neighbouring item of the same kind in its group (on the page shots
    come before external items, so a shot moves among shots and an external item among external items).
    src group: the group with caption ref swaps places with the neighbouring group, including items without
    a caption between groups. None means there is nowhere to move (first up, last down). No such item: LookupError."""
    seq = display_order(entries)
    if src == "group":
        runs = _runs(seq)
        k = next((k for k, run in enumerate(runs) if ref and run[0]["note"] == ref), None)
        if k is None:
            raise LookupError(ref)
        j = k + step
        if not 0 <= j < len(runs):
            return None
        runs[k], runs[j] = runs[j], runs[k]
        return display_order([e for run in runs for e in run])   # uncaptioned neighbours merge into one group
    k = _find(seq, src, ref)
    note = seq[k]["note"]
    lo = hi = k                                  # the item's group: neighbouring records with the same caption
    while lo > 0 and seq[lo - 1]["note"] == note:
        lo -= 1
    while hi + 1 < len(seq) and seq[hi + 1]["note"] == note:
        hi += 1
    same = [i for i in range(lo, hi + 1) if seq[i]["src"] == src]
    n = same.index(k) + step
    if not 0 <= n < len(same):
        return None
    j = same[n]
    seq[k], seq[j] = seq[j], seq[k]
    return seq


def _join(seq: list[dict], moving: list[dict], note: str) -> list[dict]:
    """Puts the records of moving at the end of the group with caption note: shots after its shots, external
    items after its external items. The group must be in seq; the records of moving must not be."""
    at = [k for k, e in enumerate(seq) if e["note"] == note]
    items = [k for k in at if seq[k]["src"] == "item"]
    shots_at = items[-1] + 1 if items else at[0]
    out = seq[:shots_at] + [e for e in moving if e["src"] == "item"] + seq[shots_at:]
    end = max(k for k, e in enumerate(out) if e["note"] == note) + 1
    return display_order(out[:end] + [e for e in moving if e["src"] == "link"] + out[end:])


def plan_note(entries: list[dict], src: str, ref: int, note: str) -> list[dict] | None:
    """New collection sequence after one item's caption is changed on the page. Caption of another group:
    the item goes to the end of that group (a shot after its shots, an external item after its external items).
    New caption: an item from a captioned group goes right after that group. Empty caption: the item goes to
    the same place, but if items without a caption stand right after its former group, it joins their group by
    the page rule: a shot goes to the start of the group, an external item after its shots. An item without a
    caption that gets a new caption stays in place. None means the caption is the same. No such item: LookupError."""
    seq = display_order(entries)
    k = _find(seq, src, ref)
    target = seq[k]
    old = target["note"]
    if note == old:
        return None
    moved = {**target, "note": note}
    rest = seq[:k] + seq[k + 1:]
    if note and any(e["note"] == note for e in rest):
        return _join(rest, [moved], note)
    left = [i for i, e in enumerate(rest) if old and e["note"] == old]
    at = left[-1] + 1 if left else k
    return display_order(rest[:at] + [moved] + rest[at:])


def plan_rename(entries: list[dict], note: str, to: str) -> list[dict] | None:
    """New collection sequence after the caption of a whole group is changed. Caption of another group: the items go
    to its end, as when one item's caption changes (the groups merge); otherwise the group stays in
    place, and an empty caption turns its items into items without a caption. None means the caption is the
    same. No group with caption note: LookupError."""
    seq = display_order(entries)
    group = [e for e in seq if note and e["note"] == note]
    if not group:
        raise LookupError(note)
    if to == note:
        return None
    moved = [{**e, "note": to} for e in group]
    rest = [e for e in seq if e["note"] != note]
    if to and any(e["note"] == to for e in rest):
        return _join(rest, moved, to)
    first = next(k for k, e in enumerate(seq) if e["note"] == note)
    return display_order(rest[:first] + moved + rest[first:])


# Source order within a group for a new external item: the library's own shots always come
# first (display_order), then archive clips, Internet Archive films, NASA videos, YouTube videos,
# Vimeo videos, photos.
SOURCE_ORDER = {"archive": 0, "ia": 1, "nasa": 2, "youtube": 3, "vimeo": 4, "photo": 5}


def plan_source(entries: list[dict], ref: int) -> list[dict] | None:
    """New collection sequence in which the just added external item ref stands by source:
    in its group right after the last external item of the same source; if there is none,
    after the last item of an earlier source (SOURCE_ORDER); if there is none either, first
    among the group's external items, right after its shots. Other items do not move: the order
    set with the arrows stays. None means the item already stands where it should (always so when
    it is the only external item in its group). No such item: LookupError."""
    seq = display_order(entries)
    k = _find(seq, "link", ref)
    note = seq[k]["note"]
    lo = hi = k                                  # the item's group: neighbouring records with the same caption
    while lo > 0 and seq[lo - 1]["note"] == note:
        lo -= 1
    while hi + 1 < len(seq) and seq[hi + 1]["note"] == note:
        hi += 1
    run = seq[lo:hi + 1]
    me = seq[k]
    rank = SOURCE_ORDER.get(me.get("kind"), len(SOURCE_ORDER))
    shots = [e for e in run if e["src"] == "item"]
    others = [e for e in run if e["src"] == "link" and e is not me]
    same = [i + 1 for i, e in enumerate(others) if e.get("kind") == me.get("kind")]
    before = [i + 1 for i, e in enumerate(others) if SOURCE_ORDER.get(e.get("kind"), len(SOURCE_ORDER)) < rank]
    at = (same or before or [0])[-1]
    new_run = shots + others[:at] + [me] + others[at:]
    if [id(e) for e in new_run] == [id(e) for e in run]:
        return None
    return seq[:lo] + new_run + seq[hi + 1:]


def follow_lines(entries: list[dict], order: list[str]) -> list[dict]:
    """The collection sequence in which its script lines stand in this order (line captions, storyboard.line_key). Only the
    group that sets a line's place moves (its first main group, or the first reserve one when there is no other), and only
    into the places such groups already take: items without a caption, reserves and lines not in order stay where they are."""
    runs = _runs(display_order(entries))
    lead: dict[str, int] = {}
    for k, run in enumerate(runs):
        note = run[0]["note"]
        key = sb.line_key(note)
        if key and (key not in lead or (key == note and runs[lead[key]][0]["note"] != key)):
            lead[key] = k
    mine = [key for key in dict.fromkeys(order) if key in lead]
    out = list(runs)
    for at, key in zip(sorted(lead[key] for key in mine), mine):
        out[at] = runs[lead[key]]
    return display_order([e for run in out for e in run])


BOARD_ID_CHARS = "abcdefghijkmnpqrstuvwxyz23456789"   # no look-alikes 0/o, 1/l
BOARD_ID_RE = re.compile(r"[a-z2-9]{8}", re.ASCII)     # collection id in URLs and folder names
BOARD_ID_LEN = 8
STEPS_KEPT = 20                                        # collections whose last storyboard step can be undone (UserDB._step)


def _clock() -> datetime:
    return datetime.now(timezone.utc)


_stamp_lock = threading.Lock()
_last_stamp = ""


def now() -> str:
    """Time of a write: UTC with milliseconds (…T10:00:05.123+00:00). Each call in this
    process gives a string strictly greater than the previous one (if the clock has not moved on, a
    millisecond is added to the previous value): the time order of rows matches the order in which they
    were written, and shots and external items added one after another do not swap places (board_order).
    Rows stored to the second are not rewritten: string comparison works for both forms."""
    global _last_stamp
    with _stamp_lock:
        stamp = _clock().isoformat(timespec="milliseconds")
        if stamp <= _last_stamp:
            stamp = (datetime.fromisoformat(_last_stamp) + timedelta(milliseconds=1)).isoformat(timespec="milliseconds")
        _last_stamp = stamp
        return stamp


def series(n: int) -> tuple[str, list[str]]:
    """Times for a sequence of n items after a manual change (UserDB._restamp): one now() and n increasing
    values inside its millisecond, with microseconds (…T10:00:05.123000+00:00,
    ….123001+00:00, …). Each is greater than that now() and less than the next now(), so reordering
    does not push the collection's time ahead of the clock: if each item took its own now(), with a
    still clock 600 items would push it 600 ms ahead, and 60 reorders half a minute. More than 1000
    items (a collection holds up to 600 shots and 1500 external items) go past the millisecond, 2100 by
    1.1 ms; the next now() is still later than the last value.
    Returns that now() and the list."""
    global _last_stamp
    base = now()
    at = datetime.fromisoformat(base)
    out = [(at + timedelta(microseconds=k)).isoformat(timespec="microseconds") for k in range(n)]
    with _stamp_lock:
        if out and out[-1] > _last_stamp:
            _last_stamp = out[-1]
    return base, out


def new_board_id() -> str:
    return "".join(secrets.choice(BOARD_ID_CHARS) for _ in range(BOARD_ID_LEN))


def same_shot(a_start: float, a_end: float, b_start: float, b_end: float,
              tol: float = SAME_SHOT_TOLERANCE) -> bool:
    return abs(a_start - b_start) <= tol and abs(a_end - b_end) <= tol


def backup(conn: sqlite3.Connection, path: Path) -> Path:
    """Copy of the database made by SQLite (whole even while the file is open). Returns the copy's path."""
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    target = path.with_name(f"{path.stem}.backup-{stamp}{path.suffix}")
    n = 1
    while target.exists():
        n += 1
        target = path.with_name(f"{path.stem}.backup-{stamp}-{n}{path.suffix}")
    dst = sqlite3.connect(target)
    try:
        conn.backup(dst)
    finally:
        dst.close()
    os.chmod(target, 0o600)
    return target


class UserDBError(Exception):
    """user.db does not open at start: the text tells a person what happened and what to do."""


class UserDBWriteError(Exception):
    """A change was not written (no space, no permission on the data folder): it is rolled back entirely."""


class ReserveTooLong(ValueError):
    """The new caption of a group with reserves does not fit: "<caption> (reserve)" is longer than the caption
    limit. args[0] is how many characters the caption itself may have."""


class UserDBBusyError(UserDBWriteError):
    """user.db is locked by another program (open in DB Browser, being copied): a read or write
    did not get it within the connection timeout."""


def busy(e: sqlite3.Error) -> bool:
    """The SQLite error means "file locked by another process", not "no space or permission"."""
    return isinstance(e, sqlite3.OperationalError) and ("locked" in str(e) or "busy" in str(e))


class UserDB:
    def __init__(self, path: Path):
        try:
            self._open(path)
        except sqlite3.OperationalError as e:
            if busy(e):
                raise UserDBBusyError(str(e)) from None
            raise UserDBError(f"can't open {path} ({e}). Check that the data folder is in place and writable.") from None
        except sqlite3.DatabaseError as e:
            raise UserDBError(f"the file with collections and hidden shots {path} is damaged ({e}). Shot Library didn't change it. "
                              "Restore it from the backup next to it (user.backup-….db), or move it aside "
                              "and Shot Library will start an empty one.") from None

    def _open(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.is_file() and path.stat().st_size > 0
        self.existed = existed            # the file was there before this open: the data folder was used before
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        # Text with broken bytes (anyone could have put it in the file) is read with replacement characters, not
        # with an SQLite error for the whole collection. Normal text is read as is.
        self.conn.text_factory = lambda b: b.decode("utf-8", "replace")
        self.backup_path: Path | None = None
        if existed:
            have = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not set(TABLES) <= have:
                # The schema changes: first a backup, then the new tables. Existing tables are not touched. A
                # read-only file or folder: no backup at all, otherwise every start attempt
                # would leave another one.
                if not (os.access(path, os.W_OK) and os.access(path.parent, os.W_OK)):
                    raise sqlite3.OperationalError("attempt to write a readonly database")
                self.backup_path = backup(self.conn, path)
                logging.getLogger("server.userdb").warning(
                    "new tables are being added to %s, backup before the change: %s", path.name, self.backup_path.name)
        try:
            self.conn.executescript(SCHEMA)
            self.conn.commit()
        except sqlite3.DatabaseError:
            # Tables were not added: the "before the change" backup saves nothing, the file is untouched.
            if self.backup_path is not None:
                self.backup_path.unlink(missing_ok=True)
                self.backup_path = None
            raise
        # Collections and marks are private: only the user running the server may read the file.
        os.chmod(path, 0o600)
        self.lock = threading.Lock()
        self._steps: dict[str, dict] = {}     # the last storyboard step of a collection, for Undo (_step)
        self._sweep_on_open()

    @staticmethod
    def _sweep(conn: sqlite3.Connection) -> int:
        """Deletes rows of board_links, board_items, board_notes, board_picks, board_story and board_lines whose
        collection or item no longer exists. Pick marks with a src the code does not know and external items of an unknown kind in
        live collections are left alone. Returns the number of deleted rows."""
        return sum(conn.execute(f"DELETE FROM {where}").rowcount for where in _ORPHANS)

    def _sweep_on_open(self) -> None:
        """Cleanup on open: dangling rows (_ORPHANS). If there is nothing to clean, nothing is
        written to the file. If it fails (file locked, read-only), the server still starts:
        such rows are not shown, and the next open or the deletion of any collection removes them."""
        log = logging.getLogger("server.userdb")
        try:
            if not any(self.conn.execute(f"SELECT 1 FROM {where} LIMIT 1").fetchone() for where in _ORPHANS):
                return
            with self.conn:
                n = self._sweep(self.conn)
            log.warning("removed %d rows left in %s by collections and items that no longer exist", n, self.path.name)
        except sqlite3.DatabaseError as e:
            log.warning("could not remove leftover rows from %s: %s", self.path.name, e)

    @contextmanager
    def _write(self):
        """One change is one transaction: on error it is rolled back entirely, and nothing stays
        in an open transaction until the next write. An SQLite error becomes UserDBWriteError with
        a clear text instead of "something broke on the server"."""
        with self.lock:
            try:
                with self.conn:
                    yield self.conn
            except sqlite3.DatabaseError as e:
                logging.getLogger("server.userdb").error("write to %s failed: %s", self.path.name, e)
                raise (UserDBBusyError if busy(e) else UserDBWriteError)(str(e)) from None

    @contextmanager
    def _read(self):
        """Read under the lock. A file locked by another program raises UserDBBusyError with a clear text,
        not a 500 with a traceback."""
        with self.lock:
            try:
                yield self.conn
            except sqlite3.OperationalError as e:
                if not busy(e):
                    raise
                logging.getLogger("server.userdb").error("read from %s failed: %s", self.path.name, e)
                raise UserDBBusyError(str(e)) from None

    def hidden(self) -> list[dict]:
        with self._read():
            return [dict(r) for r in self.conn.execute(
                "SELECT id, film_hash, start_time, end_time, hidden_at FROM hidden_shots "
                "ORDER BY hidden_at DESC, id DESC")]

    def hidden_for(self, film_hash: str) -> list[dict]:
        """Hidden-shot marks of one film."""
        with self._read():
            return [dict(r) for r in self.conn.execute(
                "SELECT id, film_hash, start_time, end_time, hidden_at FROM hidden_shots WHERE film_hash = ? "
                "ORDER BY hidden_at DESC, id DESC", (film_hash,))]

    def mark(self, hidden_id: int) -> dict | None:
        with self._read():
            r = self.conn.execute("SELECT id, film_hash, start_time, end_time, hidden_at FROM hidden_shots "
                                  "WHERE id = ?", (int(hidden_id),)).fetchone()
        return dict(r) if r else None

    def hide(self, film_hash: str, start: float, end: float, tol: float = SAME_SHOT_TOLERANCE) -> int:
        """Records a mark. Marking the same shot again (edges within tol) does not create a new row."""
        with self._write() as conn:
            for r in conn.execute("SELECT id, start_time, end_time FROM hidden_shots "
                                  "WHERE film_hash = ?", (film_hash,)).fetchall():
                if same_shot(r["start_time"], r["end_time"], start, end, tol):
                    return r["id"]
            cur = conn.execute(
                "INSERT INTO hidden_shots (film_hash, start_time, end_time, hidden_at) VALUES (?, ?, ?, ?)",
                (film_hash, float(start), float(end), now()))
            return int(cur.lastrowid)

    def unhide_ids(self, ids: list[int]) -> int:
        """Removes these marks in one write. Returns how many were removed."""
        with self._write() as conn:
            return sum(conn.execute("DELETE FROM hidden_shots WHERE id = ?", (int(i),)).rowcount for i in ids)

    def unhide(self, hidden_id: int) -> bool:
        with self._write() as conn:
            cur = conn.execute("DELETE FROM hidden_shots WHERE id = ?", (int(hidden_id),))
            return cur.rowcount > 0

    # --- collections ------------------------------------------------------------------

    def boards(self) -> list[dict]:
        """Collections, most recently changed first: count is the number of shots, links_count of external items,
        picked_count of shots and external items with a valid pick mark."""
        with self._read():
            return [dict(r) for r in self.conn.execute(
                "SELECT b.id, b.name, b.created_at, b.updated_at, COUNT(i.id) AS count, "
                "COALESCE(SUM(i.end_time - i.start_time), 0) AS seconds, "
                f"(SELECT COUNT(*) FROM board_links l WHERE l.board_id = b.id AND l.kind IN ({_KINDS_SQL})) "
                "AS links_count, "
                "(SELECT COUNT(*) FROM board_items x JOIN board_picks p ON p.src = 'item' AND p.item_id = x.id "
                f"WHERE x.board_id = b.id AND {PICK_OK}) + "
                "(SELECT COUNT(*) FROM board_links x JOIN board_picks p ON p.src = 'link' AND p.item_id = x.id "
                f"WHERE x.board_id = b.id AND x.kind IN ({_KINDS_SQL}) AND {PICK_OK}) AS picked_count "
                "FROM boards b LEFT JOIN board_items i ON i.board_id = b.id GROUP BY b.id "
                "ORDER BY b.updated_at DESC, b.created_at DESC, b.id")]

    def board(self, board_id: str) -> dict | None:
        with self._read():
            r = self.conn.execute("SELECT id, name, created_at, updated_at FROM boards WHERE id = ?",
                                  (board_id,)).fetchone()
        return dict(r) if r else None

    def board_count(self) -> int:
        with self._read():
            return int(self.conn.execute("SELECT COUNT(*) FROM boards").fetchone()[0])

    def create_board(self, name: str) -> dict:
        stamp = now()
        with self._write() as conn:
            for _ in range(20):
                bid = new_board_id()
                if conn.execute("SELECT 1 FROM boards WHERE id = ?", (bid,)).fetchone() is None:
                    break
            else:
                raise RuntimeError("could not find a free collection number")
            # Rows left by a deleted collection with the same id (dangling rows, _ORPHANS) are not
            # inherited by the new collection.
            self._drop_links(conn, bid)
            self._drop_story(conn, bid)
            conn.execute("INSERT INTO boards (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                         (bid, name, stamp, stamp))
        return {"id": bid, "name": name, "created_at": stamp, "updated_at": stamp}

    def rename_board(self, board_id: str, name: str) -> bool:
        with self._write() as conn:
            cur = conn.execute("UPDATE boards SET name = ?, updated_at = ? WHERE id = ?", (name, now(), board_id))
            return cur.rowcount > 0

    @staticmethod
    def _drop_links(conn: sqlite3.Connection, board_id: str) -> None:
        """External items of a collection and their pick marks."""
        conn.execute("DELETE FROM board_picks WHERE src = 'link' AND item_id IN "
                     "(SELECT id FROM board_links WHERE board_id = ?)", (board_id,))
        conn.execute("DELETE FROM board_links WHERE board_id = ?", (board_id,))

    @staticmethod
    def _drop_story(conn: sqlite3.Connection, board_id: str) -> None:
        """Storyboard texts of a collection."""
        conn.execute("DELETE FROM board_story WHERE board_id = ?", (board_id,))
        conn.execute("DELETE FROM board_lines WHERE board_id = ?", (board_id,))

    def delete_board(self, board_id: str) -> bool:
        with self._write() as conn:
            conn.execute("DELETE FROM board_notes WHERE item_id IN (SELECT id FROM board_items WHERE board_id = ?)",
                         (board_id,))
            conn.execute("DELETE FROM board_picks WHERE src = 'item' AND item_id IN "
                         "(SELECT id FROM board_items WHERE board_id = ?)", (board_id,))
            conn.execute("DELETE FROM board_items WHERE board_id = ?", (board_id,))
            self._drop_links(conn, board_id)
            self._drop_story(conn, board_id)
            cur = conn.execute("DELETE FROM boards WHERE id = ?", (board_id,))
            # Also any dangling rows of other collections (_ORPHANS).
            self._sweep(conn)
            return cur.rowcount > 0

    @staticmethod
    def _entries(conn: sqlite3.Connection, board_id: str) -> list[dict]:
        """entries without the lock: for reads and for writes that need the collection sequence in the same
        transaction."""
        items = [dict(r) for r in conn.execute(
            "SELECT x.*, COALESCE(n.note, '') AS note, EXISTS (SELECT 1 FROM board_picks p WHERE p.src = 'item' "
            f"AND p.item_id = x.id AND {PICK_OK}) AS picked FROM board_items x "
            "LEFT JOIN board_notes n ON n.item_id = x.id WHERE x.board_id = ? ORDER BY x.added_at, x.id",
            (board_id,))]
        links = [dict(r) for r in conn.execute(
            f"SELECT {_LINK_COLUMNS}, EXISTS (SELECT 1 FROM board_picks p WHERE p.src = 'link' AND p.item_id = x.id "
            f"AND {PICK_OK}) AS picked FROM board_links x WHERE board_id = ? AND kind IN ({_KINDS_SQL}) "
            "ORDER BY COALESCE(CAST(x.added_at AS TEXT), ''), id", (board_id,))]
        for r in links:
            r["note"] = text.clean(r["note"], sb.LINE_MAX)
        for r in (*items, *links):
            r["picked"] = bool(r["picked"])
        return board_order(items, links)

    def entries(self, board_id: str) -> list[dict]:
        """Everything in a collection, in the overall order (board_order): shots and external items. Each
        record has src (item or link), place (position, from 1), note (the caption or an empty string) and
        picked (whether a valid pick mark is set, PICK_OK). An external item of a kind the code does not
        know is not shown and takes no place. The caption of an external item is cleaned here (text.clean):
        items are grouped by it, and the group must match what goes into the response."""
        with self._read():
            return self._entries(self.conn, board_id)

    def items(self, board_id: str) -> list[dict]:
        """Shots of a collection, each with note (the caption or an empty string). Order: as added,
        except that items with the same caption stand together, where the caption first appeared.
        A shot added later to a script line (a replacement) goes to its line,
        not to the end of the collection. A collection without captions follows the order of addition
        exactly. place is the shot's position in the overall order with external items; without them it is
        its sequence number."""
        return [e for e in self.entries(board_id) if e["src"] == "item"]

    def links(self, board_id: str) -> list[dict]:
        """External items of a collection in the overall order, with place."""
        return [e for e in self.entries(board_id) if e["src"] == "link"]

    def link_count(self, board_id: str) -> int:
        with self._read():
            return int(self.conn.execute(
                f"SELECT COUNT(*) FROM board_links WHERE board_id = ? AND kind IN ({_KINDS_SQL})",
                (board_id,)).fetchone()[0])

    def link_row(self, board_id: str, link_id: int) -> dict | None:
        """The stored row of one external item of a known kind, by its id, or None."""
        with self._read():
            r = self.conn.execute(f"SELECT {_LINK_COLUMNS} FROM board_links WHERE board_id = ? AND id = ? "
                                  f"AND kind IN ({_KINDS_SQL})", (board_id, int(link_id))).fetchone()
        return dict(r) if r else None

    def link_by_key(self, board_id: str, kind: str, key: str) -> dict | None:
        with self._read():
            r = self.conn.execute(f"SELECT {_LINK_COLUMNS} FROM board_links WHERE board_id = ? AND kind = ? AND key = ?",
                                  (board_id, kind, key)).fetchone()
        return dict(r) if r else None

    def add_link(self, board_id: str, link: dict, note: str | None = None,
                 limit: int | None = None) -> tuple[int, bool] | None:
        """Adds an external item: link has kind, key, ref, url, title, source, year, start_time,
        end_time, thumb. The same key of the same kind is not added twice: for an existing item a
        non-empty note replaces the caption, None or an empty string leave it alone. Returns the item
        id and True if it is new; None means the collection already has limit external items. No
        collection: LookupError. Checks and the write are one transaction: two requests at once do not get
        around the limit, and nothing lands in a collection deleted in the middle of the call.
        A new item takes its place in its group by source (plan_source): archive clips, Internet Archive
        films, NASA videos, YouTube videos, Vimeo videos, photos. If that place is not the end of the group, the collection
        sequence is rewritten in the same transaction (_restamp); existing items do not move."""
        with self._write() as conn:
            conn.execute("BEGIN IMMEDIATE")      # reading the sequence and writing are one transaction
            if conn.execute("SELECT 1 FROM boards WHERE id = ?", (board_id,)).fetchone() is None:
                raise LookupError(board_id)
            r = conn.execute("SELECT id FROM board_links WHERE board_id = ? AND kind = ? AND key = ?",
                             (board_id, link["kind"], link["key"])).fetchone()
            stamp = now()
            if r is not None:
                if note:
                    conn.execute("UPDATE board_links SET note = ? WHERE id = ?", (note, int(r["id"])))
                return int(r["id"]), False
            if limit is not None and conn.execute(
                    f"SELECT COUNT(*) FROM board_links WHERE board_id = ? AND kind IN ({_KINDS_SQL})",
                    (board_id,)).fetchone()[0] >= limit:
                return None
            cur = conn.execute(
                "INSERT INTO board_links (board_id, kind, key, ref, url, title, source, year, start_time, end_time, "
                "thumb, note, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (board_id, link["kind"], link["key"], link.get("ref") or "", link["url"], link.get("title") or "",
                 link.get("source") or "", link.get("year"), link.get("start_time"), link.get("end_time"),
                 link.get("thumb") or "", note or "", stamp))
            link_id = int(cur.lastrowid)
            # SQLite may reuse an id: a pick mark left from another item does not pass to the new one.
            conn.execute("DELETE FROM board_picks WHERE src = 'link' AND item_id = ?", (link_id,))
            conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (stamp, board_id))
            entries = self._entries(conn, board_id)
            seq = plan_source(entries, link_id) if link["kind"] in LINK_KINDS else None
            seq = self._first_of_line(conn, board_id, seq or entries, "link", link_id) or seq
            if seq is not None:
                self._restamp(conn, board_id, seq)
            return link_id, True

    def set_link_note(self, board_id: str, link_id: int, note: str | None = None) -> bool:
        """Caption of an existing external item, by its id and in one transaction: a non-empty note
        replaces the caption, None or an empty string leave it alone. False means the collection no longer
        has this item (it was removed while the request ran); nothing is inserted."""
        with self._write() as conn:
            if note:
                cur = conn.execute("UPDATE board_links SET note = ? WHERE board_id = ? AND id = ?",
                                   (note, board_id, int(link_id)))
                return cur.rowcount > 0
            return conn.execute("SELECT 1 FROM board_links WHERE board_id = ? AND id = ?",
                                (board_id, int(link_id))).fetchone() is not None

    def retime_link(self, board_id: str, link_id: int, row: dict, note: str | None = None,
                    again: bool = False) -> bool:
        """A YouTube, Vimeo or NASA video or an Internet Archive film (kind row["kind"]) stored in the collection
        without times gets times: new key, url, start_time and end_time from row (links.from_video,
        links.from_vimeo, links.from_nasa, links.from_ia); place,
        pick mark and everything else stay. again: a row that already has times gets the new ones too. A non-empty
        note replaces the caption. One transaction. False means the row is gone, already has times (without again),
        or the same video with these times is already a separate row; then nothing changes."""
        kind = row.get("kind", "youtube")
        if kind not in ("youtube", "vimeo", "ia", "nasa"):
            return False
        with self._write() as conn:
            conn.execute("BEGIN IMMEDIATE")
            r = conn.execute("SELECT start_time, end_time FROM board_links WHERE board_id = ? AND id = ? AND kind = ?",
                             (board_id, int(link_id), kind)).fetchone()
            if r is None or (not again and (r["end_time"] is not None or r["start_time"] not in (None, 0, 0.0))):
                return False
            if conn.execute("SELECT 1 FROM board_links WHERE board_id = ? AND kind = ? AND key = ? AND id != ?",
                            (board_id, kind, row["key"], int(link_id))).fetchone() is not None:
                return False
            conn.execute("UPDATE board_links SET key = ?, url = ?, start_time = ?, end_time = ? WHERE id = ?",
                         (row["key"], row["url"], row.get("start_time"), row.get("end_time"), int(link_id)))
            if note:
                conn.execute("UPDATE board_links SET note = ? WHERE id = ?", (note, int(link_id)))
            conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (now(), board_id))
            return True

    def replace_photo(self, board_id: str, link_id: int, row: dict) -> str:
        """A photo link (kind photo) gets another page of the same photo (Library.link_photo):
        new key, url, title and source from row (links.from_photo); id, place (added_at), caption and
        pick mark stay. One transaction. Returns "ok"; "gone" if the row is missing or not a photo;
        "taken" if the same link is already in the collection as another row. Nothing changes unless "ok"."""
        if row.get("kind") != "photo":
            return "gone"
        with self._write() as conn:
            conn.execute("BEGIN IMMEDIATE")
            r = conn.execute("SELECT 1 FROM board_links WHERE board_id = ? AND id = ? AND kind = 'photo'",
                             (board_id, int(link_id))).fetchone()
            if r is None:
                return "gone"
            if conn.execute("SELECT 1 FROM board_links WHERE board_id = ? AND kind = 'photo' AND key = ? AND id != ?",
                            (board_id, row["key"], int(link_id))).fetchone() is not None:
                return "taken"
            conn.execute("UPDATE board_links SET key = ?, url = ?, title = ?, source = ? WHERE id = ?",
                         (row["key"], row["url"], row["title"], row["source"], int(link_id)))
            conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (now(), board_id))
            return "ok"

    def remove_link(self, board_id: str, link_id: int) -> bool:
        with self._write() as conn:
            cur = conn.execute("DELETE FROM board_links WHERE board_id = ? AND id = ?", (board_id, int(link_id)))
            removed = cur.rowcount > 0
            if removed:
                conn.execute("DELETE FROM board_picks WHERE src = 'link' AND item_id = ?", (int(link_id),))
                conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (now(), board_id))
            return removed

    def item_count(self, board_id: str) -> int:
        with self._read():
            return int(self.conn.execute("SELECT COUNT(*) FROM board_items WHERE board_id = ?",
                                         (board_id,)).fetchone()[0])

    def add_item(self, board_id: str, film_hash: str, fps: str, first_slot: int, end_slot: int,
                 start_time: float, end_time: float, title: str = "", year: int | None = None,
                 note: str | None = None, limit: int | None = None) -> tuple[int, bool] | None:
        """Adds a segment. The same segment of the same film is not added twice.
        note: the item caption; for an existing segment a non-empty caption replaces the old one,
        None or an empty string leave it alone. Returns the item id and True if it is new; None means the
        collection already has limit shots. No collection: LookupError. As in add_link, checks and the write are
        one transaction: two requests at once do not get around the limit, and nothing lands in a collection
        deleted in the middle of the call."""
        with self._write() as conn:
            conn.execute("BEGIN IMMEDIATE")      # the checks and the write are one transaction
            if conn.execute("SELECT 1 FROM boards WHERE id = ?", (board_id,)).fetchone() is None:
                raise LookupError(board_id)
            r = conn.execute("SELECT id FROM board_items WHERE board_id = ? AND film_hash = ? "
                             "AND first_slot = ? AND end_slot = ?",
                             (board_id, film_hash, int(first_slot), int(end_slot))).fetchone()
            if r is not None:
                if note:
                    conn.execute("INSERT OR REPLACE INTO board_notes (item_id, note) VALUES (?, ?)", (int(r["id"]), note))
                return int(r["id"]), False
            if limit is not None and conn.execute("SELECT COUNT(*) FROM board_items WHERE board_id = ?",
                                                  (board_id,)).fetchone()[0] >= limit:
                return None
            stamp = now()
            cur = conn.execute(
                "INSERT INTO board_items (board_id, film_hash, fps, first_slot, end_slot, start_time, end_time, "
                "title, year, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (board_id, film_hash, fps, int(first_slot), int(end_slot), float(start_time), float(end_time),
                 title or "", year, stamp))
            item_id = int(cur.lastrowid)
            # SQLite may reuse an id after the last item is deleted; a caption left on the deleted item
            # does not pass to the new one.
            conn.execute("DELETE FROM board_notes WHERE item_id = ?", (item_id,))
            # Same with the pick mark: it was on another shot.
            conn.execute("DELETE FROM board_picks WHERE src = 'item' AND item_id = ?", (item_id,))
            if note:
                conn.execute("INSERT INTO board_notes (item_id, note) VALUES (?, ?)", (item_id, note))
                seq = self._first_of_line(conn, board_id, self._entries(conn, board_id), "item", item_id)
                if seq is not None:
                    self._restamp(conn, board_id, seq)
            conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (stamp, board_id))
            return item_id, True

    def update_item(self, board_id: str, item_id: int, fps: str, first_slot: int, end_slot: int,
                    start_time: float, end_time: float, note: str | None = None) -> bool:
        """New edges for an existing item; its place in the collection stays. A non-empty note replaces
        the caption, None or an empty string leave it alone. False means the item is gone."""
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE board_items SET fps = ?, first_slot = ?, end_slot = ?, start_time = ?, end_time = ? "
                "WHERE board_id = ? AND id = ?",
                (fps, int(first_slot), int(end_slot), float(start_time), float(end_time), board_id, int(item_id)))
            if cur.rowcount <= 0:
                return False
            if note:
                conn.execute("INSERT OR REPLACE INTO board_notes (item_id, note) VALUES (?, ?)", (int(item_id), note))
            conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (now(), board_id))
            return True

    def remove_item(self, board_id: str, item_id: int) -> bool:
        with self._write() as conn:
            cur = conn.execute("DELETE FROM board_items WHERE board_id = ? AND id = ?", (board_id, int(item_id)))
            removed = cur.rowcount > 0
            if removed:
                conn.execute("DELETE FROM board_notes WHERE item_id = ?", (int(item_id),))
                conn.execute("DELETE FROM board_picks WHERE src = 'item' AND item_id = ?", (int(item_id),))
                conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (now(), board_id))
            return removed

    # --- pick marks -----------------------------------------------------------------------

    def set_pick(self, board_id: str, src: str, item_id: int, on: bool) -> bool | None:
        """Sets (on) or clears the pick mark on a shot (src item) or an external item (link) of a
        collection. The mark time is now(), but not earlier than the item's added_at: otherwise a mark on an
        item whose time was written with the clock ahead (after a server restart, a reorder) would not
        count. Returns whether the mark counts now; None means the collection has no such item."""
        table = {"item": "board_items", "link": "board_links"}[src]
        kind = f" AND kind IN ({_KINDS_SQL})" if src == "link" else ""
        with self._write() as conn:
            conn.execute("BEGIN IMMEDIATE")      # reading the item time and writing the mark are one transaction
            r = conn.execute(f"SELECT added_at FROM {table} WHERE board_id = ? AND id = ?{kind}",
                             (board_id, int(item_id))).fetchone()
            if r is None:
                return None
            at = r["added_at"]
            if on:
                stamp = now()
                if isinstance(at, str) and stamp < at:
                    stamp = at
                conn.execute("INSERT OR REPLACE INTO board_picks (src, item_id, picked_at) VALUES (?, ?, ?)",
                             (src, int(item_id), stamp))
            else:
                conn.execute("DELETE FROM board_picks WHERE src = ? AND item_id = ?", (src, int(item_id)))
            conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (now(), board_id))
            return bool(on and isinstance(at, str))

    # --- captions and manual order ---------------------------------------------------------------
    # The order of a collection comes from the time added (board_order); there is no separate
    # counter. Reordering and changing captions on the page compute a new sequence (plan_move, plan_note,
    # plan_rename) and write it in one transaction: every item of the collection gets a new time in
    # sequence order (_restamp). The schema does not change: the order lives in added_at alone. A collection
    # nobody reordered by hand is never rewritten.

    @staticmethod
    def _restamp(conn: sqlite3.Connection, board_id: str, seq: list[dict]) -> None:
        """Writes sequence seq: captions from the records and a new added_at for every item in order (series:
        one now() and microseconds inside its millisecond, so the time does not run ahead of the clock). Pick
        marks are kept: a valid one gets picked_at equal to its item's new added_at (rule PICK_OK: not
        earlier), and a mark that was already invalid (a dangling one) is deleted: otherwise the new
        time would bring it back to life on another item."""
        base, stamps = series(len(seq))
        for e, stamp in zip(seq, stamps):
            src, i = e["src"], int(e["id"])
            if src == "item":
                conn.execute("UPDATE board_items SET added_at = ? WHERE board_id = ? AND id = ?", (stamp, board_id, i))
                if e["note"]:
                    conn.execute("INSERT OR REPLACE INTO board_notes (item_id, note) VALUES (?, ?)", (i, e["note"]))
                else:
                    conn.execute("DELETE FROM board_notes WHERE item_id = ?", (i,))
            else:
                conn.execute("UPDATE board_links SET added_at = ?, note = ? WHERE board_id = ? AND id = ?",
                             (stamp, e["note"], board_id, i))
            if e["picked"]:
                conn.execute("UPDATE board_picks SET picked_at = ? WHERE src = ? AND item_id = ?", (stamp, src, i))
            else:
                conn.execute("DELETE FROM board_picks WHERE src = ? AND item_id = ?", (src, i))
        conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (base, board_id))

    def _replan(self, board_id: str, plan) -> bool:
        """New sequence plan(entries) and its write in one transaction: BEGIN IMMEDIATE before the read,
        otherwise SQLite reads the sequence outside the transaction and someone else could change the file
        between the read and the write. False means there is nothing to change (None). LookupError from plan
        (the item or group is gone) goes up, and nothing changes in the database."""
        with self._write() as conn:
            conn.execute("BEGIN IMMEDIATE")
            seq = plan(self._entries(conn, board_id))
            if seq is None:
                return False
            self._restamp(conn, board_id, seq)
            return True

    def move(self, board_id: str, src: str, ref, step: int) -> bool:
        """Moves "up" (step = -1) or "down" (+1): an item (src item, link; ref is its id) within its group
        or a group (src group; ref is its caption) among groups (plan_move). False means nowhere to move."""
        return self._replan(board_id, lambda entries: plan_move(entries, src, ref, step))

    def set_note(self, board_id: str, src: str, item_id: int, note: str) -> bool:
        """Caption of one item from the page; empty removes it (plan_note). False means it is the same."""
        def plan(entries):
            seq = plan_note(entries, src, int(item_id), note)
            return None if seq is None else self._first_of_line(self.conn, board_id, seq, src, int(item_id)) or seq
        return self._replan(board_id, plan)

    @staticmethod
    def _first_of_line(conn: sqlite3.Connection, board_id: str, entries: list[dict], src: str, item_id: int) -> list[dict] | None:
        """The sequence in which a storyboard line that had texts only keeps its place on the board when it gets its first
        item (src, item_id, already in entries with its caption). By itself the item would stand where it was added, usually
        at the end, and the line would go there with it. None means nothing to move."""
        key = sb.line_key(next((e["note"] for e in entries if e["src"] == src and e["id"] == item_id), ""))
        if not key or any(sb.line_key(e["note"]) == key and (e["src"], e["id"]) != (src, item_id) for e in entries):
            return None
        rows = [dict(r) for r in conn.execute(
            "SELECT line, data, part, pos FROM board_lines WHERE board_id = ? ORDER BY pos, line", (board_id,))]
        if not any(r["line"] == key and not sb.is_blank(sb.line_of(r["data"])) for r in rows):
            return None
        others = [e for e in entries if (e["src"], e["id"]) != (src, item_id)]
        seq = follow_lines(entries, [x["line"] for x in sb.compose(others, rows, 0)])
        return None if _same(seq, entries) else seq

    def rename_group(self, board_id: str, note: str, to: str, report: dict | None = None) -> bool:
        """Caption of a whole group at once (plan_rename). False means the caption is the same. Reserves of
        the same line follow: when group "X" gets a new non-empty caption "Y", group "X (reserve)" becomes
        "Y (reserve)", otherwise the reserves would stay a separate line on the board. If "Y (reserve)" is
        longer than storyboard.LINE_MAX: ReserveTooLong, nothing changes. Storyboard texts of the line (board_lines)
        follow the caption in the same transaction (_move_line). report (if given) gets kept: True when
        the groups merged and both lines had texts; the texts of the line merged into stay."""
        tail = sb.RESERVE_TAIL

        def plan(entries):
            seq = plan_rename(entries, note, to)
            if seq is None:
                return None
            reserve = note + tail
            if to and not note.endswith(tail) and not to.endswith(tail) and any(e["note"] == reserve for e in seq):
                if len(to + tail) > sb.LINE_MAX:
                    raise ReserveTooLong(sb.LINE_MAX - len(tail))
                seq = plan_rename(seq, reserve, to + tail) or seq
            kept = self._move_line(self.conn, board_id, note, to, seq)
            if report is not None:
                report["kept"] = kept
            return seq
        return self._replan(board_id, plan)

    @staticmethod
    def _move_line(conn: sqlite3.Connection, board_id: str, note: str, to: str, seq: list[dict]) -> bool:
        """Line texts after the caption of group note changes to to (seq is the new collection sequence). Same line
        ("X" and "X (reserve)") or an empty new caption: nothing. If other items still carry the old caption
        (the reserves "X (reserve)" went to a separate line "Z" while "X" stayed), the texts stay with the
        old line and the new one starts without texts. Otherwise the texts move to the new caption: if it has
        none of its own (or all fields are empty), they are moved; if it has its own (the groups merged), its
        own stay, the old ones are deleted, and the result is True (kept: the user is told so). Returns kept."""
        old, new = sb.line_key(note), sb.line_key(to)
        if not old or not new or old == new:
            return False
        row = conn.execute("SELECT data FROM board_lines WHERE board_id = ? AND line = ?", (board_id, old)).fetchone()
        if row is None or any(sb.line_key(e["note"]) == old for e in seq):
            return False
        mine = conn.execute("SELECT data FROM board_lines WHERE board_id = ? AND line = ?", (board_id, new)).fetchone()
        if mine is None:
            conn.execute("UPDATE board_lines SET line = ?, updated_at = ? WHERE board_id = ? AND line = ?",
                         (new, now(), board_id, old))
            return False
        kept = not sb.is_blank(sb.line_of(mine["data"])) and not sb.is_blank(sb.line_of(row["data"]))
        if sb.is_blank(sb.line_of(mine["data"])):
            conn.execute("UPDATE board_lines SET data = ?, updated_at = ? WHERE board_id = ? AND line = ?",
                         (row["data"], now(), board_id, new))
        conn.execute("DELETE FROM board_lines WHERE board_id = ? AND line = ?", (board_id, old))
        return kept

    # --- storyboard (server/storyboard.py) -------------------------------------------------------------

    def story(self, board_id: str) -> dict:
        """Storyboard texts as stored: passport and parts are JSON strings (or None), lines is
        [{line, data, part, pos}] by pos. Fields are checked in server/storyboard.py."""
        with self._read():
            r = self.conn.execute("SELECT passport, parts FROM board_story WHERE board_id = ?", (board_id,)).fetchone()
            lines = [dict(x) for x in self.conn.execute(
                "SELECT line, data, part, pos FROM board_lines WHERE board_id = ? ORDER BY pos, line", (board_id,))]
        # A line caption in the database is what save_story writes (line_key); any other one (anyone
        # could have put it there) matches no line of the collection and is not shown.
        return {"passport": r["passport"] if r else None, "parts": r["parts"] if r else None,
                "lines": [x for x in lines if isinstance(x["line"], str) and x["line"] and sb.line_key(x["line"]) == x["line"]]}

    def save_story(self, board_id: str, change: dict, report: dict | None = None) -> int:
        """Storyboard change in one transaction. change comes from storyboard.parse_patch: drop (captions of
        lines without material whose texts go; done first), passport (fields over the old ones), parts and
        part_lines (all parts anew; lines of these parts get their numbers, the others lose theirs), lines
        (caption and fields over the old ones; a new line goes to the end of the pos order), part (number from
        1 and fields of one part). No collection: LookupError; no part with that number: IndexError; a line
        from drop still has items, or the board has more than storyboard.MAX_LINES lines: StoryError; in all
        these cases nothing changes. An empty change writes nothing. Returns how many lines were removed.
        report (if given, an edit on the page) gets undo: the number of this step for undo_story."""
        with self._write() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM boards WHERE id = ?", (board_id,)).fetchone() is None:
                raise LookupError(board_id)
            before = self._story_state(conn, board_id) if report is not None else None
            stamp = now()
            dropped = 0
            if change.get("drop"):
                used = {sb.line_key(e["note"]) for e in self._entries(conn, board_id)}
                for key in change["drop"]:
                    if key in used:
                        raise sb.StoryError(f"line “{key[:60]}” still has items in the collection; clear its texts instead")
                    dropped += conn.execute("DELETE FROM board_lines WHERE board_id = ? AND line = ?", (board_id, key)).rowcount
            r = conn.execute("SELECT passport, parts FROM board_story WHERE board_id = ?", (board_id,)).fetchone()
            passport = sb.clean_passport(sb.load(r["passport"], dict), strict=False) if r else {}
            parts = [sb.clean_part(p, 0, strict=False)[0] for p in sb.load(r["parts"], list)][:sb.MAX_PARTS] if r else []
            touched = False
            if change.get("passport"):
                passport.update(change["passport"])
                touched = True
            if change.get("parts") is not None:
                parts = list(change["parts"])
                touched = True
            if change.get("part") is not None:
                n, fields = change["part"]
                if not 1 <= n <= len(parts):
                    raise IndexError(n)
                parts[n - 1] = {**parts[n - 1], **fields}
                touched = True
            if touched:
                conn.execute("INSERT INTO board_story (board_id, passport, parts, updated_at) VALUES (?, ?, ?, ?) "
                             "ON CONFLICT (board_id) DO UPDATE SET passport = excluded.passport, parts = excluded.parts, "
                             "updated_at = excluded.updated_at",
                             (board_id, sb.dump({k: v for k, v in passport.items() if v}),
                              sb.dump([{k: v for k, v in p.items() if v} for p in parts]), stamp))
            top = conn.execute("SELECT MAX(pos) FROM board_lines WHERE board_id = ?", (board_id,)).fetchone()[0]
            pos = top if isinstance(top, int) and not isinstance(top, bool) else 0

            def upsert(key: str, fields: dict | None = None, part: int | None = None, set_part: bool = False) -> None:
                nonlocal pos
                row = conn.execute("SELECT data FROM board_lines WHERE board_id = ? AND line = ?", (board_id, key)).fetchone()
                if row is None:
                    pos += 1
                    conn.execute("INSERT INTO board_lines (board_id, line, data, part, pos, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                                 (board_id, key, sb.dump({k: v for k, v in (fields or {}).items() if v}),
                                  part if set_part else None, pos, stamp))
                    return
                if fields:
                    data = {k: v for k, v in {**sb.line_of(row["data"]), **fields}.items() if v}
                    conn.execute("UPDATE board_lines SET data = ?, updated_at = ? WHERE board_id = ? AND line = ?",
                                 (sb.dump(data), stamp, board_id, key))
                if set_part:
                    conn.execute("UPDATE board_lines SET part = ? WHERE board_id = ? AND line = ?", (part, board_id, key))

            if change.get("part_lines") is not None:
                conn.execute("UPDATE board_lines SET part = NULL WHERE board_id = ?", (board_id,))
                for n, keys in enumerate(change["part_lines"], 1):
                    for key in keys:
                        upsert(key, part=n, set_part=True)
            for key, fields in change.get("lines") or ():
                upsert(key, fields)
            if conn.execute("SELECT COUNT(*) FROM board_lines WHERE board_id = ?", (board_id,)).fetchone()[0] > sb.MAX_LINES:
                raise sb.StoryError(f"a board holds up to {sb.MAX_LINES} lines; remove lines sent by mistake first")
            if touched or change.get("lines") or change.get("part_lines") or dropped:
                conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (stamp, board_id))
            if before is not None:
                report["undo"] = self._step(conn, board_id, before)
            return dropped

    # --- a storyboard by hand (storyboard.Draft) and its Undo ---

    def edit_story(self, board_id: str, edit: dict) -> dict:
        """One step of an edit by hand (storyboard.parse_edit) in one transaction: the board as a storyboard.Draft, the step,
        and the whole board back: the parts, a row for every line with its part and place (pos), captions of the items, and
        after a step that moves something (storyboard.MOVES), the collection sequence in the order of the lines (follow_lines). Returns undo (the number of the step for undo_story,
        None when nothing changed) and lines (captions of the lines it added or renamed). No collection: LookupError; a line, part or
        item that is no longer there: StoryGone; a limit: StoryError; in all these cases nothing changes."""
        with self._write() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM boards WHERE id = ?", (board_id,)).fetchone() is None:
                raise LookupError(board_id)
            before = self._story_state(conn, board_id)
            entries = self._entries(conn, board_id)
            story, rows = before["story"], [dict(zip(("line", "data", "part", "pos"), r)) for r in before["lines"]]
            draft = sb.Draft(entries, [r for r in rows if sb.line_key(r["line"]) == r["line"]],
                             sb.parts_of(story[1]) if story else [])
            draft.apply(edit)
            seq = entries
            if edit["op"] == "item":
                at = next((e for e in entries if e["src"] == edit["src"] and e["id"] == edit["id"]), None)
                if at is None:
                    raise sb.StoryGone(edit["id"])
                if sb.line_key(at["note"]) != edit["line"]:      # a reserve of the same line stays one
                    seq = plan_note(entries, edit["src"], edit["id"], edit["line"])
            elif draft.notes:
                seq = [{**e, "note": draft.notes.get(sb.line_key(e["note"]), e["note"])} for e in entries]
            draft.keep_words({sb.line_key(e["note"]) for e in seq})
            stamp = now()
            conn.execute("INSERT INTO board_story (board_id, parts, updated_at) VALUES (?, ?, ?) ON CONFLICT (board_id) "
                         "DO UPDATE SET parts = excluded.parts, updated_at = excluded.updated_at",
                         (board_id, sb.dump([{k: v for k, v in p.items() if v} for p in draft.parts]), stamp))
            conn.execute("DELETE FROM board_lines WHERE board_id = ?", (board_id,))
            lines = [(key, n) for n, keys in enumerate(draft.lines) for key in keys]
            conn.executemany("INSERT INTO board_lines (board_id, line, data, part, pos, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                             [(board_id, key, sb.dump({k: v for k, v in draft.data[key].items() if v}), n or None, pos, stamp)
                              for pos, (key, n) in enumerate(lines, 1)])
            if edit["op"] in sb.MOVES:
                seq = follow_lines(seq, draft.order())
            if not _same(seq, entries):
                self._restamp(conn, board_id, seq)
            conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (stamp, board_id))
            return {"undo": self._step(conn, board_id, before), "lines": draft.added}

    def _story_state(self, conn: sqlite3.Connection, board_id: str) -> dict:
        """What a storyboard step can change, as stored: the passport and parts (None without a row), the line rows, and the
        captions and order of the items."""
        r = conn.execute("SELECT passport, parts FROM board_story WHERE board_id = ?", (board_id,)).fetchone()
        return {"story": tuple(r) if r else None,
                "lines": [tuple(x) for x in conn.execute(
                    "SELECT line, data, part, pos FROM board_lines WHERE board_id = ? ORDER BY pos, line", (board_id,))],
                "items": [(e["src"], e["id"], e["note"]) for e in self._entries(conn, board_id)]}

    def _step(self, conn: sqlite3.Connection, board_id: str, before: dict) -> str | None:
        """Keeps what a storyboard step changed, for Undo: one last step for a collection, in memory only, for the
        STEPS_KEPT collections edited last. Returns its number, or None when the step changed nothing."""
        after = self._story_state(conn, board_id)
        changed = [k for k in before if before[k] != after[k]]
        if not changed:
            return None
        step = {"id": secrets.token_hex(8), "before": {k: before[k] for k in changed}, "after": {k: after[k] for k in changed}}
        self._steps.pop(board_id, None)
        self._steps[board_id] = step
        while len(self._steps) > STEPS_KEPT:
            self._steps.pop(next(iter(self._steps)))
        return step["id"]

    def undo_story(self, board_id: str, step_id: str) -> None:
        """Takes back the last storyboard step of a collection. Only what the step changed comes back, so a shot or a mark added
        since stays. StoryGone: not the last step any more (or the server was restarted), or what it changed was changed
        again; then nothing changes."""
        with self._write() as conn:
            conn.execute("BEGIN IMMEDIATE")
            step = self._steps.get(board_id)
            now_ = self._story_state(conn, board_id)
            if step is None or step["id"] != step_id or any(now_[k] != v for k, v in step["after"].items()):
                raise sb.StoryGone(step_id)
            back, stamp = step["before"], now()
            if "story" in back:
                conn.execute("DELETE FROM board_story WHERE board_id = ?", (board_id,))
                if back["story"] is not None:
                    conn.execute("INSERT INTO board_story (board_id, passport, parts, updated_at) VALUES (?, ?, ?, ?)",
                                 (board_id, *back["story"], stamp))
            if "lines" in back:
                conn.execute("DELETE FROM board_lines WHERE board_id = ?", (board_id,))
                conn.executemany("INSERT INTO board_lines (board_id, line, data, part, pos, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                                 [(board_id, *row, stamp) for row in back["lines"]])
            if "items" in back:
                here = {(e["src"], e["id"]): e for e in self._entries(conn, board_id)}
                self._restamp(conn, board_id, [{**here[src, i], "note": note} for src, i, note in back["items"]])
            conn.execute("UPDATE boards SET updated_at = ? WHERE id = ?", (stamp, board_id))
            self._steps.pop(board_id, None)

    def boards_with(self, film_hash: str, first_slot: int, end_slot: int) -> dict[str, int]:
        """Collections that hold exactly this segment: collection -> item id."""
        with self._read():
            return {r["board_id"]: int(r["id"]) for r in self.conn.execute(
                "SELECT board_id, id FROM board_items WHERE film_hash = ? AND first_slot = ? AND end_slot = ?",
                (film_hash, int(first_slot), int(end_slot)))}

    def boards_with_link(self, kind: str, key: str) -> dict[str, int]:
        """Collections that hold this external item: collection -> link id."""
        with self._read():
            return {r["board_id"]: int(r["id"]) for r in self.conn.execute(
                "SELECT board_id, id FROM board_links WHERE kind = ? AND key = ?", (kind, key))}

    def first_items(self, board_ids: list[str]) -> dict[str, dict]:
        """First item of each collection: the cover is drawn from it."""
        out: dict[str, dict] = {}
        with self._read():
            for bid in board_ids:
                r = self.conn.execute("SELECT * FROM board_items WHERE board_id = ? ORDER BY added_at, id LIMIT 1",
                                      (bid,)).fetchone()
                if r is not None:
                    out[bid] = dict(r)
        return out

    def close(self) -> None:
        self.conn.close()
