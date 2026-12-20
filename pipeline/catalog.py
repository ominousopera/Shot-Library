"""Catalog: new files from the films folder go into films.csv.

Run: uv run python -m pipeline catalog

Subfolders are read too, down to MAX_DEPTH levels. A film in a subfolder is named in films.csv by its path relative to
the films folder, with / between folders ("Clips/Pack 2/film.mp4"); a film in the folder itself by its file name.
Hidden and system folders (names starting with a dot, @ or #), links to files and folders and the library's data
folder, if it sits inside the films folder, are not read. A folder left out for @ or # is named, unless it is one a
NAS makes itself: an editor may have named it so to keep it on top.

A file is taken only once it has finished downloading: it hasn't changed for QUIET_SECONDS and
there are no downloader temp files next to it (.part, .ytdl). The hash is computed only for new
files. Title, year and director are filled in as a draft from the file name; the notes say they
need checking. Existing rows don't change, with one exception: a film is known by its hash, so when a
new name has the hash of a row whose file is no longer in the folder, the file was renamed or moved to another
folder, and that row gets the new name.

Each new file is written to films.csv as soon as its hash is known, so an interrupted first catalog of a large
folder keeps what it has read, and the next run goes on from there. A file that can't be read is named and
skipped; the others go on.
"""

from __future__ import annotations

import csv
import fcntl
import io
import os
import re
import shlex
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from server.filmscsv import BOM, delimiter
from server.sources import SKIP_PREFIXES, name_problem, sha256_file

from .films import HOLD_PREFIX, read_catalog

QUIET_SECONDS = 15 * 60
# Camera files count too: AVCHD (.mts, .m2ts) and MXF from broadcast and cinema cameras. The suffix is compared
# in lower case, so C0001.MXF and 00000.MTS are taken as they come off the card.
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".m4v", ".avi", ".webm", ".mpg", ".mpeg", ".ts", ".mts", ".m2ts",
                    ".mxf"}
# How many levels of subfolders are read. Enough for packs of clips inside folders of clips; a films folder set to
# the root of a big drive isn't walked to the bottom on every run.
MAX_DEPTH = 6
NAS_FOLDERS = {"@eadir", "#recycle", "#snapshot", "@recycle", "@recently-snapshot", "@tmp"}   # in lower case
NOT_VIDEO_LINES = 20     # files of other types named one per line; the rest are counted in one line
# country (where the film was shot), mixed (yes: the film mixes footage from different years) and type (what the film
# is: film, music video, commercial or any other word) are filled in by the user. The catalog doesn't guess them: a
# new row gets empty cells, existing rows keep their values.
CSV_FIELDS = ["file_hash", "filename", "title", "year", "director", "rights", "attribution", "notes", "kind", "era",
              "country", "mixed", "type"]


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


# --- Has the file finished downloading -------------------------------------------

def _is_sidecar(name: str) -> bool:
    low = name.lower()
    return (low.endswith(".part") or low.endswith(".ytdl") or ".part-frag" in low
            or re.search(r"\.temp\.[a-z0-9]+$", low) is not None)


def download_sidecars(video: Path, names: list[str]) -> list[str]:
    """Downloader temp files that belong to this video: yt-dlp puts
    "name.mp4.part", "name.part", "name.f137.mp4.part", "name.mp4.ytdl" next to it."""
    stem = nfc(video.stem)
    full = nfc(video.name)
    found = []
    for n in names:
        nn = nfc(n)
        if nn == full or not _is_sidecar(nn):
            continue
        if nn.startswith(full) or nn.startswith(stem + "."):
            found.append(n)
    return found


def _clock(t: float, now: float) -> str:
    """Local time of t: the hour alone for today, with the date otherwise."""
    d = datetime.fromtimestamp(t)
    return f"{d:%H:%M}" if d.date() == datetime.fromtimestamp(now).date() else f"{d:%Y-%m-%d %H:%M}"


