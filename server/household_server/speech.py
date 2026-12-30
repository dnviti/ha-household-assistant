"""Reading aloud: an answer of the assistant becomes speech, one part at a time.

The text is taken from the database, never from the browser. The audio stays in memory: it goes neither on disk nor in the database,
and neither the audio nor the text ends in the log. Only Mistral has the voices: there is no fallback.
"""

import asyncio
import base64
import logging
import re
import unicodedata
from dataclasses import replace
from functools import lru_cache

import aiohttp

from .chat import Chat, Outcome, failure, log_failure, provider_error
from .errors import ServiceError, invalid
from .languages import KNOWN, Language, current, say
from .settings import MISTRAL_SPEECH, SPEECH_USD_PER_MILLION_CHARACTERS, VOICES, ModelConfig

log = logging.getLogger(__name__)
# For every part. Home Assistant waits a little longer.
WAIT = aiohttp.ClientTimeout(total=60, connect=10)
FIRST_PART = 200  # short, so that the voice starts soon
OTHER_PARTS = 600


# --- from Markdown to speech ------------------------------------------------

_END_OF_SYMBOL = r"(?![^\W_]|['’²³])"
_IMAGE = re.compile(r"!\[[^\]]*\](?:\((?:[^()]|\([^()]*\))*\)|\[[^\]]*\])")
_LINK = re.compile(r"\[((?:[^\[\]]|\[[^\[\]]*\])*)\](?:\((?:[^()]|\([^()]*\))*\)|\[[^\]]*\])")
_ADDRESS = re.compile(r"<?\b(?:https?://|www\.)[^\s<>]+?>?(?=[.,;:!?)\]]*(?:\s|$))")
_BEFORE = (
    (_IMAGE, ""),
    (_LINK, r"\1"),
    (re.compile(r"\[\^[^\]]*\]"), ""),
    (_ADDRESS, ""),
    (re.compile(r"</?[A-Za-z][^<>]*>"), " "),
)
_MARKS = (
    (re.compile(r"\\(?=[\\`*_{}\[\]()#+\-.!|>~])"), ""),
    (re.compile(r"[`*]|~~|(?<![^\W_])_+|_+(?![^\W_])"), ""),
)
_AFTER = (
    (re.compile(r" ?(?:→|⇒|->) ?"), ", "),
    # Voxtral reads commands between square brackets ([pause], [laugh], [emotion=..]): none must arrive.
    (re.compile(r"[\[\]]"), ""),
    (re.compile(r"\( *\)"), ""),
)
_TITLE = re.compile(r"#{1,6}\s+(.*?)[\s#]*$")
_ITEM = re.compile(r"(?:[-+*•]|(\d{1,3})[.)])\s+(?:\[[ xX]\]\s+)?(.*)")
_EMPTY_OR_RULE = re.compile(r"(?:[-*_=]\s*){3,}|(?:`{3,}|~{3,})[\w+-]*|")
_SEPARATOR = re.compile(r"\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?")


def _any_of(symbols) -> str:
    return "|".join(map(re.escape, sorted(symbols, key=len, reverse=True)))


@lru_cache
def _measures(base: str) -> tuple[re.Pattern, re.Pattern]:
    """(number with its unit, currency before its number), as this language writes them."""
    language = KNOWN[base]
    unit = re.compile(rf"{language.number}[ \u00a0]?({_any_of(language.units)})(?:(?<=%)|{_END_OF_SYMBOL})"
                      rf"(?:/({_any_of(language.per)}){_END_OF_SYMBOL})?")
    currency = re.compile(rf"(?<!\d)(?<!\d )([€$£])[ \u00a0]?{language.number}")  # not in "5 € 2 times"
    return unit, currency


def _spell_units(text: str, language: Language) -> str:
    if not language.units:
        return text  # an unknown language: the voice reads the symbols as it can
    unit, currency = _measures(language.base)

    def spell(m: re.Match) -> str:
        number, symbol, per = m.groups()
        # "1°" before a noun is an ordinal: without the C a degree is spelled only from 10 on or with decimals.
        if symbol == "°" and number.isdigit() and int(number) < 10:
            return m[0]
        return f"{number} {language.units[symbol][number != '1']}" + (f" {language.per[per]}" if per else "")
    return unit.sub(spell, currency.sub(r"\2 \1", text))


