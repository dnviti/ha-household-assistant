"""Reading aloud with a fake Mistral on 127.0.0.1: no network and no spending."""

import asyncio
import base64
import logging

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from test_chat import ADMIN, CANNOT, FORBIDDEN, TOO_LONG, TOO_MANY, warnings

from household_server import languages
from household_server.speech import FIRST_PART, OTHER_PARTS, split, to_read

M, G = "mistral-key", "gemini-key"
MP3 = b"ID3 fake voice"
ANSWER = "The boiler uses **12.5 kWh** a day. [pause]"
READ = "The boiler uses 12.5 kilowatt hours a day. pause."


class Voice:
    """The only address of the voice, with the answer decided by the test: (status, body) or "silent"."""

    def __init__(self):
        self.how = 200, {"audio_data": base64.b64encode(MP3).decode()}
        self.calls = []
        self.url = ""

    async def _speech(self, r):
        self.calls.append((r.headers["Authorization"], await r.json()))
        if self.how == "silent":
            await asyncio.sleep(30)
        status, body = self.how
        if isinstance(body, bytes):
            return web.Response(body=body, status=status, content_type="application/json")
        return web.json_response(body, status=status)

    def app(self):
        app = web.Application()
        app.add_routes([web.post("/m/audio/speech", self._speech)])
        return app


@pytest_asyncio.fixture
async def voice():
    fake = Voice()
    async with TestServer(fake.app(), handler_cancellation=True, shutdown_timeout=0.1) as server:
        fake.url = str(server.make_url("")).rstrip("/")
        yield fake


async def connect(house, voice, google_first=False, **more):
    if google_first:
        await house.configure(G, base_url=voice.url + "/g",
                              fallback={"provider": "mistral", "api_key": M, "base_url": voice.url + "/m"})
    else:
        await house.configure(M, provider="mistral", base_url=voice.url + "/m", **more)


async def written(house, mariadb, text=ANSWER, role="assistant", user="anna"):
    """A conversation with a message already saved: (id of the conversation, id of the message)."""
    chat = await house.chat(user)
    mariadb.sql("INSERT INTO messages (conversation_id, role, text) VALUES (%s, %s, %s)", chat, role, text)
    return chat, mariadb.sql("SELECT MAX(id) AS id FROM messages")[0]["id"]


async def listen(house, chat, message, part=0, status=200, user="anna"):
    """With 200 (audio, headers), otherwise the body of the error."""
    async with house.http.post(f"/v1/conversations/{chat}/messages/{message}/speech",
                               headers=house.headers(user), json={"part": part}) as r:
        assert r.status == status, await r.text()
        return (await r.read(), r.headers) if status == 200 else await r.json()


def spent(mariadb, chat):
    day = mariadb.sql("SELECT COALESCE(SUM(cost_usd), 0) AS c FROM daily_usage")[0]["c"]
    return float(day), float(mariadb.sql("SELECT cost_usd FROM conversations WHERE id = %s", chat)[0]["cost_usd"])


async def test_reads_and_counts(house, mariadb, voice, caplog):
    caplog.set_level(logging.DEBUG)
    await connect(house, voice)
    chat, mid = await written(house, mariadb)
    audio, headers = await listen(house, chat, mid)
    assert audio == MP3
    assert (headers["Content-Type"], headers["Cache-Control"], headers["X-Parts"]) == ("audio/mpeg", "no-store", "1")
    assert voice.calls == [(f"Bearer {M}", {
        "model": "voxtral-mini-tts-3-1", "input": READ, "voice_id": "voice_478", "language": "en", "response_format": "mp3"})]
    expected = round(len(READ) * 13 / 1_000_000, 6)
    assert spent(mariadb, chat) == (expected, expected)
    assert (float(headers["X-Cost"]), headers["X-Currency"]) == (expected, "USD")
    assert (await house.call("GET", f"/conversations/{chat}/messages"))["cost"] == expected
    assert "boiler" not in caplog.text and M not in caplog.text
    assert not list(house.api._settings.attachments.iterdir())