def still_downloading(video: Path, names: list[str], now: float | None = None,
                      quiet: float = QUIET_SECONDS) -> str | None:
    """Reason not to take the file yet, with when to try again, or None if it has finished downloading.
    A modification date further ahead than quiet is a wrong clock, not a download: waiting won't help."""
    now = time.time() if now is None else now
    side = download_sidecars(video, names)
    if side:
        return f"still downloading, {side[0]} is next to it"
    mtime = video.stat().st_mtime
    age = now - mtime
    if -age > quiet:
        # The catalog never changes a file in the films folder: the person sets the date in their own window.
        return (f"its date is in the future ({_clock(mtime, now)}), probably from a camera with a wrong clock. "
                f"Run uv run python -m pipeline catalog again after {_clock(now + quiet + 60, now)}, once you have set "
                f"the file's date to now yourself in Terminal: touch {shlex.quote(str(video))}")
    if age < quiet:
        return (f"still downloading, changed {max(0, round(age / 60))} min ago. "
                f"Run uv run python -m pipeline catalog again after {_clock(mtime + quiet + 60, now)}.")
    return None


# --- Parsing the file name --------------------------------------------------------

@dataclass
class ParsedName:
    title: str
    year: str
    director: str


_CHAR_MAP = str.maketrans({
    "：": ":", "＂": '"', "｜": "|", "⧸": "/", "⧹": "/", "＇": "'", "＆": "&",
    "（": "(", "）": ")", "＿": "_", "　": " ",
})
# Tags known by their form: two to four capital letters in brackets, a language with SUB in parentheses. They go
# before the parentheses are read, or a subtitle mark would become a second title.
_TAGS = re.compile(r"\[[A-Z]{2,4}\]|\([A-Z]{2,3} ?SUBS?\)")
# A file's number on the site it came from, at the end of the name: the Download section writes "Title - Author [id]".
_SITE_ID = re.compile(r"\[(?=[^\]]*[\d_-])[\w.-]{8,}\]\s*$")
# The names cameras, phones and drones give: no title and no year in them. A copy's "(1)" or "copy" may follow.
_CAMERA = re.compile(r"(?:(?:IMG|DSC[NF]?|MVI|MOV|VID|PXL|DJI|GOPR|G[HXP]\d\d|C|P|CLIP)[ _-]?E?\d{3,}|A\d{3}_?C\d{3})"
                     r"(?:[ _.(-][\w .()-]*)?", re.I)
_YEAR = re.compile(r"(?<!\d)(?:18[89]\d|19\d\d|20[0-3]\d)(?!\d|s\b)")
# What follows the year in the name of a release: nothing, or marks of quality and source.
_RELEASE = re.compile(r"\W*(?:$|\d{3,4}p|4K|UHD|HD|WEB|Blu-?Ray|BD|BR|DVD|REMUX|REMASTERED|\[)", re.I)
# Words in parentheses that say what the file is, so they are no second title.
_NOT_TITLE = re.compile(r"\b(?:official|video|audio|remaster(?:ed)?|clip|live|trailer|teaser|part|episode|lyrics?)\b",
                        re.I)
# Quality and platform tags that are not part of the title.
_NOISE = [
    r"ᴴᴰ", r"⁴ᵏ", r"\b(?:HD|UHD|FHD)\b", r"\b(?:4K|4к|8K)\b",
    r"\b(?:2160|1080|720|480)p(?:\d\d)?\b", r"\b\d{2,3}\s*fps\b", r"Документальный фильм\.?",
]


def _cyr(text: str) -> bool:
    return re.search(r"[А-Яа-яЁё]", text) is not None


def _lat(text: str) -> bool:
    return re.search(r"[A-Za-z]", text) is not None


