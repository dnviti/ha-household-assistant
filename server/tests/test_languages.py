import re

import pytest

from household_server import languages
from household_server.speaker import UNDO
from household_server.text import stems
from household_server.tools import CAMERA_TOOLS, TOOLS

ENGLISH = languages.KNOWN["en"]
FIELD = re.compile(r"\{(\w+)\}")


@pytest.mark.parametrize("code", sorted(languages.KNOWN))
def test_every_table_is_complete(code):
    """A text missing in one language would be an internal error only for who speaks it."""
    language = languages.KNOWN[code]
    assert language.code == code and language.phrases.keys() == ENGLISH.phrases.keys()
    for key, text in ENGLISH.phrases.items():
        assert set(FIELD.findall(language.phrases[key])) == set(FIELD.findall(text)), key
    names = {t["name"] for t in [*TOOLS, *CAMERA_TOOLS]}
    assert language.keywords.keys() <= names and names - language.keywords.keys() <= {UNDO["name"]}
    for table in ("units", "per", "diets", "nutrients", "duration", "spoken"):
        assert table in ("units", "per") or getattr(language, table).keys() == getattr(ENGLISH, table).keys(), table


def test_known_unknown_and_regional():
    assert languages.get("it-CH").phrases is languages.KNOWN["it"].phrases and languages.get("it-CH").base == "it"
    swedish = languages.get("sv")
    assert swedish.phrases is ENGLISH.phrases and swedish.mentions_attachment is None and swedish.base == "sv"
    assert stems(["the och"], language=swedish) == ["the", "och"]  # it does not know which words say nothing
    for wrong in ("", "x", "en; drop", "en\n", None, 5, "e" * 40):
        assert not languages.valid(wrong), wrong
