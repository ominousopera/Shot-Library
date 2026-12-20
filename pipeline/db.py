"""library.db: the index the pipeline generates and can rebuild.

The films table is filled by the prepare command (inspection and proxy), the shots table by
cut. A film's shots are replaced as a whole on every new cut.

Burned-in subtitles and watermarks (the subs command): a shot has has_subs and subs_box, a film
has has_watermark, watermark and subs_info. A film also has kind and era from films.csv, the real
frame rate real_fps, the repeat phase cadence_phase and the detection details cadence_json.
connect() adds the columns a database lacks (ADDED_FILM_COLUMNS, ADDED_SHOT_COLUMNS) without touching its data.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS films (
    id                  INTEGER PRIMARY KEY,
    file_hash           TEXT NOT NULL UNIQUE,
    source_type         TEXT NOT NULL DEFAULT 'local',
    path                TEXT,
    title               TEXT,
    year                INTEGER,
    director            TEXT,
    rights              TEXT,
    attribution         TEXT,
    file_size           INTEGER,
    file_mtime_ns       INTEGER,
    hash_checked_at     TEXT,
    duration            REAL,
    video_start         REAL,
    width               INTEGER,
    height              INTEGER,
    sar                 TEXT,
    dar                 TEXT,
    fps                 TEXT,
    fps_declared        TEXT,
    fps_avg             REAL,
    frame_count         INTEGER,
    is_vfr              INTEGER,
    vfr_kind            TEXT,
    codec               TEXT,
    profile             TEXT,
    pix_fmt             TEXT,
    bit_depth           INTEGER,
    bit_rate            INTEGER,
    is_hdr              INTEGER,
    field_order         TEXT,
    interlaced          INTEGER,
    premiere_compatible INTEGER,
    premiere_note       TEXT,
    crop                TEXT,
    timing              TEXT,
    flags               TEXT,
    probe_json          TEXT,
    proxy_path          TEXT,
    proxy_size          INTEGER,
    proxy_seconds       REAL,
    proxy_time_check    TEXT,
    processed_at        TEXT,
    last_checked_at     TEXT,
    is_available        INTEGER NOT NULL DEFAULT 1,
    error               TEXT
);

-- Shot time in film seconds (frame timestamps), frames on the films.fps grid.
-- The end is not part of the shot: end_time and end_frame equal the start of the next shot.
-- first_index is the sequence number of the shot's first frame in the proxy stream, frame_count the number of its
--   frames.
-- is_black = 1: a black gap between shots (a fade), not a shot.
-- is_transition = 1: a dissolve between shots (transition frames from TransNetV2), not a shot.
-- cut_source: where the boundary at the start of the record came from: start (start of the film), adaptive,
--   transnet, both (both detectors), black (edge of a black gap), transition
--   (edge of a dissolve), vec_cut and vec_dissolve (a cut and a dissolve edge found
--   by the second check on frame vectors, the recut command), fix_dissolve (edge of frames
--   moved out by the second pass on saved data, pipeline/repair.py).
-- tn_score: for a shot, the highest TransNetV2 cut probability (single) within two
--   frames of its start; for a dissolve, the highest transition probability (many) inside it.
CREATE TABLE IF NOT EXISTS shots (
    id          INTEGER PRIMARY KEY,
    film_id     INTEGER NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    shot_no     INTEGER NOT NULL,
    start_time  REAL NOT NULL,
    end_time    REAL NOT NULL,
    start_frame INTEGER NOT NULL,
    end_frame   INTEGER NOT NULL,
    first_index INTEGER NOT NULL,
    frame_count INTEGER NOT NULL,
    cut_score   REAL,
    thumb_paths TEXT,
    is_black    INTEGER NOT NULL DEFAULT 0,
    is_transition INTEGER NOT NULL DEFAULT 0,
    cut_source  TEXT,
    tn_score    REAL,
    UNIQUE (film_id, shot_no)
);
"""

# Columns that connect() adds with ALTER TABLE when the table lacks them. They aren't in SCHEMA, so a new database
# gets them the same way.
# has_subs = 1: the shot has burned-in subtitles. subs_box: where they are, [x, y, w, h] as fractions of the full
#   frame (with bars), origin at the top left; the union of the shot's subtitle lines.
#   A new cut resets both fields; the subs command sets them again (recut does it itself).
ADDED_SHOT_COLUMNS = {"has_subs": "INTEGER NOT NULL DEFAULT 0", "subs_box": "TEXT"}
ADDED_FILM_COLUMNS = {
    "detector_params": "TEXT",  # parameters the current cut was made with
    "shots_info": "TEXT",  # cut summary: number of shots, run time
    "shots_at": "TEXT",
    # Watermark: has_watermark 1 or 0 (NULL until the subs command has run),
    # watermark is a list of marks [{"box": [x, y, w, h], "text": ..., "share": ...}]
    # as fractions of the full frame. Shots are not flagged because of a watermark.
    "has_watermark": "INTEGER",
    "watermark": "TEXT",
    # The film's subtitle summary: whether there are any, share of shots, where on the frame they are.
    "subs_info": "TEXT",
    # Catalog (films.csv): film type (chronicle, visual, documentary, fiction)
    # and era on screen (decades separated by spaces, "1960 1970").
    "kind": "TEXT",
    "era": "TEXT",
    # Real frame rate from the picture (server/cadence.py, prepare step): a fraction like 25/1 and the repeat
    # phase, if the file is recorded at a higher rate than the real one; otherwise empty. cadence_json:
    # detection details (verdict repeats, none or unclear); empty means not detected yet.
    "real_fps": "TEXT",
    "cadence_phase": "REAL",
    "cadence_json": "TEXT",
}