def _clean(part: str) -> str:
    part = re.sub(r"\s+", " ", part).strip(" -–—,|/")
    # Quotes at the edges are removed as a pair, or when unpaired («＂Лесное озеро＂ (Forest Lake)»).
    for q in ('"', "'"):
        if len(part) > 1 and part.startswith(q) and part.endswith(q):
            part = part[1:-1]
        elif part.count(q) % 2 == 1:
            part = part.strip(q)
    if len(part) > 1 and part.startswith("«") and part.endswith("»"):
        part = part[1:-1]
    part = part.strip(" -–—,|/")
    # Drop a trailing dot, except in abbreviations like "D.C." and "U.K.".
    while part.endswith(".") and not re.search(r"(?:^|[\s.])\w\.$", part):
        part = part[:-1].rstrip(" -–—,")
    part = part.lstrip(".")
    return part.strip()


def parse_filename(filename: str) -> ParsedName:
    """Draft title, year and director from a "dirty" file name.
    The user checks everything found: file names are written any old way."""
    stem = nfc(Path(filename).stem)
    if _CAMERA.fullmatch(stem):
        return ParsedName(title=stem, year="", director="")
    name = stem.translate(_CHAR_MAP)
    name = re.sub(r"\[[-\w]*_\d+\]|\[[A-Za-z0-9_-]{11}\]", " ", name)  # vk and youtube ids
    name = _SITE_ID.sub(" ", name)
    name = _TAGS.sub(" ", name)
    name = re.sub(rf"\[\s*({_YEAR.pattern})\s*\]", r"(\1)", name)
    if " " not in name.strip():
        if "_" in name:
            name = name.replace("_", " ")
        elif name.count(".") > 1:
            name = name.replace(".", " ")

    director = ""
    m = re.search(r"(?:\bdir\.|\bреж\.)\s*([^()\[\]/|]+?)(?=\s*(?:\(|\)|\[|/|\||$))", name, re.I)
    if m:
        director = _clean(m.group(1))
        # «Ivan Petrov Иван Петров»: keep one spelling, the Russian one.
        words = director.split()
        cyr = [w for w in words if _cyr(w)]
        if cyr and len(cyr) < len(words):
            director = " ".join(cyr)
        name = name[:m.start()] + " " + name[m.end():]

    year = ""
    # Parentheses with a year and notes («(2015) Иван Петров (документальный)»)
    # are not part of the title; everything after the first parentheses with a year is dropped.
    m = next((x for x in re.finditer(r"\(([^)]*)\)", name) if _YEAR.search(x.group(1))), None)
    if m:
        inside = m.group(1)
        first = _YEAR.search(inside)
        year = first.group()
        if not director:
            # «(1964, John A. Smith)»: a name follows the year. What comes before the year is most often the
            # country («(France, 1970)»), so it isn't taken.
            rest = re.sub(r"г\.", "", _YEAR.sub("", inside[first.end():]))
            rest = _clean(rest.replace(",", " "))
            if rest and re.fullmatch(r"[A-ZА-ЯЁ][\w.]*(?:\s+[A-ZА-ЯЁ][\w.]*){1,3}", rest):
                director = rest
        name = name[:m.start()] if _clean(name[:m.start()]) else name[m.end():]
    elif m := _bare_year(name):
        # Year without parentheses: genre and notes follow it in a Russian name («Лесное озеро Фильм 1975
        # Научно-популярный»), the marks of a release in any («Forest.Lake.1975.1080p.BluRay»). A year that the name
        # starts with or goes on after («2019 Trip to Utah», «New York 1940 street scenes») is a part of the title.
        year = m.group()
        if _clean(name[:m.start()]) and (_cyr(name[:m.start()]) or _RELEASE.match(name[m.end():])):
            name = name[:m.start()]
    name = re.sub(r"\s+Фильм\s*$", " ", name)
    for pattern in _NOISE:
        name = re.sub(pattern, " ", name, flags=re.I)
    name = re.sub(r"^\s*Д/ф\s*", "", name)
    name = re.sub(r"\(\s*\)|\[\s*\]", " ", name)
    name = re.sub(r"(?<=[(\[])\s+|\s+(?=[)\]])", "", name)
    if _cyr(name) and _lat(name):
        title = _two_titles(name)
    else:
        # " / " stands between the titles in two languages (split_title in server/library.py), so it can't stay here.
        title = _clean(re.sub(r"\s+/\s+", " - ", name))
    return ParsedName(title=title or stem, year=year, director=director)


