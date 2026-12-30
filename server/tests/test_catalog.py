import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import only, said, until
from documents import PNG
from test_archive import ENTRY
from test_attachments import upload

from household_server import languages
from household_server.catalog import Catalog
from household_server.tools import MEMORY, TOOLS


def last(house, kind):
    return house.commands(kind)[-1]


def instructions(house):
    arguments = next(x["arguments"] for x in house.diary() if "arguments" in x)
    return arguments[arguments.index("--system-prompt") + 1]


async def test_tools_proposed_and_never_repeated(house):
    await house.configure()
    chat = await house.chat()
    await house.write(chat, "How much did I spend on electricity this month?")
    first = last(house, "prompt")["message"]
    assert '{"name": "energy"' in first and '"parameters"' in first
    # "And yesterday?" is understood only from the question before; the description is not sent twice.
    await house.write(chat, "And yesterday?")
    second = last(house, "prompt")["message"]
    assert "Already described before" in second and "energy" in second and '{"name": "energy"' not in second
    assert '{"name": "save_entry"' in instructions(house)


@pytest.mark.parametrize("text", ["", "How much electricity does the washing machine use this month, and what do I spend?"])
async def test_with_an_attachment_it_can_always_be_remembered(house, text):
    await house.configure()
    a, chat = await upload(house, PNG, "x.png"), await house.chat()
    await house.write(chat, text, attachments=[a["id"]])
    seen = instructions(house) + last(house, "prompt")["message"]
    assert all(f'{{"name": "{n}"' in seen for n in MEMORY)
    assert ('{"name": "energy"' in seen) is bool(text)
    # Described only once; when the attachment is not mentioned not even the names are repeated.
    await house.write(chat, "save the photo")
    assert '{"name": "update_entry"' not in last(house, "prompt")["message"]
    await house.write(chat, "how cold is it outside?")
    assert "record_event" not in last(house, "prompt")["message"]


async def test_search_by_the_model_and_useful_errors(house):
    await house.configure()
    r, error, _ = await house.tool("search_capabilities", {"query": "how much electricity costs"})
    assert not error and "energy" in [s["name"] for s in r["tools"]] and r["tools"][0]["parameters"]
    # Wrong arguments: with the error comes the right description.
    text, error, _ = await house.tool("invoke_tool", {"name": "energy", "arguments": {"month": "December"}})
    assert error and '"start"' in text
    for a in ({"name": "bash", "arguments": {"command": "id"}}, {"name": "invoke_tool", "arguments": {}}, {}, {"name": 3}):
        assert (await house.tool("invoke_tool", a))[1], a
    ev = await house.write(await house.chat(), [["tool", "save_entry", ENTRY], ["text", "ok"]])
    assert only(ev, "tool") == [{"name": "save_entry"}]


@pytest.mark.parametrize("failure", ["at the start", "later"])
async def test_without_ratel_the_chat_goes_on(house, failure):
    class Broken:
        def search(self, *_):
            raise RuntimeError("broken")

    house.api.catalog._registry = None if failure == "at the start" else Broken()
    await house.configure()
    r, error, _ = await house.tool("search_archive", {"texts": ["filter"]})
    assert not error and r["entries"] == []
    names = {t["name"] for t in last(house, "set_host_tools")["tools"]}
    message = last(house, "prompt")["message"]
    if failure == "at the start":
        assert "energy" in names and "invoke_tool" not in names
    else:
        assert "invoke_tool" in names and all(f'{{"name": "{n}"' in message for n in ("energy", "statistics", "read_entry"))


@pytest.mark.parametrize("code, sentences", [
    ("en", (("deadlines", "list_due_dates"), ("the recipes", "search_archive"), ("what did I spend on electricity", "energy"),
            ("turn on the light of the ramp", "control_home"), ("open the gate", "control_home"),
            ("set the thermostat to 20 degrees", "control_home"), ("start the robot", "control_home"))),
    ("it", (("scadenza", "list_due_dates"), ("la ricetta", "search_archive"), ("quanto ho speso di corrente", "energy"),
            ("accendi la luce della rampa", "control_home"), ("apri il cancello", "control_home"),
            ("metti il termostato a 20 gradi", "control_home"), ("fai partire il robot", "control_home"),
            ("Spegnimi i lampioni", "control_home")))])
