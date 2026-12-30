"""What counts as a yes, language by language.

The whole message has to be one of these. "Ok" or "all right" alone are not enough: people say them about other things too.
"""

from __future__ import annotations

from dataclasses import dataclass
import unicodedata

from .words import words


@dataclass(frozen=True, slots=True, kw_only=True)
class Phrases:
    """The yes of one language."""

    # Typed messages, without accents and punctuation.
    yes: frozenset[str]
    # Aloud it takes a phrase with both words: either of them alone is heard by chance.
    spoken: frozenset[str]
    # The word that must never be in a question read aloud: the microphone could pick it up as the answer.
    word: str


def _phrases(text: str) -> frozenset[str]:
    return frozenset(line.strip() for line in text.split(","))


_ENGLISH = Phrases(
    yes=_phrases(
        "yes, yes yes, yes confirm, yes i confirm, yes yes i confirm, i confirm, i confirm yes, confirm, confirm yes, confirmed,"
        " yes confirmed, proceed, yes proceed, ok proceed, yes ok proceed, please proceed, yes please proceed, go ahead,"
        " yes go ahead, ok go ahead, yes ok go ahead, please go ahead, yes please go ahead, yes i confirm go ahead,"
        " yes i confirm proceed, i am sure, i m sure, yes i am sure, yes i m sure, yes sure, yes of course, yes please,"
        " yes thanks, yes thank you, yes ok, ok yes, yes all right, yes do it, do it, yes do that, yes run it, run it"
    ),
    spoken=frozenset({"yes", "confirm"}),
    word="yes",
)
_ITALIAN = Phrases(
    yes=_phrases(
        "si, si si, si confermo, confermo, confermo si, si lo confermo, confermato, si confermato, procedi, si procedi,"
        " ok procedi, si ok procedi, va bene procedi, si va bene procedi, confermo procedi, si confermo procedi,"
        " procedi pure, si procedi pure, ok confermo, si sono sicuro, si sono sicura, sono sicuro, sono sicura, si sicuro,"
        " si sicura, si certo, certo si, si grazie, si per favore, si ok, ok si, si va bene, si fallo, si fai pure, si vai,"
        " si esegui, esegui"
    ),
    spoken=frozenset({"si", "confermo"}),
    word="si",
)
PHRASES = {"en": _ENGLISH, "it": _ITALIAN}


def _bare(text: str) -> str:
    """The message without punctuation. Symbols, emoji and other scripts stay: they are not part of a yes."""
    if any("QUESTION MARK" in unicodedata.name(c, "") for c in text):
        return ""
    letters = []
    for char in unicodedata.normalize("NFKD", text):
        category = unicodedata.category(char)
        if category.startswith("M"):
            continue
        letters.append(" " if category[0] in "PZ" or char.isspace() else char)
    return " ".join("".join(letters).lower().split())


def says_yes(text: str) -> bool:
    """True only if the whole message is a yes, in any of the languages: a household may well write in two."""
    return any(_bare(text) in phrases.yes for phrases in PHRASES.values())


def says_yes_aloud(text: str, language: str) -> bool:
    """For a speaker: the full phrase, in the speaker's language."""
    phrases = PHRASES[language]
    return _bare(text) in phrases.yes and phrases.spoken <= set(words(text))


def confirms_itself(question: str) -> bool:
    """The question contains the word that would confirm it."""
    return any(phrases.word in words(question) for phrases in PHRASES.values())
