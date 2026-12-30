"""What each conversation cost: counted like the account of the day, shown in the currency of the household."""

import asyncio
import json
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import events, only, until

from household_server.exchange import Exchange
from household_server.settings import EXCHANGE_URL, Home


def figures(ev):
    return [d["cost"] for d in only(ev, "cost")]


def saved(mariadb, chat):
    return float(mariadb.sql("SELECT cost_usd FROM conversations WHERE id = %s", chat)[0]["cost_usd"])


def of_the_day(mariadb):
    return float(mariadb.sql("SELECT COALESCE(SUM(cost_usd), 0) c FROM daily_usage")[0]["c"])


async def shown(house, chat, user="anna"):
    """The figure of the two paths, which must say the same thing."""
    opened = await house.call("GET", f"/conversations/{chat}/messages", user)
    every = await house.call("GET", "/conversations", user)
    assert next(c for c in every["conversations"] if c["id"] == chat)["cost"] == opened["cost"]
    assert every["currency"] == opened["currency"] and "cost_usd" not in every["conversations"][0]
    return opened["cost"]


async def test_grows_at_every_request_and_adds_up(house, mariadb):
    await house.configure()
    chat = await house.chat()
    assert await shown(house, chat) == 0
    ev = await house.write(chat, [["cost", 0.01], ["tool", "search_archive", {"texts": ["filter"]}], ["cost", 0.02], ["text", "ok"]])
    # Three requests to the model, then the final one before the end.
    assert figures(ev) == [0.01, 0.03, 0.0301, 0.0301]
    assert [e for e, _ in ev][-2:] == ["cost", "done"] and only(ev, "cost")[0]["currency"] == "USD"
    assert saved(mariadb, chat) == of_the_day(mariadb) == await shown(house, chat) == 0.0301

    ev = await house.write(chat, [["summary", 0.15], ["text", "more"]])
    assert figures(ev) == [0.0302, 0.1802]
    assert saved(mariadb, chat) == of_the_day(mariadb) == await shown(house, chat) == 0.1802


async def test_during_the_answer_the_figures_agree(house):
    await house.configure()
    chat = await house.chat()
    await house.write(chat, [["cost", 0.01], ["text", "a"]])
    async with await house.open(chat, [["cost", 0.02], ["pause", 1]]) as r:
        assert figures(events((await r.content.readuntil(b"\n\n")).decode())) == [0.0301]
        assert await shown(house, chat) == 0.0301
        await r.read()


@pytest.mark.parametrize("steps, code", [
    ([["cost", 0.01], ["error", 500]], "model_error"), ([["cost", 0.01], ["die"]], "agent_interrupted"),
    ([["cost", 0.01], ["pause", 5]], "interrupted"), ([["cost", 10.5], ["pause", 5]], "spending_limit")])
async def test_every_outcome_counts_once(house, mariadb, steps, code):
    await house.configure()
    chat = await house.chat()
    async with await house.open(chat, steps) as r:
        raw = (await r.content.readuntil(b"\n\n")).decode()
        if code == "interrupted":
            await house.call("POST", f"/conversations/{chat}/stop")
        ev = events(raw + (await r.read()).decode())
    assert ev[-1][0] == "error" and ev[-1][1]["code"] == code and ev[-2][0] == "cost"
    expected = steps[0][1]
    assert saved(mariadb, chat) == of_the_day(mariadb) == figures(ev)[-1] == await shown(house, chat) == expected


async def test_fallback_in_the_same_turn(house, mariadb):
    await house.configure("mistral-key", provider="mistral", fallback={"provider": "google", "api_key": "gemini-key"})
    chat = await house.chat()
    ev = await house.write(chat, [{"mistral": [["cost", 0.01], ["error", 503]], "google": [["text", "here I am"]]}])
    assert figures(ev) == [0.01, 0.0101, 0.0101]
    assert saved(mariadb, chat) == of_the_day(mariadb) == 0.0101


async def test_personal_and_the_spending_stays_after_deleting(house, mariadb):
    await house.configure()
    chat, brunos = await house.chat(), await house.chat("bruno")
    await house.write(chat, [["cost", 0.5]])
    assert "cost" not in await house.call("GET", f"/conversations/{chat}/messages", "bruno", 404)
    every = (await house.call("GET", "/conversations", "bruno"))["conversations"]
    assert [(c["id"], c["cost"]) for c in every] == [(brunos, 0)]
    before = (await house.call("GET", "/health"))["month_cost_usd"]
    await house.call("DELETE", f"/conversations/{chat}")
    assert (await house.call("GET", "/health"))["month_cost_usd"] == before == of_the_day(mariadb) == 0.5


