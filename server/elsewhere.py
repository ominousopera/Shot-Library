""""Search elsewhere" links under the results of the Search section: the same query on other sites.

Paid sites are connected only this way: a plain link that opens their site in the user's browser,
in a new tab and only on a click. The server does not go to these sites and takes nothing from them; this
module only builds the address from a template and the query.

Order in the row: video first (YouTube, stock sites, search by dialogue lines), then the free archive, then
stills and mood boards. So the row reads left to right as "where to get a clip, where to get
archival footage, where to see how it is shot".

The query goes in English: Russian is translated with the same glossary as the library search.
If a site changes its search address, the link opens its page without results and nothing breaks;
the fix is in its template in SITES.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

MAX_QUERY = 300


@dataclass(frozen=True)
class Site:
    name: str
    url: str          # template, {q} is the query


SITES: tuple[Site, ...] = (
    # Video. On YouTube the query goes as typed: adding "b-roll 4K" leads to stock clips with
    # watermarks, while good footage can be titled anything.
    Site("YouTube", "https://www.youtube.com/results?search_query={q}"),
    Site("Artlist", "https://artlist.io/stock-footage/search?terms={q}"),
    Site("Artgrid", "https://artgrid.io/?search={q}"),
    # Vimeo: spec ads, director reels, short films.
    Site("Vimeo", "https://vimeo.com/search?q={q}"),
    Site("Clip.cafe", "https://clip.cafe/s/{q}/"),
    # Filmot searches YouTube subtitles; before the results it may ask to confirm you are human.
    Site("Filmot", "https://filmot.com/search/{q}/1"),
    # Free archives. Internet Archive: films only; rights are as the item's page states, often public domain.
    # Wikimedia Commons: videos under free licenses, each file shows its license.
    Site("Internet Archive", "https://archive.org/search?query={q}&and%5B%5D=mediatype%3A%22movies%22"),
    Site("Wikimedia Commons", "https://commons.wikimedia.org/w/index.php?search={q}&title=Special:MediaSearch&type=video"),
    # Stills and mood boards. Frame Set and Cosmos show results after a free sign-in.
    Site("Flim", "https://app.flim.ai/?ft={q}"),
    # ShotDeck searches only after sign-in (paid subscription); without it the link leads to its sign-in page.
    # After sign-in the address with the query shows shots from ads, music videos and films.
    Site("ShotDeck", "https://shotdeck.com/shots?search={q}"),
    Site("Frame Set", "https://frameset.app/search?q={q}"),
    Site("Cosmos", "https://www.cosmos.so/search/elements/{q}"),
    # Pinterest: mood boards. It may show results only after sign-in.
    Site("Pinterest", "https://www.pinterest.com/search/pins/?q={q}"),
)


def links(q: str, glossary=None) -> dict:
    """{query, links: [{name, url, query}]}: the query after the glossary and one link per site.
    An empty query gives an empty list. The query is encoded whole (space as %20, and "/", "#", "?", "&" too),
    so it cannot leave its place in the address."""
    text = " ".join((q or "").split())[:MAX_QUERY]
    if text and glossary is not None:
        g = glossary.translate(text)
        if g.changed:
            text = g.text
    sent = quote(text, safe="")
    out = [{"name": s.name, "url": s.url.replace("{q}", sent), "query": text} for s in SITES] if text else []
    return {"query": text, "links": out}
