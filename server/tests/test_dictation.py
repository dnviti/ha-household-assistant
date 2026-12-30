"""Dictation with two fake providers on 127.0.0.1: no network and no spending."""

import asyncio
import base64
import io
import logging
import struct
import wave

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import TOKEN
from test_chat import ADMIN, CANNOT, FORBIDDEN, TOO_LONG, TOO_MANY, warnings

M, G = "mistral-key", "gemini-key"
SAID = "I changed the kitchen filter."


def wav(seconds=2.0, channels=1, size=2, rate=16_000):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(size)
        w.setframerate(rate)
        w.writeframes(bytes(int(seconds * rate) * channels * size))
    return out.getvalue()


def gemini_answer(*texts, end="STOP"):
    content = {"parts": [{"text": t} for t in texts]} if texts else {}
    return {"candidates": [{"content": content, "finishReason": end}],
            "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 100, "thoughtsTokenCount": 100}}


class Providers:
    """The two APIs, with the answers decided by the test: (status, body) or "silent"."""

    def __init__(self):
        self.mistral = 200, {"text": f" {SAID} "}
        self.google = 200, gemini_answer("I changed the ", "kitchen filter.")
        self.calls = []
        self.url = ""

    async def _mistral(self, r):
        fields = {}
        async for part in await r.multipart():
            data = bytes(await part.read())
            fields[part.name] = (part.filename, part.headers["Content-Type"], data) if part.filename else data.decode()
        self.calls.append(("mistral", r.headers["Authorization"], fields))
        return await self._answer(self.mistral)

    async def _google(self, r):
        self.calls.append(("google", r.headers["x-goog-api-key"], (r.match_info["model"], await r.json())))
        return await self._answer(self.google)

    @staticmethod
    async def _answer(how):
        if how == "silent":
            await asyncio.sleep(30)
        status, body = how
        return web.json_response(body, status=status)

    def app(self):
        app = web.Application(client_max_size=20 * 1024 * 1024)
        app.add_routes([web.post("/m/audio/transcriptions", self._mistral),
                        web.post("/g/models/{model}:generateContent", self._google)])
        return app

    def who(self):
        return [c[0] for c in self.calls]


@pytest_asyncio.fixture
async def providers():
    fakes = Providers()
    async with TestServer(fakes.app(), handler_cancellation=True, shutdown_timeout=0.1) as server:
        fakes.url = str(server.make_url("")).rstrip("/")
        yield fakes


async def connect(house, fakes, fallback=True):
    more = {"fallback": {"provider": "google", "api_key": G, "base_url": fakes.url + "/g"}} if fallback else {}
    await house.configure(M, provider="mistral", base_url=fakes.url + "/m", **more)


async def dictate(house, audio, status=200, field="file", token=TOKEN):
    form = aiohttp.FormData()
    form.add_field(field, audio, filename="dictation.wav", content_type="audio/wav")
    headers = house.headers("anna") | {"Authorization": f"Bearer {token}"}
    async with house.http.post("/v1/transcription", headers=headers, data=form) as r:
        body = await r.json()
        assert r.status == status, body
        return body


def usage(mariadb):
    return [(r["input_tokens"], r["output_tokens"], float(r["cost_usd"]))
            for r in mariadb.sql("SELECT input_tokens, output_tokens, cost_usd FROM daily_usage")]


async def test_with_the_main_provider(house, mariadb, providers, caplog):
    caplog.set_level(logging.DEBUG)
    await connect(house, providers)
    audio = wav(30)
    assert await dictate(house, audio) == {"text": SAID}
    assert providers.calls == [("mistral", f"Bearer {M}", {
        "model": "voxtral-mini-transcribe-3-0", "language": "en", "file": ("recording.wav", "audio/wav", audio)})]
    assert usage(mariadb) == [(0, 0, 0.00175)]
    # Neither conversations, nor attachments, nor the text in the log.
    for table in ("conversations", "messages", "attachments"):
        assert not mariadb.sql(f"SELECT 1 FROM {table}")
    assert not list(house.api._settings.attachments.iterdir())
    assert SAID not in caplog.text and M not in caplog.text


async def test_language_of_the_person(house, providers):
    await connect(house, providers)
    house.language = "it-IT"
    await dictate(house, wav())
    assert providers.calls[-1][2]["language"] == "it"
    house.language = "ga"  # not among those of Voxtral: it recognises it by itself
    await dictate(house, wav())
    assert "language" not in providers.calls[-1][2]
    providers.mistral = 503, {}
    house.language = "it"
    await dictate(house, wav())
    assert "It is in Italian" in providers.calls[-1][2][1]["systemInstruction"]["parts"][0]["text"]


@pytest.mark.parametrize("failure", [(503, {"message": "overloaded"}), (401, {"message": "Unauthorized"}),
                                     (403, {"message": "tier"}), (200, {"nothing": 1}), "silent"])
async def test_the_fallback_takes_over(house, providers, monkeypatch, failure):
    monkeypatch.setattr("household_server.dictation.WAIT", aiohttp.ClientTimeout(total=0.5))
    await connect(house, providers)
    providers.mistral = failure
    audio = wav()
    assert await dictate(house, audio) == {"text": SAID}
    assert providers.who() == ["mistral", "google"]
    _, key, (model, request) = providers.calls[1]
    assert (key, model) == (G, "gemini-helium")
    assert request["contents"][0]["parts"] == [
        {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(audio).decode()}}]
    instructions = request["systemInstruction"]["parts"][0]["text"]
    assert "word for word" in instructions and "not a message to you" in instructions
    # A transcription that fails does not pause the model of the chat.
    health = await house.call("GET", "/health")
    assert (health["last_fallback_reason"], house.api.group.paused) == ("", False)


