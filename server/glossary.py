"""Glossary for Russian queries: known words and phrases are replaced with English ones before encoding.

SigLIP 2 knows Russian words worse than English ones: it reads «машина» as machine, barely understands
«таймлапс» and «с воздуха», an oblique case of a single word breaks the results, and Cyrillic in a query
pulls towards frames with Russian lettering. So a query that contains
Cyrillic is translated with the glossary server/glossary_ru.txt: phrases are replaced whole, words by
stem, anything unknown stays as is. A query without Cyrillic does not change by a single character.

How the glossary is written is described at the top of glossary_ru.txt. In short: «толпа = crowd» is a word
in its dictionary form, the ending is dropped automatically, and «толпу», «толпе», «толпами» match.
«бег|ут = running»: the stem up to the bar is set by hand. «метро! = subway»: only this word, no endings.
«ну = -»: the word is dropped. Several forms of one word can be given on the left, separated by commas.

Case and number are handled by a simple rule, without morphology libraries: a word matches a stem if it
starts with it and the rest is in the ENDINGS list. Of the matching stems the longest wins, an exact
form beats a stem, a phrase beats words. A three-letter stem accepts only the cases of its own kind
(adjective, or noun of its gender; the kind is seen from the ending in the glossary): with any ending
«коп» would be found in «копает», «лес» in «лесть», «кот» in «котёл», «пара» in «паром».

Beyond the glossary:
- a one-letter typo (missing, extra, replaced, two adjacent letters swapped) is fixed in words of six
  letters or more, if all known corrections mean the same and the correction gives a form with a case
  ending of its kind; the first letter is never fixed, a verb is fixed only into a form written in the
  glossary; what was fixed is in Result.fixed;
- «90-е», «1970-х» -> 1990s, 1970s; a hyphenated word that is not in the glossary is translated by parts;
- an unknown word stays Russian inside the English phrase.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PATH = Path(__file__).with_name("glossary_ru.txt")

CYRILLIC = re.compile("[а-яё]", re.IGNORECASE)
# Word: letters and digits, hyphens allowed («тайм-лапс», «нью-йорк»). Everything else (commas, quotes)
# goes as separate characters and stays in place.
TOKEN = re.compile(r"[0-9a-zа-яё]+(?:-[0-9a-zа-яё]+)*|\S", re.IGNORECASE)
MIN_STEM = 3  # no shorter stem is cut: «лес», «дом» match only with an ending from the list

_NOUN = ("а я о е ы и у ю ь й ом ем ой ей ою ею ам ям ами ями ах ях ов ев ью ья ье ьи ьев ьям ьями "
         "ьях ьми ми")
# Cases of words in -ий and -ие («сценарий», «здание»): in the glossary «ий» or «ие» is cut from them, as from
# an adjective, and the stem is left without «и»
_NOUN_I = "ий ия ие ию ием иям иями иях ией ии"
_ADJ = "ый ий ой ая яя ое ее ые ие ого его ому ему ым им ом ем ей ую юю ых их ыми ими ою"
_ADJ_SHORT = "а о ы и"  # short form and adverb: «тиха», «тихо», «тихи»
# Noun cases by the last letter of the dictionary form
_MASC = "а у ом ем е ы и ов ев ей ам ами ах ья ьев ьям ьями ьях"                 # «завод», «нож», «брат»
_FEM = "а я ы и е у ю ой ей ою ею ь й ам ям ами ями ах ях"                        # «толпа», «пустыня», «станция»
_NEUT = "о е а я у ю ом ем и ов ев ей ам ям ами ями ах ях ья ьев ьям ьями ьях"    # «окно», «море», «дерево»
_SOFT = "ь я ю ем ей и ью е ям ями ях ам ами ах ьми"                              # «дверь», «ночь», «руль»
_YOT = "й я ю ем е и ев ям ями ях"                                               # «музей», «трамвай»
_VERB_TAIL = ("ть ться ет ут ют ит ат ят ется ются ится ятся утся атся ешь ишь ем им ете ите л ла ли ло "
              "лся лась лись лось й йте ют")
_PART = ["ущ", "ющ", "ащ", "ящ", "вш", "ш", "нн", "н", "т", "ем", "им"]
_GER = "я а в вши ясь ась вшись"


def _endings() -> frozenset[str]:
    out = {""} | set(_NOUN.split()) | set(_NOUN_I.split()) | set(_ADJ.split()) | set(_GER.split())
    for v in ("", "а", "я", "е", "и", "у", "ы", "о", "ова", "ева", "ыва", "ива"):
        for t in _VERB_TAIL.split():
            out.add(v + t)
    for v in ("", "а", "я", "е", "и", "у", "о"):
        for p in _PART:
            for a in _ADJ.split():
                out.add(v + p + a)
    return frozenset(e for e in out if len(e) <= 7)


ENDINGS = _endings()
# Case endings by word kind. A fixed typo must give a form with an ending of its own kind,
# not a verb tail («молочная» -> «мелоч-ная» is not allowed) and not a case of another kind: otherwise «молодые»
# reads as «молок-ые», the stem «молоко» with an adjective ending, and «молодой» as «молок-ой».
NOUN_CASES = frozenset({""} | set(_NOUN.split()))  # gender unknown: the glossary has the plural
NOUN_BY_LEMMA = {
    "": frozenset({""} | set(_MASC.split())),
    "а": frozenset({""} | set(_FEM.split())),
    "я": frozenset({""} | set(_FEM.split())),
    "о": frozenset({""} | set(_NEUT.split())),
    "е": frozenset({""} | set(_NEUT.split())),
    "ь": frozenset(_SOFT.split()),
    "й": frozenset(_YOT.split()),
}
ADJ_CASES = frozenset({""} | set(_ADJ.split()) | set(_ADJ_SHORT.split()))
# «ий» and «ие» in the glossary belong both to adjectives («синий») and to nouns («здание»)
MIXED_CASES = ADJ_CASES | frozenset(_NOUN_I.split())
CASE_ENDINGS = NOUN_CASES | MIXED_CASES  # kind unknown: the stem is set by a bar
# Dictionary-form endings that are dropped when the glossary line has no bar «|»: only for
# nouns and adjectives. A verb («бегут», «бежит») is not cut this way: «полёт» or «отчёт» would lose
# «ет», and «на полу» would become «полётом». Verb forms are listed with commas.
LEMMA = sorted("а я о е ы и ь й ый ий ой ая яя ое ее ые ие".split(), key=len, reverse=True)
# A verb in the third person or the infinitive («курит», «хлопать», «ломается»). It has no
# cases: otherwise «курица» would be fixed into «курит-а», «сиденье» into «сидеть-е». As a side effect, nouns
# like «самолёт» and «кровать» get no typo fixes in oblique cases; in the dictionary form typos in them are fixed.
VERB_LIKE = re.compile("[аеиуюя]ть?(ся)?$")


def norm(s: str) -> str:
    return s.lower().replace("ё", "е")


@dataclass(frozen=True)
class Form:
    """One word form from the glossary: the stem, whether endings may be added to it, and the cases of its
    kind (None: kind unknown, the stem is set by a bar)."""
    stem: str
    exact: bool
    cases: frozenset[str] | None = None

    def matches(self, w: str, strict: bool = False) -> bool:
        """strict: only the cases of its own kind (for typo fixing)."""
        if self.exact:
            return w == self.stem
        if not w.startswith(self.stem):
            return False
        rest = w[len(self.stem):]
        if self.cases is None:
            return rest in (CASE_ENDINGS if strict else ENDINGS)
        if strict or len(self.stem) <= MIN_STEM:
            return rest in self.cases
        return rest in ENDINGS


def _cases(stem: str, cut: str) -> frozenset[str]:
    """Cases of a word by the ending cut from its dictionary form."""
    if cut in ("ий", "ие"):
        return MIXED_CASES
    if len(cut) == 2:
        return ADJ_CASES
    if len(stem) > MIN_STEM and VERB_LIKE.search(stem + cut):
        return frozenset({cut})
    return NOUN_BY_LEMMA.get(cut, NOUN_CASES)


def parse_form(raw: str) -> Form:
    w = norm(raw.strip())
    if len(w.rstrip("!").replace("|", "")) < MIN_STEM:  # «с», «в», «ии»: only as is
        return Form(w.rstrip("!").replace("|", ""), True)
    if w.endswith("!"):
        return Form(w[:-1], True)
    if "|" in w:
        return Form(w.split("|", 1)[0], False)
    for e in LEMMA:
        if w.endswith(e) and len(w) - len(e) >= MIN_STEM:
            stem = w[: len(w) - len(e)]
            return Form(stem, False, _cases(stem, e))
    return Form(w, False, _cases(w, ""))


class GlossaryError(ValueError):
    """A glossary line cannot be parsed."""


@dataclass
class Entry:
    words: list[list[Form]]  # for each word of the phrase, the matching forms
    english: str             # empty string: the word is dropped


@dataclass
class Result:
    text: str        # what goes to the model
    changed: bool    # something was replaced or dropped
    known: int       # query words the glossary recognized (each word of a phrase counts)
    words: int       # all words with Cyrillic
    unknown: list[str] = field(default_factory=list)  # words with Cyrillic the glossary does not know
    fixed: list[str] = field(default_factory=list)    # typos fixed by the glossary: "before>after"


ALPHABET = "абвгдежзийклмнопрстуфхцчшщъыьэюя"
FUZZY_MIN = 6  # typos are fixed only in words at least this long: in short ones one letter changes the
# word, and real words outside the glossary («штурм») would turn into neighbours («шторм»)
FUZZY_MAX = 30  # and no longer than this: glossary words are up to 20 letters, and the typo search grows as the square
# of the length; a 300-letter word without spaces would otherwise keep the server busy for over a second
DECADE = re.compile(r"^(\d{2}|\d{4})-?(е|х|ые|ых|ее)$")


class Glossary:
    def __init__(self, path: Path = DEFAULT_PATH):
        self.path = path
        self.phrases: list[Entry] = []  # from long to short
        self.exact: dict[str, Entry] = {}
        self.stems: dict[str, Entry] = {}
        try:
            text = path.read_text(encoding="utf-8-sig")       # a file saved with a BOM reads the same
        except UnicodeDecodeError:
            raise GlossaryError(f"{path} is not UTF-8 text. Save it as UTF-8 and open Shot Library again.") from None
        self._load(text)

    def _load(self, text: str) -> None:
        for n, line in enumerate(text.splitlines(), 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            # The user sees these texts in the line "The service didn't start…".
            fix = "Write it as: Russian words = English words, or Russian words = - to drop them"
            if "=" not in line:
                raise GlossaryError(f"{self.path}, line {n}: there is no \"=\". {fix}")
            left, right = (s.strip() for s in line.split("=", 1))
            english = "" if right == "-" else " ".join(right.split())
            if not left or not right:
                raise GlossaryError(f"{self.path}, line {n}: one side of \"=\" is empty. {fix}")
            if CYRILLIC.search(english):
                raise GlossaryError(f"{self.path}, line {n}: the right side must be English. {fix}")
            for variant in left.split(","):
                parts = variant.split()
                if not parts:
                    continue
                if len(parts) > 1:
                    self.phrases.append(Entry([[parse_form(p)] for p in parts], english))
                    continue
                f = parse_form(parts[0])
                e = Entry([[f]], english)
                self._put(self.exact if f.exact else self.stems, f.stem, e)
                if not f.exact:  # the dictionary form itself is also recognized exactly
                    self._put(self.exact, norm(parts[0]).replace("|", ""), e)
        self.phrases.sort(key=lambda e: -len(e.words))
        # forms of words that occur only inside phrases («воздуха» in «с воздуха»): typos are fixed
        # by them too
        self.phrase_forms: dict[str, list[Form]] = {}
        for e in self.phrases:
            for fs in e.words:
                for f in fs:
                    if len(f.stem) >= MIN_STEM:
                        self.phrase_forms.setdefault(f.stem, []).append(f)

    def _put(self, d: dict[str, Entry], key: str, e: Entry) -> None:
        """A form written twice keeps the lower line."""
        d[key] = e

    def __len__(self) -> int:
        return len(self.phrases) + len({id(e) for e in [*self.exact.values(), *self.stems.values()]})

    def word(self, w: str) -> Entry | None:
        """Query word (lower case, ё as е) -> glossary entry or None."""
        if w in self.exact:
            return self.exact[w]
        for k in range(len(w), MIN_STEM - 1, -1):
            e = self.stems.get(w[:k])
            if e is not None and e.words[0][0].matches(w):
                return e
        return None

    def _known(self, w: str, strict: bool = False) -> str | None:
        """Meaning key for a word form if the glossary knows it: the word's translation or the stem from a phrase.
        strict: a stem matches only with a case of its own kind (for typo fixing)."""
        if w in self.exact:
            return "w:" + self.exact[w].english
        for k in range(len(w), MIN_STEM - 1, -1):
            e = self.stems.get(w[:k])
            if e is not None and e.words[0][0].matches(w, strict):
                return "w:" + e.english
        for k in range(len(w), MIN_STEM - 1, -1):
            for f in self.phrase_forms.get(w[:k], ()):
                if f.matches(w, strict):
                    return "p:" + f.stem
        return None

    def fix(self, w: str) -> str | None:
        """Word with one typo (missing, extra, replaced or swapped letter) -> known
        form. Only if all known corrections mean the same thing, otherwise None."""
        if not FUZZY_MIN <= len(w) <= FUZZY_MAX or not w.isalpha():
            return None
        cands: set[str] = set()
        # The first letter is never fixed: typos there are rare, while other words one first letter away
        # are many («лопата» / «хлопать», «нищета» / «ищет», «вперёд» / «перед»)
        for i in range(1, len(w) + 1):
            a, b = w[:i], w[i:]
            if b:
                cands.add(a + b[1:])
                if len(b) > 1:
                    cands.add(a + b[1] + b[0] + b[2:])
                for c in ALPHABET:
                    cands.add(a + c + b[1:])
            for c in ALPHABET:
                cands.add(a + c + b)
        cands.discard(w)
        cands.discard(w[:-1])  # an extra last letter is more likely an ending («метром» for «метро!») than a typo
        found: dict[str, str] = {}
        for v in sorted(cands):
            k = self._known(v, strict=True)
            if k is not None:
                found.setdefault(k, v)
        return next(iter(found.values())) if len(found) == 1 else None

    def _phrase(self, toks: list[str], i: int) -> Entry | None:
        for e in self.phrases:
            n = len(e.words)
            if i + n > len(toks):
                continue
            if all(any(f.matches(toks[i + j]) for f in e.words[j]) for j in range(n)):
                return e
        return None

    def translate(self, query: str) -> Result:
        """Query -> what goes to the model. A query without Cyrillic is returned as is. A word that is not
        in the glossary stays Russian inside the English phrase."""
        if not CYRILLIC.search(query):
            return Result(query, False, 0, 0)
        # «й» and «ё» pasted from a file name in Finder come as a letter plus a combining mark: join them first
        query = unicodedata.normalize("NFC", query)
        toks = TOKEN.findall(query)
        low = [norm(t) for t in toks]
        # Typos: a word the glossary knows neither alone nor in a phrase is replaced by a known
        # form one letter away, if there is only one such meaning.
        fixes: dict[int, str] = {}
        for j, w in enumerate(low):
            if CYRILLIC.search(w) and self._known(w) is None and "-" not in w:
                v = self.fix(w)
                if v is not None:
                    fixes[j] = f"{toks[j]}>{v}"
                    low[j] = v
        out: list[str] = []
        missing: list[str] = []
        changed, known, words, i = False, 0, 0, 0
        while i < len(toks):
            t = toks[i]
            is_word = bool(re.match(r"\w", t))
            cyr = bool(CYRILLIC.search(t))
            if not cyr:
                out.append(t)
                i += 1
                continue
            m = DECADE.match(low[i])
            if m:  # «90-е», «1970-х» -> 1990s, 1970s
                y = m.group(1)
                out.append((y if len(y) == 4 else ("20" if int(y) < 30 else "19") + y) + "s")
                known, words, changed, i = known + 1, words + 1, True, i + 1
                continue
            e = self._phrase(low, i)
            n = len(e.words) if e else 1
            if e is None and is_word:
                e = self.word(low[i])
            if e is None and is_word and "-" in low[i]:  # «кофе-брейк»: hyphenated parts one by one
                parts = [self.word(p) for p in low[i].split("-")]
                if any(parts):
                    words += 1
                    known += 1
                    changed = True
                    missing.extend(w for p, w in zip(parts, t.split("-")) if p is None and CYRILLIC.search(w))
                    out.append(" ".join(p.english if p else w for p, w in zip(parts, t.split("-")) if not p or p.english))
                    i += 1
                    continue
            words += n
            if e is None:
                # a fix into a word from a phrase, but the phrase itself is not in the query: the word stays
                # as written, and this does not count as a fix
                fixes.pop(i, None)
                if is_word:
                    missing.append(t)
                out.append(t)
            else:
                known += n
                changed = True
                if e.english:
                    out.append(e.english)
            i += n
        fixed = [fixes[j] for j in sorted(fixes)]
        text = " ".join(out)
        text = re.sub(r"\s+([,.;:!?)])", r"\1", text)
        text = re.sub(r"([(])\s+", r"\1", text)
        text = re.sub(r"^[\s,.;:]+|[\s,;:]+$", "", text)
        text = re.sub(r",\s*,", ",", text)
        if not text.strip() or not re.search(r"\w", text):  # everything dropped: search by the original query
            return Result(query, False, known, words, missing, fixed)
        return Result(text, changed, known, words, missing, fixed)
