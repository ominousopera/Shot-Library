"""Library for the HTTP server: the search index, hidden shots and encoders together.

Outside, shots and films are named only by ids:
  film  the first 8 characters of the content hash, e.g. 1a2b3c4d;
  shot  the film and the shot number joined by a hyphen, e.g. 1a2b3c4d-120.
File paths are built here from index records; a path is never taken from a request.
A shot number changes when a film is recut, so a link to a shot lives until the index
is rebuilt. Hidden shots are tied to times and survive a rebuild (userdb.py), collections
too: their items store a segment on the film's frame grid (boards.py).
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path

import numpy as np

from . import boards as bd
from . import captions as capt
from . import links as lk
from . import models
from . import photos as ph
from . import sheet as sh
from . import speech as spch
from . import storyboard as sb
from . import vimeo as vm
from .export import (MAX_SHIFT, Exporter, ExportError, Film, Options, Shot, bounds, download_name, margin_frames,
                     slot_time, timecode)
from . import filters as flt
from .glossary import Glossary
from .search import (NARROW_FILM, RESOLUTIONS, Filters, Hit, Index, Order, OrderSettings, folder_key, open_readonly,
                     rank)
from .userdb import BOARD_ID_RE, ReserveTooLong, UserDB, UserDBBusyError

log = logging.getLogger("server.library")

FILM_ID = re.compile(r"[0-9a-f]{8}")
# A shot id as the server writes it: the film and the shot number without leading zeros ("-058" is not shot 58).
SHOT_ID = re.compile(r"([0-9a-f]{8})-(0|[1-9][0-9]{0,6})")
JOB_ID = re.compile(r"[0-9a-f]{16}")
THUMB_SHARES = (0.15, 0.5, 0.85)  # where the three shot previews are taken (pipeline/shots.py, THUMB_POSITIONS)
# A file at least this wide in pixels is a wide frame: 16:9 is 1.78, while a 4:3 DV frame is 720x480 pixels (1.5).
WIDE_FILE = 1.7
# A search hit opens at its found moment (open_at) when the shot is a long take and the moment is far in. A short
# shot plays whole from its first frame, since it loops in a few seconds anyway. In a long unbroken take the moment
# can be minutes from the start, and the three previews are too far apart to show it.
LONG_SHOT = 20.0                   # s: shots this long or longer
FAR_MOMENT = 10.0                  # s: the moment is at least this far from the shot's first frame
MAX_RESULTS = 2000                 # results do not page past this number
TOLD_FIRST = 2.0                   # search_told: the weight of the caption share next to the closeness of the picture
# Figma board: the server fetches the covers of external items while building it, into memory. A collection
# holds up to 1500 external items, hence the limit of 1500. The real limit for covers from the network is per
# source, 150 per minute (archive.py, ytimg.py, vimeo.py): beyond it, placeholders. Still frames of the chosen
# moment (server/frames.py) are on disk and do not count against these limits.
LINK_COVERS_MAX = 1500             # covers from the network per board; placeholders beyond that
LINK_COVERS_DEADLINE = 60.0        # s for all covers of a board, three sources at once


# Original on the shot page: which files the browser can play itself. Other containers (MKV,
# AVI, MXF and so on) go straight to the proxy; the browser checks the codec itself (the page falls back
# to the proxy on a video error). The type for mov is also video/mp4: that is how Chrome takes it.
ORIGINAL_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".webm": "video/webm"}
# Why the original does not play: file lookup error code -> state for the shot page.
ORIGINAL_STATE = {"films_offline": "offline", "source_checking": "checking", "films_no_access": "no_access"}
SHOWCASE_SKIP = ("dialog", "subs")  # what the home page showcase leaves out (Library.showcase)
# Frames with text: shots whose "text" score is at or above this value stay out of the showcase. The value is
# lower than the attribute threshold (0.33 for Base, 0.30 for So400m): it keeps out titles and captions over the
# frame as well and leaves only signs and banners within the scene. The scale is the score of the trained text
# rule in attrs.npy, so a new rule needs a new value, chosen from a sheet of random showcase shots. So400m has its
# own text rule and scale, hence its own value.
SHOWCASE_TEXT_MAX = {"siglip2-base-256": 0.06, "siglip2-so400m-256": 0.076}
SHOWCASE_MIN_SECONDS = 1.5  # and flashes shorter than this: such shots rarely go into an edit and flicker in the grid


def showcase_rows(mask: np.ndarray, film_of: np.ndarray, seed: int, limit: int) -> list[int]:
    """The first limit rows of the showcase: shots allowed by the mask, in rounds over films. In each round
    films come in a new random order, each with the next shot from its shuffled list."""
    rng = np.random.default_rng(seed)
    rows = np.flatnonzero(mask)
    if not len(rows) or limit <= 0:
        return []
    rows = rows[rng.permutation(len(rows))]
    order = np.argsort(film_of[rows], kind="stable")
    rows = rows[order]
    films = film_of[rows]
    starts = np.flatnonzero(np.r_[True, films[1:] != films[:-1]])
    ends = np.r_[starts[1:], len(rows)]
    out: list[int] = []
    k = 0
    while len(out) < limit:
        alive = np.flatnonzero(starts + k < ends)
        if not len(alive):
            break
        for i in alive[rng.permutation(len(alive))]:
            out.append(int(rows[starts[i] + k]))
            if len(out) >= limit:
                break
        k += 1
    return out


class ApiError(Exception):
    """Error for the user: message code from messages.py and its parameters."""

    def __init__(self, status: int, code: str, **params):
        super().__init__(code)
        self.status, self.code, self.params = status, code, params


@dataclass
class Query:
    films: list[str] | None = None      # film ids
    not_films: list[str] | None = None  # film ids to leave out of the results
    per_film: int | None = None         # at most this many shots of one film per page
    min_duration: float | None = None
    max_duration: float | None = None
    page: int = 1
    size: int = 48
    raw: flt.Raw | None = None          # other filters and order as they came (server/filters.py)


def res_label(width: int | None, height: int | None) -> str:
    """Source resolution mark on the card: 4K, HD or SD, by the same thresholds as the res filter."""
    w, h = width or 0, height or 0
    for label, key in (("4K", "4k"), ("HD", "hd")):
        rw, rh = RESOLUTIONS[key]
        if w >= rw or h >= rh:
            return label
    return "SD"


def split_title(title: str | None) -> tuple[str, str]:
    """Splits "<Russian title> / <English title>" into the two parts. A single title -> the same title twice."""
    parts = [p.strip() for p in (title or "").split(" / ", 1)]
    if len(parts) == 2 and all(parts):
        return parts[0], parts[1]
    return parts[0], parts[0]


# What can be burned into a film's frames. logo is also set by the index channel mark (films.has_watermark).
BURNED_KINDS = ("logo", "timecode", "date", "text")
BURNED_TAG = re.compile(r"burned-in:\s*([a-z]+(?:\s*,\s*[a-z]+)*)", re.IGNORECASE)


def read_catalog(catalog: Path | None) -> list[dict]:
    """Rows of the film catalog (films_csv) for what the server takes from it at start: film types, burned-in marks,
    shooting country and mixed footage. Read by the rule all readers of the catalog share (server/filmscsv.py:
    commas or semicolons, column names in any case, Excel's BOM). No file, or it cannot be read: empty (all are
    optional, the service works without them)."""
    import csv

    from .filmscsv import read_rows

    if catalog is None or not catalog.is_file():
        return []
    try:
        return read_rows(catalog)
    except (OSError, UnicodeDecodeError, csv.Error) as e:
        log.warning(
            "film catalog is not read, so there are no film types, burned-in notes, countries and mixed-footage "
            "notes: %s (%s)",
            catalog, e)
        return []


def burned_marks(rows: list[dict]) -> dict[str, list[str]]:
    """Burned-in marks from the notes field of the film catalog: "burned-in: logo, timecode" anywhere
    in the note. Film hash -> words from BURNED_KINDS in order. An unknown word is skipped with a
    log line. The mark lives in notes, not in a column of its own: pipeline catalog writes back only the
    columns it knows (CSV_FIELDS in pipeline/catalog.py)."""
    out: dict[str, list[str]] = {}
    for r in rows:
        h = (r.get("file_hash") or "").strip().lower()
        m = BURNED_TAG.search(r.get("notes") or "")
        if not h or not m:
            continue
        words = [w.strip().lower() for w in m.group(1).split(",")]
        bad = [w for w in words if w not in BURNED_KINDS]
        if bad:
            log.warning("film catalog, film %s: unknown burned-in word %s (known: %s)", h[:8], ", ".join(bad),
                        ", ".join(BURNED_KINDS))
        out[h] = [k for k in BURNED_KINDS if k in words]
    return out


def parse_country(cell: str | None) -> tuple[list[str], list[str]]:
    """The catalog country cell -> (countries in order, unknown words). The cell holds two-letter country
    codes and the word mixed (the film was shot around the world), separated by spaces or commas, case does
    not matter: "US", "us, jp", "US mixed". The first country is the main one. flt.country_word checks the
    word form; unknown is not written in the cell (an empty cell means unknown), so it also counts as unknown."""
    good: list[str] = []
    bad: list[str] = []
    for w in re.split(r"[\s,]+", (cell or "").strip()):
        if not w:
            continue
        c = flt.country_word(w)
        if c is None or c == flt.COUNTRY_UNKNOWN:
            bad.append(w)
        elif c not in good:
            good.append(c)
    return good, bad


def countries(rows: list[dict]) -> dict[str, list[str]]:
    """Film hash -> shooting countries from the catalog country column (parse_country). A film without a value
    is not in the answer. An unknown word ("USA", "Germany") is skipped with a log line."""
    out: dict[str, list[str]] = {}
    for r in rows:
        h = (r.get("file_hash") or "").strip().lower()
        good, bad = parse_country(r.get("country"))
        if not h:
            continue
        if bad:
            log.warning("film catalog, film %s: unknown country word %s (write two-letter codes such as US or DE, "
                        "or mixed)", h[:8], ", ".join(bad))
        if good:
            out[h] = good
    return out


def film_types(rows: list[dict]) -> dict[str, str]:
    """Film hash -> what the film is, from the catalog type column: film, music video, commercial or any other word
    the user writes there. A film without a value is not in the answer."""
    out: dict[str, str] = {}
    for r in rows:
        h = (r.get("file_hash") or "").strip().lower()
        word = flt.film_type(r.get("type"))
        if h and word:
            out[h] = word
    return out


def mixed_films(rows: list[dict]) -> set[str]:
    """Film hashes whose catalog mixed column says yes: the film mixes footage from different years (archive next to
    new filming), so a shot can be older or newer than the film. Empty or no means not mixed or not known. Another
    word counts as not mixed, with a log line."""
    out: set[str] = set()
    for r in rows:
        h = (r.get("file_hash") or "").strip().lower()
        word = (r.get("mixed") or "").strip().lower()
        if not h or word in ("", "no"):
            continue
        if word == "yes":
            out.add(h)
        else:
            log.warning("film catalog, film %s: unknown mixed value %s (write yes, or leave the cell empty)", h[:8],
                        word)
    return out


def burned_in(films: list[dict], rows: list[dict]) -> dict[str, list[str]]:
    """Film hash -> what is burned into the frame: the channel mark from the index (logo) and the catalog marks."""
    marks = burned_marks(rows)
    out = {}
    for f in films:
        words = set(marks.get(f["file_hash"], []))
        if f.get("has_watermark"):
            words.add("logo")
        if words:
            out[f["file_hash"]] = [k for k in BURNED_KINDS if k in words]
    return out


def range_link(first: str, last: str, shift_start: int, shift_end: int) -> str:
    """The shot page's address for a range: the shot it starts in, the one it ends in if another, the edge moves."""
    return (f"/?shot={first}" + (f"&to={last}" if last != first else "")
            + (f"&start={shift_start}" if shift_start else "") + (f"&end={shift_end}" if shift_end else ""))


def range_poster(shot: dict, start: float, end: float) -> int:
    """The preview for a range that starts in shot (shot_json): the one closest to the middle of the part of the range
    inside that shot."""
    s0, s1 = shot["start"], shot["end"]
    mid = (max(start, s0) + min(end, s1)) / 2
    return min(range(len(shot["thumbs"])), default=0,
               key=lambda k: abs(s0 + THUMB_SHARES[min(k, 2)] * (s1 - s0) - mid))


