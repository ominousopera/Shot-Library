"""How films.csv, the film catalog, is read: the same rule for the server, the pipeline and the tools.

Excel and Numbers separate cells with semicolons where the decimal mark is a comma, so both separators are read:
the first one that gives the file_hash and filename columns in the header wins. Column names are taken without
spaces at the edges and in lower case (" File_Hash " is file_hash). Excel writes a byte order mark at the start,
which would otherwise stick to the name of the first column. Lines above the header with nothing but separators,
quotes and spaces are skipped: a row inserted above the header in a table app leaves one, and read as the header it
would make the catalog look empty. Only the standard library is used, so a tool started outside the project's
environment can read the catalog through this module too.
"""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path

DELIMITERS = (",", ";")
BOM = b"\xef\xbb\xbf"
# Blank lines at the start of the text: each holds only separators, quotes and spaces and ends with a line break.
_LEADING_BLANK = re.compile(r'(?:[ \t,;"]*(?:\r\n|\r|\n))*')
_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def column(name: str) -> str:
    """A column name as the catalog's readers know it: no spaces at the edges, lower case."""
    return name.strip().lower()


def from_header(text: str) -> tuple[str, int]:
    """The catalog text from its header on, and how many blank lines above the header were skipped (to count file
    lines in messages)."""
    lead = _LEADING_BLANK.match(text).group()
    return text[len(lead):], len(_LINE_BREAK.findall(lead))


def delimiter(text: str) -> str | None:
    """The cell separator of the catalog text: the first of DELIMITERS whose header has the file_hash and filename
    columns, or None if none has."""
    text = from_header(text)[0]
    for d in DELIMITERS:
        head = [column(c) for c in next(csv.reader(io.StringIO(text, newline=""), delimiter=d), [])]
        if "file_hash" in head and "filename" in head:
            return d
    return None


def rows(text: str) -> list[dict]:
    """The rows of the catalog text as dicts by column name, for readers that take what they can from it. The
    pipeline's checks (pipeline/films.py, read_catalog) are not made here. A BOM at the start is dropped; a header
    without the file_hash and filename columns is read with commas."""
    text = from_header(text.removeprefix("\ufeff"))[0]
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter(text) or ",")
    if reader.fieldnames is None:
        return []
    reader.fieldnames = [column(c) for c in reader.fieldnames]
    return list(reader)


def read_rows(path: Path) -> list[dict]:
    """rows() of the file at path, read as UTF-8 with or without a BOM. OSError, UnicodeDecodeError and csv.Error
    go to the caller."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return rows(fh.read())