def _bare_year(name: str) -> re.Match | None:
    """The year of a name without parentheses: the one before the marks of a release
    («1975.Forest.Lake.1999.1080p»), or the first."""
    years = list(_YEAR.finditer(name))
    return next((m for m in years if _RELEASE.match(name[m.end():])), years[0] if years else None)


def _two_titles(name: str) -> str:
    """A name with Russian and another language in it as "<Russian title> / <other title>"."""
    # Parentheses without a year are a second title: «"Лесное озеро" (Forest Lake)».
    name = re.sub(r"\(([^()]*)\)",
                  lambda g: g.group() if _NOT_TITLE.search(g.group(1)) else f" / {g.group(1)} / ", name)
    parts = [_clean(p) for p in re.split(r"\s*[/|]\s*", name)]
    parts = [p for p in parts if p]
    # «Лесное озеро Forest Lake»: Russian and English with no separator.
    if len(parts) == 1 and _cyr(parts[0]) and _lat(parts[0]):
        m = re.match(r"^([^A-Za-z]+?)\s+([A-Za-z].*)$", parts[0])
        if m and not _cyr(m.group(2)):
            parts = [_clean(m.group(1)), _clean(m.group(2))]
    ru = [p for p in parts if _cyr(p)]
    other = [p for p in parts if not _cyr(p)]
    seen, titles = set(), []
    for p in ru + other:
        key = p.lower()
        if key not in seen:
            seen.add(key)
            titles.append(p)
    return " / ".join(titles)


# --- Catalog -------------------------------------------------------------------------

def _title_keys(title: str) -> set[str]:
    """Title parts without case, punctuation and spaces: «Лесное-Озеро» = «Лесное озеро». None for a camera's file
    name: two cards hold different files under one name."""
    if _CAMERA.fullmatch(title):
        return set()
    keys = set()
    for part in title.split(" / "):
        k = re.sub(r"[\W_]+", "", nfc(part).lower().replace("ё", "е"))
        if len(k) >= 3:
            keys.add(k)
    return keys


def same_film(a: dict, b: dict) -> bool:
    """The same film in another file: the titles match and the years don't contradict. A title in one language
    matches a pair that has it; two pairs must match in both languages."""
    ka, kb = sorted((_title_keys(a["title"]), _title_keys(b["title"])), key=len)
    if not ka or not ka <= kb:
        return False
    return not (a.get("year") and b.get("year") and a["year"] != b["year"])


@dataclass
class CatalogResult:
    added: list[dict]
    skipped: list[tuple[str, str]]       # name, reason
    duplicates: list[tuple[str, str]]    # new name, name with the same hash
    not_video: list[str]
    held: list[tuple[str, str]] = field(default_factory=list)  # new name, file of the same film
    links: list[str] = field(default_factory=list)       # links to files or folders, not followed
    too_deep: list[str] = field(default_factory=list)    # folders below MAX_DEPTH levels, not read
    left_out: list[str] = field(default_factory=list)    # folders with @ or # in front, not read
    renamed: list[tuple[str, str]] = field(default_factory=list)  # old name, new name of a renamed file
    unreadable: list[tuple[str, str]] = field(default_factory=list)  # name, why it couldn't be read
    # new name, name in a row of the same film whose file is no longer in the folder
    replacing: list[tuple[str, str]] = field(default_factory=list)
    bad_names: list[str] = field(default_factory=list)   # names with a backslash, also in skipped
    empty: list[str] = field(default_factory=list)       # files of 0 bytes, also in skipped
    dropped: list[str] = field(default_factory=list)     # rows on hold whose file is gone, taken out of films.csv
    kept_copy: Path | None = None        # films.csv as it was before a rewrite with fewer rows (write_rows)


