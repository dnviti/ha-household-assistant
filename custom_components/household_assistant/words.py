"""Words that can be compared: no accents, no upper case, no punctuation."""

from __future__ import annotations

import re
import unicodedata

_WORD = re.compile(r"[^\W_]+")


def plain(text: str) -> str:
    """Lower case, without accents."""
    split = unicodedata.normalize("NFKD", text)
    return "".join(c for c in split if not unicodedata.combining(c)).casefold()


def words(text: str) -> list[str]:
    """The words and the numbers, in order."""
    return _WORD.findall(plain(text))