async def test_day_and_conversation_together_or_not_at_all(house, mariadb):
    chat = await house.chat()
    mariadb.sql("CREATE TRIGGER break_it BEFORE UPDATE ON conversations FOR EACH ROW SIGNAL SQLSTATE '45000'")
    try:
        with pytest.raises(Exception):  # noqa: B017
            await house.api.db.record_usage(1, 1, 1, 0.25, chat)
    finally:
        await asyncio.sleep(0.2)  # the closed connection must reach the database, which leaves the table
        mariadb.sql("DROP TRIGGER break_it")
    assert of_the_day(mariadb) == saved(mariadb, chat) == 0


# --- exchange rates ------------------------------------------------------------------


def rates(usd, chf="0.9"):
    return (f"<Cube><Cube time='2026-12-24'><Cube currency='USD' rate='{usd}'/><Cube currency='CHF' rate='{chf}'/>"
            "</Cube></Cube>")


@pytest.fixture
async def bank():
    """A fake central bank: `answer` is (status, text); None does not answer until the test ends."""
    state = {"answer": (200, rates("1.2500")), "requests": 0}
    over = asyncio.Event()

    async def page(_request):
        state["requests"] += 1
        if state["answer"] is None:
            await over.wait()
            return web.Response(status=503)
        status, text = state["answer"]
        return web.Response(status=status, text=text)

    app = web.Application()
    app.router.add_get("/", page)
    server = TestServer(app)
    await server.start_server()
    state["url"] = str(server.make_url("/"))
    yield state
    over.set()
    await server.close()


@pytest.fixture
def ready(settings, bank):
    settings.sessions.mkdir()
    settings.exchange_url, settings.home = bank["url"], Home(currency="EUR")
    return settings


async def test_good_rates_failures_and_after_a_restart(bank, ready):
    exchange = Exchange(ready)
    assert exchange.show(1) == {"cost": 1, "currency": "USD"}  # not known yet: it says dollars
    await exchange.refresh()
    assert exchange.show(1) == {"cost": 0.8, "currency": "EUR"}
    ready.home = Home(currency="CHF")
    assert exchange.show(1) == {"cost": 0.72, "currency": "CHF"}
    ready.home = Home(currency="ARS")  # the bank does not publish it
    assert exchange.show(1) == {"cost": 1, "currency": "USD"}
    ready.home = Home(currency="EUR")
    for answer in ((500, rates("1.5")), (200, "<html>maintenance</html>"), (200, rates("0.01")), (200, rates("99"))):
        bank["answer"] = answer
        await exchange.refresh()
        assert exchange.rates["USD"] == 1.25, answer
    ready.exchange_url = ""
    restarted = Exchange(ready)
    restarted.start()
    assert restarted.rates["USD"] == 1.25
    for damaged in ("not json", "[]", '{"tried": 1, "rates": {"USD": 50}}', '{"tried": 1, "rates": [1]}'):
        (ready.sessions / "exchange.json").write_text(damaged)
        exchange = Exchange(ready)
        exchange.start()
        assert exchange.rates == {}, damaged
    assert EXCHANGE_URL.startswith("https://www.ecb.europa.eu/")


async def test_at_most_once_a_day_and_never_for_dollars(bank, ready):
    async def started():
        exchange = Exchange(ready)
        exchange.start()
        await asyncio.sleep(0.3)
        await exchange.close()
        return exchange.rates.get("USD")

    ready.home = Home(currency="USD")
    assert await started() is None and bank["requests"] == 0
    ready.home = Home(currency="EUR")
    assert await started() == 1.25 and bank["requests"] == 1
    assert await started() == 1.25 and bank["requests"] == 1  # not asked again after a restart
    (ready.sessions / "exchange.json").write_text(json.dumps({"tried": time.time() - 90_000, "rates": {"USD": 1.1}}))
    assert await started() == 1.25 and bank["requests"] == 2


async def test_the_configuration_starts_the_reading(house, bank, mariadb):
    house.api._settings.exchange_url = bank["url"]
    house.api.exchange.start()
    await house.configure(currency="EUR")
    await until(lambda: house.api.exchange.rates)
    chat = await house.chat()
    ev = await house.write(chat, [["cost", 0.01]])
    assert only(ev, "cost")[-1] == {"cost": 0.008, "currency": "EUR"} and await shown(house, chat) == 0.008
    assert saved(mariadb, chat) == 0.01


async def test_a_silent_bank_does_not_stop_the_chat(house, bank):
    bank["answer"] = None
    house.api._settings.exchange_url = bank["url"]
    house.api.exchange.start()
    await house.configure(currency="EUR")
    async with asyncio.timeout(5):
        await until(lambda: bank["requests"] == 1)
        ev = await house.write(await house.chat(), [["cost", 0.01], ["text", "ok"]])
    assert ev[-1][0] == "done" and only(ev, "cost")[-1] == {"cost": 0.0101, "currency": "USD"}
