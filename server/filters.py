"""Filters and result order: parsing parameters, the panel description
for the interface and the bridge (GET /api/filters), themes (GET /api/themes).

The parameters are the same in the page address, in the API and in the bridge:
  Film    film (several allowed), not_film, not_folder=old clips (leave a whole folder out; / is the films
          outside folders), type=music video (what the film is, a word from the catalog),
          year=1960-1989 (either end can be left out), era=1960,1970,
          kind=chronicle,visual, rights=public_domain, res=hd|4k (or higher), mark=0|1 (channel logo:
          hide, or only these), country=US,DE (shooting country from the catalog: two-letter codes,
          mixed for a film shot around the world, unknown when no country is given; a film passes if
          at least one requested word is in its cell)
  Shot    min, max (duration, s), color=bw|color, aspect=narrow|wide
  Frame   has=<attributes> (only these), no=<attributes> (hide these), prefer=<attributes> (these
          first); subs only in no (hide shots with subtitles); the derived people (with people) and
          outdoor (exterior) only in has, see DERIVED
  Order   mix=0 (do not mix films), titles=1|0 (text and titles lower)
Values are comma-separated or given by repeating the parameter; not_folder and type only repeat, since a comma
can be part of the name. An unknown value is a 400 error, not a silent skip: this way the bridge and the page
address never disagree with the server.

By default nothing is removed: the index has no black frames and transitions, everything else
is shown. Automation hides no shots: a lost shot is worse than an extra one.

The interface panel (GET /api/filters) shows not all of this but five rows
(color, era on screen, duration, people, setting), two checkboxes (hide dialogue, hide shots with
subtitles) and the film choice in a collapsed section (more). The other parameters
work in the API and in the page address; the panel only names them on chips.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .glossary import CYRILLIC
from .search import NO_FOLDER, RESOLUTIONS, Filters, Index, Order, OrderSettings, folder_key

KINDS = ("chronicle", "visual", "documentary", "fiction")
COLORS = ("bw", "color")
ASPECTS = ("narrow", "wide")
POSITIONS = ("has", "no", "prefer")
# Shooting country of a film (the country column of the films.csv catalog). A word is checked only by form: two
# Latin letters, mixed (film shot around the world) or unknown (no country given). There is no table of
# countries: the user types the code, and "XX" simply finds nothing.
COUNTRY_MIXED, COUNTRY_UNKNOWN = "mixed", "unknown"


def country_word(word: str) -> str | None:
    """"us" -> "US", "Mixed" -> "mixed"; None if it is not a two-letter code, mixed or unknown."""
    w = word.strip()
    if w.lower() in (COUNTRY_MIXED, COUNTRY_UNKNOWN):
        return w.lower()
    return w.upper() if re.fullmatch(r"[A-Za-z]{2}", w) else None


# Derived frame attributes for the panel: built from index attributes, not written to the index.
#   people   with people: not "no people"
#   outdoor  exterior: not "interior" and not "text or graphics" (titles and graphics show no place)
DERIVED = {"people": ("nopeople",), "outdoor": ("interior", "text")}

# Duration in the panel: three choices; in the API these are min and max (ends included), s.
DURATIONS = (("short", None, 3), ("mid", 3, 10), ("long", 10, None))

# Names in the filter panel. One thing has one name everywhere.
NAMES = {
    "film": "Film",
    "not_folder": "Folders to leave out",
    "type": "Film type",
    "year": "Film year",
    "era": "Era on screen",
    "kind": "Genre",
    "rights": "Rights",
    "country": "Shot in",
    "country.mixed": "many countries",
    "country.unknown": "unknown",
    "res": "Resolution",
    "mark": "Channel logo",
    "duration": "Duration",
    "color": "Color",
    "aspect": "Aspect ratio",
    "subs": "Subtitles",
    "dialog": "Dialogue",
    "people": "People",
    "place": "Setting",
    "more": "More",
    "mix": "Mix films",
    "titles": "Push text and titles down",
    "kind.chronicle": "Newsreel",
    "kind.visual": "Non-narrative",
    "kind.documentary": "Documentary",
    "kind.fiction": "Fiction",
    "rights.public_domain": "Public domain",
    "rights.copyrighted": "Copyrighted",
    "rights.unknown": "Unknown",
    "res.hd": "HD and up",
    "res.4k": "4K",
    "res.only4k": "4K only",
    "mark.0": "Hide",
    "mark.1": "Only these",
    "color.bw": "B&W",
    "color.color": "Color",
    "aspect.narrow": "Narrow, 4:3",
    "aspect.wide": "Widescreen",
    "duration.short": "Under 3 s",
    "duration.mid": "3–10 s",
    "duration.long": "Over 10 s",
    "people.people": "With people",
    "people.nopeople": "No people",
    "people.crowd": "Crowd",
    "place.interior": "Interior",
    "place.outdoor": "Exterior",
    "check.dialog": "No dialogue",
    "check.subs": "No subtitles",
    "pos.has": "only",
    "pos.no": "hidden",
    "pos.prefer": "shown first",
}


def name(key: str) -> str:
    return NAMES[key]


class BadParam(ValueError):
    """A parameter with an unknown value. args[0] is the parameter name."""


@dataclass
class Raw:
    """Filter parameters as they came in the request (strings or lists of strings)."""
    not_folder: list[str] | None = None
    type: list[str] | None = None
    year: str | None = None
    era: list[str] | None = None
    kind: list[str] | None = None
    rights: list[str] | None = None
    country: list[str] | None = None
    res: str | None = None
    mark: str | None = None
    color: str | None = None
    aspect: str | None = None
    has: list[str] | None = None
    no: list[str] | None = None
    prefer: list[str] | None = None
    mix: bool | None = None
    titles: bool | None = None


def split(values: list[str] | None) -> set[str]:
    """["a,b", "c"] -> {a, b, c}."""
    return {x.strip() for v in values or [] for x in v.split(",") if x.strip()}


def film_type(cell: str | None) -> str:
    """The catalog type cell as it is shown and compared: lower case, single spaces. Any word will do."""
    return " ".join((cell or "").split()).lower()


def parse_year(v: str | None) -> tuple[int | None, int | None] | None:
    if not v or not v.strip():
        return None
    m = re.fullmatch(r"\s*(\d{4})?\s*(-)?\s*(\d{4})?\s*", v)
    if not m or not (m.group(1) or m.group(3)) or (m.group(1) and m.group(3) and not m.group(2)):
        raise BadParam("year")      # «19601989» and «1960 1989» are two years without the hyphen of a range
    lo = int(m.group(1)) if m.group(1) else None
    hi = int(m.group(3)) if m.group(3) else None
    if not m.group(2):  # one year without a hyphen: exactly that year
        hi = lo
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    return lo, hi


def attr_positions(index: Index) -> dict[str, tuple[str, ...]]:
    """Which positions a frame attribute has: a filter gets only these, hide, these first;
    a weak attribute gets only "these first". Subtitles get only
    "hide" (recognized text, not the model)."""
    out = {}
    for a in index.attr_specs:
        out[a["key"]] = POSITIONS if a["kind"] == "filter" else ("prefer",)
    out["dialog"] = ("has", "no")  # every index the server accepts (INDEX_VERSION) has the is_dialog column
    out["subs"] = ("no",)
    for key, parts in DERIVED.items():
        if parts[0] in index.attr_col:  # "text" is optional for "outdoor"
            out[key] = ("has",)
    return out


def parse(raw: Raw, index: Index, order_settings: OrderSettings) -> tuple[Filters, Order]:
    """Raw -> Filters (without films, duration and hidden shots) and Order. BadParam on error."""
    f = Filters()
    folders = {folder_key(x) for x in raw.not_folder or [] if x.strip()}
    if folders - {folder_key(x) for x in index.f_folder} - {NO_FOLDER}:
        raise BadParam("not_folder")
    f.not_folders = folders or None
    types = {film_type(x) for x in raw.type or []} - {""}
    if types - set(index.f_type):
        raise BadParam("type")
    f.types = types or None
    f.year = parse_year(raw.year)
    eras = split(raw.era)
    if eras:
        if not all(re.fullmatch(r"\d{3}0", e) for e in eras):
            raise BadParam("era")
        f.eras = {int(e) for e in eras}
    kinds = split(raw.kind)
    if kinds - set(KINDS):
        raise BadParam("kind")
    f.kinds = kinds or None
    rights = split(raw.rights)
    known_rights = set(index.f_rights)
    if rights - known_rights - {"unknown"}:
        raise BadParam("rights")
    f.rights = rights or None
    countries = {country_word(c) for c in split(raw.country)}
    if None in countries:
        raise BadParam("country")
    f.countries = countries or None
    if raw.res:
        if raw.res not in RESOLUTIONS:
            raise BadParam("res")
        f.res = raw.res
    if raw.mark not in (None, ""):
        if raw.mark not in ("0", "1"):
            raise BadParam("mark")
        f.mark = int(raw.mark)
    if raw.color:
        if raw.color not in COLORS:
            raise BadParam("color")
        f.color = raw.color
    if raw.aspect:
        if raw.aspect not in ASPECTS:
            raise BadParam("aspect")
        f.aspect = raw.aspect
    pos = attr_positions(index)
    chosen: dict[str, str] = {}
    for p in POSITIONS:
        for key in split(getattr(raw, p)):
            if p not in pos.get(key, ()):
                raise BadParam(p)
            if chosen.get(key, p) != p:  # an attribute has one position
                raise BadParam(p)
            chosen[key] = p
    f.has = {k for k, p in chosen.items() if p == "has"}
    f.no = {k for k, p in chosen.items() if p == "no"}
    order = Order(prefer={k for k, p in chosen.items() if p == "prefer"},
                  mix=True if raw.mix is None else bool(raw.mix),
                  titles=order_settings.titles_default if raw.titles is None else bool(raw.titles))
    return f, order


# --- text lower: only for queries that do not ask for text ---------------------------------

TEXT_WORDS = re.compile(
    r"текст|титр|надпис|подпис|букв|слов|цифр|числ|график|диаграм|схем|карт[аыуе]?\b|экран|монитор|"
    r"диспле|табло|котиров|бегущ|строк|газет|заголов|журнал|вывеск|плакат|афиш|знак|логотип|сайт|"
    r"интерфейс|документ|договор|контракт|бумаг|письм|книг|страниц|твит|стать|кадр.*текст|"
    r"\btext|title|caption|subtitle|letter|word|number|digit|chart|graph|diagram|\bmap|screen|monitor|"
    r"display|ticker|board|newspaper|headline|magazine|sign|poster|logo|website|interface|document|"
    r"contract|paper|book|page|tweet|article|typ",
    re.IGNORECASE)


def mentions_text(query: str | None) -> bool:
    """The query asks for text, titles, captions, charts or screens: then text is not pushed down."""
    return bool(query and TEXT_WORDS.search(query))


# --- nearly black lower: only for queries that do not ask for darkness ---------------------

# English words only: a Russian query arrives here already translated by the glossary (server/glossary.py).
# black is not here: "on a black background" asks for an object on black, not an empty black frame.
DARK_WORDS = re.compile(
    r"\bnight|dark|midnight|nocturn|dusk|silhouett|\bspace\b|\bstars?\b|starry|galax|nebula|firework|candle|\bmoon|lunar|\bplanet|eclipse|"
    r"lightning|thunder|countdown",
    re.IGNORECASE)


def mentions_dark(query: str | None) -> bool:
    """The query asks for night, darkness, space, the moon, a planet, an eclipse, fireworks, a candle, lightning,
    thunder or a film countdown (numbers on black): nearly black shots are not pushed down.
    A Russian query is checked in its glossary translation."""
    return bool(query and DARK_WORDS.search(query))


# --- empty frames lower: only for queries that do not ask for them -----------------------------

# Light leaks, flares, flashes and plain backgrounds are used by editors as overlays and cutaways: such a query
# itself asks for a nearly empty frame.
FLAT_WORDS = re.compile(
    r"light\s*leak|flare|film\s*burn|\bflash\b|overexpos|blown\s*out|white\s*out|\bblank|plain\s+background|"
    r"solid\s+(?:colou?r|background)|empty\s+(?:frame|screen)|white\s+screen|\bhaze",
    re.IGNORECASE)


def mentions_flat(query: str | None) -> bool:
    """The query asks for a light leak, flare, flash or plain frame: empty shots are not pushed down.
    A Russian query is checked in its glossary translation."""
    return bool(query and FLAT_WORDS.search(query))


# --- panel description ----------------------------------------------------------------------

def decade_name(d: int) -> str:
    return f"{d}s"


def describe(index: Index, order_settings: OrderSettings) -> dict:
    """What the filter panel is built from: five rows, two checkboxes and the film choice in a collapsed section.
    Film type, genre, rights, aspect ratio and "4K only" are not shown in the panel to keep it simple;
    the API parameters type, kind, rights, aspect and res stay (the bridge, page addresses that carry them, chips).
    The panel groups the films by folder, and a folder's check box sets not_folder.

    Each choice of a row and each checkbox has a set field: which API parameters it sets. List
    parameters (has, no, era, kind, rights, film) as a list of values, the others as a string; null means
    the parameter must be absent. A choice is on if everything in set is already in the page address.
    names: names of all parameters and values, including those the panel does not
    show (film year, channel logo, order): chips of active filters are named by them.
    attrs: all frame attributes with their positions, for the bridge and for chips."""
    from .library import split_title

    films = []
    for f in index.films:
        ru, en = split_title(f["title"])
        films.append({"id": f["file_hash"][:8], "title_ru": ru, "title_en": en, "year": f["year"],
                      "type": index.f_type[f["id"]] or None, "folder": index.f_folder[f["id"]],
                      "kind": f.get("kind"), "era": sorted(index.f_eras[f["id"]]), "rights": f.get("rights"),
                      "width": f["width"], "height": f["height"], "mark": bool(f.get("has_watermark"))})
    films.sort(key=lambda x: (x["title_en"].lower(), x["title_ru"].lower(), x["year"] or 0))
    decades = sorted({d for e in index.f_eras for d in e})
    pos = attr_positions(index)

    def value(prefix: str, key: str, set_: dict, **extra) -> dict:
        return {"value": key, "name": name(f"{prefix}.{key}"), "set": set_, **extra}

    def shots(flag) -> int:
        return int(flag.sum())

    rows = [
        {"key": "color", "name": name("color"), "type": "choice",
         "values": [value("color", c, {"color": c}) for c in COLORS]},
    ]
    if decades:
        rows.append({"key": "era", "name": name("era"), "type": "decades", "param": "era",
                     "values": [{"value": str(d), "name": decade_name(d)} for d in decades]})
    rows.append({"key": "duration", "name": name("duration"), "type": "choice",
                 "values": [value("duration", k, {"min": None if lo is None else str(lo),
                                                  "max": None if hi is None else str(hi)})
                            for k, lo, hi in DURATIONS]})
    people = [value("people", k, {"has": [k]}, shots=shots(index.attr_flag(k)))
              for k in ("people", "nopeople", "crowd") if "has" in pos.get(k, ())]
    if people:
        rows.append({"key": "people", "name": name("people"), "type": "choice", "values": people})
    place = [value("place", k, {"has": [k]}, shots=shots(index.attr_flag(k)))
             for k in ("interior", "outdoor") if "has" in pos.get(k, ())]
    if place:
        rows.append({"key": "place", "name": name("place"), "type": "choice", "values": place})
    checks = [{"key": k, "name": name(f"check.{k}"), "set": {"no": [k]}, "shots": shots(index.attr_flag(k))}
              for k in ("dialog", "subs")]
    more = [
        {"key": "film", "name": name("film"), "type": "films", "param": "film", "values": films},
    ]
    attrs = []
    for key in ("dialog", "subs"):
        attrs.append({"key": key, "name": name(key) if key == "subs" else _attr_name(index, key),
                      "positions": list(pos[key]), "shots": shots(index.attr_flag(key))})
    for a in index.attr_specs:
        if a["key"] == "dialog":
            continue
        attrs.append({"key": a["key"], "name": a.get("name_en") or a["name"],
                      "kind": a["kind"], "positions": list(pos[a["key"]]), "shots": shots(index.attr_flag(a["key"]))})
    for key in DERIVED:
        if key in pos:
            attrs.append({"key": key, "name": name(f"{'people' if key == 'people' else 'place'}.{key}"),
                          "kind": "filter", "positions": list(pos[key]), "shots": shots(index.attr_flag(key))})
    names = dict(NAMES)
    names.update({f"era.{d}": decade_name(d) for d in decades})
    return {
        "rows": rows,
        "checks": checks,
        "more": more,
        "attrs": attrs,
        "names": names,
        "positions": {p: name(f"pos.{p}") for p in POSITIONS},
        "order": {"mix": True, "titles": order_settings.titles_default,
                  "window": order_settings.mix_window, "cap": order_settings.mix_cap},
        "shots": len(index),
    }


def _attr_name(index: Index, key: str) -> str:
    """Attribute name from the index: name_en if the index has it (name is then not in English), otherwise name."""
    a = next((x for x in index.attr_specs if x["key"] == key), None)
    return (a.get("name_en") or a["name"]) if a else name(key)


# --- themes ---------------------------------------------------------------------------------

MARKS = {"закрыто": "closed", "мало": "few", "пусто": "empty"}


def read_themes(path: Path) -> list[dict]:
    """Themes file (rules/themes.md): "## group", then lines "- query in English". A file kept in two
    languages has "## Russian | English" and "- Russian | English | mark": a line that starts in Cyrillic gives
    its English part, and the coverage mark (a Russian word from MARKS) marks the button as few or hides an empty
    theme. A line in English is taken whole, so "- cats | dogs" stays one query. Groups without themes are left
    out."""
    groups: list[dict] = []
    if not path.is_file():
        return groups
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            name = line[3:].strip()
            if CYRILLIC.match(name) and " | " in name:
                name = name.split(" | ", 1)[1].strip()
            groups.append({"name": name, "themes": []})
            continue
        if not line.startswith("- ") or not groups:
            continue
        query, mark = line[2:].strip(), ""
        if CYRILLIC.match(query) and " | " in query:
            parts = [p.strip() for p in query.split(" | ")]
            query = parts[1]
            mark = MARKS.get(parts[2], "") if len(parts) > 2 else ""
        if query and mark != "empty":
            groups[-1]["themes"].append({"query": query, "mark": mark or None})
    return [g for g in groups if g["themes"]]