@dataclass
class Folder:
    """What walk() found in the films folder and its subfolders."""
    files: list[tuple[str, Path, list[str]]] = field(default_factory=list)  # name for films.csv, path, names beside it
    links: list[str] = field(default_factory=list)
    too_deep: list[str] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)
    unreadable: list[tuple[str, str]] = field(default_factory=list)          # subfolder, why it couldn't be listed


def walk(films_dir: Path, skip: tuple[Path, ...] = ()) -> Folder:
    """Files of the films folder and its subfolders down to MAX_DEPTH levels: the files of a folder by name, then
    each subfolder by name. A file's name for films.csv is its path relative to films_dir with / between folders.
    Not read: folders named like hidden and system ones (SKIP_PREFIXES, which the service skips too when it looks for
    a film by content) and the folders in skip (the data folder, which holds proxies and cut shots). A skipped folder
    with @ or # in front that isn't a NAS's own (NAS_FOLDERS) is named in left_out. Links are not followed, so a name
    in films.csv never leads out of the films folder. The films folder itself must be listable (OSError goes to the
    caller); a subfolder that can't be listed goes into unreadable."""
    out = Folder()
    skip_real = {os.path.realpath(p) for p in skip}

    def visit(folder: Path, rel: str, depth: int) -> None:
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as e:
            if not rel:
                raise
            out.unreadable.append((rel, e.strerror or str(e)))
            return
        names = [e.name for e in entries]
        subfolders = []
        for e in entries:
            name = f"{rel}/{e.name}" if rel else e.name
            try:
                if e.is_symlink():
                    if not e.name.startswith("."):
                        out.links.append(name)
                    continue
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False    # the file check in scan() names it
            if not is_dir:
                out.files.append((name, Path(e.path), names))
            elif e.name.startswith(SKIP_PREFIXES):
                if not e.name.startswith(".") and e.name.lower() not in NAS_FOLDERS:
                    out.left_out.append(name)
            elif not (skip_real and os.path.realpath(e.path) in skip_real):
                subfolders.append((Path(e.path), name))
        for path, name in subfolders:
            if depth >= MAX_DEPTH:
                out.too_deep.append(name)
            else:
                visit(path, name, depth + 1)

    visit(films_dir, "", 0)
    return out


def read_rows(path: Path) -> list[dict]:
    """Rows of films.csv after the same check as every pipeline command (films.read_catalog)."""
    if not path.is_file():
        return []
    return read_catalog(path)[1]


def filled_rows(data: bytes) -> int:
    """How many rows below the header have text, counted straight from the file's bytes, apart from read_catalog:
    a check on what the catalog read."""
    text = data.decode("utf-8-sig", "replace")
    try:
        records = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter(text) or ",")
        filled = sum(1 for r in records if any(c.strip(' \t,;"') for c in r))
    except csv.Error:
        return 0
    return max(filled - 1, 0)


def write_rows(path: Path, rows: list[dict], dropped: int = 0) -> Path | None:
    """Writes rows to films.csv through a temporary file. The catalog only adds rows, changes names and drops the
    rows it was told to (dropped: how many), so a rewrite with fewer rows than that means a row was misread: the file
    as it was is kept next to it first, and its path is returned (None otherwise)."""
    # Line endings, BOM and cell separator as in the existing file: by default the csv module writes CRLF, which
    # would change every line of the file, not add one, and Excel that saved it with a BOM or semicolons expects
    # them back. A new file gets LF, no BOM and commas.
    data = path.read_bytes() if path.is_file() else b""
    old = data[:65536]
    end = "\r\n" if b"\r\n" in old else "\n"
    bom = old.startswith(BOM)
    sep = delimiter(old.decode("utf-8-sig", "replace")) or ","
    kept = None
    if len(rows) + dropped < filled_rows(data):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        kept = path.with_name(f"{path.stem}.before-catalog-{stamp}{path.suffix}")
        n = 2
        while kept.exists():
            kept = path.with_name(f"{path.stem}.before-catalog-{stamp}-{n}{path.suffix}")
            n += 1
        kept.write_bytes(data)
    # Columns the user added to films.csv stay where they are; a catalog column that an older file lacks goes at
    # the end, empty.
    head = header(path)
    fields = head + [k for k in CSV_FIELDS if k not in head]
    tmp = path.with_suffix(".csv.tmp")
    try:
        with open(tmp, "w", newline="", encoding="utf-8-sig" if bom else "utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields, delimiter=sep, lineterminator=end)
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in fields})
        tmp.replace(path)
    except BaseException:
        # films.csv itself is untouched; a half-written copy with film names would stay in the project folder.
        tmp.unlink(missing_ok=True)
        raise
    return kept