FILM_COLUMNS = {
    "file_hash", "source_type", "path", "title", "year", "director", "rights",
    "attribution", "file_size", "file_mtime_ns", "hash_checked_at", "duration",
    "video_start", "width", "height", "sar", "dar", "fps", "fps_declared", "fps_avg",
    "frame_count", "is_vfr", "vfr_kind", "codec", "profile", "pix_fmt", "bit_depth",
    "bit_rate", "is_hdr", "field_order", "interlaced", "premiere_compatible",
    "premiere_note", "crop", "timing", "flags", "probe_json", "proxy_path", "proxy_size",
    "proxy_seconds", "proxy_time_check", "processed_at", "last_checked_at",
    "is_available", "error", *ADDED_FILM_COLUMNS,
}


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    have = {r["name"] for r in conn.execute("PRAGMA table_info(films)")}
    for col, kind in ADDED_FILM_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE films ADD COLUMN {col} {kind}")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(shots)")}
    for col, kind in ADDED_SHOT_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE shots ADD COLUMN {col} {kind}")
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
    return conn


def get_film(conn: sqlite3.Connection, file_hash: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM films WHERE file_hash = ?", (file_hash,)).fetchone()


def upsert_film(conn: sqlite3.Connection, file_hash: str, **fields) -> None:
    """Updates only the given fields. Column names come from an allowlist."""
    unknown = set(fields) - FILM_COLUMNS
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    fields = {"file_hash": file_hash, **fields}
    cols = list(fields)
    placeholders = ", ".join("?" for _ in cols)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "file_hash")
    sql = f"INSERT INTO films ({', '.join(cols)}) VALUES ({placeholders})"
    sql += f" ON CONFLICT(file_hash) DO UPDATE SET {updates}" if updates else " ON CONFLICT DO NOTHING"
    conn.execute(sql, [fields[c] for c in cols])
    conn.commit()


SHOT_COLUMNS = ("shot_no", "start_time", "end_time", "start_frame", "end_frame",
                "first_index", "frame_count", "cut_score", "thumb_paths", "is_black",
                "is_transition", "cut_source", "tn_score")


def replace_shots(conn: sqlite3.Connection, file_hash: str, shots: list[dict], **film_fields) -> None:
    """Replaces all of a film's shots and updates the film's fields in one transaction:
    on failure the previous cut stays whole. The cut time shots_at is set even without an explicit value
    (recut): from it the server sees that the index was built before the current shots (index_behind)."""
    film = get_film(conn, file_hash)
    if film is None:
        raise ValueError(f"film {file_hash[:8]} is not in the database")
    film_fields.setdefault("shots_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    unknown = set(film_fields) - FILM_COLUMNS
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    with conn:
        conn.execute("DELETE FROM shots WHERE film_id = ?", (film["id"],))
        conn.executemany(
            f"INSERT INTO shots (film_id, {', '.join(SHOT_COLUMNS)}) "
            f"VALUES (?, {', '.join('?' for _ in SHOT_COLUMNS)})",
            [(film["id"], *(s[c] for c in SHOT_COLUMNS)) for s in shots],
        )
        sets = ", ".join(f"{c} = ?" for c in film_fields)
        conn.execute(f"UPDATE films SET {sets} WHERE id = ?", (*film_fields.values(), film["id"]))


def get_shots(conn: sqlite3.Connection, file_hash: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT s.* FROM shots s JOIN films f ON f.id = s.film_id "
        "WHERE f.file_hash = ? ORDER BY s.shot_no", (file_hash,)).fetchall()


def save_text_results(conn: sqlite3.Connection, file_hash: str,
                      shot_flags: dict[int, tuple[bool, str | None]], watermark: str,
                      subs_info: str) -> None:
    """Result of the subs command in one transaction: flags of all the film's shots (shots not in
    shot_flags are reset) and the watermark with the summary on the film."""
    film = get_film(conn, file_hash)
    if film is None:
        raise ValueError(f"film {file_hash[:8]} is not in the database")
    has_wm = int(bool(json.loads(watermark)))
    with conn:
        conn.execute("UPDATE shots SET has_subs = 0, subs_box = NULL WHERE film_id = ?", (film["id"],))
        conn.executemany(
            "UPDATE shots SET has_subs = ?, subs_box = ? WHERE film_id = ? AND shot_no = ?",
            [(int(v[0]), v[1], film["id"], no) for no, v in shot_flags.items()])
        conn.execute("UPDATE films SET has_watermark = ?, watermark = ?, subs_info = ? WHERE id = ?",
                     (has_wm, watermark, subs_info, film["id"]))
