"""Cleaning of text that did not come from the user: titles from the archive and from downloader sites,
collection names, beat captions, film titles and authors in list.txt and in provenance files.

The rule set is the same as in the Claude bridge (mcp/server/data.mjs, stripInvisible); change both together:
  - control characters (Cc), line and paragraph separators (Zl, Zp) become a space;
  - removed without a trace: format characters (Cf: text direction, zero width, the Tags block),
    private use (Co), unassigned (Cn), surrogate halves (Cs), all
    Default_Ignorable_Code_Point characters (variation selectors, Hangul fillers, CGJ), the blank
    Braille pattern U+2800 and U+1D159;
  - spaces are collapsed.
unicodedata has no Default_Ignorable_Code_Point property, so its ranges are listed below
(Unicode 15.1, DerivedCoreProperties.txt); the bridge takes the same property from the Node regular
expression engine. The bridge also removes markup and defuses links (needed only for text
for the model), while the service keeps punctuation as is: the user writes collection names.
"""

from __future__ import annotations

import unicodedata

DEFAULT_IGNORABLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5),
    (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164),
    (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
)
EXTRA_INVISIBLE = {0x2800, 0x1D159}
REMOVED_CATEGORIES = {"Cf", "Co", "Cn", "Cs"}
SPACE_CATEGORIES = {"Cc", "Zl", "Zp"}


def invisible(cp: int) -> bool:
    return cp in EXTRA_INVISIBLE or any(lo <= cp <= hi for lo, hi in DEFAULT_IGNORABLE)


def strip_invisible(s: str) -> str:
    """Invisible characters removed, line breaks and control characters turned into spaces."""
    out = []
    for ch in s:
        cat = unicodedata.category(ch)
        if cat in SPACE_CATEGORIES:
            out.append(" ")
        elif cat in REMOVED_CATEGORIES or invisible(ord(ch)):
            continue
        else:
            out.append(ch)
    return "".join(out)


def clean(s, limit: int | None = None) -> str:
    """The string on one line without invisible characters, NFC, spaces collapsed; a non-string gives ""."""
    if not isinstance(s, str):
        return ""
    s = " ".join(unicodedata.normalize("NFC", strip_invisible(s)).split())
    return s[:limit].rstrip() if limit is not None else s