class Library:
    def __init__(self, data: Path, index: Index | None = None, text_encoder=None,
                 exporter: Exporter | None = None, order: OrderSettings | None = None,
                 themes: Path | None = None, glossary: "Glossary | None | str" = "settings",
                 catalog: "Path | None | str" = "settings", model: "models.ModelSpec | None" = None):
        """model: the search model (server/models.py); if not given, [model] name from settings.toml.
        It defines the index folder (data/<index_dir>), the text model and the scale of the [order] weights.
        text_encoder: texts -> vectors [n, dim]; if not given, the model's text model from data/<onnx_dir>
        (with checksums). The server does not load the image encoder: there is no search by image,
        only the pipeline encodes images.
        exporter: shot cutting; if not given, the films folder and [export] from settings.toml.
        glossary: the glossary for Russian queries; "settings" means server/glossary_ru.txt unless [search]
        turns ru_glossary off; None means no glossary.
        catalog: the film catalog for film types, burned-in marks, shooting country and mixed footage; "settings"
        means the path from settings.toml; None means without them."""
        self.data = data
        if model is None:
            from .config import model_spec

            model = model_spec()
        self.model = model
        if exporter is None:
            from .config import export_settings, films_dir

            exporter = Exporter(data, films_dir(), export_settings())
        self.exporter = exporter
        # No index yet (no films processed): the line for the start and tools.launcher (search.not_built); None
        # when an index is loaded. Then search and Similar answer no_films, everything else works as usual.
        self.no_index: str | None = None
        if index is None:
            from .config import load, search_settings
            from .search import IndexMissing, not_built

            path = data / model.index_dir
            try:
                index = Index(path, expected_model=model.model_id, settings=search_settings())
            except IndexMissing as e:
                if e.other:   # another model's index is here: the settings name the wrong model, refuse
                    raise
                index = Index(path, expected_model=model.model_id, settings=search_settings(), empty=True)
                self.no_index = not_built(path)
            # Attribute names come from the current settings.toml, not only from the index: that way
            # a corrected name shows at once, without rebuilding the index. Thresholds stay from the index.
            # name_en is set too: the index may carry it, and filters.py prefers it to name.
            names = load().get("attrs", {})
            for a in index.attr_specs:
                s = names.get(a["key"])
                new = s.get("name") if isinstance(s, dict) else None
                if isinstance(new, str) and new:
                    a["name"] = a["name_en"] = new
        self.index = index
        self.user = UserDB(data / "user.db")
        # Without films nothing is searched, so the text model isn't loaded and its files aren't needed yet.
        if text_encoder is None and self.no_index is None:
            from .encoders import TextEncoder

            text_encoder = TextEncoder.for_model(data, model)
        self.encode_text = text_encoder
        self.lock = threading.Lock()  # the index SQLite is shared by all server threads
        self.film_ids: dict[str, int] = {}
        names: dict[str, str] = {}
        for f in self.index.films:
            key = f["file_hash"][:8]
            name = Path(f.get("path") or "").name or f.get("title") or key
            if key in self.film_ids:
                from .search import IndexUnavailable

                raise IndexUnavailable(
                    f"two films have the same short id {key} (the first 8 characters of the file hash): "
                    f"“{names[key]}” and “{name}”, and Shot Library can't tell them apart. Put one of them on hold: "
                    "in films.csv add hold- in front of its file_hash. Then rebuild the index with "
                    "uv run python -m pipeline index and open Shot Library again.")
            self.film_ids[key] = f["id"]
            names[key] = name
        self.version = re.sub(r"\D", "", self.index.meta.get("built_at", ""))[:14] or "0"
        self.hidden_rows: dict[int, int] = {}  # index row -> mark id
        self.hidden_lock = threading.Lock()     # one hidden_rows change at a time; read without the lock
        self._stale_logged = False
        # The index_behind line taken at start (server/__main__.py, open_library): /api/health returns it
        # so that tools.launcher status and tools.doctor report a stale index, not only the start log.
        self.behind: str | None = None
        self.refresh_hidden()
        self.by_hash = {f["file_hash"]: f for f in self.index.films}
        self.archives = bd.Archives(self)
        if order is None:
            from .config import order_settings

            order = order_settings()
        # The [order] weights are tuned for Base; another model multiplies them by its order_scale (server/models.py).
        self.order = order.scaled(model.order_scale)
        if themes is None:
            from .config import themes_path

            themes = themes_path()
        self.themes_file = themes
        if glossary == "settings":
            from .config import search_settings

            glossary = Glossary() if search_settings().ru_glossary else None
        self.glossary = glossary
        if catalog == "settings":
            from .config import films_csv

            catalog = films_csv()
        self.catalog = catalog
        # Still frames of the chosen moment of videos in collections (server/frames.py). Set by server/app.py;
        # None means no frames, cards show covers.
        self.frames = None
        rows = read_catalog(catalog)   # the catalog is read once, for everything taken from it below
        # What is burned into the film's frames (channel logo, timecode, date): the channel mark from the index and
        # the burned-in: mark in the notes field of the catalog (burned_marks). Film hash -> list of words.
        self.burned = burned_in(self.index.films, rows)
        # Shooting country of a film: the catalog country column, the index does not have it. Film hash ->
        # codes in order and mixed; a film without a value is not here, for the filter
        # it is "unknown".
        self.country = countries(rows)
        self.index.f_country = [set(self.country.get(f["file_hash"], [])) or {flt.COUNTRY_UNKNOWN}
                                for f in self.index.films]
        # What each film is (music video, trailer): the catalog type column, the index does not have it either.
        types = film_types(rows)
        self.index.f_type = [types.get(f["file_hash"], "") for f in self.index.films]
        # Films with footage from different years: the catalog mixed column, the index does not have it either.
        self.mixed = mixed_films(rows)
        # What is said in the films (pipeline speech, data/speech/): read once, like the index. Without the files the
        # shot cards have no phrases and the search by words finds nothing.
        self.speech = spch.Speech.load(data / "speech", self.index.films)
        # A short line on what each shot shows (pipeline captions, data/captions/): read once too. Without the files
        # the shots have no line, and the search goes by the pictures alone.
        self.captions = capt.Captions.load(data / "captions", self.index)

    # --- ids -----------------------------------------------------------

    def film_row(self, film_id: str) -> dict:
        if not FILM_ID.fullmatch(film_id or "") or film_id not in self.film_ids:
            raise ApiError(404, "film_not_found", id=film_id[:40] if film_id else "")
        return self.index.films[self.film_ids[film_id]]

    def row(self, shot_id: str) -> int:
        m = SHOT_ID.fullmatch(shot_id or "")
        if not m or m.group(1) not in self.film_ids:
            raise ApiError(404, "shot_not_found", id=(shot_id or "")[:40])
        with self.lock:
            r = self.index.conn.execute("SELECT row FROM shots WHERE film_id = ? AND shot_no = ?",
                                        (self.film_ids[m.group(1)], int(m.group(2)))).fetchone()
        if r is None:
            raise ApiError(404, "shot_not_found", id=shot_id)
        return int(r["row"])

    def shot_record(self, row: int) -> dict:
        with self.lock:
            return self.index.shot(row)

    def shot_id(self, row: int, rec: dict | None = None) -> str:
        rec = rec or self.shot_record(row)
        return f"{self.index.film(row)['file_hash'][:8]}-{rec['shot_no']}"

    # --- files --------------------------------------------------------------------

    def thumb_path(self, shot_id: str, k: int, missing_ok: bool = False) -> Path | None:
        """missing_ok: the index has a preview with this number but the file is not on disk: None instead of
        404 (the contact sheet draws a grey cell in its place)."""
        rec = self.shot_record(self.row(shot_id))
        paths = json.loads(rec["thumb_paths"] or "[]")
        if not 0 <= k < len(paths):
            raise ApiError(404, "not_found")
        if missing_ok:
            root, path = (self.data / "thumbs").resolve(), (self.data / paths[k]).resolve()
            if path.is_relative_to(root) and not path.exists():
                return None
        return self._inside(self.data / "thumbs", self.data / paths[k])

    def thumb_strip(self, shot_id: str, n: int) -> list:
        """n previews of the shot from its first to its last, for one row of a strip sheet. A preview missing from
        the disk is None (a grey cell); places past the previews a short shot has are sheet.EMPTY."""
        from .sheet import EMPTY

        have = len(json.loads(self.shot_record(self.row(shot_id))["thumb_paths"] or "[]"))
        if have >= n:
            pick = [round(i * (have - 1) / (n - 1)) for i in range(n)]
        else:
            pick = list(range(have))
        return [self.thumb_path(shot_id, k, missing_ok=True) for k in pick] + [EMPTY] * (n - len(pick))

    def proxy_path(self, film_id: str) -> Path:
        f = self.film_row(film_id)
        return self._inside(self.data / "proxies", self.data / "proxies" / f"{f['file_hash']}.mp4")

    def grid_cells(self, shot_id: str, n: int) -> list[tuple[bytes | None, str]]:
        """Frames of the bridge's shot card: n frames spread evenly over the shot, each from the middle of its part,
        taken from the film's proxy (404 not_found without it), the film timecode of each as its cell label.
        503 shot_frames_failed when no frame came (no ffmpeg, a broken proxy): the bridge then shows the previews."""
        row = self.row(shot_id)
        rec = self.shot_record(row)
        f = self.index.film(row)
        proxy = self.proxy_path(f["file_hash"][:8])
        fps = Fraction(f["fps"])
        first = rec["start_frame"]
        count = max(1, rec["end_frame"] - first)
        cells = []
        for k in range(n):
            pos = first + count * (2 * k + 1) // (2 * n)
            # A quarter frame before the frame's own time: ffmpeg gives the first frame at or after the time.
            t = rec["start_time"] + float((pos - first - Fraction(1, 4)) / fps)
            cells.append((sh.frame_at(self.exporter.s.ffmpeg, proxy, t), timecode(pos, fps)))
        if not any(src for src, _ in cells):
            raise ApiError(503, "shot_frames_failed")
        return cells

    def moment_frame(self, shot_id: str, t: float) -> bytes | None:
        """The frame of a shot at film time t (kept inside the shot) from the film's proxy: a bridge sheet cell
        of a long shot that opens at its found moment (open_at). None without a proxy or when ffmpeg gave
        nothing: the cell then shows a preview."""
        row = self.row(shot_id)
        rec = self.shot_record(row)
        f = self.index.film(row)
        try:
            proxy = self.proxy_path(f["file_hash"][:8])
        except ApiError:
            return None
        fd = float(1 / Fraction(f["fps"]))
        t = min(max(t, rec["start_time"]), rec["end_time"] - fd)
        # A quarter frame before the frame's own time: ffmpeg gives the first frame at or after the time.
        return sh.frame_at(self.exporter.s.ffmpeg, proxy, t - fd / 4)

    def original(self, f: dict) -> dict:
        """The film original for the shot page: {"url"} or {"state"}: offline (no drive), no_access (macOS does
        not let the service read the drive), unsupported (container not for the browser), checking (file is being
        verified), missing (no file)."""
        if Path(f.get("path") or "").suffix.lower() not in ORIGINAL_TYPES:
            return {"state": "unsupported"}
        try:
            self.exporter.source(self.export_film(f))
        except ExportError as e:
            return {"state": ORIGINAL_STATE.get(e.code, "missing")}
        return {"url": f"/media/original/{f['file_hash'][:8]}"}

    def original_path(self, film_id: str) -> tuple[Path, str]:
        """The original file and its type. The path only from the index (by content, server/sources.py),
        the file inside the films folder; the request gives only the film id."""
        f = self.film_row(film_id)
        try:
            path = self.exporter.source(self.export_film(f))
        except ExportError as e:
            raise ApiError(e.status, e.code, **e.params) from None
        kind = ORIGINAL_TYPES.get(path.suffix.lower())
        if kind is None:
            raise ApiError(415, "original_unsupported")
        return self._inside(self.exporter.films_dir, path), kind

    @staticmethod
    def _inside(root: Path, path: Path) -> Path:
        """Path inside root and the file exists, otherwise "not found"."""
        root, path = root.resolve(), path.resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ApiError(404, "not_found")
        return path

    # --- hidden shots -------------------------------------------------------------

    def refresh_hidden(self) -> None:
        """All marks anew: at start. After hiding and unhiding: refresh_film."""
        rows: dict[int, int] = {}
        by_hash = {f["file_hash"]: f["id"] for f in self.index.films}
        with self.hidden_lock:
            with self.lock:
                for h in self.user.hidden():
                    fid = by_hash.get(h["film_hash"])
                    if fid is None:
                        continue
                    for r in self._same_shots(fid, h["start_time"], h["end_time"]):
                        rows[r] = h["id"]
            self.hidden_rows = rows

    def refresh_film(self, film_hash: str) -> None:
        """Marks of one film anew, the rest as they were: hiding does not recompute all marks
        with a query for each."""
        fid = next((f["id"] for f in self.index.films if f["file_hash"] == film_hash), None)
        if fid is None:
            return
        marks = self.user.hidden_for(film_hash)
        with self.hidden_lock:
            rows = {r: m for r, m in self.hidden_rows.items() if self.index.film_of[r] != fid}
            mine: dict[int, int] = {}
            with self.lock:
                for h in marks:   # the same order as in refresh_hidden: the same result on ties
                    for r in self._same_shots(fid, h["start_time"], h["end_time"]):
                        mine[r] = h["id"]
            rows.update(mine)
            self.hidden_rows = rows

    def _same_shots(self, film_id: int, start: float, end: float) -> list[int]:
        """The shot a mark belongs to: among shots within the tolerance on both edges, the closest by the sum
        of edge shifts, the first on a tie. One mark hides at most one shot, otherwise neighbouring
        shots shorter than the tolerance would be hidden together."""
        from .userdb import SAME_SHOT_TOLERANCE as tol

        return [r["row"] for r in self.index.conn.execute(
            "SELECT row FROM shots WHERE film_id = ? AND start_time BETWEEN ? AND ? "
            "AND end_time BETWEEN ? AND ? ORDER BY abs(start_time - ?) + abs(end_time - ?), row LIMIT 1",
            (film_id, start - tol, start + tol, end - tol, end + tol, start, end))]

    def _marks_of(self, row: int, film_hash: str) -> list[int]:
        """Marks that hide exactly this shot."""
        fid = int(self.index.film_of[row])
        with self.lock:
            return [h["id"] for h in self.user.hidden_for(film_hash)
                    if self._same_shots(fid, h["start_time"], h["end_time"]) == [row]]

    def hide(self, shot_id: str) -> dict:
        row = self.row(shot_id)
        rec = self.shot_record(row)
        film_hash = self.index.film(row)["file_hash"]
        if not self._marks_of(row, film_hash):
            # A neighbouring shot's mark within the tolerance does not hide this shot: it needs its own, exact match.
            self.user.hide(film_hash, rec["start_time"], rec["end_time"], tol=0.0)
        self.refresh_film(film_hash)
        return {"id": shot_id, "hidden": True}

    def unhide(self, shot_id: str) -> dict:
        row = self.row(shot_id)
        film_hash = self.index.film(row)["file_hash"]
        self.user.unhide_ids(self._marks_of(row, film_hash))   # marks of neighbouring shots stay
        self.refresh_film(film_hash)
        return {"id": shot_id, "hidden": False}

    def remove_mark(self, mark_id: int) -> dict:
        m = self.user.mark(mark_id)
        if m is None or not self.user.unhide(mark_id):
            raise ApiError(404, "mark_not_found")
        self.refresh_film(m["film_hash"])
        return {"mark": mark_id, "removed": True}

    def hidden_list(self) -> dict:
        """All marks. Each with the shot of the current index, if there is one."""
        by_hash = {f["file_hash"]: f for f in self.index.films}
        marks_to_row = {}
        for r, mark in self.hidden_rows.items():
            marks_to_row.setdefault(mark, r)
        items = []
        for h in self.user.hidden():
            row = marks_to_row.get(h["id"])
            f = by_hash.get(h["film_hash"])
            title_ru, title_en = split_title(f["title"] if f else None)
            items.append({
                "mark": h["id"], "film": h["film_hash"][:8], "title_ru": title_ru, "title_en": title_en,
                "start": round(h["start_time"], 3), "end": round(h["end_time"], 3), "hidden_at": h["hidden_at"],
                "shot": self.shot_json(row) if row is not None else None,
            })
        return {"items": items}

    # --- results -------------------------------------------------------------------

    def _filters(self, q: Query, extra_exclude: set[int] = frozenset(),
                 text: str | None = None, model_text: str | None = None) -> tuple[Filters, Order]:
        """model_text: the query as it went to the model (a Russian query after the glossary), for the rules that
        keep dark and flat shots up when the query asks for them."""
        films = not_films = None
        if q.films:
            for f in q.films:
                self.film_row(f)
            films = set(q.films)
        if q.not_films:
            for f in q.not_films:
                self.film_row(f)
            not_films = set(q.not_films)
        try:
            f, order = flt.parse(q.raw or flt.Raw(), self.index, self.order)
        except flt.BadParam as e:
            key = e.args[0]
            label = flt.NAMES.get(f"pos.{key}", flt.NAMES.get(key, key))
            raise ApiError(400, "bad_param", field=label) from None
        f.films, f.not_films, f.min_duration, f.max_duration = films, not_films, q.min_duration, q.max_duration
        f.exclude_rows = set(self.hidden_rows) | set(extra_exclude)
        if order.titles and flt.mentions_text(text):
            order.titles = False  # the query itself asks for text: captions are not pushed down
        if flt.mentions_dark(model_text or text) or "night" in order.prefer:
            order.dark = False  # the query itself asks for night or darkness: dark shots are not pushed down
        if flt.mentions_flat(model_text or text):
            order.flat = False  # the query asks for glare, a flare or a flat frame: empty ones stay up
        order.per_film = q.per_film
        return f, order

    @staticmethod
    def _limit(q: Query) -> int:
        limit = q.page * q.size + 1
        if (q.page - 1) * q.size >= MAX_RESULTS:
            raise ApiError(400, "page_too_far", max=MAX_RESULTS)
        return min(limit, MAX_RESULTS + 1)

    def _page(self, hits: list[Hit], q: Query, took_ms: float | None = None, unlimited: bool = False,
              **extra) -> dict:
        """A results page. Results do not page past MAX_RESULTS, except the film strip (unlimited).
        The last page does not cross the limit: the shot number MAX_RESULTS + 1 is not in the answer."""
        limit = None if unlimited else MAX_RESULTS
        lo = (q.page - 1) * q.size
        hi = lo + q.size if limit is None else min(lo + q.size, limit)
        page = hits[lo:hi]
        items = [self.shot_json(h.row, h) for h in page]
        self._mark_boards(items, [self._whole(h.row, x) for h, x in zip(page, items)])
        out = {"items": items, "page": q.page, "size": q.size,
               "has_more": len(hits) > hi and (limit is None or hi < limit)}
        if took_ms is not None:
            out["took_ms"] = round(took_ms, 1)
        out.update(extra)
        return out

    def _whole(self, row: int, item: dict) -> tuple[str, int, int]:
        return self.index.film(row)["file_hash"], item["start_frame"], item["end_frame"]

    def _mark_boards(self, items: list[dict], spans: list[tuple[str, int, int]]) -> None:
        """The boards field of the cards: collections that already hold what the card adds, the most recently changed
        first. spans: the film hash and the frames of each card, the whole shot or a phrase. A segment with other
        edges does not count: a click on "+" on the card would add another item, and the mark means exactly "this no
        longer needs adding"."""
        try:
            names = {b["id"]: b["name"] for b in self.user.boards()}
            if not names:
                return
            marks = []
            for item, span in zip(items, spans):
                has = self.user.boards_with(*span)
                if has:
                    marks.append((item, [{"id": b, "name": name} for b, name in names.items() if b in has]))
        except UserDBBusyError:
            return    # collections db locked by another program: results go without marks
        for item, boards in marks:
            item["boards"] = boards

    def search_vector(self, v: np.ndarray, q: Query, exclude: set[int] = frozenset(),
                      text: str | None = None, source: int | None = None, model_text: str | None = None,
                      closeness: np.ndarray | None = None,
                      words: np.ndarray | None = None,
                      told: np.ndarray | None = None) -> tuple[list[Hit], dict, Order, float | None]:
        """Results, the removed field and the closeness: how close the closest shot the filters allow comes to the
        closeness vector (v itself, or the query without the feedback shift), with no order adjustments; None
        without a closeness vector or without such shots.
        removed: how many shots the active filters removed from this page.
        Counted like this: results without filters (the same order, shots hidden with the "Hide shot"
        button do not count), places from (page-1)*size to page*size; of the shots there, total were removed by
        at least one filter, by tells how many each one removed (a shot may fall under several).
        The interface adds the numbers up over the loaded pages.
        words: the share of the query's words in each shot's caption (Captions.match), added with [order]
        caption_weight to the order only: the closeness stays about the picture.
        told: only the shots with a share here (Captions.told), a fuller line first, then a closer picture."""
        f, order = self._filters(q, exclude, text, model_text)
        if source is not None and self.index.is_dark(source, self.order):
            order.dark = False  # "similar" to a dark shot: dark shots are what is wanted
        if source is not None and self.index.is_flat(source, self.order.flat_level):
            order.flat = False  # "similar" to an empty frame: such frames are what is wanted
        limit = self._limit(q)
        mix = self.order if order.mix else None
        if mix is not None and source is not None:
            # "Similar": the same windows as in search, without the margin. Shots of the source's own scene are
            # nearly always far closer than any other film, and with the margin they would fill the whole first
            # screen. Extra shots of a film go lower and do not disappear; mix=0 gives plain closeness.
            mix = replace(self.order, mix_margin=float("inf"), head_margin=float("inf"))
        if order.per_film:
            # Hard limit: in any size places in a row at most per_film shots of a film, the extra ones go
            # lower (to the next pages) instead of vanishing. A shot of another film moves up however much worse it is.
            mix = replace(self.order, mix_window=q.size, mix_cap=order.per_film, mix_margin=float("inf"),
                          head_places=0)
        # Near-duplicates lower: text search only. "Similar" looks for exactly such shots, and per_film is a hard
        # limit per page that moving shots after the mixing would break.
        dups = order.dups and source is None and mix is not None and not order.per_film
        vectors = self.index.vectors if dups else None
        with self.lock:
            s = self.index.scores(v)
            adj = self.index.adjust(s, order, self.order)
            if words is not None and self.order.caption_weight > 0:
                adj = adj + np.float32(self.order.caption_weight) * words
            base, parts = self.index.masks(f)
            if told is not None:
                adj = adj + np.float32(TOLD_FIRST) * told
                base = base & (told > 0)
            m = base.copy()
            for pm in parts.values():
                m &= pm
            hits = rank(adj, m, self.index.film_of, limit, mix=mix, vectors=vectors)
            self.index.add_times(hits, np.asarray(v, np.float32).reshape(-1))
            closest = None
            if closeness is not None and m.any():
                raw = s if closeness is v else self.index.scores(closeness)
                closest = float(raw[m].max())
            removed = {"total": 0, "by": {}}
            if parts:
                lo, hi = (q.page - 1) * q.size, q.page * q.size
                top = rank(adj, base, self.index.film_of, hi, mix=mix, vectors=vectors)[lo:hi]
                rows = np.array([h.row for h in top], dtype=np.int64)
                if len(rows):
                    removed["total"] = int((~m[rows]).sum())
                    removed["by"] = {k: int((~pm[rows]).sum()) for k, pm in parts.items()}
                else:
                    removed["by"] = {k: 0 for k in parts}
        return hits, removed, order, closest

    def need_films(self) -> None:
        """Search and Similar need at least one film in the index: without films they say so and point to the
        archives instead of answering with an empty page."""
        if not self.index.films:
            raise ApiError(409, "no_films")

    @staticmethod
    def _order_json(order: Order) -> dict:
        return {"mix": order.mix, "titles": order.titles, "prefer": sorted(order.prefer)}

    def feedback(self, more: list[str] | None, less: list[str] | None) -> tuple[np.ndarray | None, set[int]]:
        """"More like this, less like this": the shift of the query vector ([search] more_weight, less_weight) and
        the rows of the marked shots, which leave the results (they have been seen). None: no marks."""
        more_rows = list(dict.fromkeys(self.row(s) for s in more or []))
        less_rows = [r for r in dict.fromkeys(self.row(s) for s in less or []) if r not in more_rows]
        if not more_rows and not less_rows:
            return None, set()
        st = self.index.settings
        shift = np.zeros(self.index.vectors.shape[1], np.float32)
        if more_rows:
            shift += np.float32(st.more_weight) * np.asarray(self.index.vectors[more_rows], np.float32).mean(axis=0)
        if less_rows:
            shift -= np.float32(st.less_weight) * np.asarray(self.index.vectors[less_rows], np.float32).mean(axis=0)
        return shift, set(more_rows) | set(less_rows)

    def search_text(self, text: str, q: Query, more: list[str] | None = None, less: list[str] | None = None) -> dict:
        """more, less: shots marked "more like this" and "less like this" (feedback)."""
        import time

        text = " ".join((text or "").split())
        if not text:
            raise ApiError(400, "query_empty")
        self.need_films()
        t0 = time.perf_counter()
        shift, marked = self.feedback(more, less)
        # A Russian query is translated with the glossary; what went to the model is returned in searched_as only
        # if the glossary replaced something. The "captions lower" rule looks at the query as written.
        g = self.glossary.translate(text) if self.glossary is not None else None
        model_text = g.text if g is not None and g.changed else text
        v = text_v = self.encode_text([model_text])[0]
        if shift is not None:
            v = np.asarray(v, np.float32) + shift
        hits, removed, order, closest = self.search_vector(v, q, marked, text=text, model_text=model_text,
                                                           closeness=v if shift is None else text_v,
                                                           words=self.captions.match(model_text))
        extra = {"searched_as": model_text} if model_text != text else {}
        # Words the glossary does not know that went to the model in Russian: the site shows them under
        # "Searched as" so that it is clear not everything was translated.
        if g is not None and g.unknown:
            extra["not_translated"] = list(dict.fromkeys(g.unknown))
        # No shot the filters allow comes as close as the model threshold: nothing close in the library, results show
        # the nearest. The threshold is about how close the text itself comes, so the closeness is taken without the
        # feedback shift and without order adjustments (defects, fragments, captions, prefer).
        if self.model.close_match is not None and closest is not None and closest < self.model.close_match:
            extra["no_close_match"] = True
        return self._page(hits, q, 1000 * (time.perf_counter() - t0), removed=removed,
                          order=self._order_json(order), **extra)

    def search_told(self, text: str, q: Query) -> dict:
        """Shots whose caption names what the query asks (Captions.told), up to q.size; the same filters and order
        rules as in search_text. Empty without captions and with [order] caption_weight = 0."""
        text = " ".join((text or "").split())
        if not text:
            raise ApiError(400, "query_empty")
        self.need_films()
        g = self.glossary.translate(text) if self.glossary is not None else None
        model_text = g.text if g is not None and g.changed else text
        told = self.captions.told(model_text) if self.order.caption_weight > 0 else None
        if told is None:
            self._filters(q)     # a wrong filter is refused here too
            return self._page([], q)
        hits, _, _, _ = self.search_vector(self.encode_text([model_text])[0], q, text=text, model_text=model_text,
                                           told=told)
        return self._page(hits, q)

    def similar(self, shot_id: str, q: Query) -> dict:
        import time

        self.need_films()
        t0 = time.perf_counter()
        row = self.row(shot_id)
        hits, removed, order, _ = self.search_vector(self.index.vector(row), q, {row}, source=row)
        return self._page(hits, q, 1000 * (time.perf_counter() - t0), source=self.shot_json(row),
                          removed=removed, order=self._order_json(order))

    def showcase(self, q: Query, seed: int | None = None) -> dict:
        """The home page showcase: shots of different films mixed, without a query.

        seed sets the order: with one seed pages match without repeats, with a new seed
        the results differ (the interface takes a new one on every visit). Films go in rounds in random
        order, one shot per round, so a film gets a second shot only after every film has had one.
        Query filters apply as in search. This is a showcase, not search results: it does not
        take shots hidden with the button, dialogue, shots with subtitles, frames with text or graphics, blank
        frames or shots shorter than SHOWCASE_MIN_SECONDS (the rule that automatic checks never hide shots applies
        to search results). If the user asks for such shots with a filter (has=dialog, has=text, max=1),
        they are not cut; blank frames have no filter and always stay out."""
        import random
        import time

        t0 = time.perf_counter()
        if seed is None:
            seed = random.randrange(2**31)
        f, _ = self._filters(q)
        limit = self._limit(q)
        with self.lock:
            m = self.index.mask(f)
            if q.films:
                # A film is chosen (Films tab): all its shots in order,
                # as in the film, without the showcase cuts. Other filters work as usual.
                rows = np.flatnonzero(m)
                rows = rows[np.lexsort((self.index.frame_lo[rows], self.index.film_of[rows]))][:limit].tolist()
            else:
                for key in SHOWCASE_SKIP:
                    if key not in f.has:
                        m &= ~self.index.attr_flag(key)
                if "text" not in f.has and "text" in self.index.attr_col:
                    # A threshold stricter than the attribute exists only for models in SHOWCASE_TEXT_MAX: for a new
                    # model without a chosen value the showcase cuts text by the attribute alone instead of failing.
                    text_max = SHOWCASE_TEXT_MAX.get(self.model.name)
                    if text_max is not None:
                        m &= self.index.attrs[:, self.index.attr_col["text"]] < text_max
                    m &= ~self.index.attr_flag("text")
                if q.max_duration is None or q.max_duration >= SHOWCASE_MIN_SECONDS:
                    m &= self.index.duration >= SHOWCASE_MIN_SECONDS
                m &= ~self.index.flat(self.order.flat_level)  # showcase: no empty frames on the home page
                rows = showcase_rows(m, self.index.film_of, seed, limit)
        lo = (q.page - 1) * q.size
        hi = min(lo + q.size, MAX_RESULTS)
        page = rows[lo:hi]
        items = [self.shot_json(r) for r in page]
        self._mark_boards(items, [self._whole(r, x) for r, x in zip(page, items)])
        return {"items": items, "page": q.page, "size": q.size, "seed": seed,
                "has_more": len(rows) > hi and hi < MAX_RESULTS,
                "took_ms": round(1000 * (time.perf_counter() - t0), 1)}

    def filters(self) -> dict:
        return flt.describe(self.index, self.order)

    def themes(self) -> dict:
        return {"groups": flt.read_themes(self.themes_file)}

    def _film_rows(self, fid: int) -> list[tuple[int, float]]:
        """Film shots in order (index row, start), except those hidden with the "Hide shot" button."""
        with self.lock:
            rows = self.index.conn.execute(
                "SELECT row, start_time FROM shots WHERE film_id = ? ORDER BY start_time", (fid,)).fetchall()
        return [(r["row"], r["start_time"]) for r in rows if r["row"] not in self.hidden_rows]

    def film_json(self, f: dict, shots: int | None = None) -> dict:
        ru, en = split_title(f["title"])
        out = {"id": f["file_hash"][:8], "title_ru": ru, "title_en": en, "year": f["year"],
               "duration": round(f["duration"] or 0, 2),
               # Optional fields: an index without them gives None.
               "director": f.get("director") or None, "rights": f.get("rights") or None,
               "attribution": f.get("attribution") or None, "burned_in": self.burned.get(f["file_hash"], []),
               # What the film is, from the catalog, and its folder inside the films folder ("/": outside folders).
               "type": self.index.f_type[f["id"]] or None, "folder": self.index.f_folder[f["id"]],
               # Decades on screen: shown in place of a missing year.
               "era": sorted(self.index.f_eras[f["id"]]),
               # Shooting country from the catalog: codes in order and mixed; an empty list means unknown.
               "country": self.country.get(f["file_hash"], []),
               # Genre and frame size: the bridge shows them in the film list (filters kind and res).
               "kind": f.get("kind") or None, "width": f.get("width"), "height": f.get("height")}
        if shots is not None:
            out["shots"] = shots
        return out

    def film_shots(self, film_id: str, q: Query, at: str | None = None) -> dict:
        """All film shots in order, except hidden ones. Filters do not apply here: this is viewing
        the whole film.
        at: a shot of this film; then the page it stands on is returned (q.page does not matter),
        and the answer has position: its place in the film from zero. A hidden shot is not on the strip,
        then position belongs to the nearest next one."""
        fid = self.film_ids[self.film_row(film_id)["file_hash"][:8]]
        rows = self._film_rows(fid)
        extra = {}
        if at is not None:
            row = self.row(at)
            if self.index.film(row)["id"] != fid:
                raise ApiError(404, "shot_not_found", id=at[:40])
            start = self.shot_record(row)["start_time"]
            pos = next((i for i, (r, t) in enumerate(rows) if r == row or t >= start), max(len(rows) - 1, 0))
            q = Query(page=pos // q.size + 1, size=q.size)
            extra["position"] = pos
        # The search results limit (MAX_RESULTS) does not apply to the film strip: this is viewing the whole
        # film, and a long film can have more than 2000 shots.
        hits = [Hit(r, 0.0) for r, _ in rows]
        return self._page(hits, q, unlimited=True, film=self.film_json(self.index.films[fid], len(rows)),
                          total=len(rows), **extra)

    def films(self) -> dict:
        """Films for the gallery: each with its first shot (the film page opens from it)
        and a frame from the shot at a third of the film, where the titles are usually over."""
        items = []
        for f in self.index.films:
            rows = self._film_rows(f["id"])
            item = self.film_json(f, len(rows))
            item["first_shot"] = item["cover"] = None
            if rows:
                third = rows[0][1] + ((f["duration"] or 0) - rows[0][1]) / 3
                cover = next((r for r, t in reversed(rows) if t <= third), rows[0][0])
                item["first_shot"] = self.shot_id(rows[0][0])
                c = self.shot_json(cover)
                item["cover"] = c["thumbs"][c["poster"]] if c["thumbs"] else None
            items.append(item)
        items.sort(key=lambda x: (x["title_en"].lower(), x["title_ru"].lower(), x["year"] or 0))
        return {"items": items}

    # --- shot description --------------------------------------------------------------

    def shot_json(self, row: int, hit: Hit | None = None) -> dict:
        rec = self.shot_record(row)
        f = self.index.film(row)
        sid = f"{f['file_hash'][:8]}-{rec['shot_no']}"
        start, end = rec["start_time"], rec["end_time"]
        dur = end - start
        n = len(json.loads(rec["thumb_paths"] or "[]"))
        thumbs = [f"/media/thumbs/{sid}/{k}?v={self.version}" for k in range(n)]
        best = hit.time if hit is not None else None
        poster = min(range(n), key=lambda k: abs(start + THUMB_SHARES[min(k, 2)] * dur - best)) \
            if (best is not None and n) else (1 if n > 1 else 0)
        ru, en = split_title(f["title"])
        out = {
            "id": sid, "film": f["file_hash"][:8], "shot_no": rec["shot_no"],
            "tc_in": timecode(rec["start_frame"], Fraction(f["fps"])),
            "title_ru": ru, "title_en": en, "year": f["year"], "type": self.index.f_type[f["id"]] or None,
            "start": round(start, 4), "end": round(end, 4), "duration": round(dur, 3),
            "start_frame": rec["start_frame"], "end_frame": rec["end_frame"],
            "fps": float(Fraction(f["fps"])), "thumbs": thumbs, "poster": poster,
            "proxy": f"/media/proxy/{f['file_hash'][:8]}",
            "res": res_label(f["width"], f["height"]),
            "era": sorted(self.index.f_eras[f["id"]]),
            "hidden": row in self.hidden_rows,
            "dialog": bool(self.index.is_dialog[row]),
            "subs": bool(self.index.has_subs[row]),
            # Nearly black: the same mark as the "near-black lower" rule ([order] dark_level, dark_share). The bridge
            # uses it to keep such shots off the top of a sheet merged from several phrasings. False if brightness
            # and black share are unknown.
            "dark": self.index.is_dark(row, self.order),
            # What the shot shows in one line (pipeline captions); null without one.
            "caption": self.captions.line(row),
        }
        if hit is not None:
            out["score"] = round(hit.score, 4)
            out["best_time"] = None if best is None else round(best, 4)
            # The film time the shot page and the bridge sheet open the shot at; null: from its start.
            out["open_at"] = out["best_time"] if best is not None and dur >= LONG_SHOT and best - start >= FAR_MOMENT \
                else None
        return out

    def card(self, shot_id: str, to: str | None = None) -> dict:
        """The shot page's data. to: the other end of a range of shots of the same film, its phrases then cover the
        whole range."""
        row = self.row(shot_id)
        rec = self.shot_record(row)
        f = self.index.film(row)
        fps = Fraction(f["fps"])
        out = self.shot_json(row)
        frames = rec["end_frame"] - rec["start_frame"]
        narrow = bool(self.index.narrow[row] or self.index.f_narrow[f["id"]])
        file_ratio = f["width"] / f["height"] if f["width"] and f["height"] else 16 / 9
        aspect = f.get("aspect") or file_ratio
        out.update({
            "start_frame": rec["start_frame"], "end_frame": rec["end_frame"], "frames": frames,
            "tc_in": timecode(rec["start_frame"], fps),
            "tc_out": timecode(rec["end_frame"] - 1, fps),   # the last frame of the shot, like Out in an editing app
            "tc_duration": timecode(frames, fps),
            "fps_text": f"{float(fps):.3f}".rstrip("0").rstrip("."),
            "width": f["width"], "height": f["height"],
            "original": self.original(f),
            "dialog_score": round(float(rec.get("dialog_score") or 0), 4),
            "kind": f.get("kind") or None,
            "bw": bool(self.index.is_bw[row]),
            "narrow": narrow,
            # Bars on the sides of a wide frame: found in this shot's frame of a film shown wide, or cut off a wide file
            # for the whole film. Otherwise a narrow shot is a narrow file. aspect: width to height of the picture.
            "pillarbox": narrow and (aspect >= NARROW_FILM or file_ratio >= WIDE_FILE),
            "aspect": round(aspect, 2),
            # Frame attributes in small print on the shot page: score and on/off (why a filter removed the shot).
            "attrs": [{"key": a["key"], "on": bool(self.index.attr_flag(a["key"])[row]),
                       "score": round(float(self.index.attrs[row, j]), 3)}
                      for j, a in enumerate(self.index.attr_specs)],
            # Real frame rate for "1 frame": position i is a new frame if floor((i - phase) * q)
            # grows, q = real_fps / fps (server/cadence.py). None means the film's frames go one after another.
            "real_fps": float(Fraction(f["real_fps"])) if f.get("real_fps") else None,
            "cadence_phase": f.get("cadence_phase"),
            "director": f.get("director") or None, "rights": f.get("rights") or None,
            "attribution": f.get("attribution") or None,
            "burned_in": self.burned.get(f["file_hash"], []),
            "country": self.country.get(f["file_hash"], []),
            # The film mixes footage from different years (catalog mixed column): the shot page says so.
            "mixed": f["file_hash"] in self.mixed,
            "export": {"margin": self.exporter.s.margin, "margin_seconds": self.exporter.s.margin_seconds,
                       "max_seconds": self.exporter.s.max_seconds},
            # Grid positions where the film has frames: the start and end cannot move beyond them.
            "film_first_frame": round((f.get("video_start") or 0.0) * fps),
            "film_end_frame": round((f.get("video_end") or f["duration"] or 0.0) * fps),
        })
        # Phrases said during the shot (pipeline speech), for the shot page and the bridge's card.
        ends = [rec]
        if to and self.index.film(self.row(to))["id"] == f["id"]:
            ends.append(self.shot_record(self.row(to)))
        out["speech"] = self.speech.said_in(f["id"], min(x["start_time"] for x in ends), max(x["end_time"] for x in ends))
        with self.lock:
            before = [r["row"] for r in self.index.conn.execute(
                "SELECT row FROM shots WHERE film_id = ? AND start_time < ? ORDER BY start_time DESC LIMIT 4",
                (f["id"], rec["start_time"]))]
            after = [r["row"] for r in self.index.conn.execute(
                "SELECT row FROM shots WHERE film_id = ? AND start_time > ? ORDER BY start_time LIMIT 4",
                (f["id"], rec["start_time"]))]
        out["neighbors"] = [self.shot_json(r) for r in reversed(before)] + [out_short(out)] + \
            [self.shot_json(r) for r in after]
        return out

    # --- words said in the films -------------------------------------------------------

    def said(self, say: str, size: int = 24, in_a_row: bool = False, films: list[str] | None = None,
             not_films: list[str] | None = None, not_folders: list[str] | None = None) -> dict:
        """Search by words said in the films (server/speech.py), for the bridge and the site. in_a_row: only where the
        words are said in a row. films, not_films (ids) and not_folders: the Film filter, as in the search. Each item
        is a phrase found, best first, with the range that cuts exactly that phrase: shot (the shot it starts in), to
        (the shot it ends in, if another one) and shift_start, shift_end in film frames, as export and collections take
        them. count: the phrases found, without those left out on the way to the last item. films: how many films of the
        index have recognized speech (0: pipeline speech hasn't been run), languages: those films by the language
        spoken."""
        if not isinstance(say, str) or not spch.terms(say):
            raise ApiError(400, "say_empty")
        found, hits, asked = self.speech.find(say)
        if films or not_films or not_folders:
            only, without, out = set(films or []), set(not_films or []), {folder_key(x) for x in not_folders or []}

            def kept(fid: int) -> bool:
                film = self.index.films[fid]["file_hash"][:8]
                return (not only or film in only) and film not in without \
                    and folder_key(self.index.f_folder[fid]) not in out
            hits = [h for h in hits if kept(self.speech.film[h.first])]
        if in_a_row:
            hits = [h for h in hits if h.kind == "phrase"]
        if hits:
            found = "phrase" if any(h.kind == "phrase" for h in hits) else "words"
        items, spans, out_of_reach = [], [], 0
        for h in hits:
            if len(items) >= size:
                break
            found_at = self._said_item(h)
            if found_at is None:
                out_of_reach += 1
            else:
                items.append(found_at[0])
                spans.append(found_at[1])
        self._mark_boards(items, spans)
        return {"say": say, "found": found if items else None, "count": len(hits) - out_of_reach, "of": asked,
                "films": self.speech.films, "languages": self.speech.languages(), "items": items}

    def _said_item(self, h: "spch.Hit") -> tuple[dict, tuple[str, int, int]] | None:
        """One phrase found and its span for _mark_boards: the frames that cover it on the film's grid (a moment t
        falls in the frame at floor(t * fps)) and the shots over them. A phrase over a gap the index leaves out (black frames, a
        dissolve) takes the nearest shot with its edge moved. None if any shot its cut shows is hidden.

        The numbers are ones the bridge and the export take as they are: an edge moves outward by at most
        spch.OUT_FRAMES (a phrase over a longer gap is cut to that, one with no shot that near is left out), a
        range spans at most spch.RANGE_SHOTS shot numbers (a phrase over a faster cut ends with the last of
        them), and a phrase deeper than MAX_SHIFT frames into a shot is left out."""
        sp = self.speech
        fid = sp.film[h.first]
        f = self.index.films[fid]
        fps = Fraction(f["fps"])
        first_frame = round((f.get("video_start") or 0.0) * fps)
        end_frame = round((f.get("video_end") or f["duration"] or 0.0) * fps)
        t0, t1 = sp.start[h.first], sp.end[h.last]
        lo = max(first_frame, math.floor(t0 * fps))
        hi = max(lo + 1, min(end_frame, math.ceil(t1 * fps)) if end_frame > first_frame else math.ceil(t1 * fps))
        q = "SELECT row, shot_no, start_frame, end_frame FROM shots WHERE film_id = ? "
        with self.lock:
            rows = self.index.conn.execute(q + "AND end_frame > ? AND start_frame < ? ORDER BY start_frame",
                                           (fid, lo, hi)).fetchall()
            if not rows:
                near = [r for r in (
                    self.index.conn.execute(q + "AND end_frame <= ? ORDER BY end_frame DESC LIMIT 1", (fid, lo)).fetchone(),
                    self.index.conn.execute(q + "AND start_frame >= ? ORDER BY start_frame LIMIT 1", (fid, hi)).fetchone())
                        if r is not None]
                rows = sorted(near, key=lambda r: min(abs(r["end_frame"] - lo), abs(r["start_frame"] - hi)))[:1]
        if not rows:
            return None
        first = rows[0]
        kept = [r for r in rows if r["shot_no"] - first["shot_no"] < spch.RANGE_SHOTS]
        if any(r["row"] in self.hidden_rows for r in kept):
            return None
        last = kept[-1]
        lo = max(lo, first["start_frame"] - spch.OUT_FRAMES)
        hi = min(hi, last["end_frame"] + (spch.OUT_FRAMES if len(kept) == len(rows) else 0))
        if hi <= lo or lo - first["start_frame"] > MAX_SHIFT or last["end_frame"] - hi > MAX_SHIFT:
            return None
        a, b = self.shot_id(first["row"]), self.shot_id(last["row"])
        ru, en = split_title(f["title"])
        base = self.shot_json(int(first["row"]))
        shift_start, shift_end = lo - first["start_frame"], hi - last["end_frame"]
        item = {"shot": a, "to": b if b != a else None, "shift_start": shift_start, "shift_end": shift_end,
                # For the site's card: what the shot page opens, the frame near the phrase and the proxy to play.
                "link": range_link(a, b, shift_start, shift_end), "thumbs": base["thumbs"],
                "poster": range_poster(base, t0, t1), "proxy": base["proxy"], "fps": base["fps"], "era": base["era"],
                "type": base["type"], "boards": [],
                "start": round(t0, 3), "end": round(t1, 3), "duration": round(float((hi - lo) / fps), 3),
                "tc_in": timecode(lo, fps), "tc_out": timecode(hi - 1, fps),
                "text": " ".join(sp.text[h.first:h.last + 1]), "kind": h.kind,
                "film": f["file_hash"][:8], "title_ru": ru, "title_en": en, "year": f["year"],
                "country": self.country.get(f["file_hash"], []), "language": sp.language.get(fid)}
        return item, (f["file_hash"], lo, hi)

    # --- export --------------------------------------------------------------------

    def export_film(self, f: dict) -> Film:
        ru, en = split_title(f["title"])
        return Film(file_hash=f["file_hash"], path=f.get("path") or "", size=f.get("file_size") or -1,
                    mtime_ns=f.get("file_mtime_ns") or -1, fps=Fraction(f["fps"]), title_ru=ru, title_en=en,
                    year=f["year"], video_start=f.get("video_start") or 0.0,
                    video_end=f.get("video_end") or f["duration"] or 0.0,
                    format_start=f.get("format_start") or 0.0, has_audio=bool(f.get("has_audio")),
                    # Real frame rate from the picture (server/cadence.py): the prepare step writes it only
                    # if the film has repeated frames; otherwise empty.
                    real_fps=Fraction(f["real_fps"]) if f.get("real_fps") else None,
                    cadence_phase=f.get("cadence_phase"), rights=f.get("rights") or "")

    def export(self, shot_id: str, mode: str = "exact", audio: bool = True, margin: bool | None = None,
               start: int = 0, end: int = 0, to: str | None = None) -> dict:
        """Cuts the shot (or takes it from the cache) and returns the file description and the download URL.
        start, end: shift of the first frame and of the end in film frames (minus is earlier, plus is later).
        to: another shot of the same film; then the piece from the start of the first of the two to the
        end of the last is cut, with everything between them (hidden shots, fades, dissolves)."""
        return self._export(shot_id, mode, audio, margin, start, end, to)[0]

    def export_moment(self, shot_id: str, mode: str = "exact", audio: bool = True, margin: bool | None = None,
                      start: int = 0, end: int = 0, to: str | None = None) -> tuple[dict, float, float]:
        """export() and where the asked range lies inside the file: head is how many seconds the file runs before
        the range's first frame, tail how many after its end (the handles; 0 without them). The AE and PR buttons
        trim the clip to the range with them."""
        out, film, shot = self._export(shot_id, mode, audio, margin, start, end, to)
        m = margin_frames(film.fps, self.exporter.s.margin_seconds) if out["margin"] else 0
        lo, hi = bounds(film, shot, m, start, end)
        mlo, mhi = bounds(film, shot, 0, start, end)
        if out["mode"] == "exact":      # the file is exactly positions lo .. hi-1
            head, tail = float((mlo - lo) / film.fps), float((hi - mhi) / film.fps)
        else:
            head = slot_time(film, shot, mlo) - out["start"]
            tail = out["end"] - slot_time(film, shot, mhi)
        return out, round(max(0.0, head), 4), round(max(0.0, tail), 4)

    def _export(self, shot_id: str, mode: str, audio: bool, margin: bool | None, start: int, end: int,
                to: str | None) -> tuple[dict, Film, Shot]:
        row = self.row(shot_id)
        rec = self.shot_record(row)
        f = self.index.film(row)
        if margin is None:
            margin = self.exporter.s.margin
        shot = Shot(shot_id, rec["start_time"], rec["end_time"], rec["start_frame"], rec["end_frame"])
        if to and to != shot_id:
            row2 = self.row(to)
            if self.index.film(row2)["id"] != f["id"]:
                raise ApiError(400, "range_other_film")
            rec2 = self.shot_record(row2)
            a, b = sorted([(rec, shot_id), (rec2, to)], key=lambda x: x[0]["start_time"])
            shot = Shot(f"{a[1]}..{b[1]}", a[0]["start_time"], b[0]["end_time"], a[0]["start_frame"],
                        b[0]["end_frame"])
        film, opts = self.export_film(f), Options(mode, audio, margin, start, end)
        try:
            res = self.exporter.export(film, shot, opts)
        except ExportError as e:
            raise ApiError(e.status, e.code, **e.params) from None
        out = res.to_json()
        out["url"] = f"/media/exports/{res.key}"
        out["shot"] = shot_id
        if to and to != shot_id:
            out["to"] = to
        return out, film, shot

    def export_file(self, key: str) -> tuple[Path, str]:
        """The finished file for a key from the export() answer and the download name."""
        try:
            path, meta = self.exporter.file_for(key)
        except ExportError as e:
            raise ApiError(e.status, e.code, **e.params) from None
        film = next((f for f in self.index.films if f["file_hash"][:16] == key[:16]), None)
        if film is None:
            raise ApiError(404, "export_not_found")
        name = download_name(self.export_film(film), meta["first_slot"], meta["last_slot"],
                             Options(meta["mode"], meta["audio"]))
        return path, name

    # --- collections -------------------------------------------------------------------

    def segment(self, shot_id: str, start: int = 0, end: int = 0, to: str | None = None) -> dict:
        """The segment that loops in the shot page player: the shot or the piece up to shot to, edges
        shifted by start and end film frames. The same rules as for export."""
        row = self.row(shot_id)
        rec = self.shot_record(row)
        f = self.index.film(row)
        a = b = rec
        if to and to != shot_id:
            row2 = self.row(to)
            if self.index.film(row2)["id"] != f["id"]:
                raise ApiError(400, "range_other_film")
            a, b = sorted([rec, self.shot_record(row2)], key=lambda x: x["start_time"])
        fps = Fraction(f["fps"])
        piece = Shot(shot_id, a["start_time"], b["end_time"], a["start_frame"], b["end_frame"])
        lo, hi = bounds(self.export_film(f), piece, 0, start, end)
        if hi <= lo:
            raise ApiError(400, "export_empty")
        length = float((hi - lo) / fps)
        if length > self.exporter.s.max_seconds + 1e-6:
            raise ApiError(413, "item_too_long", max=int(self.exporter.s.max_seconds), length=round(length))
        return {"film": f, "fps": fps, "lo": lo, "hi": hi,
                "start_time": a["start_time"] if lo == a["start_frame"] else float(lo / fps),
                "end_time": b["end_time"] if hi == b["end_frame"] else float(hi / fps)}

    def place(self, item: dict) -> bd.Placed | None:
        """Where a collection item stands in the current index. None means the film is no longer in the index."""
        f = self.by_hash.get(item["film_hash"])
        if f is None:
            return None
        fps = Fraction(f["fps"])
        lo, hi = int(item["first_slot"]), int(item["end_slot"])
        if Fraction(item["fps"]) != fps:   # the film grid changed: positions by time
            lo, hi = round(item["start_time"] * fps), round(item["end_time"] * fps)
            hi = max(hi, lo + 1)
        with self.lock:
            first = bd.covering(self.index.conn, f["id"], lo)
            last = bd.covering(self.index.conn, f["id"], hi - 1)
            shots = self.index.conn.execute(
                "SELECT COUNT(*) FROM shots WHERE film_id = ? AND start_frame < ? AND end_frame > ?",
                (f["id"], hi, lo)).fetchone()[0]
        if first is None or last is None:
            return None
        return bd.Placed(f, fps, lo, hi, first, last, int(first["row"]), int(last["row"]), int(shots))

    def item_json(self, item: dict, p: bd.Placed | None = None, placed: bool = False) -> dict:
        if not placed:
            p = self.place(item)
        ru, en = split_title(item.get("title"))
        out = {"id": item["id"], "film": item["film_hash"][:8], "title_ru": ru, "title_en": en,
               "year": item.get("year"), "added_at": item["added_at"], "missing": p is None,
               "note": item.get("note") or ""}
        if item.get("place"):    # place in the overall collection order, from 1 (userdb.board_order)
            out["place"] = item["place"]
        if p is None:
            fps = Fraction(item["fps"])
            lo, hi = int(item["first_slot"]), int(item["end_slot"])
            out.update({"start": round(item["start_time"], 4), "end": round(item["end_time"], 4),
                        "duration": round(float((hi - lo) / fps), 3), "frames": hi - lo,
                        "tc_in": timecode(lo, fps), "tc_out": timecode(hi - 1, fps), "thumbs": [], "poster": 0,
                        "link": None})
            return out
        base = self.shot_json(p.first_row)
        first_id = base["id"]
        last_id = self.shot_id(p.last_row, p.last)
        shift_start, shift_end = p.lo - p.first["start_frame"], p.hi - p.last["end_frame"]
        start, end = p.start_time, p.end_time
        ru, en = split_title(p.film["title"])
        out.update({"title_ru": ru, "title_en": en, "year": p.film["year"], "type": base["type"], "era": base["era"],
                    "shot": first_id, "to": last_id if last_id != first_id else None,
                    "shift_start": shift_start, "shift_end": shift_end, "shots": p.shots,
                    "link": range_link(first_id, last_id, shift_start, shift_end),
                    "first_slot": p.lo, "end_slot": p.hi, "frames": p.hi - p.lo, "fps": float(p.fps),
                    "start": round(start, 4), "end": round(end, 4), "duration": round(float((p.hi - p.lo) / p.fps), 3),
                    "tc_in": timecode(p.lo, p.fps), "tc_out": timecode(p.hi - 1, p.fps),
                    "thumbs": base["thumbs"], "poster": range_poster(base, start, end), "proxy": base["proxy"],
                    "hidden": base["hidden"]})
        return out

    def _board(self, board_id: str) -> dict:
        b = self.user.board(board_id) if BOARD_ID_RE.fullmatch(board_id or "") else None
        if b is None:
            raise ApiError(404, "board_not_found")
        return b

    @staticmethod
    def _board_name(name: str | None) -> str:
        name = bd.clean_name(name)
        if not name:
            raise ApiError(400, "board_name_empty")
        if len(name) > bd.MAX_NAME:
            raise ApiError(400, "board_name_long", max=bd.MAX_NAME)
        return name

    def boards(self, shot: str | None = None, start: int = 0, end: int = 0, to: str | None = None,
               clip: str | None = None) -> dict:
        """All collections. With shot: each also gets item, the id of the item with exactly this segment, or None.
        With clip (a Moving Image Archive shot, for the site's Add to collection menu): item is the id of the
        external item with this clip, or None. An id that is not a clip id is in no collection. A collection that
        holds the item also gets line, the script line it is in ("" for none), and lines, the lines of its
        storyboard ([caption, words]), so the menu can put the item under another one.
        cover is the preview of the first shot. A collection without one has cover_links instead: the outside
        cards that can give it a cover (_cover_links); vimeo_covers is the Vimeo cover prefix the page allows, as
        in the collection answer."""
        rows = self.user.boards()
        firsts = self.user.first_items([b["id"] for b in rows])
        has: dict[str, int] | None = None
        if shot:
            seg = self.segment(shot, start, end, to)
            has = self.user.boards_with(seg["film"]["file_hash"], seg["lo"], seg["hi"])
        elif clip is not None:
            key = lk.clip_key(clip)
            has = self.user.boards_with_link("archive", key) if key else {}
        items = []
        for b in rows:
            out = {"id": b["id"], "name": b["name"], "created_at": b["created_at"], "updated_at": b["updated_at"],
                   "count": b["count"], "links_count": b["links_count"], "picked_count": b["picked_count"],
                   "seconds": round(b["seconds"], 2), "cover": None}
            first = firsts.get(b["id"])
            if first is not None:
                j = self.item_json(first)
                out["cover"] = j["thumbs"][j["poster"]] if j["thumbs"] else None
            if out["cover"] is None and b["links_count"]:
                out["cover_links"] = self._cover_links(b["id"])
            if has is not None:
                out["item"] = has.get(b["id"])
                if out["item"] is not None:
                    out |= self._lines_for(b["id"], "item" if shot else "link", out["item"])
            items.append(out)
        return {"items": items, "max_items": bd.MAX_ITEMS, "max_links": lk.MAX_LINKS, "vimeo_covers": vm.THUMB_PREFIX}

    def _lines_for(self, board_id: str, src: str, item_id: int) -> dict:
        """line and lines for one item of a collection (boards). A line's words: its time and text, or its caption."""
        entries = self.user.entries(board_id)
        note = next((e["note"] for e in entries if e["src"] == src and e["id"] == item_id), "")
        _, _, lines = self._story(board_id, entries)
        return {"line": sb.line_key(note), "lines": [[x["line"], sb.words_of(x)] for x in lines if x["line"]]}

    def _cover_links(self, board_id: str) -> list[dict]:
        """Outside cards that can give a collection without shots its cover, in collection order, as
        {kind, frame, thumb}: the first card with the service's own picture (a still frame, a photo picture, a film
        cover; frames.url) and, before it, the first card of each kind with a thumbnail (an archive preview, a
        video cover). The page takes the first one its own checks let through, as on the collection page
        (linkThumb in web/app.js): a kind whose thumbnails it may not show gives way to the next. A card with the
        service's picture always passes, so nothing after it is needed. Empty: no card has a picture yet."""
        out: list[dict] = []
        kinds: set[str] = set()
        for x in self._links(board_id):
            frame = self.frames.url(board_id, x) if self.frames is not None else None
            if frame:
                out.append({"kind": x["kind"], "frame": frame, "thumb": None})
                break
            thumb = x.get("thumb")
            if isinstance(thumb, str) and thumb and x["kind"] not in kinds:
                kinds.add(x["kind"])
                out.append({"kind": x["kind"], "frame": None, "thumb": thumb})
        return out

    def board_create(self, name: str | None) -> dict:
        name = self._board_name(name)
        if self.user.board_count() >= bd.MAX_BOARDS:
            raise ApiError(400, "boards_too_many", max=bd.MAX_BOARDS)
        return self.user.create_board(name) | {"count": 0, "links_count": 0, "picked_count": 0, "seconds": 0.0,
                                               "cover": None}

    def board_rename(self, board_id: str, name: str | None) -> dict:
        self._board(board_id)
        self.user.rename_board(board_id, self._board_name(name))
        return self.user.board(board_id)

    def board_delete(self, board_id: str) -> dict:
        self._board(board_id)
        self.user.delete_board(board_id)
        if self.frames is not None:
            self.frames.drop_board(board_id)
        return {"id": board_id, "deleted": True}

    def board(self, board_id: str, lazy: bool = False) -> dict:
        """A collection. items are only shots; links are external items (server/links.py). Both have
        place: the position in the overall collection order, from 1. count, missing and seconds count only
        shots. picked on shots and external items is the pick mark; picked_count is how many are picked in
        total. vimeo_covers is the Vimeo cover URL prefix the page policy allows (server/app.py, csp): the page
        inserts a Vimeo video cover only if its URL starts with this string.
        A YouTube or Vimeo video with a time has frame: the URL of the still frame of the chosen moment on the
        service (server/frames.py), or null until there is one; likewise a photo has the URL of its
        picture (server/photos.py), and an Internet Archive film or a NASA video the URL of its cover or of the
        chosen moment (server/openarchives.py, server/nasa.py); frames_pending is how many frames and pictures are
        still being taken.
        A photo with a picture has size, [width, height] of the site's full-size photo, when the picture step
        learned it (photos.source_of).
        A photo, Internet Archive film or NASA video without a picture has picture: why there is none
        (Frames.picture: pending, rest or failed with a reason and the final flag): the bridge names such cards
        to Claude during picking, and Claude fixes final photo failures with another page (link_photo).
        lazy (the collection shown by its own page or the bridge): missing frames are queued, and
        frames of removed cards are deleted."""
        b = self._board(board_id)
        entries = self.user.entries(board_id)
        items = [self.item_json(e) | {"picked": e["picked"]} for e in entries if e["src"] == "item"]
        links = [lk.link_json(e) | {"picked": e["picked"]} for e in entries if e["src"] == "link"]
        here = [x for x in items if not x["missing"]]
        extra = {}
        if self.frames is not None:
            if lazy:
                self.frames.sync(board_id, links)
            extra["frames_pending"] = self.frames.want(board_id, links) if lazy else self.frames.pending(board_id)
            queued = self.frames.queued(board_id)            # the queue once for the whole collection
            for x in links:
                x["frame"] = self.frames.url(board_id, x)
                if x["frame"] is not None and x["kind"] == "photo":
                    size = ph.source_of(self.frames.path(board_id, x))
                    if size:
                        x["size"] = list(size)
                if x["frame"] is None and x["kind"] in ("photo", "ia", "nasa"):
                    why = self.frames.picture(board_id, x, queued)
                    if why is not None:
                        x["picture"] = why
        return b | extra | {"items": items, "count": len(items), "missing": len(items) - len(here),
                    "links": links, "links_count": len(links),
                    "picked_count": sum(x["picked"] for x in (*items, *links)),
                    "seconds": round(sum(x["duration"] for x in here), 3), "max_items": bd.MAX_ITEMS,
                    "max_links": lk.MAX_LINKS, "vimeo_covers": vm.THUMB_PREFIX,
                    "archive_max_seconds": bd.ARCHIVE_MAX_SECONDS, "folder": bd.folder_name(b["name"], b["id"]),
                    "story": sb.story_json(*self._story(board_id, entries))}

    # --- storyboard (server/storyboard.py) -------------------------------------------------------------

    def _story(self, board_id: str, entries: list[dict]) -> tuple[dict, list[dict], list[dict]]:
        """Passport, parts and board lines in order (storyboard.compose) for a collection with these items."""
        raw = self.user.story(board_id)
        parts = sb.parts_of(raw["parts"])
        return sb.passport_of(raw["passport"]), parts, sb.compose(entries, raw["lines"], len(parts))

    def story_patch(self, board_id: str, body, page: bool = False) -> dict:
        """Board text change: the Claude bridge (passport, parts and lines at once) and the page (one field or the
        project details). Checked by storyboard.parse_patch, written by UserDB.save_story in one transaction. Answer:
        the board as in the collection answer (story), how much of what came (saved) and line captions from the change
        that are not in the collection (unmatched: a line without material or a typo in the caption). For the page also
        undo, the number of this step for story_undo."""
        self._board(board_id)
        try:
            change = sb.parse_patch(body)
        except sb.StoryError as e:
            raise ApiError(400, "story_bad", what=str(e)) from None
        try:
            report: dict | None = {} if page else None
            dropped = self.user.save_story(board_id, change, report)
        except IndexError:          # before LookupError: IndexError is its subclass
            raise ApiError(400, "story_bad", what=f"part {change['part'][0]} doesn't exist") from None
        except LookupError:
            raise ApiError(404, "board_not_found") from None
        except sb.StoryError as e:
            raise ApiError(400, "story_bad", what=str(e)) from None
        entries = self.user.entries(board_id)
        have = {sb.line_key(e["note"]) for e in entries}
        given = [k for k, _ in change["lines"]] + [k for ks in change["part_lines"] or () for k in ks]
        unmatched = [k for k in dict.fromkeys(given) if k not in have and k not in change["drop"]]
        return {"board": board_id, "story": sb.story_json(*self._story(board_id, entries)),
                "saved": {"passport": len(change["passport"] or {}), "parts": len(change["parts"] or ()),
                          "lines": len(change["lines"])},
                "dropped": dropped, "unmatched": unmatched} | (report or {})

    def story_edit(self, board_id: str, body) -> dict:
        """One step of building the storyboard by hand (storyboard.parse_edit, UserDB.edit_story): add a script, a line's time
        or text, move or delete a line, add, move or delete a part, put an item under another line. Answer: undo, the
        number of the step for story_undo (None when nothing changed), and lines, the captions of the lines it
        added or renamed."""
        self._board(board_id)
        try:
            return {"board": board_id} | self.user.edit_story(board_id, sb.parse_edit(body))
        except sb.StoryError as e:
            raise ApiError(400, "story_bad", what=str(e)) from None
        except sb.StoryGone:          # before LookupError: StoryGone is its subclass
            raise ApiError(409, "story_gone") from None
        except LookupError:
            raise ApiError(404, "board_not_found") from None

    def story_undo(self, board_id: str, step: str) -> dict:
        """Takes back the last storyboard step made on the page (UserDB.undo_story)."""
        self._board(board_id)
        try:
            self.user.undo_story(board_id, step)
        except sb.StoryGone:
            raise ApiError(409, "story_undo_gone") from None
        return {"board": board_id}

    def board_svg(self, board_id: str, archive=None, youtube=None, vimeo=None, brand=None) -> tuple[bytes, str, dict]:
        """The storyboard as one SVG for Figma (storyboard.build_svg): bytes, file name and summary. All
        options of each line, the ones marked Pick first; the first as a large frame with a title (the
        picture at its own width, up to storyboard.STILL_MAX). Frames are embedded as JPEG: previews of own
        shots from disk, still frames of the chosen moment of videos, photo pictures and Internet Archive film
        covers from data/board_frames; covers of archive clips, YouTube and Vimeo videos the server fetches now
        into memory (_link_covers). archive, youtube, vimeo: where to take covers from; None means no covers of
        that kind. brand: the studio name, logo and heading font (storyboard.Brand); None means none of them. If the
        file comes out larger than storyboard.SVG_SOFT_MAX, pictures are shrunk again (SMALL_*)."""
        b = self._board(board_id)
        entries = self.user.entries(board_id)
        passport, parts, lines = self._story(board_id, entries)
        if not entries and not lines:
            raise ApiError(400, "story_empty")
        by_ref = {(e["src"], int(e["id"])): e for e in entries}
        tiles: dict = {}
        sources: dict = {}         # (src, id) -> file path or picture bytes, None means a placeholder
        links = {}
        for ref, e in by_ref.items():
            if ref[0] == "link":
                x = lk.link_json(e)
                if x is not None:
                    links[ref] = x
                continue
            p = self.place(e)
            j = self.item_json(e, p, placed=True)
            src = None
            if p is not None and j["thumbs"]:
                try:
                    src = self.thumb_path(j["shot"], j["poster"], missing_ok=True)
                except ApiError:
                    src = None
            sources[ref] = src
            tiles[ref] = {"kind": "shot", "title": j["title_en"] or j["title_ru"], "year": j.get("year"),
                          "source": "Shot Library" + (f" · {j['tc_in']}" if j.get("tc_in") else ""),
                          "url": None, "picked": bool(e.get("picked")),
                          "flag": "Film not in library" if p is None else ""}
        frames = {}
        if self.frames is not None:
            for ref, x in links.items():
                path = self.frames.path(board_id, x)
                if path is not None:
                    frames[ref] = path
        covers = self._link_covers([x for ref, x in links.items() if ref not in frames], archive, youtube, vimeo)
        for ref, x in links.items():
            cell = self._sheet_link(x, None)      # title and "time · channel"
            name = lk.KIND_NAMES.get(x["kind"], "")
            extra = ("" if x["kind"] == "archive"
                     else (self._link_at(x) or lk.WHOLE[x["kind"]]) if x["kind"] in lk.WHOLE
                     else x["host"] if x["kind"] == "photo" else cell["meta"])
            sources[ref] = frames.get(ref) or covers.get(x["id"])
            tiles[ref] = {"kind": x["kind"], "title": cell["title"], "year": x.get("year"),
                          "source": " · ".join(s for s in (name, extra) if s), "url": x["url"],
                          "picked": bool(by_ref[ref].get("picked")), "flag": ""}
        # The first option of a line stands as a large frame: the same picture wider (sb.still), the rest are tiles.
        big = sb.stills(lines, tiles)
        images = {ref: sb.still(src) if ref in big else sb.jpeg(src) for ref, src in sources.items()}
        if sum(len(v) for v in images.values() if v) * 4 // 3 > sb.SVG_SOFT_MAX:
            images = {ref: sb.still(src, sb.STILL_SMALL, sb.SMALL_QUALITY) if ref in big
                      else sb.jpeg(src, sb.SMALL_W, sb.SMALL_H, sb.SMALL_QUALITY) for ref, src in sources.items()}
        body, stats = sb.build_svg(b["name"], passport, parts, lines, tiles, images, brand)
        shown = [links[ref]["kind"] for ref in frames if images.get(ref)]
        stats.update({"frames": sum(k in ("youtube", "vimeo", "nasa") for k in shown), "photos": shown.count("photo"),
                      "ia_covers": shown.count("ia"), "bytes": len(body)})
        return body, f"{bd.folder_name(b['name'], b['id'])}-storyboard.svg", stats

    def _links(self, board_id: str) -> list[dict]:
        """External items of a collection in checked form, in the overall order. A row link_json does not
        accept (a kind the code does not know) is left out."""
        return [x for e in self.user.links(board_id) if (x := lk.link_json(e)) is not None]

    # --- still frames of the chosen moment (server/frames.py) -----------------------------------------------

    def frame_names(self, board_id: str) -> set[str]:
        """Frame names the collection needs now: one per video with a time, per photo and per Internet
        Archive film."""
        from . import frames as fm

        return {n for n in map(fm.name_of, (x for x in self._links(board_id) if x)) if n}

    def board_frames(self, board_id: str) -> dict:
        """Ready collection frames without queueing: {frames: {item id: URL}, pending}.
        The page asks for this while frames are being taken and swaps pictures in place."""
        self._board(board_id)
        if self.frames is None:
            return {"board": board_id, "frames": {}, "pending": 0}
        got = {}
        for x in self._links(board_id):
            url = self.frames.url(board_id, x) if x else None
            if url:
                got[str(x["id"])] = url
        return {"board": board_id, "frames": got, "pending": self.frames.pending(board_id)}

    def _frames_want(self, board_id: str, link: dict | None) -> None:
        """A frame for a just added video or a video with a new time, a picture for a new photo, a cover
        for a new Internet Archive film: into the queue, the add answer does not wait for them. The old frame
        of the same card is removed."""
        if self.frames is None or not link:
            return
        try:
            self.frames.sync(board_id, self._links(board_id))
            self.frames.want(board_id, [link])
        except Exception:      # noqa: BLE001 — the frame is optional, the add has already gone through
            log.warning("frames: could not queue a frame")

    def link_add(self, board_id: str, *, clip: str | None = None, video: str | None = None,
                 t: float | None = None, end: float | None = None, url: str | None = None,
                 title: str | None = None, note: str | None = None, archive=None, youtube=None,
                 vimeo=None, ia=None, nasa=None) -> dict:
        """Adds an external item to a collection: exactly one of clip, video or url.

        clip: a Moving Image Archive shot, which keeps its own times (t or end: 400 link_clip_time), or an Internet
        Archive film or a NASA video, ids of the same form (_film_seen, kinds ia and nasa), which take t and end like a
        video.
        video: a YouTube video id or a Vimeo video URL; t and end are the start and end in seconds.
        url: a photo link (links.photo_url), with title.

        Details. A clip, a film and a YouTube video come only from the server's memory of its recent results (known):
        the client cannot set the title, year, source, preview or a clip's time. For a vimeo.com/<id> URL (vimeo.parse)
        one oEmbed request (vimeo.info) gives title, author, length and cover; the start is t, or else "#t=…" in the
        URL. A photo's picture, a film's cover and the still frame of a video's moment are taken later in the
        background (server/frames.py): the answer does not wait for them.

        Times. end without t means "from the start", t = 0. A film's t under a second without an end is the whole film.

        Repeats. The same clip, the same link, or the same video or film from the same second (links.video_key,
        links.vimeo_key, links.film_key) is not added twice, and neither the results memory nor a Vimeo request is
        needed for it. A non-empty note becomes its caption (added: false, note_was, place_was), but the item does
        not move here from another script line: 409 link_other_caption (_other_caption; "X" and "X (reserve)" are
        one line). The caption is written by the item's id: if the item was removed in the meantime, the answer is
        404 link_not_found and it is not inserted again.

        A video or film that stands here without a time (no t or 0, and no end) and now comes with one gets the time in
        its own row, not a second card (retimed: true, _link_retime). Under another script line it is a new excerpt: a
        new card, the old one stays untouched. Another non-zero start second is always another item.

        note and place as for shots (board_add)."""
        self._board(board_id)
        note = bd.clean_name(note) if note is not None else None
        if note and len(note) > sb.LINE_MAX:
            raise ApiError(400, "board_note_long", max=sb.LINE_MAX)
        given = [k for k, v in (("clip", clip), ("video", video), ("url", url)) if v is not None]
        if len(given) != 1 or (given == ["url"] and (t is not None or end is not None)) \
                or (given != ["url"] and title is not None):
            raise ApiError(400, "link_what")
        if clip is not None:
            kind, key = "archive", lk.clip_key(clip)
            if t is None and end is not None:
                t = 0.0          # end without a start: a part from the start of the film
            if end is not None and end <= (t or 0):
                raise ApiError(400, "link_bad_time")
            if t is not None and t < 1 and end is None:
                t = None         # from the very start without an end: the whole film
        elif video is not None:
            kind = "youtube"
            if lk.video_key(video, None) is None and vm.is_vimeo(video):
                kind = "vimeo"
                try:
                    video, at = vm.parse(video)       # from here on video is the Vimeo video id
                except vm.VimeoError as e:
                    raise ApiError(e.status, e.code, **e.params) from None
                if t is None:
                    t = at
            if t is None and end is not None:
                t = 0.0          # end without a start: a segment from the start of the video
            key = lk.video_key(video, t) if kind == "youtube" else lk.vimeo_key(video, t)
            if end is not None and end <= (t or 0):
                raise ApiError(400, "link_bad_time")
        else:
            kind, key = "photo", lk.photo_url(url)
            if key is None:      # case: a link to a video or an archive clip has its own kind and its own refusal text
                raise ApiError(400, "link_bad_url", max=lk.PHOTO_URL_MAX, case=lk.own_kind(url))
        if key is None:
            raise ApiError(404, "link_clip_unknown" if kind == "archive" else "link_video_unknown")
        old = self.user.link_by_key(board_id, kind, key)
        if kind == "archive" and old is None:
            # An id of the same form may be an Internet Archive film or a NASA video: it already stands in the
            # collection as such (from this second), or the server saw it in its results from there but not as an
            # archive clip.
            film_key = lk.film_key(key, t)
            for film, source in (("ia", ia), ("nasa", nasa)):
                film_old = self.user.link_by_key(board_id, film, film_key)
                if film_old is not None or self._film_seen(key, archive, source):
                    kind, key, old = film, film_key, film_old
                    break
        if kind == "archive" and (t is not None or end is not None):
            # Not in this collection and not in recent results (the service restarted): it may as well be a
            # film with its time, so the answer is "find it again", not "drop the time".
            if old is None and (archive is None or archive.known(clip) is None):
                raise ApiError(404, "link_clip_unknown")
            raise ApiError(400, "link_clip_time")
        if kind in ("youtube", "vimeo", "ia", "nasa") and (t or end is not None):
            # The same video or film already lies without a time: it gets the time, no second card appears.
            # One with another non-zero start second stays a different item.
            bare_key = (lk.video_key(video, None) if kind == "youtube" else lk.vimeo_key(video, None) if kind == "vimeo"
                        else lk.film_key(clip, None))
            bare = self.user.link_by_key(board_id, kind, bare_key)
            if bare is not None and lk._time(bare.get("end_time")) is None and not lk._time(bare.get("start_time")) \
                    and (old is None or int(old["id"]) == int(bare["id"])) and not self._other_line(bare, note):
                row = self._film_row(kind, clip, t, end, ia if kind == "ia" else nasa) if kind in lk.WHOLE \
                    else self._video_row(kind, video, t, end, youtube, vimeo)
                out = self._link_retime(board_id, int(bare["id"]), row, note)
                if out is not None:
                    self._frames_want(board_id, out["link"])
                    return out
                old = self.user.link_by_key(board_id, kind, key)
            # The video without a time stands in another line, and this excerpt came with a time: it is a new excerpt
            # for its own line, it goes in as a new card below, the old one stays untouched. With the same key
            # (t = 0 with an end) it is the same item: refused below.
        if old is not None:
            self._other_caption(board_id, "link", old, note)
            return self._link_note(board_id, int(old["id"]), note or None)
        if kind == "archive":
            known = archive.known(clip) if archive is not None else None
            if known is None:
                raise ApiError(404, "link_clip_unknown")
            row = lk.from_clip(known)
        elif kind in lk.WHOLE:
            row = self._film_row(kind, clip, t, end, ia if kind == "ia" else nasa)
        elif kind in ("youtube", "vimeo"):
            row = self._video_row(kind, video, t, end, youtube, vimeo)
        else:
            name = lk.photo_title(title)
            if not name:
                raise ApiError(400, "link_title_empty")
            row = lk.from_photo(key, name)
        try:
            got = self.user.add_link(board_id, row, note or None, limit=lk.MAX_LINKS)
        except LookupError:
            raise ApiError(404, "board_not_found") from None
        if got is None:
            raise ApiError(400, "board_links_full", max=lk.MAX_LINKS)
        link_id, added = got
        links = self._links(board_id)
        link = next((x for x in links if x["id"] == link_id), None)
        if link is None:   # the collection or item was deleted between adding and answering
            raise ApiError(404, "board_not_found")
        out = {"board": board_id, "added": added, "link": link, "links_count": len(links), "place": link["place"]}
        if not added:        # another request added the same item first: the caption changed, as on a repeat
            out["note_was"], out["place_was"] = "", None
        self._frames_want(board_id, link)
        return out

    @staticmethod
    def _film_seen(key: str, archive, source) -> bool:
        """The id is a film from recent results of source (Internet Archive or NASA), not a Moving Image Archive clip.
        Ids of all of them are UUIDs; they can match only by chance, and then the clip goes first."""
        return source is not None and source.known(key) is not None and (archive is None or archive.known(key) is None)

    @staticmethod
    def _other_line(row: dict, note: str | None) -> bool:
        """The item stands under a non-empty caption of another line and came with a new non-empty caption.
        storyboard.line_key gives the line by caption: "X" and "X (reserve)" are one line (Claude skill reserves)."""
        was = bd.clean_name(row.get("note") or "")
        return bool(note and was and sb.line_key(note) != sb.line_key(was))

    def _other_caption(self, board_id: str, src: str, row: dict, note: str | None) -> None:
        """The item already lies in the collection under the caption of another script line and came with a new
        one: refusal 409 item_other_caption or link_other_caption, nothing changes: otherwise a shot added a second
        time would silently move to another line. An item can be moved to another line on the collection page.
        A repeat with the same caption, without a caption, for an item without a caption, and a move within a
        line ("X" and "X (reserve)") pass: the caption changes."""
        if not self._other_line(row, note):
            return
        was = bd.clean_name(row.get("note") or "")
        where = self._where(board_id, src, int(row["id"]))
        raise ApiError(409, "item_other_caption" if src == "item" else "link_other_caption",
                       note=was, place=where[1] if where else "?")

    @classmethod
    def _film_row(cls, kind: str, item: str, t: float | None, end: float | None, source) -> dict:
        """Internet Archive film or NASA video row for board_links from the server's memory of its results
        (source.known); the time must lie inside the film when its length is known."""
        known = source.known(item) if source is not None else None
        if known is None:
            raise ApiError(404, "link_clip_unknown")
        cls._fits(known.get("runtime"), t, end)
        return (lk.from_ia if kind == "ia" else lk.from_nasa)(known, t, end)

    @classmethod
    def _video_row(cls, kind: str, video: str, t: float | None, end: float | None, youtube, vimeo) -> dict:
        """Video row for board_links: YouTube from the results memory, Vimeo from the oEmbed answer."""
        if kind == "vimeo":
            return lk.from_vimeo(video, cls._vimeo_info(video, t, end, vimeo), t, end)
        return lk.from_video(video, cls._video_known(video, t, end, youtube), t, end)

    @staticmethod
    def _fits(length, t: float | None, end: float | None) -> None:
        """The time must lie inside the video: the start before the video end, the end at most a second past it."""
        if length and ((t or 0) >= length or (end is not None and end > length + 1)):
            raise ApiError(400, "link_bad_time")

    @classmethod
    def _video_known(cls, video: str, t: float | None, end: float | None, youtube) -> dict:
        """A video from the server's memory of YouTube results; the time must lie inside the video."""
        known = youtube.known(video) if youtube is not None else None
        if known is None:
            raise ApiError(404, "link_video_unknown")
        cls._fits(known.get("duration"), t, end)
        return known

    @classmethod
    def _vimeo_info(cls, video: str, t: float | None, end: float | None, vimeo) -> dict:
        """A Vimeo video: one oEmbed request (or the answer from the last hour's memory); the time inside the
        video. Vimeo did not answer, answered "no such video" or something unclear: refusal, nothing goes in."""
        if vimeo is None:
            raise ApiError(503, "vimeo_no_answer")
        try:
            info = vimeo.info(video)
        except vm.VimeoError as e:
            raise ApiError(e.status, e.code, **e.params) from None
        cls._fits(info.get("duration"), t, end)
        return info

    def _link_retime(self, board_id: str, link_id: int, row: dict, note: str | None) -> dict | None:
        """A video already in the collection without a time gets the time from row (userdb.retime_link):
        place, mark and caption stay, a non-empty note replaces the caption. The time is already checked against
        the video, as when adding (_video_row). The answer is like a repeat (added: false) plus retimed: true.
        None means the row was changed or removed in the meantime: the caller goes the usual way."""
        before = next((x for x in self._links(board_id) if x["id"] == link_id), None)
        if not self.user.retime_link(board_id, link_id, row, note or None):
            return None
        links = self._links(board_id)
        link = next((x for x in links if x["id"] == link_id), None)
        if link is None:     # the item was removed between the write and the answer
            raise ApiError(404, "link_not_found")
        return {"board": board_id, "added": False, "retimed": True, "link": link, "links_count": len(links),
                "place": link["place"], "note_was": before["note"] if before else "",
                "place_was": before["place"] if before else None}

    def link_time(self, board_id: str, link_id: int, t: float, end: float | None = None, *, youtube=None, vimeo=None,
                  ia=None, nasa=None) -> dict:
        """Moves a video or film card (kinds youtube, vimeo, ia, nasa) to another moment: t and end in seconds, with
        the checks and the sources of link_add. Without an end the card has only a start. Place, caption, pick mark
        and the collection's order stay; the old frame goes and a new one is queued. Answer: the card, changed and
        was, the times before. The times it already has change nothing and need no source: changed False.
        Refusals: 404 link_not_found, 400 link_no_moment (a photo or an archive clip), 400 link_bad_time, 404
        link_video_unknown or link_clip_unknown (no longer in the memory of results, so the length is unknown), the
        refusals of Vimeo, 409 link_time_taken (another card of the same video starts in that second)."""
        link = self.board_link(board_id, link_id)
        kind, was = link["kind"], {"start": link["start"], "end": link["end"]}
        if kind not in ("youtube", "vimeo", *lk.WHOLE) or not link["ref"]:
            raise ApiError(400, "link_no_moment")
        t, end = round(t, 1), None if end is None else round(end, 1)       # as the card keeps them
        if end is not None and end <= t:
            raise ApiError(400, "link_bad_time")
        start = None if kind in lk.WHOLE and t < 1 and end is None else t     # a film from its very start: all of it
        if (start or None, end) != (was["start"] or None, was["end"]):
            row = self._film_row(kind, link["clip"], start, end, ia if kind == "ia" else nasa) if kind in lk.WHOLE \
                else self._video_row(kind, link["ref"], start, end, youtube, vimeo)
            if not self.user.retime_link(board_id, link_id, row, again=True):
                other = self.user.link_by_key(board_id, kind, row["key"])
                where = self._where(board_id, "link", int(other["id"])) if other is not None else None
                if where is None or int(other["id"]) == link_id:
                    raise self._gone("link")
                raise ApiError(409, "link_time_taken", place=where[1])
            link = self.board_link(board_id, link_id)
            self._frames_want(board_id, link)
        return {"board": board_id, "link": link, "place": link["place"], "was": was,
                "changed": was != {"start": link["start"], "end": link["end"]}}

    def board_stills(self, board_id: str, ids: list[int]) -> dict:
        """The real frames of these external items for the bridge (Frames.stills): the missing ones are taken in a
        hurry, the answer waits for them up to frames.STILLS_WAIT. Returns cells, [(place, caption with the time, file)]
        of the frames that are ready, and info for the bridge, only numbers and site names: board, shown, loading and
        failed (item ids), retry and paused. An item that is not in the collection: 404 link_not_found."""
        from . import frames as fm

        self._board(board_id)
        have = {x["id"]: x for x in self._links(board_id)}
        if any(i not in have for i in ids):
            raise self._gone("link")
        cards = [have[i] for i in dict.fromkeys(ids)]
        got = self.frames.stills(board_id, cards, fm.STILLS_WAIT) if self.frames is not None \
            else {"ready": [], "loading": [], "failed": [x["id"] for x in cards], "retry": 0, "paused": {}}
        ready = got.pop("ready")
        return {"cells": [(x["place"], lk.clock(x["start"]) if x["start"] else x["kind"], file) for x, file in ready],
                "info": {"board": board_id, "shown": [x["id"] for x, _ in ready], **got}}

    def _link_note(self, board_id: str, link_id: int, note: str | None) -> dict:
        """A repeated add for an item already in the collection: only the caption changes."""
        before = next((x for x in self._links(board_id) if x["id"] == link_id), None)
        if not self.user.set_link_note(board_id, link_id, note):
            raise ApiError(404, "link_not_found")
        links = self._links(board_id)
        link = next((x for x in links if x["id"] == link_id), None)
        if link is None:     # the item was removed between the write and the answer
            raise ApiError(404, "link_not_found")
        return {"board": board_id, "added": False, "link": link, "links_count": len(links), "place": link["place"],
                "note_was": before["note"] if before else "", "place_was": before["place"] if before else None}

    def board_name(self, board_id: str) -> str:
        return self._board(board_id)["name"]

    def board_link(self, board_id: str, link_id: int) -> dict:
        """One external item of a collection in checked form (link_json); 404 link_not_found."""
        self._board(board_id)
        link = next((x for x in self._links(board_id) if x["id"] == link_id), None)
        if link is None:
            raise ApiError(404, "link_not_found")
        return link

    def picked(self, board_id: str) -> list[dict]:
        """Picked items of a collection in the overall order, each with src: a shot as item_json, an external item
        as link_json. Nothing picked: picked_none."""
        self._board(board_id)
        chosen = [e for e in self.user.entries(board_id) if e["picked"]]
        if not chosen:
            raise ApiError(400, "picked_none")
        out = []
        for e in chosen:
            x = self.item_json(e) if e["src"] == "item" else lk.link_json(e)
            if x is not None:
                out.append(x | {"src": e["src"]})
        return out

    def link_video(self, board_id: str, link_id: int, archive) -> dict:
        """File URL of an archive clip from the collection for the player on its page (on a click): {"video":
        URL in the archive storage}. The clip id comes from the collection row, already checked (link_json). No
        item: 404 link_not_found; not an archive clip: 400 link_no_video; then the archive refusals (off,
        no such clip on the site, the site did not answer)."""
        link = self.board_link(board_id, link_id)
        if link["kind"] != "archive" or not link["ref"] or archive is None:
            raise ApiError(400, "link_no_video")
        return {"board": board_id, "link": link_id, "video": archive.video_of(link["ref"])}

    def link_photo(self, board_id: str, link_id: int, url, title) -> dict:
        """Another page of the same photo for a card without a picture:
        the card's link and title change in place, in one write (UserDB.replace_photo); id, place,
        caption and pick mark stay, the picture is fetched again in the background. This is not a deletion:
        the card stays, the old link goes into the answer (was). Only a photo and only without a picture. The
        new link passes all photo link checks of adding (links.photo_url: https, a public name, not YouTube,
        Vimeo or the archive site) and also: not ShotDeck or Flim (photos.BLOCKED), not a search page
        (photos.search_page; LOC and NASA item pages are checked by their JSON), not the same link and not the
        link of another card of this collection. Only after the picture failed (Frames.picture: failed).
        Refusals: 404 link_not_found, 400 link_not_photo, 409 link_has_picture, 409 link_picture_waiting (the
        picture is still being taken or waits for a pause), 400 link_bad_url, link_photo_blocked,
        link_photo_search_page, link_photo_same, link_title_empty, 409 link_photo_taken (with the place of that
        card) or link_photo_taken_here (place unknown)."""
        self._board(board_id)
        before = next((x for x in self._links(board_id) if x["id"] == link_id), None)
        if before is None:
            raise ApiError(404, "link_not_found")
        if before["kind"] != "photo":
            raise ApiError(400, "link_not_photo")
        if self.frames is not None and self.frames.url(board_id, before):
            raise ApiError(409, "link_has_picture", place=before["place"])
        # Only once the picture has failed (failed, final or later): while it is queued or waits for
        # a site pause, it may arrive between the check and the write, and the next sync would remove it.
        why = self.frames.picture(board_id, before) if self.frames is not None else None
        if why is None or why["state"] != "failed":
            raise ApiError(409, "link_picture_waiting", place=before["place"])
        key = lk.photo_url(url)
        if key is None:
            raise ApiError(400, "link_bad_url", max=lk.PHOTO_URL_MAX, case=lk.own_kind(url))
        if ph.blocked(lk.host_of(key)):
            raise ApiError(400, "link_photo_blocked")
        if ph.source_api(key) is None and ph.search_page(key):
            raise ApiError(400, "link_photo_search_page")
        if key == before["url"]:
            raise ApiError(400, "link_photo_same")
        name = lk.photo_title(title)
        if not name:
            raise ApiError(400, "link_title_empty")
        other = self.user.link_by_key(board_id, "photo", key)
        if other is not None and int(other["id"]) != link_id:
            raise self._photo_taken(board_id, key)
        got = self.user.replace_photo(board_id, link_id, lk.from_photo(key, name))
        if got == "taken":       # another card took this link between the check and the write
            raise self._photo_taken(board_id, key)
        if got != "ok":
            raise ApiError(404, "link_not_found")
        links = self._links(board_id)
        link = next((x for x in links if x["id"] == link_id), None)
        if link is None:     # the item was removed between the write and the answer
            raise ApiError(404, "link_not_found")
        self._frames_want(board_id, link)
        return {"board": board_id, "replaced": True, "link": link, "links_count": len(links), "place": link["place"],
                "was": {"url": before["url"], "title": before["title"]}}

    def _photo_taken(self, board_id: str, key: str) -> ApiError:
        """Refusal "this link already belongs to another card": with the place of that card if it is known,
        otherwise without a place (link_photo_taken_here), so "at place ?" is never printed."""
        other = self.user.link_by_key(board_id, "photo", key)
        where = self._where(board_id, "link", int(other["id"])) if other is not None else None
        if where and isinstance(where[1], int):
            return ApiError(409, "link_photo_taken", place=where[1])
        return ApiError(409, "link_photo_taken_here")

    def link_copy(self, board_id: str, src_board: str, src_link: int, note: str | None = None) -> dict:
        """Copies an external item of another collection into this one: the stored row as it is (kind, id,
        address, title, time), so a merge of collections needs no new search and no request to any site; the
        caption is the given note or the source item's own. The pick mark is not copied (PUT picks). The same
        item already standing here keeps its caption and place: added False. The moment's frame comes from the
        source collection's folder (Frames._copy) when the frame queue reaches it.
        Refusals: 404 board_not_found (either collection), 404 link_not_found, 400 board_note_long,
        400 board_links_full."""
        self._board(board_id)
        self._board(src_board)
        note = bd.clean_name(note) if note is not None else None
        if note and len(note) > sb.LINE_MAX:
            raise ApiError(400, "board_note_long", max=sb.LINE_MAX)
        src = self.user.link_row(src_board, src_link)
        if src is None:
            raise ApiError(404, "link_not_found")
        row = {k: src[k] for k in ("kind", "key", "ref", "url", "title", "source", "year", "start_time",
                                   "end_time", "thumb")}
        old = self.user.link_by_key(board_id, row["kind"], row["key"])
        if old is not None:
            link = next((x for x in self._links(board_id) if x["id"] == int(old["id"])), None)
            if link is None:
                raise ApiError(404, "board_not_found")
            return {"board": board_id, "added": False, "link": link, "place": link["place"],
                    "links_count": self.user.link_count(board_id)}
        caption = note if note is not None else src["note"]
        try:
            got = self.user.add_link(board_id, row, caption or None, limit=lk.MAX_LINKS)
        except LookupError:
            raise ApiError(404, "board_not_found") from None
        if got is None:
            raise ApiError(400, "board_links_full", max=lk.MAX_LINKS)
        link_id, added = got
        links = self._links(board_id)
        link = next((x for x in links if x["id"] == link_id), None)
        if link is None:   # the collection or item was deleted between adding and answering
            raise ApiError(404, "board_not_found")
        self._frames_want(board_id, link)
        return {"board": board_id, "added": added, "link": link, "links_count": len(links), "place": link["place"]}

    def link_remove(self, board_id: str, link_id: int) -> dict:
        self._board(board_id)
        if not self.user.remove_link(board_id, link_id):
            raise ApiError(404, "link_not_found")
        if self.frames is not None:
            self.frames.sync(board_id, self._links(board_id))      # the frame goes with the card
        return {"board": board_id, "link": link_id, "removed": True, "links_count": self.user.link_count(board_id)}

    # --- pick mark, caption and order from the collection page -------------------------------------------

    @staticmethod
    def _gone(src: str) -> ApiError:
        return ApiError(404, "item_not_found" if src == "item" else "link_not_found")

    def _picked_count(self, board_id: str) -> int:
        return sum(e["picked"] for e in self.user.entries(board_id))

    def board_pick(self, board_id: str, src: str, item_id: int, on: bool) -> dict:
        """Pick mark on a shot (src item) or an external item (link): set or clear.
        A repeat changes nothing. No such item in the collection: 404 item_not_found or link_not_found."""
        self._board(board_id)
        picked = self.user.set_pick(board_id, src, item_id, on)
        if picked is None:
            raise self._gone(src)
        return {"board": board_id, "src": src, "id": item_id, "picked": picked,
                "picked_count": self._picked_count(board_id)}

    def _note(self, note: str | None) -> str:
        note = bd.clean_name(note)
        if len(note) > sb.LINE_MAX:
            raise ApiError(400, "board_note_long", max=sb.LINE_MAX)
        return note

    def _where(self, board_id: str, src: str, item_id: int) -> tuple[str, int] | None:
        e = next((e for e in self.user.entries(board_id) if e["src"] == src and e["id"] == item_id), None)
        return (e["note"], e["place"]) if e else None

    def board_note(self, board_id: str, src: str, item_id: int, note: str | None) -> dict:
        """Caption of a shot (src item) or an external item (link) from the collection page. An empty caption
        takes the item out of its group. The caption of another group puts the item at its end; an item that
        left a group goes right after it (userdb.plan_note). Answer: note and place as they are now, note_was
        and place_was as they were."""
        self._board(board_id)
        note = self._note(note)
        was = self._where(board_id, src, item_id)
        try:
            self.user.set_note(board_id, src, item_id, note)
        except LookupError:
            raise self._gone(src) from None
        now = self._where(board_id, src, item_id)
        if was is None or now is None:     # the item was removed between the write and the answer
            raise self._gone(src)
        return {"board": board_id, "src": src, "id": item_id, "note": now[0], "place": now[1],
                "note_was": was[0], "place_was": was[1]}

    def board_group(self, board_id: str, note: str | None, to: str | None) -> dict:
        """Caption of a whole group (script line) at once: items with caption note get caption to.
        An empty to removes the caption; the caption of another group merges them (userdb.plan_rename). note
        is compared exactly with the caption from the collection answer. No group: 404 group_not_found."""
        self._board(board_id)
        to = self._note(to)
        report: dict = {}
        try:
            changed = self.user.rename_group(board_id, note, to, report)
        except LookupError:
            raise ApiError(404, "group_not_found") from None
        except ReserveTooLong as e:
            raise ApiError(400, "board_note_long_reserve", max=e.args[0]) from None
        # kept (with a storyboard): the groups merged and both lines had board texts; the texts of line to stayed.
        return {"board": board_id, "note": to, "note_was": note, "changed": changed, "kept": bool(report.get("kept"))}

    def board_move(self, board_id: str, *, item: int | None = None, link: int | None = None,
                   group: str | None = None, down: bool = False) -> dict:
        """Moves "up" or "down": a shot (item) or an external item (link) by one place within its group, among
        items of the same kind; a group (group, its caption) by one place among groups. moved: false means
        nowhere to move (first up, last down)."""
        self._board(board_id)
        given = [(src, ref) for src, ref in (("item", item), ("link", link), ("group", group)) if ref is not None]
        if len(given) != 1:
            raise ApiError(400, "move_what")
        src, ref = given[0]
        try:
            moved = self.user.move(board_id, src, ref, 1 if down else -1)
        except LookupError:
            raise (ApiError(404, "group_not_found") if src == "group" else self._gone(src)) from None
        return {"board": board_id, "moved": moved}

    def base_shots(self, film_id: int, lo: int, hi: int) -> tuple[int, ...]:
        """Shots the segment [lo, hi) covers by more than half (of their own length or the segment's
        length, whichever is shorter). This way a shot with shifted edges has the same shots as without the
        shift: a piece of a neighbour at the edge does not count, a trimmed shot stays itself."""
        with self.lock:
            rows = self.index.conn.execute(
                "SELECT row, start_frame, end_frame FROM shots WHERE film_id = ? AND start_frame < ? AND end_frame > ? "
                "ORDER BY start_frame", (film_id, hi, lo)).fetchall()
        return tuple(int(r["row"]) for r in rows
                     if 2 * (min(r["end_frame"], hi) - max(r["start_frame"], lo)) >= min(r["end_frame"] - r["start_frame"], hi - lo))

    def same_items(self, board_id: str, f: dict, shot: str, to: str | None) -> list[dict]:
        """Collection items with the same shot (or the same piece shot..to), however the edges are shifted."""
        try:
            base = self.segment(shot, 0, 0, to)
        except ApiError:
            return []
        want = self.base_shots(f["id"], base["lo"], base["hi"])
        out = []
        for it in self.user.items(board_id):
            if it["film_hash"] != f["file_hash"]:
                continue
            p = self.place(it)
            if p is not None and self.base_shots(f["id"], p.lo, p.hi) == want:
                out.append(it)
        return out

    def _keep_edges(self, seg: dict, item: dict, keep_start: bool, keep_end: bool) -> dict:
        """Segment seg in which an edge not given explicitly (keep_start, keep_end) is taken from the existing
        item, with the same checks as in segment. If the edges come out the same as the item's: its segment
        without checks (it already stands)."""
        p = self.place(item)
        if p is None:
            return seg
        fps = seg["fps"]
        lo = p.lo if keep_start else seg["lo"]
        hi = p.hi if keep_end else seg["hi"]
        if (lo, hi) == (p.lo, p.hi):
            return {**seg, "lo": lo, "hi": hi, "start_time": item["start_time"], "end_time": item["end_time"]}
        if hi <= lo:
            raise ApiError(400, "export_empty")
        length = float((hi - lo) / fps)
        if length > self.exporter.s.max_seconds + 1e-6:
            raise ApiError(413, "item_too_long", max=int(self.exporter.s.max_seconds), length=round(length))
        grid = Fraction(item["fps"]) == fps     # the same grid: the edge time is taken from the item as is
        return {**seg, "lo": lo, "hi": hi,
                "start_time": (item["start_time"] if grid else float(lo / fps)) if keep_start else seg["start_time"],
                "end_time": (item["end_time"] if grid else float(hi / fps)) if keep_end else seg["end_time"]}

    def board_add(self, board_id: str, shot: str, start: int | None = None, end: int | None = None,
                  to: str | None = None, note: str | None = None, replace: bool = False) -> dict:
        """note: the item caption (beat and script line), plain text on one line up to sb.LINE_MAX
        characters; the collection page shows neighbouring items with one caption under one heading.
        replace (the bridge): if the same shot (or piece) already stands in the collection with other edges,
        it gets the edges given explicitly (start, end) and the caption, and no second item appears; the answer
        has updated and was (as it was). An edge not given stays as it is: a trim done by
        a person is not undone by a repeat of the shot without edges (a pick mark, a move to reserves). If only
        the caption changes, the answer is like a repeat of the same segment: updated false.
        Without replace (the site) an edge not given is the shot edge, and another segment of the same shot is
        added as a separate item.
        note_was: the old caption when the item already existed. place: the item's place in the collection
        (from 1, in display order); place_was: where it stood before this call when the item already existed.
        A caption given to an item without one puts it next to the shots with the same caption, so the place may
        change, and the bridge says so in words. A shot that already stands under another caption does not
        move with a new caption: refusal 409 item_other_caption (_other_caption)."""
        self._board(board_id)
        note = bd.clean_name(note) if note is not None else None
        if note and len(note) > sb.LINE_MAX:
            raise ApiError(400, "board_note_long", max=sb.LINE_MAX)
        seg = self.segment(shot, start or 0, end or 0, to)
        f = seg["film"]
        fps = seg["fps"]
        exact = self.user.boards_with(f["file_hash"], seg["lo"], seg["hi"]).get(board_id)
        if exact is not None:
            row = next((it for it in self.user.items(board_id) if it["id"] == exact), None)
            if row is not None:
                self._other_caption(board_id, "item", row, note)
        same = self.same_items(board_id, f, shot, to) if replace and exact is None else []
        if same:
            # Of the copies of the same shot, the one under the same caption (or without a caption) is edited; under
            # another caption the shot does not move (_other_caption).
            fit = [it for it in same if not self._other_line(it, note)]
            if note and not fit:
                self._other_caption(board_id, "item", same[0], note)
            fit.sort(key=lambda it: bd.clean_name(it.get("note") or "") != note)   # the same caption first
            old = (fit or same)[0]
            was = self.item_json(old)
            place_was = self._item_place(board_id, old["id"])
            if start is None or end is None:
                seg = self._keep_edges(seg, old, keep_start=start is None, keep_end=end is None)
            stands = self.user.boards_with(f["file_hash"], seg["lo"], seg["hi"]).get(board_id)
            if stands is None:
                if not self.user.update_item(board_id, old["id"], f"{fps.numerator}/{fps.denominator}", seg["lo"],
                                             seg["hi"], seg["start_time"], seg["end_time"], note or None):
                    raise ApiError(404, "board_not_found")
                item = next((it for it in self.user.items(board_id) if it["id"] == old["id"]), None)
                if item is None:
                    raise ApiError(404, "board_not_found")
                keep = ("shot", "to", "tc_in", "tc_out", "duration", "frames", "shift_start", "shift_end", "note")
                return {"board": board_id, "added": False, "updated": True, "item": self.item_json(item),
                        "was": {k: was.get(k) for k in keep}, "note_was": was.get("note") or "",
                        "same_left": len(same) - 1, "count": self.user.item_count(board_id),
                        "place": self._item_place(board_id, old["id"]), "place_was": place_was}
            if stands == old["id"]:
                # The edges are the ones that stand: only the caption changes, as on a repeat of the same segment.
                # If the caption is the same or not given, nothing is written, and the collection is not "changed".
                if note and note != bd.clean_name(old.get("note") or "") and not self.user.update_item(
                        board_id, old["id"], old["fps"], old["first_slot"], old["end_slot"],
                        old["start_time"], old["end_time"], note):
                    raise ApiError(404, "board_not_found")
                item = next((it for it in self.user.items(board_id) if it["id"] == old["id"]), None)
                if item is None:
                    raise ApiError(404, "board_not_found")
                return {"board": board_id, "added": False, "updated": False, "item": self.item_json(item),
                        "count": self.user.item_count(board_id), "place": self._item_place(board_id, old["id"]),
                        "note_was": was.get("note") or "", "place_was": place_was}
            # New edges on another copy of the shot (the site keeps different trims apart): this copy is left alone,
            # the answer is like a repeat of the same segment, the edges stay, only a non-empty caption is written.
            row = next((it for it in self.user.items(board_id) if it["id"] == stands), None)
            if row is not None:
                self._other_caption(board_id, "item", row, note)
            exact = stands
        note_was = next((it["note"] for it in self.user.items(board_id) if it["id"] == exact), "") if exact else ""
        place_was = self._item_place(board_id, exact) if exact else None
        try:
            got = self.user.add_item(board_id, f["file_hash"], f"{fps.numerator}/{fps.denominator}",
                                     seg["lo"], seg["hi"], seg["start_time"], seg["end_time"],
                                     f["title"] or "", f["year"], note or None, limit=bd.MAX_ITEMS)
        except LookupError:
            raise ApiError(404, "board_not_found") from None
        if got is None:
            raise ApiError(400, "board_full", max=bd.MAX_ITEMS)
        item_id, added = got
        item = next((it for it in self.user.items(board_id) if it["id"] == item_id), None)
        if item is None:   # the collection or item was deleted between adding and answering
            raise ApiError(404, "board_not_found")
        out = {"board": board_id, "added": added, "updated": False, "item": self.item_json(item),
               "count": self.user.item_count(board_id), "place": self._item_place(board_id, item_id)}
        if not added:
            out["note_was"] = note_was or ""
            out["place_was"] = place_was
        return out

    def _item_place(self, board_id: str, item_id: int) -> int | None:
        """The shot's place in the collection, from 1, in the order in which the site and the bridge show it.
        External items stand in the same sequence; without them it is the shot's position among the shots."""
        return next((it["place"] for it in self.user.items(board_id) if it["id"] == item_id), None)

    def board_remove(self, board_id: str, item_id: int) -> dict:
        self._board(board_id)
        if not self.user.remove_item(board_id, item_id):
            raise ApiError(404, "item_not_found")
        return {"board": board_id, "item": item_id, "removed": True, "count": self.user.item_count(board_id)}

    # --- collection archive ---------------------------------------------------------------

    def export_placed(self, p: bd.Placed):
        """The exact-mode file with sound exactly at the item's positions (through the export cache)."""
        shot, opts = bd.piece_shot(p)
        return self.exporter.export(self.export_film(p.film), shot, opts)

    def archive_row(self, p: bd.Placed, res, name: str) -> dict:
        f = p.film
        ru, en = split_title(f["title"])
        return {"filename": name, "title": f["title"] if ru != en else ru, "title_en": en, "year": f["year"],
                "director": f.get("director"), "rights": f.get("rights"), "attribution": f.get("attribution"),
                "tc_in": timecode(res.first_slot, p.fps), "tc_out": timecode(res.last_slot, p.fps),
                "duration": res.duration, "frames": res.frames, "fps": float(Fraction(res.fps))}

    @staticmethod
    def missing_row(m: dict) -> dict:
        return {"title": split_title(m.get("title"))[1] if m.get("title") else "", "film": m["film_hash"][:8], "start": m["start_time"],
                "end": m["end_time"]}

    def _chosen(self, board_id: str, picked: bool) -> list[dict]:
        """Collection items in the overall order; picked means only those with a pick mark. A collection with
        shots where no shot is picked answers picked_empty in the Picked view: nobody needs an empty ZIP."""
        entries = self.user.entries(board_id)
        if not picked:
            return entries
        chosen = [e for e in entries if e["picked"]]
        if any(e["src"] == "item" for e in entries) and not any(e["src"] == "item" for e in chosen):
            raise ApiError(400, "picked_empty")
        return chosen

    def archive_start(self, board_id: str, picked: bool = False) -> dict:
        """Builds the collection ZIP. picked: only picked shots (and picked external items in
        list.txt), the folder and file get the -picked suffix, files are numbered in collection order from 1."""
        b = self._board(board_id)
        entries = self._chosen(board_id, picked)
        job = self.archives.start(b, [e for e in entries if e["src"] == "item"],
                                  [lk.link_json(e) for e in entries if e["src"] == "link"], picked=picked)
        return self.job_json(job)

    def job_json(self, job: bd.Job) -> dict:
        from .messages import message

        out = job.to_json()
        if job.error:
            out["error"] = job.error["code"]
            out["message"] = message(job.error["code"], **job.error["params"])
        return out

    def archive_status(self, job_id: str) -> dict:
        job = self.archives.get(job_id) if JOB_ID.fullmatch(job_id or "") else None
        if job is None:
            raise ApiError(404, "archive_not_found")
        return self.job_json(job)

    def archive_file(self, job_id: str) -> tuple[Path, str]:
        job = self.archives.get(job_id) if JOB_ID.fullmatch(job_id or "") else None
        if job is None or job.state != "ready":
            raise ApiError(404, "archive_not_found")
        return self.archives.path(job_id), f"{job.folder}.zip"

    # --- external item covers for the Figma board -------------------------------------------------

    @staticmethod
    def _link_at(x: dict) -> str:
        """Time of a video or film card: "0:12–0:40", "at 0:42", or empty from the very start. Seconds are
        rounded down, as on the page and in the link."""
        clock = lambda s: lk.clock(int(s or 0))  # noqa: E731
        return (f"{clock(x['start'])}–{clock(x['end'])}" if x["end"] else
                f"at {clock(x['start'])}" if (x["start"] or 0) >= 1 else "")

    @staticmethod
    def _sheet_link(x: dict, cover: "bytes | Path | None") -> dict:
        """External item tile on the board: kind, cover, title, source with time, link."""
        if x["kind"] == "photo":
            meta = x["host"]
        elif x["kind"] == "archive":
            meta = " · ".join(p for p in (str(x["year"]) if x["year"] else "", x["source"]) if p)
        elif x["kind"] in lk.WHOLE:      # a film or a moment in it: cover from disk, otherwise a placeholder
            at = Library._link_at(x) or lk.WHOLE[x["kind"]]
            meta = " · ".join(p for p in (str(x["year"]) if x["year"] else "", at) if p)
        else:
            meta = " · ".join(p for p in (Library._link_at(x), x["source"]) if p)
        return {"kind": x["kind"], "src": cover, "title": x["title"] or "Untitled", "meta": meta, "url": x["url"],
                "host": x["host"], "note": x["note"]}

    def _link_covers(self, links: list[dict], archive, youtube, vimeo) -> dict[int, bytes | None]:
        """External item covers for the board: item id -> picture bytes or None. At most
        LINK_COVERS_MAX per board (placeholders beyond that), all three sources at once and no longer than
        LINK_COVERS_DEADLINE seconds. URLs come from the checked database row: archive previews only from its
        storage (archive.media_url, checked again in Archive.covers), the YouTube cover is built from the video
        id (ytimg.cover_url), the Vimeo cover only under i.vimeocdn.com/video/ (vimeo.thumb_url).
        Each source keeps its own per-minute limits, picture size and timeout (server/archive.py,
        server/ytimg.py, server/vimeo.py); nothing is written to disk."""
        from concurrent.futures import ThreadPoolExecutor, wait

        from . import ytimg

        want: dict[str, list[tuple[int, str]]] = {"archive": [], "youtube": [], "vimeo": []}
        room = LINK_COVERS_MAX
        for x in links:
            url = (ytimg.cover_url(x["ref"]) if x["kind"] == "youtube" else x["thumb"]) if x["kind"] in want else None
            if url and room > 0:
                want[x["kind"]].append((x["id"], url))
                room -= 1
        fetch = {"archive": archive.covers if archive is not None else None,
                 "youtube": (lambda urls: youtube.images.fetch(urls, ytimg.COVER_MAX)) if youtube is not None else None,
                 "vimeo": vimeo.covers if vimeo is not None else None}
        jobs = {k: fetch[k] for k, v in want.items() if v and fetch[k] is not None}
        out: dict[int, bytes | None] = {}
        if not jobs:
            return out
        pool = ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="board-covers")
        try:
            futures = {pool.submit(fn, [u for _, u in want[k]]): k for k, fn in jobs.items()}
            done, _ = wait(futures, timeout=LINK_COVERS_DEADLINE)
            for fu in done:
                try:
                    got = fu.result()
                except Exception:      # noqa: BLE001 — covers are optional, the board is built without them
                    log.warning("collection covers from %s failed", futures[fu])
                    continue
                for link_id, url in want[futures[fu]]:
                    out[link_id] = got.get(url)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return out

    def index_on_disk(self) -> str | None:
        """Build date of the index that lies in the folder now (may be newer than the loaded one)."""
        import sqlite3

        try:
            conn = open_readonly(self.index.path / "index.db")
            try:
                r = conn.execute("SELECT value FROM meta WHERE key = 'built_at'").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
        return r[0] if r else None

    def index_behind(self) -> str | None:
        """A line for start if the index of the chosen model is older than the library (data/library.db): a
        film is cut into shots but is not in the index (no vectors of this model, or the index was built
        earlier), or was recut after the index was built. This happens after switching back to another model:
        pipeline all rebuilds only the index of the chosen one, and the other model's index is not rebuilt by
        itself: a line at start tells about it. Films are counted only
        from the film catalog if it can be read: held ones (hold-) are not in the index.
        None: everything matches, or library.db cannot be read (the server works without it)."""
        import csv
        import sqlite3
        from datetime import datetime

        db = self.data / "library.db"
        if not db.is_file():
            return None
        try:
            conn = open_readonly(db)
            try:
                rows = conn.execute("SELECT f.file_hash, f.title, f.shots_at FROM films f "
                                    "WHERE EXISTS (SELECT 1 FROM shots s WHERE s.film_id = f.id)").fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
        if self.catalog is not None and self.catalog.is_file():
            from .filmscsv import read_rows

            try:
                # Read as read_catalog reads it: a catalog with semicolons or another case of file_hash would
                # otherwise list no film, and the line about an index behind the library would never show.
                listed = {(r.get("file_hash") or "").strip().lower() for r in read_rows(self.catalog)}
            except (OSError, UnicodeDecodeError, csv.Error):
                listed = None
            if listed is not None:
                rows = [r for r in rows if r[0] in listed]

        def when(s):
            try:
                t = datetime.fromisoformat(s)
                return t if t.tzinfo else None
            except (TypeError, ValueError):
                return None

        built = when(self.index.meta.get("built_at"))
        missing = [r for r in rows if r[0] not in self.by_hash]
        recut = [r for r in rows if r[0] in self.by_hash and built and when(r[2]) and when(r[2]) > built]
        if not missing and not recut:
            return None
        parts = []
        for what, xs in (("not in it", missing), ("re-cut after it was built", recut)):
            if xs:
                names = ", ".join((r[1] or r[0][:8]).split(" / ")[-1] for r in xs[:3]) + (", …" if len(xs) > 3 else "")
                parts.append(f"{len(xs)} {'film' if len(xs) == 1 else 'films'} {what} ({names})")
        return (f"the search index for {self.model.name} ({self.index.path}) is older than the library: "
                f"{'; '.join(parts)}. Search shows the old index. To update it: uv run python -m pipeline all, "
                "then quit Shot Library and open it again.")

    def busy(self) -> bool:
        """Whether a shot is being cut or a collection archive built."""
        job = self.archives.running
        return bool(self.exporter.procs) or (job is not None and job.state == "running")

    def health(self) -> dict:
        """restart_needed: the index folder already holds another build, while the server runs the one loaded
        at start. Their shot numbers differ and the previews on disk are new: a restart is needed."""
        loaded, on_disk = self.index.meta.get("built_at"), self.index_on_disk()
        stale = on_disk is not None and on_disk != loaded
        if stale and not self._stale_logged:
            self._stale_logged = True
            log.warning("the index on disk was rebuilt (%s), the service still runs the old one (%s): "
                        "restart the service", on_disk, loaded)
        src = self.exporter.sources
        online = src.online()
        return {"ok": True, "shots": len(self.index), "films": len(self.index.films),
                "built_at": loaded, "built_at_on_disk": on_disk, "restart_needed": stale,
                "hidden": len(self.hidden_rows),
                # Whether the films drive is visible: without it only downloads and collection archives do not work.
                "films_online": online,
                # Why the films folder is missing: "drive" (its drive isn't connected) or "folder" (a wrong films_dir
                # or a moved folder), null while it is in place.
                "films_missing": None if online else ("drive" if src.missing() == "films_offline" else "folder"),
                # The index is older than the library (index_behind at start): text for a person or null.
                "index_behind": self.behind,
                # No index yet, the service runs without the user's films (search.not_built): text or null.
                "no_index": self.no_index}


def out_short(card: dict) -> dict:
    keys = ("id", "film", "shot_no", "tc_in", "title_ru", "title_en", "year", "start", "end", "duration", "fps",
            "start_frame", "end_frame",
            "thumbs", "poster", "proxy", "hidden", "dialog", "subs")
    return {k: card[k] for k in keys} | {"current": True}
