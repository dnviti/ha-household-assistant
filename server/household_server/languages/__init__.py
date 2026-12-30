"""Everything that depends on the language of a person. One module per language, `en` for all the others.

Prompts and texts for the model are in English; the model answers in the language of the person. The texts written by the
server itself come from `phrases`.
"""

import re
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date


@dataclass(frozen=True, eq=False)
class Language:
    code: str  # as Home Assistant sends it, for example pt-BR
    name: str  # in English, for the model
    phrases: dict[str, str]
    date_format: str
    # Search: words that say nothing, and the endings that singular, plural and conjugations add.
    empty_words: frozenset[str]
    ending: re.Pattern
    keywords: dict[str, str]  # everyday words that lead to each tool
    # None: there is no list for this language, so it counts as said.
    mentions_attachment: re.Pattern | None
    asks_undo: re.Pattern | None
    # Reading aloud
    abbreviation: re.Pattern
    units: dict[str, tuple[str, str]]  # symbol: (for 1, for any other number)
    per: dict[str, str]  # what can follow the slash
    number: str  # how a number is written
    spoken: dict[str, str]
    # Recipes
    diets: dict[str, str]
    nutrients: dict[str, str]
    duration: dict[str, tuple[str, str]]  # hour, minute: (one, many)

    @property
    def base(self) -> str:
        """The language without its region."""
        return re.split(r"[-_]", self.code)[0].lower()

    def day(self, when: date) -> str:
        return when.strftime(self.date_format)


from .en import ENGLISH  # noqa: E402
from .it import ITALIAN  # noqa: E402

KNOWN = {"en": ENGLISH, "it": ITALIAN}
current: ContextVar[Language] = ContextVar("language", default=ENGLISH)


def valid(code) -> bool:
    return isinstance(code, str) and re.fullmatch(r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{1,8}){0,3}", code) is not None


def get(code: str) -> Language:
    base = re.split(r"[-_]", code)[0].lower()
    if known := KNOWN.get(base):
        return known if known.code == code else replace(known, code=code)
    # English texts, but nothing that would change what the person wrote.
    return replace(ENGLISH, code=code, name=f"the language with code {code}", empty_words=frozenset(),
                   mentions_attachment=None, asks_undo=None, units={}, per={}, spoken={})


def say(key: str, **values) -> str:
    """A text for the person, in the language of the request."""
    return current.get().phrases[key].format(**values)