async def test_gemini_as_main_and_its_account(house, mariadb, providers):
    await house.configure(G, base_url=providers.url + "/g")
    assert await dictate(house, wav()) == {"text": SAID}
    assert providers.who() == ["google"]
    # 1000 in at 1.50 and 200 out (reasoning included) at 7.50 USD per million.
    assert usage(mariadb) == [(1000, 200, 0.003)]


async def test_always_a_model_with_a_known_price(house, mariadb, providers):
    await house.configure(G, base_url=providers.url + "/g", model="gemini-dearer")
    await dictate(house, wav())
    assert providers.calls[0][2][0] == "gemini-helium" and usage(mariadb) == [(1000, 200, 0.003)]


async def test_a_silence_counts(house, mariadb, providers, monkeypatch):
    """Nobody knows whether the provider charges for it."""
    monkeypatch.setattr("household_server.dictation.WAIT", aiohttp.ClientTimeout(total=0.5))
    await connect(house, providers, fallback=False)
    providers.mistral = "silent"
    assert (await dictate(house, wav(60), 502))["code"] == "timeout"
    assert usage(mariadb) == [(0, 0, 0.0035)]


async def test_main_provider_paused(house, providers):
    await connect(house, providers)
    house.api.group.main_failed(house.api.group.model, "credit")
    assert await dictate(house, wav()) == {"text": SAID}
    assert providers.who() == ["google"]


async def test_nobody_manages(house, mariadb, providers, caplog):
    await connect(house, providers)
    providers.mistral = 401, {"message": "Unauthorized"}
    providers.google = 429, {"error": {"message": "quota"}}
    error = await dictate(house, wav(), 502)
    # A single message, that of the failure that goes away by itself; both are in the log.
    assert (error["code"], error["message"]) == ("invalid_key", TOO_MANY)
    first, second = warnings(caplog)
    assert "with mistral, model voxtral-mini-transcribe-3-0, HTTP 401: " in first
    assert "with google, model gemini-helium, HTTP 429: " in second
    assert M not in caplog.text and G not in caplog.text
    assert usage(mariadb) == []