def header(path: Path) -> list[str]:
    """The column names of films.csv in the file's order, each once; [] for a missing or empty file."""
    if not path.is_file():
        return []
    return read_catalog(path)[0]


def _key(row: dict) -> str:
    """The row's hash without hold-, in lower case."""
    return row["file_hash"].strip().lower().removeprefix(HOLD_PREFIX)


def scan(films_dir: Path, films_csv: Path, now: float | None = None,
         hasher=sha256_file, echo=None, skip: tuple[Path, ...] = ()) -> CatalogResult:
    """New files of the folder and its subfolders go into films_csv, which is written after each one. echo(line), if
    given, gets a line for every file added or renamed as soon as it is in the file, so a long first run shows its
    progress. skip: folders inside films_dir that are not read (walk)."""
    rows = read_rows(films_csv)
    found = walk(films_dir, skip)
    # A row's file is in the folder: names compared in NFC, as locate() compares each part of the path. A row whose
    # file is behind a link, deeper than MAX_DEPTH or not a plain path inside the folder counts as gone: the pipeline
    # doesn't open it either.
    here = {nfc(n) for n, _, _ in found.files if name_problem(n) is None}
    res = CatalogResult([], [], [], [], links=found.links, too_deep=found.too_deep,
                        left_out=found.left_out)
    known_names = {nfc(r["filename"]) for r in rows}
    by_hash = {_key(r): r["filename"] for r in rows}
    for n, why in found.unreadable:
        res.unreadable.append((n, why))
        if echo:
            echo(f"skipped, can't read the folder: {n} ({why}). Check its permissions in Finder (File > Get Info), "
                 "then run uv run python -m pipeline catalog again.")

    def save() -> None:
        all_rows = rows + res.added
        kept = write_rows(films_csv, all_rows, dropped=len(res.dropped))
        if kept:
            res.kept_copy = res.kept_copy or kept
            if echo:
                echo(f"{films_csv.name} had {filled_rows(kept.read_bytes())} rows with text, and the catalog was "
                     f"about to write {len(all_rows)}: the file as it was is kept in {kept}. Compare the two and "
                     "copy back what is missing.")

    for n, p, names in found.files:
        if p.name.startswith(".") or not p.is_file():
            continue
        if p.suffix.lower() not in VIDEO_EXTENSIONS:
            if not _is_sidecar(p.name):
                res.not_video.append(n)
            continue
        if nfc(n) in known_names:
            continue
        if name_problem(n):
            # The pipeline doesn't open such a name (locate in pipeline/films.py), so it doesn't go into films.csv.
            # Of the names it refuses, a folder listing can give only one with a backslash.
            res.skipped.append((n, "a backslash (\\) in the name of the file or its folder can't go into films.csv: "
                                   "rename it without the backslash and run uv run python -m pipeline catalog "
                                   "again"))
            res.bad_names.append(n)
            continue
        try:
            reason = still_downloading(p, names, now)
            if reason:
                res.skipped.append((n, reason))
                continue
            if p.stat().st_size == 0:
                # A copy that failed leaves an empty file: it has no film in it, so it doesn't go into films.csv.
                res.skipped.append((n, "the file is empty (0 bytes). Copy the film into the films folder again, "
                                       "then run uv run python -m pipeline catalog again"))
                res.empty.append(n)
                continue
            h = hasher(p)
        except OSError as e:
            # One unreadable file (no permission, a bad sector, the file went away) doesn't stop the others.
            res.unreadable.append((n, e.strerror or str(e)))
            if echo:
                echo(f"skipped, can't read: {n} ({e.strerror or e}). Check that it opens in a video player, "
                     "then run uv run python -m pipeline catalog again.")
            continue
        same = [r for r in rows if _key(r) == h]
        if same and not any(nfc(r["filename"]) in here for r in same):
            # None of the rows with this hash has its file in the folder: the file was renamed or moved to
            # another folder.
            res.renamed.append((same[0]["filename"], n))
            same[0]["filename"] = n
            by_hash[h] = n
            save()
            if echo:
                echo(f"renamed, films.csv now has the new name: {res.renamed[-1][0]} -> {n}")
            continue
        parsed = parse_filename(n)
        notes = ["Draft: title, year and director were read from the file name, check them"]
        if not parsed.year:
            notes.append("No year in the file name")
        if h in by_hash:
            res.duplicates.append((n, by_hash[h]))
            notes.append(f"Duplicate: same hash as \"{by_hash[h]}\", on hold. Decide which one to keep")
        row = dict(file_hash=h, filename=n, title=parsed.title, year=parsed.year,
                   director=parsed.director, rights="", attribution="", notes="")
        # A row whose file is no longer in the folder isn't a twin: the new file most likely replaces it (the same
        # film converted to another format), and holding the replacement would leave the film without a file.
        present, gone = [], []
        for r in rows + res.added:
            (present if nfc(r["filename"]) in here else gone).append(r)
        twin = None if h in by_hash else next((r for r in present if same_film(row, r)), None)
        if h in by_hash:
            row["file_hash"] = HOLD_PREFIX + h
        elif twin:
            res.held.append((n, twin["filename"]))
            row["file_hash"] = HOLD_PREFIX + h
            notes.append(f"On hold: looks like the same film as \"{twin['filename']}\". "
                         f"To process it, delete \"{HOLD_PREFIX}\" in the file_hash column")
        elif old := next((r for r in gone if same_film(row, r) and not r["file_hash"].startswith(HOLD_PREFIX)),
                         None):
            res.replacing.append((n, old["filename"]))
            notes.append(f"Looks like a new file of \"{old['filename']}\", which is no longer in the films folder. "
                         "If it replaces that file, delete the old row")
        row["notes"] = ". ".join(notes)
        res.added.append(row)
        by_hash.setdefault(h, n)
        save()
        if echo:
            echo(f"added {h[:8]} {row['title']} ({row['year'] or 'year ?'})")
    # A file on hold (a second copy, or what looked like one) that is still not in the folder after the renames
    # above: the person decided by deleting it, so its row goes. Not after a subfolder that couldn't be read: its
    # files would only look gone.
    gone = [] if found.unreadable else [r for r in rows if r["file_hash"].strip().lower().startswith(HOLD_PREFIX)
                                        and nfc(r["filename"]) not in here]
    if gone:
        res.dropped = [r["filename"] for r in gone]
        rows[:] = [r for r in rows if not any(r is g for g in gone)]
        save()
        if echo:
            for n in res.dropped:
                echo(f"removed from {films_csv.name}: {n} was on hold and is no longer in the films folder")
    return res


