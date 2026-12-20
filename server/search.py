"""Search over the index: cosine similarity by brute force.

The index (data/<index_dir> of the chosen model, built by pipeline/index.py) is opened read-only.
Vector matrices are read through a memory map. The query vector and the index vectors
are normalized, so similarity equals the dot product.

Selection order: score all shots -> order adjustments ("these first", captions lower)
-> filters as a mask (before picking the best, otherwise a results page would come out half empty) ->
best by score -> mixing films (shots of one film do not come in a row; the extra ones
move lower but stay) -> near-duplicates lower (defer_dups). Filter parameters are parsed in server/filters.py.

Scoring all shots is done in Index.scores() alone: the rest of the code only gets the scores, so another way
of scoring changes only that method.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import numpy as np

from . import models

INDEX_VERSION = 4  # index layout; an index of another version is refused. It holds the dialogue score per shot,
# original file details for export and the facts for filters: film kind and era, channel mark, dialogue
# subtitles, frame aspect, real frame rate; per shot black-and-white, narrow frame, subtitles, motion; attrs.npy
INDEX_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- Original file for export (server/export.py): path relative to the films folder, file size and
-- modification time at processing, video_start and video_end: timestamp of the first frame
-- and end of the last one (film time, s), format_start: container start (s), has_audio: the file has sound.
-- director, rights, attribution: from the film catalog for the shot page (optional: may be empty).
CREATE TABLE films (
    id INTEGER PRIMARY KEY, file_hash TEXT NOT NULL UNIQUE, title TEXT, year INTEGER,
    duration REAL, fps TEXT, width INTEGER, height INTEGER,
    path TEXT, file_size INTEGER, file_mtime_ns INTEGER, video_start REAL, video_end REAL,
    format_start REAL NOT NULL DEFAULT 0, has_audio INTEGER NOT NULL DEFAULT 0,
    director TEXT, rights TEXT, attribution TEXT,
    kind TEXT, era TEXT, has_watermark INTEGER NOT NULL DEFAULT 0, subs_kind TEXT, aspect REAL,
    real_fps TEXT, cadence_phase REAL
);
-- kind: chronicle, visual, documentary, fiction (film catalog); era: decades on screen, separated by spaces.
-- has_watermark: the channel mark was painted over before the vectors (pipeline/embed.py, channel_marks).
-- subs_kind: replies (dialogue subtitles), captions (the film's own titles) or empty.
-- aspect: frame width to height after cropping the borders, taking the pixel shape into account.
-- real_fps, cadence_phase: real frame rate and phase of repeated frames (server/cadence.py), empty: no repeats.
-- row: row number in vectors.npy. shot_id: shot id in library.db at build time.
-- frame_lo..frame_hi: rows of frames.npy with the shot's frames, frame_times: their time in the film, s.
-- dialog_score: closeness to descriptions of conversation minus closeness to cutaways (pipeline/dialog.py),
-- is_dialog: the score is above the [dialog] threshold from settings.toml at build time.
CREATE TABLE shots (
    row INTEGER PRIMARY KEY, shot_id INTEGER NOT NULL, film_id INTEGER NOT NULL REFERENCES films(id),
    shot_no INTEGER NOT NULL, start_time REAL NOT NULL, end_time REAL NOT NULL,
    start_frame INTEGER NOT NULL, end_frame INTEGER NOT NULL, first_index INTEGER NOT NULL,
    frame_count INTEGER NOT NULL, thumb_paths TEXT, frame_lo INTEGER NOT NULL,
    frame_hi INTEGER NOT NULL, frame_times TEXT NOT NULL,
    dialog_score REAL NOT NULL DEFAULT 0, is_dialog INTEGER NOT NULL DEFAULT 0,
    is_bw INTEGER NOT NULL DEFAULT 0, narrow INTEGER NOT NULL DEFAULT 0,
    has_subs INTEGER NOT NULL DEFAULT 0, motion REAL, inner_jump REAL, brightness REAL,
    mean_norm REAL, defect REAL, detail REAL, black_share REAL
);
-- is_bw: the middle preview is black-and-white; narrow: a narrow frame with side borders inside a wide one;
-- has_subs: dialogue subtitles (only in films with subs_kind = replies); motion: median brightness change
-- between neighbouring frames (no filter uses it). inner_jump: jump of the average grey 16×9 copy
-- between parts of the shot, 0–255 (pipeline/facts.py), empty for shots shorter than 12 frames; in an index
-- without the column the "jump inside lower" rule doesn't apply.
-- brightness: average brightness of the shot's frames, 0–255 (pipeline/facts.py), empty if the statistics are
-- shorter than the shot; in an index without the column the "near-black lower" rule doesn't apply.
-- mean_norm: length of the mean of the shot's normalized frame vectors (below 1 if the frames differ);
-- written by pipeline/defect.py, the server doesn't read it.
-- defect: probability of a hard defect by the project's own model (pipeline/defect.py), empty without the model.
-- The column is optional: without it the "defect model score" rule doesn't apply.
-- detail: shot detail from the preview, 0–20 (pipeline/facts.py, detail), empty if there is no preview; in an
-- index without the column the "blank frames lower" rule doesn't apply.
-- black_share: share of the shot's previews that is dark and without detail, 0–1, the mean over its previews
-- (pipeline/facts.py, black_share), empty if there is no preview; in an index without the column the "near-black
-- lower" rule goes by brightness alone.
-- Frame attribute scores are in attrs.npy,
-- float16 [shots, attributes], column order and thresholds in meta under the key attrs.
"""
# Indexes on the shot table: a shot by number, a film's shots in order, the shot at a position.
# Without them every such query would scan all rows. The pipeline creates them when it builds the index
# (INDEX_SCHEMA), and the server adds any that are missing when it opens an index (ensure_indexes).
SHOT_INDEXES = (
    ("shots_film_no", "CREATE INDEX IF NOT EXISTS shots_film_no ON shots (film_id, shot_no)"),
    ("shots_film_frame", "CREATE INDEX IF NOT EXISTS shots_film_frame ON shots (film_id, start_frame)"),
    ("shots_film_time", "CREATE INDEX IF NOT EXISTS shots_film_time ON shots (film_id, start_time)"),
)
INDEX_SCHEMA += "".join(f"{sql};\n" for _, sql in SHOT_INDEXES)
# Similarity is computed in chunks of this many vector rows: the temporary float32 copy is 12 MB (768-dim vectors)
# instead of a copy of the whole matrix. The chunk is a multiple of 1024: with small or uneven chunks BLAS
# splits rows into blocks differently, scores differ in the last bit, and the results could swap equal
# shots.
CHUNK = 4096