async def test_the_voice_suits_the_language(house, mariadb, voice):
    chat, mid = await written(house, mariadb)

    async def used(chosen, language):
        await connect(house, voice, reading_voice=chosen)
        house.language = language
        await listen(house, chat, mid)
        return voice.calls[-1][1]["voice_id"], voice.calls[-1][1]["language"]

    assert await used("", "it") == ("voice_482", "it")
    assert await used("", "en-GB") == ("voice_1787", "en")
    assert await used("voice_3147", "en-US") == ("voice_3147", "en")
    assert await used("voice_3147", "fr") == ("voice_592", "fr")  # an English voice does not read French
    assert await used("my_own_voice", "sv") == ("my_own_voice", "sv")  # a voice of the account: who chose it knows
    await connect(house, voice)
    error = await listen(house, chat, mid, status=409)
    assert error["code"] == "voice_missing" and "no reading voice for sv" in error["message"]
    voices = await house.call("GET", "/voices")
    assert voices["available"] is True and {"id": "voice_482", "name": "Lorenzo", "language": "it"} in voices["voices"]


async def test_parts_of_a_long_answer(house, mariadb, voice):
    await connect(house, voice)
    text = "\n\n".join(f"This is sentence number {n} of an answer that is rather long." for n in range(30))
    chat, mid = await written(house, mariadb, text)
    expected = split(to_read(text))
    for part in range(len(expected)):
        _, headers = await listen(house, chat, mid, part)
        assert headers["X-Parts"] == str(len(expected))
    assert len(expected) > 2 and [c["input"] for _, c in voice.calls] == expected
    assert (await listen(house, chat, mid, len(expected), 400))["code"] == "invalid_request"
    assert len(voice.calls) == len(expected)


async def test_only_ones_own_answers(house, mariadb, voice):
    await connect(house, voice)
    chat, mid = await written(house, mariadb)
    question_chat, question = await written(house, mariadb, role="user")
    for where in ((chat, mid, "bruno"), (question_chat, question, "anna"), (chat, question, "anna"), (chat, 999999, "anna")):
        assert (await listen(house, where[0], where[1], status=404, user=where[2]))["code"] == "not_found"
    assert voice.calls == [] and spent(mariadb, chat) == (0, 0)


async def test_requests_not_valid(house, mariadb, voice):
    chat, mid = await written(house, mariadb)
    assert (await listen(house, chat, mid, status=409))["code"] == "configuration_missing"
    await connect(house, voice)
    for part in (-1, True, "0", None, 1.0):
        assert (await listen(house, chat, mid, part, 400))["code"] == "invalid_request"
    empty, nothing = await written(house, mariadb, "![photo](/api/x.jpg)\n\n👍")
    assert (await listen(house, empty, nothing, status=422))["code"] == "nothing_to_read"
    assert voice.calls == []


async def test_spending_limit(house, mariadb, voice):
    await connect(house, voice)
    chat, mid = await written(house, mariadb)
    mariadb.sql("INSERT INTO daily_usage (day, cost_usd) VALUES (UTC_DATE(), 10)")
    assert (await listen(house, chat, mid, status=402))["code"] == "spending_limit"
    assert voice.calls == []


@pytest.mark.parametrize("how, code, message, log", [
    ((401, {"message": "Unauthorized"}), "invalid_key", ADMIN, "HTTP 401: key refused"),
    ((403, {"message": "tier"}), "model_not_allowed", ADMIN, "HTTP 403: reading aloud not allowed"),
    ((429, {}), "model_error", TOO_MANY, "HTTP 429: limit"),
    ((503, {}), "model_error", CANNOT, "HTTP 503: service overloaded"),
    ("silent", "timeout", TOO_LONG, "HTTP none: no answer in time"),
])
async def test_the_provider_does_not_manage(house, mariadb, voice, caplog, monkeypatch, how, code, message, log):
    monkeypatch.setattr("household_server.speech.WAIT", aiohttp.ClientTimeout(total=0.5))
    await connect(house, voice, fallback={"provider": "google", "api_key": G, "base_url": voice.url + "/g"})
    chat, mid = await written(house, mariadb)
    voice.how = how
    error = await listen(house, chat, mid, status=502)
    assert (error["code"], error["message"]) == (code, message) and not FORBIDDEN.search(error["message"])
    (line,) = warnings(caplog)
    assert line.startswith("Reading aloud failed with mistral, model voxtral-mini-tts-3-1, ") and log in line
    # After a silence nobody knows whether it is paid: it counts.
    expected = round(len(READ) * 13 / 1_000_000, 6) if how == "silent" else 0
    assert spent(mariadb, chat) == (expected, expected)
    assert (house.api.group.last_reason, house.api.group.paused) == ("", False)


@pytest.mark.parametrize("body", [{"nothing": 1}, {"audio_data": ""}, {"audio_data": "not base64"}, {"audio_data": 5}, [],
                                  b"{broken"])