def hold_list(films_csv: Path) -> int | None:
    """Locks the folder of films_csv for this run (flock on the folder itself, so no file is left behind and the
    system frees it however the run ends). Two runs at once would each write the file with their own rows only.
    Another run holding it: SystemExit with what to do. None on a file system without locks."""
    if not films_csv.parent.is_dir():
        raise SystemExit(f"The folder for {films_csv.name} doesn't exist: {films_csv.parent}. Check films_csv in "
                         "settings.local.toml.")
    fd = os.open(films_csv.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        raise SystemExit(f"Another catalog run is already adding files to {films_csv}. Wait for it to finish, or stop "
                         "it with Ctrl+C in its Terminal window, then run this command again.") from None
    except OSError:
        os.close(fd)
        return None


def run(films_dir: Path, films_csv: Path, skip: tuple[Path, ...] = ()) -> CatalogResult:
    lock = hold_list(films_csv)
    try:
        return _run(films_dir, films_csv, skip)
    finally:
        if lock is not None:
            os.close(lock)


def _run(films_dir: Path, films_csv: Path, skip: tuple[Path, ...]) -> CatalogResult:
    res = scan(films_dir, films_csv, echo=lambda line: print(line, flush=True), skip=skip)
    for n, why in res.skipped:
        print(f"skipped: {n}: {why}", flush=True)
    for n, other in res.duplicates:
        print(f"same hash: {n} = {other}", flush=True)
    for n, other in res.held:
        print(f"on hold, looks like the same film: {n} = {other}", flush=True)
    if res.held:
        print(f"A film on hold isn't processed. If the two are different films, delete {HOLD_PREFIX} in the file_hash "
              f"column of its row in {films_csv.name}.", flush=True)
    for n, old in res.replacing:
        print(f"looks like a new file of a film whose file is gone: {n} replaces {old}? If so, delete the row of "
              f"{old} in {films_csv.name}, or both versions go into search.", flush=True)
    for n in res.not_video[:NOT_VIDEO_LINES]:
        print(f"skipped, not a file type the catalog takes: {n}", flush=True)
    if len(res.not_video) > NOT_VIDEO_LINES:
        print(f"skipped {len(res.not_video) - NOT_VIDEO_LINES} more files of types the catalog doesn't take",
              flush=True)
    if res.not_video:
        print(f"The catalog takes {' '.join(sorted(VIDEO_EXTENSIONS))} files. "
              "If a skipped file is a video, convert it to .mov or .mp4 and run uv run python -m pipeline catalog "
              "again.", flush=True)
    for n in res.links:
        print(f"skipped, a link isn't followed: {n}. Put the file or folder itself in {films_dir}.", flush=True)
    for n in res.left_out:
        print(f"skipped, a folder whose name starts with @ or # isn't read: {n}. If your films are in it, rename it "
              "and run uv run python -m pipeline catalog again.", flush=True)
    if res.too_deep:
        many = len(res.too_deep) > 1
        print(f"{len(res.too_deep)} {'folders are' if many else 'folder is'} more than {MAX_DEPTH} levels inside "
              f"{films_dir} and {'aren' if many else 'isn'}'t read: {res.too_deep[0]}{' and others' if many else ''}. "
              "Move the films in it a level or more up and run uv run python -m pipeline catalog again.", flush=True)
    if not films_csv.is_file() and not (res.skipped or res.duplicates or res.not_video or res.held or res.links
                                        or res.too_deep or res.left_out or res.unreadable):
        # Nothing at all in the folder: without the file every other pipeline command would send the person back here
        print(f"No films found in {films_dir}, so {films_csv.name} wasn't created. Put your films in that folder "
              "and run uv run python -m pipeline catalog again.", flush=True)
    print(f"catalog: {len(res.added)} added, {len(res.skipped) - len(res.bad_names) - len(res.empty)} not ready yet, "
          f"{len(res.duplicates)} with the same hash, {len(res.held)} on hold, {len(res.renamed)} renamed"
          + (f", {len(res.bad_names)} with a name films.csv can't take" if res.bad_names else "")
          + (f", {len(res.empty)} empty" if res.empty else "")
          + (f", {len(res.dropped)} on hold removed, their files are gone" if res.dropped else "")
          + (f", {len(res.unreadable)} can't be read" if res.unreadable else ""), flush=True)
    return res