def open_readonly(db: Path, **kwargs) -> sqlite3.Connection:
    """Opens an SQLite file read-only. The path goes into a file: URI percent-encoded: SQLite reads "?" and "#"
    there as the start of the query and the fragment and decodes %XX, so a data folder named "data #2" or
    "what?" would otherwise open another file, for writing and with an empty one created next to the folder."""
    return sqlite3.connect("file:" + urllib.parse.quote(str(db)) + "?mode=ro", uri=True, **kwargs)


def ensure_indexes(db: Path) -> bool:
    """Adds the missing shot table indexes to an existing index.db. Table data and vector files
    do not change and no rebuild is needed; even for a large library this takes a fraction of a second.
    If the index folder is not writable, search works without them, only collections and film strips
    open more slowly. Returns True if the indexes exist."""
    log = logging.getLogger("server.search")
    try:
        conn = open_readonly(db)
        try:
            have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        finally:
            conn.close()
        if all(name in have for name, _ in SHOT_INDEXES):
            return True
        conn = sqlite3.connect(db, timeout=5)
        try:
            with conn:
                for _, sql in SHOT_INDEXES:
                    conn.execute(sql)
        finally:
            conn.close()
        log.info("added shot table indexes to %s", db)
        return True
    except sqlite3.Error as e:
        log.warning("could not add indexes to %s (%s): search works, collections and film pages "
                    "open more slowly", db, e)
        return False


# The folder of a film that lies right in the films folder. No real folder can have this name.
NO_FOLDER = "/"


def folder_of(path: str | None) -> str:
    """The folder a film is in: the first part of its path inside the films folder, as written on the disk.
    NO_FOLDER for a film right in the films folder. The rest of the path stays on the server."""
    parts = PurePosixPath(path or "").parts
    return parts[0] if len(parts) > 1 else NO_FOLDER


def folder_key(name: str) -> str:
    """A folder name as it is compared: macOS takes "Clips" and "clips" for one folder, and stores an accented
    letter as one character or two."""
    return unicodedata.normalize("NFC", name).casefold()


class IndexUnavailable(RuntimeError):
    """The index cannot be used: it is missing, damaged or built with another model."""


class IndexMissing(IndexUnavailable):
    """There is no index.db for the chosen model. other: an index of another model lies next to it, so the
    settings point at the wrong model rather than at a library that isn't built yet."""

    def __init__(self, text: str, other: bool):
        super().__init__(text)
        self.other = other


@dataclass
class Hit:
    row: int
    score: float
    time: float | None = None  # time of the frame (s) where the shot best matched the query


@dataclass
class Filters:
    """What to remove from the results. An empty field: the filter is off. exclude_rows: shots hidden with
    the Hide shot button, the shot itself in "similar" and the shots marked "more like this" or "less like this";
    this is not a filter and is not counted as removed."""
    films: set[str] | None = None  # film hashes (or their prefixes), None: all
    not_films: set[str] | None = None  # film hashes (or their prefixes) to remove
    not_folders: set[str] | None = None  # folders to remove, as folder_key writes them
    types: set[str] | None = None      # what the film is (music video, trailer), words from the film catalog
    min_duration: float | None = None
    max_duration: float | None = None
    exclude_rows: set[int] = field(default_factory=set)
    year: tuple[int | None, int | None] | None = None  # film year from and to, both ends inclusive
    eras: set[int] | None = None       # decades on screen: 1960, 1970...
    kinds: set[str] | None = None      # chronicle, visual, documentary, fiction
    rights: set[str] | None = None     # codes from the film catalog, unknown: rights not given
    countries: set[str] | None = None  # country of filming: codes (US, DE), mixed, unknown; one match is enough
    res: str | None = None             # hd or 4k: at least
    mark: int | None = None            # channel mark: 0 hide, 1 only such shots
    color: str | None = None           # bw or color
    aspect: str | None = None          # narrow or wide
    has: set[str] = field(default_factory=set)  # frame features: only these
    no: set[str] = field(default_factory=set)   # frame features: hide these (subs too)


@dataclass
class Order:
    """How to order the results. Removes nothing."""
    prefer: set[str] = field(default_factory=set)  # "these first"
    mix: bool = True        # mix films: at most mix_cap shots of one film in a window of mix_window
    titles: bool = True     # captions and credits lower (adjustment by the text feature)
    dark: bool = True       # near-black shots lower ([order] dark_weight); not for a query about night or darkness
    flat: bool = True       # blank frames lower ([order] flat_weight); not for "similar" to a blank shot
    dups: bool = True       # near-duplicates lower ([order] dup_level, dup_gap); text search with films mixed, no per_film
    per_film: int | None = None  # at most this many shots of one film per page (hard limit, the rest move lower)


