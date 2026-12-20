"""Short descriptions of the shots: the lines of pipeline captions (data/captions/<hash>.json.gz), one plain English
line a shot, made on this Mac by a vision-language model.

Read once when the service starts, as the index and the speech are: after pipeline captions the service is
restarted. A shot gets its line by its film and its start and end frame, so after a new cut a changed shot has none
until pipeline captions runs again. A file that can't be read is left out with a line in the log, and the service
works without it. Nothing here goes online.

Search (Captions.match): the words of the query as the model got it (after the glossary), less the stop words, each
cut to a plain stem (stem: walks, walking and walked are one word); a shot scores the share of those words its line
holds. The search adds [order] caption_weight times that share to the shot's similarity: a shot whose line says what
was asked moves up, a shot without a line keeps its place, and no shot is removed.

A list of its own (Captions.told, /api/search/told): an action or a small detail ("signs a paper", "looks at his
watch") is often missed by the picture as a whole and named by the line. The words weigh by how rare they are in the
lines, words that say nothing about the picture's subject (LOOSE) don't count, and a line must hold TOLD_SHARE of the
weight, so a general word alone brings nothing in.
"""

from __future__ import annotations

import gzip
import json
import logging
import math
import re
from pathlib import Path

import numpy as np

from . import text
from .ytcaptions import STOP

log = logging.getLogger("server.captions")

TEXT_MAX = 200                # characters of a line in answers
WORD_RE = re.compile(r"[a-z0-9]+")
TOLD_SHARE = 0.75             # of the weight of the query's words, for a line to count as naming what was asked


def stem(word: str) -> str:
    """A plain English stem, enough for a query word to meet the same word in a line: walks, walking, walked -> walk;
    cities -> city; buildings, building -> build; dances, dancing -> danc. Both sides go through it, so a stem that
    is not a word does no harm."""
    w = word
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 4 and w.endswith(("ches", "shes", "sses", "xes", "zes")):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]
    for suffix in ("ing", "ed"):
        # "speed" keeps its ending: an -ed after another e is part of the word.
        if w.endswith(suffix) and len(w) - len(suffix) >= 3 and not (suffix == "ed" and w[-3] == "e"):
            w = w[:-len(suffix)]
            if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "aeiouls":
                w = w[:-1]    # running -> run, stopped -> stop
            break
    if len(w) > 3 and w.endswith("e"):
        w = w[:-1]
    return w


def terms(s: str) -> set[str]:
    """The meaningful words of s as stems. A hyphen joins its halves: time-lapse is timelapse, close-up is closeup."""
    words = WORD_RE.findall((s or "").lower().replace("-", ""))
    return {stem(w) for w in words if len(w) > 1 and w not in STOP}


# Stems a line shares with a query without showing the same thing: who is in the frame, directions, hands.
LOOSE = frozenset(stem(w) for w in (
    "up down out off over back into onto from front with for while then each other his her their him someone somebody "
    "something person people man men woman women hand hands close closeup").split())


class Captions:
    """The line of each index row (None: no line), and the rows by the stems of their lines."""

    def __init__(self, n: int = 0):
        self.n = n
        self.lines: list[str | None] = [None] * n
        self.where: dict[str, np.ndarray] = {}

    @classmethod
    def load(cls, folder: Path, index) -> "Captions":
        """Lines for the shots of the index from folder; a film without a file has none."""
        cap = cls(len(index))
        if not folder.is_dir():
            return cap
        rows: dict[int, dict[tuple[int, int], int]] = {}
        for r in index.conn.execute("SELECT row, film_id, start_frame, end_frame FROM shots"):
            rows.setdefault(int(r["film_id"]), {})[(int(r["start_frame"]), int(r["end_frame"]))] = int(r["row"])
        for f in index.films:
            path = folder / f"{f['file_hash']}.json.gz"
            if not path.is_file():
                continue
            try:
                with gzip.open(path, "rt", encoding="utf-8") as fh:
                    doc = json.load(fh)
                cap._add(rows.get(int(f["id"]), {}), doc)
            except Exception as e:      # any damage (zlib.error inside a gzip too): one optional file, not a failed start
                log.warning("captions of %s left out, the file can't be read: %s", f["file_hash"][:8], e)
        by_word: dict[str, list[int]] = {}
        for row, line in enumerate(cap.lines):
            if line:
                for w in terms(line):
                    by_word.setdefault(w, []).append(row)
        cap.where = {w: np.array(r, dtype=np.int64) for w, r in by_word.items()}
        if cap.count:
            log.info("captions: %d shots of %d, %d words", cap.count, cap.n, len(cap.where))
        return cap

    def _add(self, rows: dict[tuple[int, int], int], doc: dict) -> None:
        shots = doc.get("shots") if isinstance(doc, dict) else None
        if not isinstance(shots, list):
            raise ValueError("no shots list")
        for s in shots:
            if (isinstance(s, list) and len(s) == 4 and all(isinstance(x, int) and not isinstance(x, bool) for x in s[:3])
                    and isinstance(s[3], str)):
                row = rows.get((s[1], s[2]))
                t = text.clean(s[3], TEXT_MAX)
                if row is not None and t and not t.rstrip(".").endswith(":"):     # a heading without its sentence
                    self.lines[row] = t

    @property
    def count(self) -> int:
        """Shots that have a line."""
        return sum(1 for x in self.lines if x)

    def line(self, row: int) -> str | None:
        return self.lines[row] if 0 <= row < self.n else None

    def match(self, query: str) -> np.ndarray | None:
        """The share of the query's meaningful words each shot's line holds, 0–1 a row; None when no line holds any."""
        words = terms(query)
        found = [self.where[w] for w in words if w in self.where]
        if not found:
            return None
        share = np.zeros(self.n, np.float32)
        for rows in found:
            share[rows] += 1.0
        share /= len(words)
        return share

    def told(self, query: str) -> np.ndarray | None:
        """The rows whose line names what the query asks: the share of the weight of its words the line holds, 0 for
        a line under TOLD_SHARE. A word no line has weighs as the rarest one. None when there is no such line."""
        words = terms(query) - LOOSE
        n = self.count
        weight = {w: math.log(1 + n / max(1, len(self.where.get(w, ())))) for w in words}
        total = sum(weight.values())
        if not total:
            return None
        share = np.zeros(self.n, np.float32)
        for w in words:
            if w in self.where:
                share[self.where[w]] += weight[w]
        share /= total
        share[share < TOLD_SHARE - 1e-6] = 0
        return share if share.any() else None
