"""The list of films from films.csv and finding the file."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from pathlib import Path

from server.filmscsv import column, delimiter, from_header
from server.sources import find_inside, name_problem

# A file on hold has "hold-<hash>" in the hash column: the pipeline skips its row, and the catalog doesn't add the
# file again. To process the file, the user deletes "hold-".
HOLD_PREFIX = "hold-"
SAVE_HINT = ("Open it in Numbers or Excel and save it as CSV in UTF-8 (in Excel: CSV UTF-8), "
             "then run the command again.")


@dataclass
class FilmEntry:
    file_hash: str
    filename: str
    title: str
    year: str
    director: str
    rights: str
    attribution: str
    notes: str
    kind: str = ""
    era: str = ""

    @property
    def short_title(self) -> str:
        """The first title (before " / "), for terminal lines."""
        return self.title.split(" / ")[0]


def is_hash(text: str) -> bool:
    return len(text) == 64 and all(c in "0123456789abcdef" for c in text)


def numbers(columns: list[int]) -> str:
    """Column numbers counted from 1 for a message: "4 and 5", "4, 5 and 7"."""
    n = [str(i + 1) for i in columns]
    return " and ".join(n) if len(n) < 3 else ", ".join(n[:-1]) + " and " + n[-1]


def read_catalog(path: Path) -> tuple[list[str], list[dict]]:
    """The column names and rows of films.csv, checked the same way for every command: UTF-8, cells separated by
    commas or semicolons, the file_hash and filename columns, a 64-character hash (or hold- and a hash) and a file
    name in every row, no hash twice outside hold- rows, no two columns with one name (an unnamed column counts only
    when a row has text in it). The separator, the column names and the blank lines skipped above the header follow
    server/filmscsv.py, the rule every reader of the catalog shares. A row shorter than the header gets empty cells.
    A problem stops the command with SystemExit that names the line and says what to do. An empty file has no
    columns and no rows."""
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise SystemExit(f"{path} is saved as UTF-16, and the pipeline reads UTF-8. {SAVE_HINT}")
    try:
        # utf-8-sig: Excel writes a BOM at the start; read as utf-8 it sticks to the name of the first column.
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        line = data[:e.start].count(b"\n") + 1
        raise SystemExit(f"{path} isn't in UTF-8: line {line} has text in another encoding. {SAVE_HINT}") from None
    text, skipped = from_header(text)
    first = next(csv.reader(io.StringIO(text, newline="")), [])
    if not any(c.strip() for c in first):
        return [], []
    sep = delimiter(text)
    if sep is None:
        why = ("its columns are separated by tabs" if "\t" in ",".join(first) else
               "the first line has no file_hash and filename columns")
        raise SystemExit(f"{path} can't be read: {why}. {SAVE_HINT}")
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=sep)
    head = [column(c) for c in next(reader)]
    # Two columns with one name would become one, and the text of the other would be lost on the next rewrite.
    # Empty columns without a name, which Excel often leaves at the end, lose nothing.
    first_of: dict[str, int] = {}
    for i, k in enumerate(head):
        if k and k in first_of:
            raise SystemExit(f"{path}: columns {first_of[k] + 1} and {i + 1} are both named \"{k}\" (case and "
                             "spaces at the edges don't count), so one of them would be lost. Rename one of them or "
                             "move its text into the other, then run the command again.")
        first_of.setdefault(k, i)
    unnamed = [i for i, k in enumerate(head) if not k]
    rows, lines = [], {}
    for cells in reader:
        n = reader.line_num + skipped
        if not any(c.strip() for c in cells):
            continue
        if any(c.strip() for c in cells[len(head):]):
            raise SystemExit(f"{path} line {n} has {len(cells)} cells, more than the {len(head)} columns of the "
                             f"header: a value with a \"{sep}\" must be in quotes. {SAVE_HINT}")
        filled = [i for i in unnamed if i < len(cells) and cells[i].strip()]
        if len(unnamed) > 1 and filled:
            raise SystemExit(f"{path}: columns {numbers(unnamed)} have no name in the first line, and line {n} has "
                             f"text in column {filled[0] + 1}. Name these columns in the first line, then run the "
                             "command again.")
        row = {k: (cells[i] if i < len(cells) else "") for i, k in enumerate(head)}
        raw = row["file_hash"].strip()
        h = raw.lower()
        held = h.startswith(HOLD_PREFIX)
        if not is_hash(h.removeprefix(HOLD_PREFIX)):
            raise SystemExit(f"{path} line {n}: \"{raw}\" in the file_hash column isn't a file hash (64 characters, "
                             "0-9 and a-f; hold- before it puts the file on hold). The catalog writes the hash: "
                             "delete the row and run uv run python -m pipeline catalog.")
        if not row["filename"].strip():
            raise SystemExit(f"{path} line {n} has no file name in the filename column. Delete the row and run "
                             "uv run python -m pipeline catalog: it adds the file again with its name.")
        if not held:
            if h in lines:
                raise SystemExit(f"{path} lines {lines[h]} and {n} have the same file_hash: they are one film. "
                                 f"Keep one of the rows, or put {HOLD_PREFIX} before the hash in the other to skip "
                                 "that file, then run the command again.")
            lines[h] = n
        rows.append(row)
    return list(dict.fromkeys(head)), rows


def read_films_csv(path: Path) -> list[FilmEntry]:
    """Films of the catalog that the pipeline processes: every checked row except the ones on hold."""
    # Without this check any command would fail with a traceback, and tools.films would blame a disconnected drive.
    if not path.is_file():
        raise SystemExit(f"{path} not found. Run uv run python -m pipeline catalog: it creates {path.name} from "
                         f"the films in the films folder. If {path.name} is elsewhere, set films_csv in "
                         "settings.local.toml.")
    entries = []
    for row in read_catalog(path)[1]:
        h = row["file_hash"].strip().lower()
        if h.startswith(HOLD_PREFIX):
            continue
        entries.append(FilmEntry(
            file_hash=h,
            filename=row["filename"],
            title=row.get("title", ""),
            year=row.get("year", ""),
            director=row.get("director", ""),
            rights=row.get("rights", ""),
            attribution=row.get("attribution", ""),
            notes=row.get("notes", ""),
            kind=(row.get("kind") or "").strip(),
            era=" ".join((row.get("era") or "").split()),
        ))
    return entries


def select_films(entries: list[FilmEntry], only: list[str] | None) -> list[FilmEntry]:
    """Selection by hash prefix. An empty list means all films."""
    if not only:
        return entries
    prefixes = [p.lower() for p in only]
    chosen = [e for e in entries if any(e.file_hash.startswith(p) for p in prefixes)]
    missing = [p for p in prefixes if not any(e.file_hash.startswith(p) for e in entries)]
    if missing:
        raise SystemExit(f"No films in films.csv with a hash starting with: {', '.join(missing)}. Check the start "
                         "of the hash after --only.")
    return chosen


def names(titles: list[str], limit: int = 5) -> str:
    """At most limit titles separated by commas, then "and N more": a long list gets lost in the output."""
    if len(titles) <= limit:
        return ", ".join(titles)
    return f"{', '.join(titles[:limit])} and {len(titles) - limit} more"


NOT_FOUND = "file not found in the films folder"
FIX_NAME = ("Write the file's path inside the films folder with / between folders, such as Folder/film.mp4, or "
            "delete the row and run uv run python -m pipeline catalog")


def locate(films_dir: Path, filename: str) -> Path | None:
    """Finds the file by its name from films.csv: a path relative to the films folder, with / between folders
    (a film in a subfolder is "Folder/film.mp4"). macOS can store Cyrillic in a different Unicode normalization, so
    each part of the path is compared in NFC form. films.csv is edited by hand: a name that isn't a plain path
    inside the folder (absolute, with "..", a backslash or NUL, an empty or "." part), a link on the way or a path
    that resolves outside the folder gives None, and the file is never opened (missing_reason says why)."""
    return find_inside(films_dir, filename)[0]


def missing_reason(films_dir: Path, filename: str) -> tuple[str, str]:
    """Why locate found no file, for the line a command prints: (what happened, what to do). For a file that simply
    isn't there it is NOT_FOUND and "": the command adds its own advice."""
    why = find_inside(films_dir, filename)[1]
    if why == "name":
        return f"the filename in films.csv {name_problem(filename)}, so the file isn't opened", FIX_NAME
    if why == "link":
        return ("the filename in films.csv leads through a link, and links aren't followed",
                "Put the file itself in the films folder or a folder inside it, then run "
                "uv run python -m pipeline catalog")
    if why == "outside":
        return "the filename in films.csv leads outside the films folder, so the file isn't opened", FIX_NAME
    return NOT_FOUND, ""