@dataclass(frozen=True)
class OrderSettings:
    """The [order] section of settings.toml."""
    mix_window: int = 12      # window of consecutive places
    mix_cap: int = 3          # this many shots of one film per window
    mix_margin: float = 0.005  # a shot gives its place to another film if that one is worse by no more than this
    # The first places of the results (two grid rows) are mixed harder: a film gets at most head_cap of them,
    # and it gives way to another film if that one is worse by no more than head_margin. Shots do not
    # disappear, they go right after the first places. head_places = 0 turns this off.
    head_places: int = 10
    head_cap: int = 2
    head_margin: float = 0.0145
    prefer_weight: float = 0.008   # "these first": bonus per standard deviation of the feature
    titles_default: bool = True    # captions lower by default
    titles_weight: float = 0.004   # captions lower: penalty per standard deviation of "text" above the threshold
    # Fragments lower: a shot shorter than short_seconds gets short_weight subtracted from its similarity.
    # 0 turns it off.
    short_seconds: float = 0.5
    short_weight: float = 0.04
    # Jump inside lower: a shot whose average picture before and after the best split point
    # differs by more than jump_threshold (brightness 0–255, column shots.inner_jump)
    # gets the jump_weight penalty. 0 turns it off; in an index without the column the rule does not apply.
    jump_threshold: float = 30.0
    jump_weight: float = 0.01
    # Defect model score: defect_weight · defect probability (shots.defect) is subtracted from similarity.
    # 0 turns it off; in an index without the column the rule does not apply.
    defect_weight: float = 0.04
    # Near-black shots lower: a shot with average brightness below dark_level (0–255, index column
    # shots.brightness), or with more than dark_share of its frame black (0–1, index column shots.black_share:
    # a small light spot on black), gets the penalty dark_weight · darkness (darkness). The black share part
    # grows from 0 at dark_share to the full penalty at dark_share_full: a frame on black keeps a few percent
    # that are not black (the spot, its glow, a caption), so a share of 1 is rare even for a black frame.
    # A query that asks for night or darkness itself, and "similar" to a dark shot, get no penalty.
    # dark_weight = 0 turns the rule off, dark_level = 0 its brightness part, dark_share = 1 its black share part.
    dark_level: float = 12.0
    dark_share: float = 0.9
    dark_share_full: float = 0.95
    dark_weight: float = 0.04
    # Blank frames lower: a shot with detail below flat_level (index column shots.detail, percent,
    # pipeline/facts.py) — a plain grey, white or single-colour frame, overexposure, a smooth gradient —
    # gets the flat_weight penalty. "Similar" to such a shot gets no penalty.
    # 0 turns it off; in an index without the column the rule does not apply.
    flat_level: float = 4.3
    flat_weight: float = 0.04
    # Near-duplicates lower: a shot whose vector is at least dup_level similar to a shot in the DUP_LOOKBACK
    # places above it (another cut of the same scene, the same angle again) moves dup_gap places lower, so the
    # results show more different options. Shot-to-shot similarity, the same for both models. Text search only:
    # "similar", mix=0 and per_film keep their order. dup_gap = 0 turns it off.
    dup_level: float = 0.95
    dup_gap: int = 12
    # Caption words: a text search adds caption_weight times the share of the query's words the shot's caption holds
    # (server/captions.py, pipeline captions). A shot without a caption keeps its place. 0 turns it off.
    caption_weight: float = 0.015

    # Weights in similarity units: scaled() fits them to the model's similarity spread (ModelSpec.order_scale).
    SCALED = ("mix_margin", "head_margin", "prefer_weight", "titles_weight", "short_weight", "jump_weight", "defect_weight",
              "dark_weight", "flat_weight", "caption_weight")

    def scaled(self, k: float) -> "OrderSettings":
        """The same settings with the SCALED weights multiplied by k; thresholds (seconds, brightness, jump)
        do not change. This carries weights tuned for Base over to another model."""
        if k == 1.0:
            return self
        from dataclasses import replace

        return replace(self, **{f: getattr(self, f) * k for f in self.SCALED})

    @classmethod
    def from_toml(cls, t: dict) -> "OrderSettings":
        known = {k: t[k] for k in cls.__dataclass_fields__ if k in t}
        s = cls(**known)
        for k in ("mix_margin", "prefer_weight", "titles_weight", "short_seconds", "short_weight", "jump_threshold",
                  "jump_weight", "defect_weight", "dark_level", "dark_weight", "flat_level", "flat_weight",
                  "head_margin", "dup_level", "caption_weight"):
            v = getattr(s, k)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                raise ValueError(f"[order] {k}: expected a number not below 0, got {v!r}")
        for k in ("dark_share", "dark_share_full"):
            v = getattr(s, k)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1:
                raise ValueError(f"[order] {k}: expected a number from 0 to 1, got {v!r}")
        for k in ("mix_window", "mix_cap", "head_places", "head_cap", "dup_gap"):
            v = getattr(s, k)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"[order] {k}: expected a whole number not below 0, got {v!r}")
        if not isinstance(s.titles_default, bool):
            raise ValueError(f"[order] titles_default: expected true or false, got {s.titles_default!r}")
        return s


@dataclass(frozen=True)
class SearchSettings:
    """The [search] section of settings.toml."""
    # Glossary for Russian queries (server/glossary.py): a query with Cyrillic is translated with
    # server/glossary_ru.txt before encoding. false: a Russian query goes to the model as is.
    ru_glossary: bool = True
    # "More like this, less like this" for a text search (more= and less= shots, used by the bridge): the query
    # vector gets more_weight times the mean vector of the shots marked "more" added and less_weight times the
    # mean of the shots marked "less" taken away. Shot-to-shot similarity is several times larger than
    # text-to-shot similarity, so the weights are small. 0 turns that half off.
    more_weight: float = 0.1
    less_weight: float = 0.05

    @classmethod
    def from_toml(cls, t: dict) -> "SearchSettings":
        known = {k: t[k] for k in cls.__dataclass_fields__ if k in t}
        s = cls(**known)
        if not isinstance(s.ru_glossary, bool):
            raise ValueError(f"[search] ru_glossary: expected true or false, got {s.ru_glossary!r}")
        for k in ("more_weight", "less_weight"):
            v = getattr(s, k)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                raise ValueError(f"[search] {k}: expected a number not below 0, got {v!r}")
        return s


RESOLUTIONS = {"hd": (1280, 720), "4k": (3840, 2160)}  # at least: width or height
NARROW_FILM = 1.5   # a film narrower than 3:2 is a "narrow frame" as a whole (4:3, 1.37)
POOL = 4096         # how many top shots are mixed; does not depend on the page
DUP_LOOKBACK = 48   # near-duplicates: a shot is compared with this many places above it


