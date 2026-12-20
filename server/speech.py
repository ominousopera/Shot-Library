"""Words said in the films: the phrases of pipeline speech (data/speech/<hash>.json.gz) with their times.

Read once when the service starts, as the index is: after pipeline speech the service is restarted. A file that
can't be read is left out with a line in the log, and the service works without it. So are the phrases whisper makes up
over music and silence (made_up). Nothing here goes online.

Search by words (Speech.find) splits words the way say does for YouTube captions (server/ytcaptions.py, norm):
no case or punctuation, the Russian yo the same as ye (whisper writes either), "a|b|c" for any of several words or
phrases. A word ending in * stands for every word that starts with it ("bank*" finds bank, banks and banking), for
languages with many word endings. A phrase is found when the words are said in it in a row, also across the border with
the next phrase when the pause between them is at most GLUE_GAP (whisper cuts a long sentence in two): then the hit
covers both. Without such a hit, a phrase where at least half of the meaningful words are said (all of one or two) is
found too, ranked lower. Within a rank the films take turns, so one talkative film does not fill the page.
"""

from __future__ import annotations

import bisect
import gzip
import json
import logging
import math
from array import array
from dataclasses import dataclass
from pathlib import Path

from . import text
from .ytcaptions import ANY, SPLIT_RE, STOP, norm

log = logging.getLogger("server.speech")

SAY_MAX = 200                # characters of say
SAY_WORDS = 30
TEXT_MAX = 300               # characters of a phrase in answers
OVERLAP = 0.25               # s a phrase must share with a shot to count as said in it
# A found phrase's cut as the bridge takes it (mcp/server/index.mjs): an edge moved outward by at most
# MAX_SHIFT_FRAMES, a range of at most MAX_RANGE_SHOTS shot numbers.
OUT_FRAMES = 300
RANGE_SHOTS = 12
GLUE_GAP = 2.0               # s of pause at most between two phrases a quote in a row runs across
SHOT_PHRASES = 60            # phrases of one shot in its card
MADE_UP_SECONDS = 29.0       # s: whisper works in windows of 30 s, and a phrase made up over music fills one whole
MADE_UP_LAST = 10.0          # s: the film's last window is shorter, down to what is left of the film
MADE_UP_RATE = 2.0           # characters a second: speech has 10 and more, such a phrase is "Thank you." for 30 s
PREFIX = "*"
# Russian words that don't count when a phrase is found by separate words (STOP has the English ones).
STOP_RU = frozenset("а бы был была были было в вам вас во вот все всё вы да для до его ее её если есть же за и из "
                    "или им их к как ко когда кто ли мне мы на над не нет ни но ну о об он она они от по под при "
                    "с со так там то тоже ты у уже что чтобы это этот эта эти я".split())


@dataclass
class Hit:
    first: int        # global phrase number of the first phrase
    last: int         # and of the last one (the same, or the next one for a quote across the border)
    kind: str         # "phrase": the words in a row; "words": enough of them in one phrase
    matched: int = 0  # meaningful words said, for "words"


def made_up(start: float, end: float, said: str, film_end: float = math.inf) -> bool:
    """A few words over a whole window of sound: over music, noise and silence whisper writes "Thank you." or "We'll be
    right back.", sure of it, so its own thresholds keep them. Signs without a word (a pilcrow for music) go too."""
    least = MADE_UP_LAST if end >= film_end - 1 else MADE_UP_SECONDS
    return not words_of(said) or (end - start >= least and len(said) < MADE_UP_RATE * (end - start))


YO_AS_YE = {0x0451: 0x0435}  # the Russian yo as ye: whisper and people write either


def words_of(text: str) -> list[str]:
    """The words of text as search compares them: norm, and the Russian yo as ye."""
    return [w.translate(YO_AS_YE) for w in norm(text)]