async def test_everyday_words(code, sentences):
    c = Catalog(TOOLS)
    await c.start()
    names = {t["name"] for t in TOOLS}
    for sentence, expected in sentences:
        assert expected in c.search(sentence, allowed=names, language=languages.KNOWN[code]), sentence
    assert c.search("😀 ?!", allowed=names) == []
    assert "read_entry" not in c.search("read the details", allowed=names - {"read_entry"})


class Mcp:
    """An MCP server over HTTP: it answers sometimes in JSON, sometimes as a stream of events."""

    def __init__(self):
        self.calls, self.expired, self.broken = [], False, False
        self.app = web.Application()
        self.app.router.add_post("/mcp", self.answer)

    async def answer(self, r):
        assert r.headers["Authorization"] == "Bearer weather-secret"
        m = await r.json()
        if self.broken:
            return web.Response(status=500)
        if m["method"] == "initialize":
            self.expired = False
            return web.json_response({"jsonrpc": "2.0", "id": m["id"], "result": {}}, headers={"Mcp-Session-Id": "s1"})
        assert r.headers["Mcp-Session-Id"] == "s1"
        if self.expired:
            return web.Response(status=404)
        if "id" not in m:
            return web.Response(status=202)
        if m["method"] == "tools/list":
            result = {"tools": [
                {"name": n, "description": "Weather forecast, rain, snow", "inputSchema": {
                    "type": "object", "properties": {"day": {"type": "string"}}}} for n in ("forecast", "delete")]}
        else:
            self.calls.append(m["params"])
            result = {"content": [{"type": "text", "text": "Rain tomorrow"}]}
        body = json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": result})
        return web.Response(text=f'data: {{"method": "ping"}}\n\nevent: message\ndata: {body}\n\n', content_type="text/event-stream")


async def test_other_mcp_servers_only_listed_tools(house, caplog):
    fake = Mcp()
    async with TestServer(fake.app) as server:
        servers = {"mcp_servers": [{"name": "weather", "url": str(server.make_url("/mcp")), "tools": ["forecast"],
                                    "headers": {"Authorization": "Bearer weather-secret"}}]}
        await house.configure(**servers)
        await until(lambda: house.api.extra.cards)
        chat = await house.chat()
        call = ["tool", "weather__forecast", {"day": "tomorrow"}]
        ev = await house.write(chat, [["text", "Will it rain or snow tomorrow?"], call, ["result"]])
        assert '{"name": "weather__forecast"' in last(house, "prompt")["message"]
        assert "Rain tomorrow" in said(ev)
        fake.expired = True
        await house.write(chat, [call, ["text", "ok"]])
        assert fake.calls == [{"name": "forecast", "arguments": {"day": "tomorrow"}}] * 2
        assert (await house.tool("weather__delete", {}))[1] and len(fake.calls) == 2
        # Nobody knows whether it changed something: after a failure the fallback does not call it again.
        await house.configure("mistral-key", provider="mistral", fallback={"provider": "google", "api_key": "gemini-key"}, **servers)
        await house.write(chat, [{"mistral": [call, ["error", 503]], "google": [call, ["text", "ok"]]}])
        assert len(fake.calls) == 3
        fake.broken = True
        text, error, _ = await house.tool("weather__forecast", {"day": "tomorrow"})
        assert error and "does not answer" in text and "weather-secret" not in caplog.text
        # Removed from the options it is gone at once.
        await house.configure()
        assert (await house.tool("weather__forecast", {}))[1] and house.api.extra.cards == {}


@pytest.mark.parametrize("server", [
    "x", {"name": "a", "url": "file:///etc/passwd", "tools": ["x"]}, {"name": "a", "url": "http://x.example/mcp"},
    {"name": "A b", "url": "http://x.example/mcp", "tools": ["x"]},
    {"name": "a", "url": "http://x.example/mcp", "tools": ["x"], "headers": {"X": "a\nb"}}])
async def test_a_wrong_mcp_server_is_refused(house, server):
    await house.call("PUT", "/configuration", status=400, json={"provider": "google", "api_key": "k" * 20, "mcp_servers": [server]})
    assert house.api.group.model is None