def model_mismatch(path: Path, built: str | None, expected: str) -> str:
    """Refusal text: the index was built with a different model than the one chosen in the settings."""
    by_id = {m.model_id: m.name for m in models.MODELS.values()}
    want = by_id.get(expected, expected)
    text = (f"The index in {path} was built with a different embedding model ({built or 'not recorded'}), "
            f"but the settings choose {want}. Vectors from different models cannot be compared. ")
    if built in by_id:
        return text + (f"Either set [model] name = \"{by_id[built]}\" in settings.local.toml, or build the index "
                       f"for {want}: uv run python -m pipeline embed, then index")
    return text + "Rebuild the index: uv run python -m pipeline embed, then index"


def never_processed(data: Path) -> bool:
    """The data folder has never had a library: no record of a library backup and no frame vectors of any model.
    The service starts without films and makes user.db, so user.db doesn't tell. After tools.library clear the
    backup record stays, and then the usual advice applies: restore from a backup or build again."""
    if (data / "library-backup.json").exists():
        return False
    return not any(next((data / m.embeddings_dir).glob("*.frames.npz"), None) for m in models.MODELS.values()
                   if (data / m.embeddings_dir).is_dir())


def other_indexes(path: Path, expected: str) -> list[models.ModelSpec]:
    """Models other than the chosen one whose index lies next to path."""
    return [m for m in models.MODELS.values() if m.model_id != expected and m.index_dir != path.name
            and (path.parent / m.index_dir / "index.db").is_file()]


def not_built(path: Path) -> str:
    """One line for the start, tools.doctor and tools.launcher when the chosen model has no index and no other
    model has one either: the service runs without the user's films. What works, and what to do next."""
    if never_processed(path.parent):
        return ("There are no films in the library yet. Archives, Download and collections work. To search your own "
                "films, choose their folder and process them in the Settings tab.")
    return (f"There is no search index in {path}, so your own films can't be searched. Archives, Download and "
            "collections work. Restore the library from a backup (uv run python -m tools.library restore FOLDER) "
            "or build it again from the films (uv run python -m pipeline all), then quit Shot Library and open it again.")


def no_index(path: Path, expected: str) -> str:
    """Text for a missing index of the chosen model. If an index of another model lies next to it, the server
    refuses to start, and the text says that the [model] name line can switch back to that model; otherwise
    the service runs without the user's films (not_built)."""
    by_id = {m.model_id: m for m in models.MODELS.values()}
    want = by_id[expected].name if expected in by_id else expected
    others = other_indexes(path, expected)
    if not others:
        return not_built(path)
    m = others[0]
    return (f"The library is not built for the model {want}: there is no index in {path}. Build it: "
            f"uv run python -m pipeline all (it computes the frame vectors for {want} first, which takes long). "
            f"Or go back to the model that has an index ({path.parent / m.index_dir}): "
            f"set [model] name = \"{m.name}\" in settings.local.toml.")