async def test_an_unreadable_answer_is_paid(house, mariadb, voice, caplog, body):
    await connect(house, voice)
    chat, mid = await written(house, mariadb)
    voice.how = 200, body
    assert (await listen(house, chat, mid, status=502))["message"] == CANNOT
    (line,) = warnings(caplog)
    assert "answer not readable" in line
    expected = round(len(READ) * 13 / 1_000_000, 6)
    assert spent(mariadb, chat) == (expected, expected)


async def test_google_first_and_mistral_as_fallback(house, mariadb, voice):
    await connect(house, voice, google_first=True)
    chat, mid = await written(house, mariadb)
    assert (await listen(house, chat, mid))[0] == MP3
    assert voice.calls[0][0] == f"Bearer {M}"


async def test_without_mistral(house, mariadb, voice):
    await house.configure(G, base_url=voice.url + "/g")
    chat, mid = await written(house, mariadb)
    error = await listen(house, chat, mid, status=409)
    assert (error["code"], error["message"]) == ("speaking_unavailable", ADMIN)
    assert voice.calls == [] and (await house.call("GET", "/voices"))["available"] is False


@pytest.fixture
def speaking():
    def use(code):
        languages.current.set(languages.get(code))
    yield use
    use("en")


@pytest.mark.parametrize("markdown, spoken", [
    ("## Kitchen\n\n> The **filter** is _new_ 🔧✅", "Kitchen. The filter is new."),
    ("See [the manual](https://x.example/a_(b).pdf) and https://x.example/c, then ![plate](/f.jpg) that is all.",
     "See the manual and, then that is all."),
    ("- milk\n- eggs:\n1. Mix\n2. Cook!", "milk. eggs: 1, Mix. 2, Cook!"),
    ("```\ncode `x`\n```\n---\nend", "code x. end."),
    ("| Room | Degrees |\n|---|:-:|\n| Bath | 1 °C |\n| Hall | 21.5 °C |", "Room: Bath, Degrees: 1 degree. Room: Hall, Degrees: 21.5 degrees."),
    ("€ 1,234.56, 1 € and $0.25/kWh: 45% of 3 kW, 1 m² and 12 m³, 100 km at 90 km/h with 800 W.",
     "1,234.56 euros, 1 euro and 0.25 dollars per kilowatt hour: 45 percent of 3 kilowatts, 1 square metre and "
     "12 cubic metres, 100 kilometres at 90 kilometres per hour with 800 watts."),
    ("[emotion=happy] hi [laugh] [see][1] [[x]] \\[pause\\]", "emotion=happy hi laugh see x pause."),
])
def test_from_markdown_to_speech(markdown, spoken):
    assert to_read(markdown) == spoken


@pytest.mark.parametrize("markdown, spoken", [
    ("€ 1.234,56, 1 € e 0,25 €/kWh: 45% di 3 kW, 1 m² e 12 m³, 100 km a 90 km/h con 800 W.",
     "1.234,56 euro, 1 euro e 0,25 euro al chilowattora: 45 per cento di 3 chilowatt, 1 metro quadro e "
     "12 metri cubi, 100 chilometri a 90 chilometri orari con 800 watt."),
    ("Il 29/12/2026 alle 18:30, al 1° piano, 21 mele e 3 l'anno: 20° fuori.",
     "Il 29/12/2026 alle 18:30, al 1° piano, 21 mele e 3 l'anno: 20 gradi fuori."),
])
def test_the_units_of_italian(speaking, markdown, spoken):
    speaking("it")
    assert to_read(markdown) == spoken


def test_an_unknown_language_keeps_its_symbols(speaking):
    speaking("sv")
    assert to_read("**12,5 kWh** kostar 3 €") == "12,5 kWh kostar 3 €."


def test_stable_parts_at_the_end_of_a_sentence():
    text = to_read("The boiler has 1,234.56 hours of work, e.g. the kitchen one is of 2020. " * 30)
    parts = split(text)
    assert parts == split(text) and " ".join(parts) == text
    assert len(parts[0]) <= FIRST_PART and all(0 < len(p) <= OTHER_PARTS for p in parts)
    assert all(p.endswith("2020.") for p in parts)


def test_a_sentence_longer_than_a_part():
    text = ("word, another word and " * 80).strip()
    parts = split(text)
    assert " ".join(parts) == text
    assert len(parts[0]) <= FIRST_PART and all(len(p) <= OTHER_PARTS for p in parts)
    assert split("a" * 700) == ["a" * 700] and split("") == []
