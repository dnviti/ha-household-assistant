"""The sentences people read or hear, in their language. They are in `translations/`, under `exceptions`."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations

from .const import DOMAIN, LANGUAGES

_PREFIX = f"component.{DOMAIN}.exceptions."


def supported(language: str | None) -> str:
    """The language of the sentences for a person who uses `language`; English when there is no translation."""
    base = (language or "").replace("_", "-").split("-")[0].lower()
    return base if base in LANGUAGES else LANGUAGES[0]


class Texts:
    """The sentences of one language."""

    def __init__(self, language: str, sentences: dict[str, str]) -> None:
        """`language` is one of LANGUAGES."""
        self.language = language
        self._sentences = sentences

    def __call__(self, key: str, **values: Any) -> str:
        """A sentence, with its values."""
        return self._sentences[f"{_PREFIX}{key}.message"].format(**values)

    def error(self, code: str) -> str:
        """What to say for an error code, when whoever raised it said nothing."""
        return self._sentences.get(f"{_PREFIX}error_{code}.message") or self("error_unknown")

    def number(self, value: float) -> str:
        """A number as it is written in this language."""
        digits = f"{Decimal(repr(value)):f}"  # exactly the value: no exponent, no rounding
        if "." in digits:
            digits = digits.rstrip("0").rstrip(".")
        return digits.replace(".", self("decimal_separator"))

    def date(self, day: date) -> str:
        """Day and month, without doubts about which is which."""
        return f"{day.day} {self('months').split()[day.month - 1]}"

    def state(self, value: Any) -> str | None:
        """A state in words; None when it has no translation."""
        return self._sentences.get(f"{_PREFIX}state_{value}.message")


async def async_texts(hass: HomeAssistant, language: str | None = None) -> Texts:
    """The sentences for a person, or for the household when the language is not known."""
    chosen = supported(language or hass.config.language)
    return Texts(chosen, await async_get_translations(hass, chosen, "exceptions", [DOMAIN]))