class Index:
    def __init__(self, path: Path, expected_model: str = models.BASE.model_id, settings: SearchSettings = SearchSettings(),
                 empty: bool = False):
        """empty: no index on disk yet; an index with no films and no shots, so that collections, the archives and
        Download work before the first film is processed. path stays the folder where the index will be built:
        /api/health compares it with what lands there (restart_needed)."""
        self.settings = settings
        db = path / "index.db"
        if empty:
            conn = sqlite3.connect(":memory:", check_same_thread=False)
            conn.executescript(INDEX_SCHEMA)
            dim = next((m.dim for m in models.MODELS.values() if m.model_id == expected_model), models.BASE.dim)
            conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", [
                ("index_version", str(INDEX_VERSION)), ("model_id", expected_model), ("dim", str(dim))])
        else:
            if not db.is_file():
                raise IndexMissing(no_index(path, expected_model), other=bool(other_indexes(path, expected_model)))
            ensure_indexes(db)
            conn = open_readonly(db, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            self.meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
        except sqlite3.DatabaseError as e:
            raise IndexUnavailable(f"The index in {path} is incomplete or damaged: index.db cannot be read ({e}). "
                                   "Copy the whole index folder again or rebuild it: "
                                   "uv run python -m pipeline index") from None
        if self.meta.get("index_version") != str(INDEX_VERSION):
            raise IndexUnavailable(f"The index in {path} is version {self.meta.get('index_version') or 'unknown'}, "
                                   f"version {INDEX_VERSION} is needed. Rebuild it: uv run python -m pipeline index")
        if self.meta.get("model_id") != expected_model:
            raise IndexUnavailable(model_mismatch(path, self.meta.get("model_id"), expected_model))
        self.films = [dict(r) for r in conn.execute("SELECT * FROM films ORDER BY id")]
        # A shot finds its film as films[film_id]: the pipeline numbers films 0, 1, 2… in list order. Any other
        # numbering would give a shot another film's title and file, and a cut from the wrong film.
        if any(f.get("id") != i for i, f in enumerate(self.films)):
            raise IndexUnavailable(f"The index in {path} is damaged: its films are not numbered in order. "
                                   "Rebuild it: uv run python -m pipeline index")
        # Only the numeric columns for filters and ranking stay in memory (a few dozen bytes
        # per shot); the rest is read from SQLite for the shots found.
        cols = np.array(conn.execute(
            "SELECT row, film_id, end_time - start_time, frame_lo, frame_hi, is_dialog, is_bw, narrow, has_subs "
            "FROM shots ORDER BY row"
        ).fetchall(), dtype=np.float64).reshape(-1, 9)
        self.conn = conn
        if empty:
            self.vectors = self.frames = np.zeros((0, int(self.meta["dim"])), np.float32)
        else:
            self.vectors = _load_npy(path, "vectors.npy", mmap=True)
            self.frames = _load_npy(path, "frames.npy", mmap=True)
        n = len(cols)
        if self.vectors.shape != (n, int(self.meta["dim"])) or not np.array_equal(cols[:, 0], np.arange(n)):
            raise IndexUnavailable(f"The index in {path} is damaged: the number of vectors does not match the number of shots. "
                                   "Rebuild it: uv run python -m pipeline index")
        self.film_of = cols[:, 1].astype(np.int32)
        if n and (int(self.film_of.min()) < 0 or int(self.film_of.max()) >= len(self.films)):
            raise IndexUnavailable(f"The index in {path} is damaged: a shot refers to a film that is not in it. "
                                   "Rebuild it: uv run python -m pipeline index")
        self.duration = cols[:, 2].astype(np.float32)
        self.frame_lo = cols[:, 3].astype(np.int64)
        self.frame_hi = cols[:, 4].astype(np.int64)
        # Frame vectors must have the same length and cover all shots: otherwise another model's frames.npy
        # would pass, and search would then answer 500.
        if (self.frames.ndim != 2 or self.frames.shape[1] != int(self.meta["dim"])
                or (n and int(self.frame_hi.max()) > len(self.frames))):
            raise IndexUnavailable(f"The index in {path} is damaged: frames.npy does not match the index (another "
                                   "model or an incomplete copy). Copy the whole index folder again or rebuild it: "
                                   "uv run python -m pipeline index")
        self.is_dialog = cols[:, 5].astype(bool)
        self.is_bw = cols[:, 6].astype(bool)
        self.narrow = cols[:, 7].astype(bool)
        self.has_subs = cols[:, 8].astype(bool)
        # Jump inside the shot. Empty is NaN and never passes the threshold; no column gives None.
        shot_cols = {r[1] for r in conn.execute("PRAGMA table_info(shots)")}
        self.inner_jump = self._column(conn, shot_cols, "inner_jump", np.nan)
        # Defect probability. No column, or the column is empty for every shot (an index without the defect
        # model): None, the rule does not apply.
        self.defect = self._column(conn, shot_cols, "defect", 0.0)
        # Average shot brightness for the "near-black lower" rule. Empty is NaN, no penalty;
        # no column gives None, the rule does not apply until a rebuild.
        self.brightness = self._column(conn, shot_cols, "brightness", np.nan)
        if self.brightness is None and n:
            logging.getLogger("server.search").warning(
                "the index in %s has no shot brightness: near-black shots are not moved down. "
                "Rebuild it: uv run python -m pipeline index", path)
        # Share of the frame that is black, for the same rule. Empty is NaN, not black; no column gives None,
        # the rule goes by brightness alone until a rebuild.
        self.black_share = self._column(conn, shot_cols, "black_share", np.nan)
        if self.black_share is None and n:
            logging.getLogger("server.search").warning(
                "the index in %s has no shot black share: nearly black frames with a small light spot are not "
                "moved down. Rebuild it: uv run python -m pipeline index", path)
        # Shot detail from the thumbnails for the "blank frames lower" rule. Empty is NaN, no penalty;
        # no column gives None, the rule does not apply until a rebuild.
        self.detail = self._column(conn, shot_cols, "detail", np.nan)
        if self.detail is None and n:
            logging.getLogger("server.search").warning(
                "the index in %s has no shot detail: blank frames (plain grey, white, one colour) are not "
                "moved down. Rebuild it: uv run python -m pipeline index", path)
        # Frame features: shot scores by column; the columns are described in meta["attrs"].
        self.attr_specs = json.loads(self.meta.get("attrs") or "[]")
        attrs_path = path / "attrs.npy"
        attrs = _load_npy(path, "attrs.npy") if attrs_path.is_file() and not empty else np.zeros((n, 0), np.float16)
        if attrs.shape != (n, len(self.attr_specs)):
            raise IndexUnavailable(f"The index in {path} is damaged: attrs.npy does not match the number of shots or "
                                   "features. Rebuild it: uv run python -m pipeline index")
        want = self.meta.get("attrs_sha256")   # an index without the checksum: it is not checked
        if want and hashlib.sha256(attrs_path.read_bytes()).hexdigest() != want:
            raise IndexUnavailable(f"The index in {path} is damaged: attrs.npy is not the file this index was built "
                                   "with (another model's file?). Copy the whole index folder again or rebuild it: "
                                   "uv run python -m pipeline index")
        self.attrs = attrs.astype(np.float16, copy=False)  # 2 bytes per score, the whole array in memory
        self.attr_col = {a["key"]: j for j, a in enumerate(self.attr_specs)}
        a32 = self.attrs.astype(np.float32)
        thr = np.array([a["threshold"] for a in self.attr_specs], np.float32)
        # A shot has a feature when its score is at or above the threshold. Dialog uses is_dialog (it also
        # depends on the film kind).
        self.attr_on = a32 >= thr if len(thr) else np.zeros((n, 0), bool)
        if "dialog" in self.attr_col:
            self.attr_on[:, self.attr_col["dialog"]] = self.is_dialog
        # How far the score is above the threshold, in standard deviations of the feature: for order adjustments.
        sd = a32.std(axis=0) if n else np.ones(len(thr), np.float32)
        self.attr_z = ((a32 - thr) / np.maximum(sd, 1e-6)).astype(np.float16)
        del a32
        self._film_facts()
        self.path = path

    @staticmethod
    def _column(conn, cols: set, name: str, empty: float) -> np.ndarray | None:
        """An optional numeric shot column as a float32 array; NULL values are replaced with the empty argument.
        None: the column is missing or empty for every shot."""
        if name not in cols:
            return None
        vals = [r[0] for r in conn.execute(f"SELECT {name} FROM shots ORDER BY row")]
        if vals and all(v is None for v in vals):
            return None
        return np.array([empty if v is None else v for v in vals], np.float32)

    def darkness(self, s: OrderSettings, rows: slice = slice(None)) -> np.ndarray:
        """How near-black the shots are, 0–1 (the function darkness); above 0 means near-black, for both the
        penalty and the dark mark."""
        n = len(range(len(self))[rows])
        return darkness(None if self.brightness is None else self.brightness[rows],
                        None if self.black_share is None else self.black_share[rows], s, n)

    def is_dark(self, row: int, s: OrderSettings) -> bool:
        """The shot is near-black (Index.darkness above 0)."""
        return bool(self.darkness(s, slice(row, row + 1))[0] > 0)

    def flat(self, level: float) -> np.ndarray:
        """Which shots are blank: detail below level. Unknown detail (NaN) is not blank."""
        if self.detail is None or level <= 0:
            return np.zeros(len(self), bool)
        return np.nan_to_num(self.detail, nan=np.inf) < level

    def is_flat(self, row: int, level: float) -> bool:
        """The shot is blank: detail is known and below level."""
        return self.detail is not None and level > 0 and bool(self.detail[row] < level)

    def _film_facts(self) -> None:
        """Film facts as arrays by film number: for the masks of the Film filter group."""
        fl = self.films
        self.f_year = np.array([f["year"] if f["year"] is not None else -1 for f in fl], np.int32)
        self.f_kind = [f.get("kind") or "" for f in fl]
        self.f_eras = [{int(x) for x in (f.get("era") or "").split() if x.isdigit()} for f in fl]
        self.f_rights = [f.get("rights") or "unknown" for f in fl]
        # Country of filming: the index does not have it; the server fills it in from the film catalog
        # at start (server/library.py, countries). Without the catalog every film is "unknown".
        self.f_country = [{"unknown"} for _ in fl]
        # What each film is (music video, trailer): from the film catalog too (server/library.py, film_types).
        self.f_type = ["" for _ in fl]
        self.f_folder = [folder_of(f.get("path")) for f in fl]
        self.f_res = {k: np.array([(f["width"] or 0) >= w or (f["height"] or 0) >= h for f in fl], bool)
                      for k, (w, h) in RESOLUTIONS.items()}
        self.f_mark = np.array([bool(f.get("has_watermark")) for f in fl], bool)
        self.f_narrow = np.array([(f.get("aspect") or 16 / 9) < NARROW_FILM for f in fl], bool)

    def __len__(self) -> int:
        return len(self.film_of)

    def shot(self, row: int) -> dict:
        r = self.conn.execute("SELECT * FROM shots WHERE row = ?", (int(row),)).fetchone()
        if r is None:
            raise KeyError(f"no shot in row {row}")
        return dict(r)

    def film(self, row: int) -> dict:
        return self.films[int(self.film_of[row])]

    def scores(self, q: np.ndarray) -> np.ndarray:
        """Score of every shot by its shot vector."""
        return _matvec(self.vectors, np.asarray(q, dtype=np.float32).reshape(-1))

    def best_time(self, row: int, frame_scores: np.ndarray, offset: int) -> float:
        """Film time of the frame where the shot best matched the query.
        frame_scores: scores of frames.npy rows starting at offset."""
        lo, hi = int(self.frame_lo[row]) - offset, int(self.frame_hi[row]) - offset
        times = json.loads(self.shot(row)["frame_times"])
        return times[int(np.argmax(frame_scores[lo:hi]))]

    def masks(self, f: Filters | None) -> tuple[np.ndarray, dict[str, np.ndarray]]:
        """The "not hidden" mask and the masks of the enabled filters one by one: filter name -> which
        shots it keeps. Names as in the removed field of the API response: film, not_film, not_folder, type,
        year, era, kind, rights, country, res, mark, duration, color, aspect, has:<key>, no:<key>."""
        n = len(self)
        base = np.ones(n, dtype=bool)
        parts: dict[str, np.ndarray] = {}
        if f is None:
            return base, parts
        if f.exclude_rows:
            base[list(f.exclude_rows)] = False

        def by_film(ok) -> np.ndarray:
            ok = np.asarray(ok, bool)
            return ok[self.film_of] if len(ok) else np.zeros(n, bool)

        if f.films:
            some = tuple(f.films)
            parts["film"] = by_film([x["file_hash"].startswith(some) for x in self.films])
        if f.not_films:
            some = tuple(f.not_films)
            parts["not_film"] = by_film([not x["file_hash"].startswith(some) for x in self.films])
        if f.not_folders:
            parts["not_folder"] = by_film([folder_key(x) not in f.not_folders for x in self.f_folder])
        if f.types:
            parts["type"] = by_film([t in f.types for t in self.f_type])
        if f.year and (f.year[0] is not None or f.year[1] is not None):
            lo, hi = f.year
            y = self.f_year
            parts["year"] = by_film((y >= 0) & (y >= (lo if lo is not None else -1)) &
                                    (y <= (hi if hi is not None else 10**6)))
        if f.eras:
            parts["era"] = by_film([bool(e & f.eras) for e in self.f_eras])
        if f.kinds:
            parts["kind"] = by_film([k in f.kinds for k in self.f_kind])
        if f.rights:
            parts["rights"] = by_film([r in f.rights for r in self.f_rights])
        if f.countries:
            # A film passes if at least one requested word is in its cell: US takes "US" and
            # "US mixed", while plain "mixed" and a film without a value (unknown) pass only when asked for.
            parts["country"] = by_film([bool(c & f.countries) for c in self.f_country])
        if f.res:
            parts["res"] = by_film(self.f_res[f.res])
        if f.mark is not None:
            parts["mark"] = by_film(self.f_mark if f.mark else ~self.f_mark)
        if f.min_duration is not None or f.max_duration is not None:
            m = np.ones(n, bool)
            if f.min_duration is not None:
                m &= self.duration >= f.min_duration
            if f.max_duration is not None:
                m &= self.duration <= f.max_duration
            parts["duration"] = m
        if f.color:
            parts["color"] = self.is_bw if f.color == "bw" else ~self.is_bw
        if f.aspect:
            narrow = self.narrow | self.f_narrow[self.film_of]
            parts["aspect"] = narrow if f.aspect == "narrow" else ~narrow
        for key in sorted(f.has):
            parts[f"has:{key}"] = self.attr_flag(key)
        for key in sorted(f.no):
            parts[f"no:{key}"] = ~self.attr_flag(key)
        return base, parts

    def attr_flag(self, key: str) -> np.ndarray:
        """Which shots have a frame feature. subs: dialogue subtitles (has_subs). Composite
        panel features (server/filters.py, DERIVED): people is not "no people", outdoor is neither
        "interior" nor "text or graphics"."""
        if key == "subs":
            return self.has_subs
        if key == "dialog":
            return self.is_dialog
        if key == "people":
            return ~self.attr_on[:, self.attr_col["nopeople"]]
        if key == "outdoor":
            out = ~self.attr_on[:, self.attr_col["interior"]]
            if "text" in self.attr_col:
                out &= ~self.attr_on[:, self.attr_col["text"]]
            return out
        return self.attr_on[:, self.attr_col[key]]

    def mask(self, f: Filters | None) -> np.ndarray:
        base, parts = self.masks(f)
        for m in parts.values():
            base = base & m
        return base

    def adjust(self, scores: np.ndarray, order: Order | None, s: OrderSettings = OrderSettings()) -> np.ndarray:
        """Order adjustments to the scores: "these first", captions lower, fragments lower, jump inside
        lower, defect model score, near-black and blank frames lower.
        Shots are not removed. order None: order by similarity only, no adjustments."""
        if order is None:
            return scores
        short = s.short_weight > 0 and s.short_seconds > 0
        jump = s.jump_weight > 0 and s.jump_threshold > 0 and self.inner_jump is not None
        defect = s.defect_weight > 0 and self.defect is not None
        dark = order.dark and s.dark_weight > 0 and ((s.dark_level > 0 and self.brightness is not None)
                                                     or (s.dark_share < 1 and self.black_share is not None))
        flat = order.flat and s.flat_weight > 0 and s.flat_level > 0 and self.detail is not None
        if not order.prefer and not order.titles and not short and not jump and not defect \
                and not dark and not flat:
            return scores
        out = np.asarray(scores, np.float32).copy()
        if defect:  # defect model score: penalty by probability, the shot only moves lower
            out -= np.float32(s.defect_weight) * self.defect
        if short:  # fragments lower: a shot of one or two frames matches more sharply than a whole shot
            out -= np.float32(s.short_weight) * (self.duration < s.short_seconds)
        if jump:  # a cut or dissolve inside the shot
            out -= np.float32(s.jump_weight) * (self.inner_jump > s.jump_threshold)
        if dark:  # near-black shot: the darker, the bigger the penalty; unknown brightness and black share get none
            out -= np.float32(s.dark_weight) * self.darkness(s)
        if flat:  # blank frame: flat, single-colour, overexposed; unknown detail (NaN) gets no penalty
            out -= np.float32(s.flat_weight) * self.flat(s.flat_level)
        for key in sorted(order.prefer):
            z = self.attr_z[:, self.attr_col[key]].astype(np.float32)
            out += s.prefer_weight * np.clip(z, -1.0, 2.0)
        if order.titles and "text" in self.attr_col:
            z = self.attr_z[:, self.attr_col["text"]].astype(np.float32)
            out -= s.titles_weight * np.clip(z, 0.0, 3.0)
        return out

    def add_times(self, hits: list[Hit], q: np.ndarray) -> None:
        """Time of the best frame for the shots found: only the frames of those shots are read from disk."""
        for h in hits:
            lo, hi = int(self.frame_lo[h.row]), int(self.frame_hi[h.row])
            h.time = self.best_time(h.row, np.asarray(self.frames[lo:hi], dtype=np.float32) @ q, lo)

    def vector(self, row: int) -> np.ndarray:
        return np.asarray(self.vectors[row], dtype=np.float32)


def darkness(brightness: np.ndarray | None, black_share: np.ndarray | None, s: OrderSettings, n: int) -> np.ndarray:
    """How near-black n pictures are, 0–1; above 0 means near-black. The larger of 1 − brightness / dark_level and
    (black_share − dark_share) / (dark_share_full − dark_share), each counted when it is above 0; with
    dark_share_full not above dark_share, any share above dark_share is fully dark. Unknown brightness or black
    share (None, or NaN) counts as 0. Library shots (Index.darkness) and archive previews (/api/archive/sheet)
    use this one definition."""
    d = np.zeros(n, np.float32)
    if brightness is not None and s.dark_level > 0:
        d = np.fmax(d, 1.0 - np.asarray(brightness, np.float32) / np.float32(s.dark_level))
    if black_share is not None and s.dark_share < 1:
        over = np.asarray(black_share, np.float32) - np.float32(s.dark_share)
        width = s.dark_share_full - s.dark_share
        d = np.fmax(d, over / np.float32(width) if width > 0 else np.where(over > 0, 1.0, 0.0).astype(np.float32))
    return np.clip(d, 0.0, 1.0).astype(np.float32)


def _load_npy(path: Path, name: str, mmap: bool = False) -> np.ndarray:
    """A numpy index file. A missing or truncated file (not fully copied, sync not finished)
    gives a clear error instead of a traceback or a "settings error"."""
    try:
        return np.load(path / name, mmap_mode="r" if mmap else None, allow_pickle=False)
    except (OSError, ValueError, EOFError) as e:
        raise IndexUnavailable(f"The index in {path} is incomplete or damaged: {name} cannot be read ({e}). "
                               "Copy the whole index folder again or rebuild it: "
                               "uv run python -m pipeline index") from None


def _matvec(m: np.ndarray, q: np.ndarray, chunk: int = CHUNK) -> np.ndarray:
    """m @ q in chunks: the float16 matrix is converted to float32 chunk rows at a time, so a full copy
    of it is never held in memory. Why the chunk is a multiple of 1024 rows: see CHUNK."""
    out = np.empty(len(m), dtype=np.float32)
    for i in range(0, len(m), chunk):
        out[i:i + chunk] = np.asarray(m[i:i + chunk], dtype=np.float32) @ q
    return out


def rank(scores: np.ndarray, mask: np.ndarray, film_of: np.ndarray, limit: int,
         mix: OrderSettings | None = None, vectors: np.ndarray | None = None) -> list[Hit]:
    """The best by score among the shots the mask allows.
    mix: mix films (see mixed); None means plain order by score.
    vectors: shot vectors; with mix, near-duplicates move lower (see defer_dups). None: no such rule."""
    s = np.where(mask, scores, -np.inf)
    allowed = int(mask.sum())
    if allowed == 0 or limit <= 0:
        return []
    if mix is not None:
        if vectors is None or mix.dup_gap <= 0:
            return mixed(s, allowed, film_of, limit, mix)
        # Deferring needs mixed places below the page; take more until the page is final.
        want = 2 * limit + mix.dup_gap
        while True:
            got = mixed(s, allowed, film_of, want, mix)
            out = defer_dups(got, vectors, mix.dup_level, mix.dup_gap, limit, complete=len(got) < want)
            if out is not None:
                return out
            want *= 2
    # Take the page first; sort everything only if non-finite scores left it short.
    k = min(allowed, limit)
    while True:
        # Equal scores go by row number. At the cut-off argpartition takes whichever of the equal ones it
        # happens to, and equal shots would swap places or disappear with another page size.
        # So at the cut-off the equal ones are taken in row order.
        if k < len(s):
            v = s[np.argpartition(-s, k - 1)[k - 1]]
            better = np.flatnonzero(s > v)
            top = np.concatenate([better, np.flatnonzero(s == v)[:k - len(better)]])
        else:
            top = np.arange(len(s))
        top = top[np.lexsort((top, -s[top]))]   # the last key is the primary one: score, then row
        top = top[np.isfinite(s[top])]
        hits = [Hit(int(r), float(s[r])) for r in top[:limit]]
        if len(hits) == limit or k >= allowed:
            return hits
        k = allowed


def defer_dups(hits: list[Hit], vectors: np.ndarray, level: float, gap: int, limit: int,
               complete: bool) -> list[Hit] | None:
    """Near-duplicates lower. Go through hits in order; a shot whose vector is at least level similar to one of
    the DUP_LOOKBACK places already taken waits and takes the place gap places further down (it is not compared
    again then). Nothing disappears. A place depends only on the hits above it, so pages fit together.

    complete: hits are all there is; the waiting shots go to the end. Otherwise None if hits ran out before
    limit places were final (the caller passes more hits)."""
    from collections import deque

    out: list[Hit] = []
    taken = np.empty((len(hits), vectors.shape[1]), np.float32)   # vectors of out, place by place
    waiting: deque = deque()   # (place it takes, hit, vector)

    def put(h: Hit, v: np.ndarray) -> None:
        taken[len(out)] = v
        out.append(h)

    for h in hits:
        while waiting and waiting[0][0] <= len(out):
            put(*waiting.popleft()[1:])
        if len(out) >= limit:
            return out[:limit]
        v = np.asarray(vectors[h.row], np.float32)
        n = len(out)
        if n and float((taken[max(0, n - DUP_LOOKBACK):n] @ v).max()) >= level:
            waiting.append((n + gap, h, v))
        else:
            put(h, v)
    while waiting and len(out) < limit:
        if not complete and waiting[0][0] > len(out):
            return None
        put(*waiting.popleft()[1:])
    if len(out) < limit and not complete:
        return None
    return out[:limit]


def mixed(s: np.ndarray, allowed: int, film_of: np.ndarray, limit: int, st: OrderSettings) -> list[Hit]:
    """Order with films mixed. Go through the result places from top to bottom. A place gets
    the best remaining shot if its film has fewer than mix_cap shots in the last mix_window - 1
    places. Otherwise the place goes to the best shot of another film, but only if it is worse by no
    more than mix_margin; if there is none, the shot takes the place anyway (a film that alone has
    what is needed does not give way to junk). Shots do not disappear, they move lower.

    The first head_places places have their own, stricter limit and margin (head_cap, head_margin): the
    first two grid rows are seen at once, and one film should not fill them entirely.

    The top POOL shots are mixed; this number does not depend on the page, so result pages
    fit together without repeats or gaps."""
    import heapq
    from collections import deque

    k = min(allowed, POOL)
    top = np.argpartition(-s, k - 1)[:k] if k < len(s) else np.arange(len(s))
    top = top[np.argsort(-s[top], kind="stable")]
    top = top[np.isfinite(s[top])]
    if st.mix_cap <= 0 or st.mix_window <= 1:
        return [Hit(int(r), float(s[r])) for r in top[:limit]]
    # The first places are not softer than the rest: the limit is not above the general one, the margin not below it
    head = st.head_places if st.head_cap > 0 else 0
    head_cap, head_margin = min(st.head_cap, st.mix_cap), max(st.head_margin, st.mix_margin)
    queues: dict[int, deque] = {}
    for r in top:
        queues.setdefault(int(film_of[r]), deque()).append(int(r))
    # Heap of film queue heads: (-score, shot position in top for a stable order, film).
    pos = {int(r): i for i, r in enumerate(top)}
    heap = [(-float(s[q[0]]), pos[q[0]], f) for f, q in queues.items()]
    heapq.heapify(heap)
    recent: deque = deque()
    count: dict[int, int] = {}
    hits: list[Hit] = []
    while heap and len(hits) < limit:
        first = heapq.heappop(heap)
        chosen, skipped = first, []
        cap, margin = (head_cap, head_margin) if len(hits) < head else (st.mix_cap, st.mix_margin)
        if count.get(first[2], 0) >= cap:
            chosen = None
            skipped.append(first)
            while heap:
                cand = heapq.heappop(heap)
                if -cand[0] < -first[0] - margin:
                    heapq.heappush(heap, cand)
                    break
                if count.get(cand[2], 0) < cap:
                    chosen = cand
                    break
                skipped.append(cand)
            if chosen is None:
                chosen = first
                skipped.remove(first)
        for x in skipped:
            heapq.heappush(heap, x)
        f = chosen[2]
        r = queues[f].popleft()
        hits.append(Hit(r, float(s[r])))
        if queues[f]:
            nxt = queues[f][0]
            heapq.heappush(heap, (-float(s[nxt]), pos[nxt], f))
        recent.append(f)
        count[f] = count.get(f, 0) + 1
        if len(recent) >= st.mix_window:
            old = recent.popleft()
            count[old] -= 1
    return hits