def _inline(text: str) -> str:
    language = current.get()
    for expression, how in _BEFORE:
        text = expression.sub(how, text)
    if times := language.spoken.get("times"):
        text = re.sub(r"(?<=\d) ?[*×] ?(?=\d)", times, text)
    for expression, how in _MARKS:
        text = expression.sub(how, text)
    text = _spell_units(text, language)
    if about := language.spoken.get("about"):
        text = re.sub(r"(?:≈|~) ?(?=\d)", about, text)
    for expression, how in _AFTER:
        text = expression.sub(how, text)
    # Without emoji and graphic symbols, and what keeps them together; the degree stays.
    text = "".join(c for c in text if c == "°" or not (
        unicodedata.category(c) in ("So", "Cs", "Co") or c in "\u200d\ufe0e\ufe0f\u20e3" or "\U0001f3fb" <= c <= "\U0001f3ff"))
    return re.sub(r" +(?=[.,;:!?])", "", " ".join(text.split()))


def _cells(line: str) -> list[str]:
    return [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().removeprefix("|").removesuffix("|"))]


def to_read(markdown: str) -> str:
    """The text to pronounce: sentences one after the other, each with its pause."""
    out: list[str] = []
    paragraph: list[str] = []

    def close(text: str) -> None:
        text = _inline(text)
        if any(c.isalnum() for c in text):
            out.append(text if text.rstrip("\"'»”)")[-1:] in (".", "!", "?", "…", ":", ";", ",") else text + ".")

    def end_paragraph() -> None:
        if paragraph:
            close(" ".join(paragraph))
            paragraph.clear()

    lines = [re.sub(r"^(?:\s*>)+", "", line).strip() for line in markdown.splitlines()]
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if "|" in line and i < len(lines) and "|" in lines[i] and _SEPARATOR.fullmatch(lines[i]):
            end_paragraph()
            headings = _cells(line)
            i += 1
            first = i
            while i < len(lines) and "|" in lines[i]:
                cells = _cells(lines[i])
                close(", ".join(f"{t}: {v}" if t else v for t, v in
                                zip(headings + [""] * len(cells), cells, strict=False) if _inline(v)))
                i += 1
            if i == first:  # only the headings
                close(", ".join(filter(None, headings)))
        elif _EMPTY_OR_RULE.fullmatch(line):
            end_paragraph()
        elif m := _TITLE.match(line):
            end_paragraph()
            close(m[1])
        elif m := _ITEM.match(line):
            end_paragraph()
            # The item may go on in the next line. The number stays, with a comma: with the full stop it sounds like a sentence.
            paragraph.append(f"{m[1]}, {m[2]}" if m[1] else m[2])
        else:
            paragraph.append(line)
    end_paragraph()
    return " ".join(out)


# --- parts -------------------------------------------------------------------

_END_OF_SENTENCE = re.compile(r"""[.!?…]+["'»”)]* """)


def _sentences(text: str):
    abbreviation, start = current.get().abbreviation, 0
    for m in _END_OF_SENTENCE.finditer(text):
        if not abbreviation.search(text, start, m.end()):
            yield text[start:m.end() - 1]
            start = m.end()
    if start < len(text):
        yield text[start:]


def _cut(sentence: str, limit: int) -> int:
    """Where to break a sentence that is too long: at a comma if it is not too early, otherwise at a space."""
    commas = max(sentence.rfind(s, 0, limit + 1) for s in (", ", "; ", ": "))
    if commas >= limit // 2:
        return commas + 1
    abbreviation = current.get().abbreviation
    space = sentence.rfind(" ", 0, limit + 1)
    while space > 0 and abbreviation.search(sentence, 0, space + 1):
        space = sentence.rfind(" ", 0, space)
    if space > 0:
        return space
    # A single word longer than the part: it stays whole.
    after = sentence.find(" ", limit)
    return after if after > 0 else len(sentence)


def split(text: str) -> list[str]:
    """Parts cut at the end of a sentence: always the same for the same text."""
    parts: list[str] = []
    part = ""
    for sentence in _sentences(text):
        limit = OTHER_PARTS if parts else FIRST_PART
        if part and len(part) + 1 + len(sentence) <= limit:
            part += " " + sentence
            continue
        if part:
            parts.append(part)
        while len(sentence) > (limit := OTHER_PARTS if parts else FIRST_PART):
            cut = _cut(sentence, limit)
            parts.append(sentence[:cut])
            sentence = sentence[cut:].lstrip()
        part = sentence
    if part:
        parts.append(part)
    return parts


