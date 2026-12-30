"""Real OMP, fake model, fake sites: no network and no spending. It needs OMP_COMMAND (see docs/server.md)."""

import asyncio
import json
import os

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import only, until
from fake_model import FakeModel
from test_internet import site
from test_recipes import BASE, ld

pytestmark = pytest.mark.skipif("OMP_COMMAND" not in os.environ, reason="OMP_COMMAND is missing (see docs/server.md)")


@pytest_asyncio.fixture
async def model(house, settings):
    settings.omp_command, settings.start_s, settings.silence_s, settings.turn_s = tuple(os.environ["OMP_COMMAND"].split()), 60, 45, 120
    fake = FakeModel()
    async with TestServer(fake.app) as server:
        house.connect = lambda: house.configure("fake-key-1", provider="mistral", base_url=str(server.make_url("/v1")))
        yield fake


def html(body, head=""):
    async def f(_):
        return web.Response(text=f"<html><head><title>Test</title>{head}</head><body>{body}</body></html>", content_type="text/html")
    return f


async def redirect(r):
    raise web.HTTPFound(r.query["to"])


async def test_page_recipe_and_everything_else_forbidden(house, model, mariadb):
    long = "".join(f"<p>Line number {n} with some text to take room in the test page, nothing more.</p>" for n in range(400))
    async with site(house, recipe=html('<h1>Cake</h1><p>Text.</p><a href="/other?x=1">other</a>', ld(BASE)[12:-7]),
                    other=html("<p>Second page, found in the first one.</p>"), long=html(long), redirect=redirect) as s:
        async with TestServer(web.Application()) as my_home:
            inside = str(my_home.make_url("/"))
            await house.connect()
            chat = await house.chat()
            model.steps = [
                [("read", {"path": "http://site.example/recipe"}), ("read", {"path": "/etc/passwd"}), ("read", {"path": "omp://"}),
                 ("read", {"path": "http://10.0.0.10:8123"}), ("read", {"path": "http://site.example/recipe;/etc/passwd"}),
                 ("read", {"path": inside}), ("bash", {"command": "id"}), ("report_issue", {"report": "x"}),
                 ("web_search", {"query": "x"})],
                [("read", {"path": "http://site.example/other?x=1"}), ("read", {"path": f"http://site.example/redirect?to={inside}"}),
                 ("invoke_tool", {"name": "save_recipe", "arguments": {"reference": "1.1", "keywords": ["cake"]}})],
                "I saved the cake."]
            ev = await house.write(chat, f"Save http://site.example/recipe and look at http://site.example/redirect?to={inside}")
        r = model.results()
        assert ev[-1][0] == "done", ev
        assert '"ingredients": ["200 g of flour", "3 eggs"]' in r[0] and "root:" not in "".join(r)
        assert all("Address not allowed" in x for x in r[1:6]) and "id=" not in r[6] and len(r[8]) < 400
        assert "Second page" in r[9] and "not read" in r[10] and json.loads(r[11])["id"]
        assert mariadb.sql("SELECT JSON_VALUE(data, '$.source') f FROM entries") == [{"f": "http://site.example/recipe"}]
        assert sorted(d["name"] for d in only(ev, "tool")) == ["open_page"] * 3 + ["save_recipe"]
        # Nothing more is downloaded for the recipe: the other request is of OMP, which asks whether there is a Markdown version.
        assert ["markdown" in t["Accept"] for p, t in s.seen if p == "/recipe"] == [False, True]
        # A long page: the line number to go on from is the right one, without holes.
        model.steps = [[("read", {"path": "http://site.example/long"})], "ok"]
        await house.write(chat, "http://site.example/long")
        first = model.results()[-1]
        go_on = first.split("use read with ")[1].split("]")[0]
        model.steps = [[("read", {"path": go_on})], "ok"]
        await house.write(chat, "go on")
        read = [int(x.split(" ")[0]) for t in (first, model.results()[-1]) for x in t.split("Line number ")[1:]]
        assert read == list(range(len(read))) and len(read) > 200
    names = {t["function"]["name"] for t in model.requests[0]["tools"]}
    assert names == {"read", "web_search", "search_capabilities", "invoke_tool"}
    assert float(mariadb.sql("SELECT cost_usd FROM daily_usage")[0]["cost_usd"]) > 0


async def test_without_the_checks_the_internet_is_not_used(house, model, monkeypatch, tmp_path):
    async with site(house, page=html("secret")) as s:
        # The server does not answer about permissions: the tool does not start.
        async def broken(*_):
            raise RuntimeError("broken")
        real, house.api.proxy._respond = house.api.proxy._respond, broken
        await house.connect()
        chat = await house.chat()
        model.steps = [[("read", {"path": "http://site.example/page"}), ("read", {"path": "/etc/passwd"}),
                        ("search_capabilities", {"query": "x"})], "ok"]
        await house.write(chat, "http://site.example/page")
        assert not s.seen and "root:" not in "".join(model.results()) and "secret" not in "".join(model.results())
        house.api.proxy._respond = real
        # The extension does not load: OMP does not even start, and the model receives nothing.
        damaged = tmp_path / "damaged.js"
        damaged.write_text("export default function ( {")
        monkeypatch.setattr("household_server.omp.EXTENSION", damaged)
        await house.configure("fake-key-2", provider="mistral", base_url=house.api.group.model.base_url)
        n = len(model.requests)
        ev = await house.write(chat, "hello")
        assert ev[-1][1]["code"] == "agent_interrupted" and len(model.requests) == n


async def test_at_night_no_internet_tool(house, model):
    from test_tidy_up import NIGHT, entry
    await entry(house, "Filter")
    await house.connect()
    assert await house.api.tidy_up.round(NIGHT) == "done"
    assert {t["function"]["name"] for t in model.requests[-1]["tools"]} == {
        "search_archive", "read_entry", "archive_history", "list_due_dates", "leave_proposal"}


async def test_stopping_while_a_page_opens(house, model):
    async def slow(_):
        await asyncio.sleep(60)
    async with site(house, slow=slow) as s:
        await house.connect()
        chat = await house.chat()
        model.steps = [[("read", {"path": "http://site.example/slow"})], "ok"]
        async with await house.open(chat, "http://site.example/slow") as r:
            await until(lambda: s.seen, 20)
            await house.call("POST", f"/conversations/{chat}/stop")
            async with asyncio.timeout(12):
                assert "interrupted" in (await r.read()).decode()
        assert (await house.write(chat, "are you there?"))[-1][0] == "done"