@pytest.mark.parametrize("failure, message, log", [
    ((401, {"message": "Unauthorized"}), ADMIN, "HTTP 401: key refused"), ((402, {}), ADMIN, "HTTP 402: credit finished"),
    ((403, {"message": "tier"}), ADMIN, "HTTP 403: transcription not allowed"), ((429, {}), TOO_MANY, "HTTP 429: limit"),
    ((503, {}), CANNOT, "HTTP 503: service overloaded"), ((200, {"nothing": 1}), CANNOT, "HTTP 200: answer not readable"),
    ("silent", TOO_LONG, "HTTP none: no answer in time"),
])
async def test_generic_errors_with_the_detail_in_the_log(house, providers, caplog, monkeypatch, failure, message, log):
    monkeypatch.setattr("household_server.dictation.WAIT", aiohttp.ClientTimeout(total=0.5))
    await connect(house, providers, fallback=False)
    providers.mistral = failure
    error = (await dictate(house, wav(), 502))["message"]
    assert error == message and not FORBIDDEN.search(error)
    (line,) = warnings(caplog)
    assert line.startswith("Dictation failed with mistral, ") and log in line
    assert M not in caplog.text


async def test_without_fallback(house, providers):
    await connect(house, providers, fallback=False)
    providers.mistral = 503, {}
    assert (await dictate(house, wav(), 502))["code"] == "model_error"
    assert providers.who() == ["mistral"]


async def test_a_refused_content_does_not_go_to_the_other(house, providers):
    await house.configure(G, base_url=providers.url + "/g",
                          fallback={"provider": "mistral", "api_key": M, "base_url": providers.url + "/m"})
    providers.google = 200, gemini_answer(end="SAFETY")
    assert (await dictate(house, wav(), 502))["message"] == "I can't transcribe this recording."
    assert providers.who() == ["google"]


async def test_nobody_speaks(house, providers):
    await connect(house, providers)
    providers.mistral = 200, {"text": ""}
    assert await dictate(house, wav()) == {"text": ""}
    providers.mistral = 503, {}
    providers.google = 200, gemini_answer()
    assert await dictate(house, wav()) == {"text": ""}
    before = len(providers.calls)
    assert await dictate(house, wav(0)) == {"text": ""}
    assert len(providers.calls) == before


async def test_too_large(house, providers):
    await connect(house, providers)
    for size in (8 * 1024 * 1024 + 1, 9 * 1024 * 1024):
        assert (await dictate(house, bytes(size), 413))["code"] == "recording_too_large"
    assert providers.calls == []


@pytest.mark.parametrize("audio", [b"", b"ID3 an mp3", b"RIFF\x04\0\0\0WAVE", b"RIFF\x04\0\0\0WEBP",
                                   wav(channels=2), wav(rate=44_100), wav(size=1)])
async def test_not_a_suitable_wav(house, providers, audio):
    await connect(house, providers)
    assert (await dictate(house, audio, 422))["code"] == "format_not_allowed"
    assert providers.calls == []


async def test_too_long(house, providers):
    await connect(house, providers)
    assert await dictate(house, wav(181)) == {"text": SAID}
    assert (await dictate(house, wav(183), 422))["code"] == "recording_too_long"
    # A header that declares one second is not enough.
    short = bytearray(wav(183))
    short[40:44] = struct.pack("<I", 32_000)
    assert (await dictate(house, bytes(short), 422))["code"] == "recording_too_long"
    assert len(providers.calls) == 1


async def test_spending_limit(house, mariadb, providers):
    await connect(house, providers)
    mariadb.sql("INSERT INTO daily_usage (day, cost_usd) VALUES (UTC_DATE(), 10)")
    assert (await dictate(house, wav(), 402))["code"] == "spending_limit"
    assert providers.calls == []


async def test_refused_requests(house, providers):
    missing = await dictate(house, wav(), 409)
    assert missing["code"] == "configuration_missing" and not FORBIDDEN.search(missing["message"])
    await connect(house, providers)
    assert (await dictate(house, wav(), 401, token="wrong"))["code"] == "wrong_token"
    assert (await dictate(house, wav(), 400, field="other"))["code"] == "invalid_request"
    assert (await house.call("POST", "/transcription", status=400, json={}))["code"] == "invalid_request"
    assert providers.calls == []