# --- the voice ---------------------------------------------------------------


def _mistral(chat: Chat) -> ModelConfig:
    g = chat.group
    if g.model is None:
        raise ServiceError(409, "configuration_missing", say("configuration_missing"))
    for m in (g.model, g.fallback):
        if m and m.provider == "mistral":
            return replace(m, model=MISTRAL_SPEECH)
    log.warning("Reading aloud without a key: Mistral is needed as provider or fallback")
    raise ServiceError(409, "speaking_unavailable", say("needs_admin"))


def voice_for(chosen: str, language: Language) -> str:
    """The chosen voice for its own language, otherwise the default voice of the language of the person."""
    known = next((v for v in VOICES if v["id"] == chosen), None)
    # A voice we do not know is one of the account: who chose it knows which language it speaks.
    if chosen and (known is None or known["language"].split("-")[0] == language.base):
        return chosen
    same = [v for v in VOICES if v["language"].split("-")[0] == language.base]
    exact = [v for v in same if v["language"].lower() == language.code.replace("_", "-").lower()]
    if not same:
        raise ServiceError(409, "voice_missing", say("voice_missing", language=language.code))
    return (exact or same)[0]["id"]


async def speak(chat: Chat, chosen_voice: str, user_id: str, conversation: str, message_id: int, part: int) -> tuple[bytes, int]:
    """(MP3 of the part asked for, how many parts the answer has)"""
    m, voice = _mistral(chat), voice_for(chosen_voice, current.get())
    parts = split(to_read(await chat.answer(user_id, conversation, message_id)))
    if not parts:
        raise ServiceError(422, "nothing_to_read", say("nothing_to_read"))
    if part >= len(parts):
        raise invalid("This part does not exist.")
    if await chat.month_cost() >= chat.limit_usd:
        raise ServiceError(402, "spending_limit", say("spending_limit"))
    return await _ask(chat, m, voice, conversation, parts[part]), len(parts)


def _failed(m: ModelConfig, outcome: Outcome) -> ServiceError:
    # The failure is only logged: the fallback and the pause of the chat are not touched.
    log_failure("Reading aloud", m, outcome)
    return ServiceError(502, outcome.code, outcome.message)


async def _ask(chat: Chat, m: ModelConfig, voice: str, conversation: str, text: str) -> bytes:
    body = {"model": m.model, "input": text, "voice_id": voice, "language": current.get().base, "response_format": "mp3"}
    unreadable = failure("model_error", "model_error", "unreadable", http=200)
    paid = False
    try:
        # Without redirects: the key goes only to the configured address.
        async with aiohttp.ClientSession(timeout=WAIT) as http, \
                http.post(f"{m.base_url}/audio/speech", headers={"Authorization": f"Bearer {m.api_key}"}, json=body,
                          allow_redirects=False) as r:
            if r.status != 200:
                # The text of the error only serves to recognise it: it is neither logged nor shown.
                outcome = provider_error(m, r.status, (await r.content.read(4096)).decode("utf-8", "replace"))
                if outcome.code == "model_not_allowed":
                    outcome.diagnosis = "reading aloud not allowed with this key or subscription, check in {console}"
                elif outcome.reason is None:  # content refused
                    outcome.message = say("refused_reading")
                raise _failed(m, outcome)
            paid = True
            data = await r.json(content_type=None)
        audio = base64.b64decode(data["audio_data"], validate=True)
    except asyncio.CancelledError:
        paid = True  # stopped while the provider was working: it is not known whether it charges for it, so it counts
        raise
    except TimeoutError as err:
        paid = not isinstance(err, aiohttp.ConnectionTimeoutError)
        raise _failed(m, failure("timeout", "timeout")) from None
    except (aiohttp.ClientError, OSError):
        raise _failed(m, provider_error(m, None, "")) from None
    except (ValueError, KeyError, TypeError):
        raise _failed(m, unreadable) from None
    finally:
        # The provider answered: it is paid even if the audio then cannot be read.
        if paid:
            cost = round(len(text) * SPEECH_USD_PER_MILLION_CHARACTERS / 1_000_000, 6)
            log.info("Reading aloud with %s: %d characters, estimated cost %.6f USD", m.model, len(text), cost)
            await chat.count_speech(conversation, cost)
    if not audio:
        raise _failed(m, unreadable)
    return audio