def terms(say) -> list[list[tuple[str, bool]]]:
    """The alternatives of say, each a list of (word, is a prefix). Empty means there is nothing to search for."""
    if not isinstance(say, str):
        return []
    out, total = [], 0
    for alt in say[:SAY_MAX].split(ANY):
        words = []
        for part in SPLIT_RE.split(alt):
            prefix = part.rstrip().endswith(PREFIX)
            for w in words_of(part):
                words.append((w, False))
            if prefix and words and part.strip(PREFIX):
                words[-1] = (words[-1][0], True)
        if words and total + len(words) <= SAY_WORDS:
            out.append(words)
            total += len(words)
    return out


class Speech:
    """The phrases of all films in the index, in one numbering: film by film, by time."""

    def __init__(self):
        self.film: array = array("i")        # phrase -> film id in the index
        self.start: array = array("d")
        self.end: array = array("d")
        self.text: list[str] = []
        self.span: dict[int, tuple[int, int, float]] = {}   # film id -> first phrase, past the last, longest phrase
        self.language: dict[int, str] = {}
        self.vocab: dict[str, int] = {}
        self.words: list[str] = []           # vocab number -> word
        self.stream: array = array("i")      # every word said, by vocab number, film by film
        self.word_phrase: array = array("i")  # word position -> phrase
        self.where: dict[int, array] = {}    # vocab number -> word positions

    @classmethod
    def load(cls, folder: Path, films: list[dict]) -> "Speech":
        """Phrases of the index's films from folder; a film without a file has none."""
        sp = cls()
        if not folder.is_dir():
            return sp
        for f in films:
            path = folder / f"{f['file_hash']}.json.gz"
            if not path.is_file():
                continue
            try:
                with gzip.open(path, "rt", encoding="utf-8") as fh:
                    doc = json.load(fh)
                sp._add(int(f["id"]), doc)
            except Exception as e:      # any damage (zlib.error inside a gzip too): one optional file, not a failed start
                log.warning("speech of %s left out, the file can't be read: %s", f["file_hash"][:8], e)
        if sp.span:
            log.info("speech: %d films, %d phrases, %d words", len(sp.span), len(sp.text), len(sp.stream))
        return sp

    def _add(self, fid: int, doc: dict) -> None:
        phrases = doc.get("phrases") if isinstance(doc, dict) else None
        if not isinstance(phrases, list):
            raise ValueError("no phrases list")
        film_end = doc.get("duration")
        if not isinstance(film_end, (int, float)):
            film_end = math.inf
        good = []
        for p in phrases:
            if (isinstance(p, list) and len(p) == 3 and all(isinstance(x, (int, float)) and math.isfinite(x)
                                                            for x in p[:2]) and isinstance(p[2], str) and p[1] >= p[0]):
                t = text.clean(p[2], TEXT_MAX)
                if t and not made_up(p[0], p[1], t, film_end):
                    good.append((float(p[0]), float(p[1]), t))
        good.sort()
        lo = len(self.text)
        longest = 0.0
        for t0, t1, t in good:
            n = len(self.text)
            self.film.append(fid)
            self.start.append(t0)
            self.end.append(t1)
            self.text.append(t)
            longest = max(longest, t1 - t0)
            for w in words_of(t):
                k = self.vocab.get(w)
                if k is None:
                    k = self.vocab[w] = len(self.words)
                    self.words.append(w)
                    self.where[k] = array("i")
                self.where[k].append(len(self.stream))
                self.stream.append(k)
                self.word_phrase.append(n)
        if len(self.text) > lo:
            self.span[fid] = (lo, len(self.text), longest)
            if isinstance(doc.get("language"), str):
                self.language[fid] = doc["language"][:8]

    @property
    def films(self) -> int:
        return len(self.span)

    def languages(self) -> dict[str, int]:
        """Films with speech by the language whisper detected, most first: words are searched in that language."""
        out: dict[str, int] = {}
        for fid in self.span:
            lang = self.language.get(fid) or "?"
            out[lang] = out.get(lang, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))

    # --- a shot ------------------------------------------------------------------------------------------

    def said_in(self, fid: int, start: float, end: float) -> list[dict]:
        """Phrases said during start..end of the film: those sharing at least OVERLAP s with it (or most of a
        shorter span), by time."""
        if fid not in self.span:
            return []
        lo, hi, longest = self.span[fid]
        i = bisect.bisect_left(self.start, start - longest, lo, hi)
        need = min(OVERLAP, (end - start) / 2)
        out = []
        while i < hi and self.start[i] < end and len(out) < SHOT_PHRASES:
            if min(end, self.end[i]) - max(start, self.start[i]) >= need:
                out.append({"start": round(self.start[i], 3), "end": round(self.end[i], 3), "text": self.text[i]})
            i += 1
        return out

    # --- search by words ----------------------------------------------------------------------------------

    def _positions(self, term: tuple[str, bool]) -> list[int]:
        word, prefix = term
        if not prefix:
            k = self.vocab.get(word)
            return list(self.where[k]) if k is not None else []
        out: list[int] = []
        for w, k in self.vocab.items():
            if w.startswith(word):
                out.extend(self.where[k])
        return sorted(out)

    def _fits(self, pos: int, term: tuple[str, bool]) -> bool:
        w = self.words[self.stream[pos]]
        return w.startswith(term[0]) if term[1] else w == term[0]

    def _in_a_row(self, alt: list[tuple[str, bool]]) -> list[tuple[int, int]]:
        """(first phrase, last phrase) of every place where the words of alt are said in a row in one film and in at
        most two phrases next to each other, with at most GLUE_GAP s between them."""
        out, k, n = [], len(alt), len(self.stream)
        for p in self._positions(alt[0]):
            q = p + k - 1
            if q >= n:
                continue
            a, b = self.word_phrase[p], self.word_phrase[q]
            if b - a > 1 or self.film[a] != self.film[b] or (b > a and self.start[b] - self.end[a] > GLUE_GAP):
                continue
            if all(self._fits(p + j, alt[j]) for j in range(1, k)):
                out.append((a, b))
        return out

    def find(self, say) -> tuple[str | None, list[Hit], int]:
        """Hits for say, best first: (found "phrase" | "words" | None, hits, meaningful words asked when the
        phrase is searched by separate words, else 0). At most one hit per phrase."""
        alts = terms(say)
        if not alts or not self.text:
            return None, [], 0
        taken: set[int] = set()
        in_a_row: list[Hit] = []
        for alt in alts:
            for a, b in self._in_a_row(alt):
                if a not in taken and b not in taken:
                    taken.update((a, b))
                    in_a_row.append(Hit(a, b, "phrase"))
        by_words: list[Hit] = []
        asked = 0
        if len(alts) == 1 and len(alts[0]) > 1:
            keys = {t for t in alts[0] if t[0] not in STOP and t[0] not in STOP_RU} or set(alts[0])
            asked = len(keys)
            need = len(keys) if len(keys) <= 2 else math.ceil(len(keys) / 2)
            count: dict[int, set] = {}
            for t in keys:
                for p in self._positions(t):
                    count.setdefault(self.word_phrase[p], set()).add(t)
            by_words = [Hit(ph, ph, "words", len(ts)) for ph, ts in count.items()
                        if len(ts) >= need and ph not in taken]
        found = "phrase" if in_a_row else "words" if by_words else None
        out = self._turns(in_a_row)
        for rank in sorted({h.matched for h in by_words}, reverse=True):
            out += self._turns([h for h in by_words if h.matched == rank])
        return found, out, asked

    def _turns(self, hits: list[Hit]) -> list[Hit]:
        """The films take turns: the first hit of each film, then the second, and so on; a film's hits by time."""
        by_film: dict[int, list[Hit]] = {}
        for h in sorted(hits, key=lambda h: h.first):
            by_film.setdefault(self.film[h.first], []).append(h)
        out: list[Hit] = []
        queues = list(by_film.values())
        for i in range(max((len(q) for q in queues), default=0)):
            out += [q[i] for q in queues if i < len(q)]
        return out


__all__ = ["Hit", "Speech", "terms", "SAY_MAX"]
