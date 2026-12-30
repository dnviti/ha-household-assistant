import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import KEY, script

from household_server import languages
from household_server.archive import Author

ANNA = Author("anna", "Anna")
NIGHT = datetime(2026, 12, 26, 3, 15, tzinfo=ZoneInfo("Europe/Rome"))


async def entry(house, title, text="Text", **k):
    return (await house.api.archive.save_entry(ANNA, "note", title, text, **k))[0]["id"]


def merge(a, b):
    return {"type": "duplicate", "reason": "They are about the same filter.", "entries": [a, b], "changes": [
        {"tool": "update_entry", "arguments": {"id": a, "version": 1, "append_text": "It is 57 cm wide."}},
        {"tool": "update_entry", "arguments": {"id": b, "version": 1, "status": "archived"}}]}


def link(a, b):
    return {"type": "link", "reason": "One is the fault of the other.", "entries": [a, b], "changes": [
        {"tool": "link_entry", "arguments": {"entry_id": a, "other_entry_id": b}}]}


async def night(house, *steps, day=0):
    async def text(*_):
        return script(*steps)
    house.api.tidy_up._text = text
    return await house.api.tidy_up.round(NIGHT + timedelta(days=day))


async def proposals(house):
    return (await house.call("GET", "/proposals"))["proposals"]


async def test_a_round_then_apply_and_undo(house, mariadb):
    a, b = await entry(house, "Hood filter"), await entry(house, "Filter of the hood")
    assert await night(house) is None  # without a key it is tried again later
    await house.configure()
    chat = await house.chat()
    assert await night(house, ["tool", "leave_proposal", merge(a, b)], ["text", "Done"]) == "done"
    assert await night(house, ["text", "Done"]) is None  # once per night
    (p,) = await proposals(house)
    assert p["entries"] == [{"id": a, "title": "Hood filter"}, {"id": b, "title": "Filter of the hood"}]
    assert p["summary"] == "Changed the entry “Hood filter”; Archived the entry “Filter of the hood”"
    assert {"entry_id": a, "field": "append_text", "before": None, "after": "It is 57 cm wide."} in p["changes"]
    # Until someone says yes nothing changes, and no trace stays among the conversations.
    assert mariadb.sql("SELECT DISTINCT version FROM entries") == [{"version": 1}]
    assert [c["id"] for c in (await house.call("GET", "/conversations"))["conversations"]] == [chat]
    assert mariadb.sql("SELECT proposals, cost_usd > 0 AS cost FROM tidy_ups") == [{"proposals": 1, "cost": 1}]
    assert float(mariadb.sql("SELECT SUM(cost_usd) c FROM daily_usage")[0]["c"]) > 0
    # The tidy-up counts in the day but belongs to no conversation.
    assert mariadb.sql("SELECT cost_usd FROM conversations") == [{"cost_usd": 0}]

    op = await house.call("POST", f"/proposals/{p['id']}/apply")
    assert mariadb.sql("SELECT status FROM entries ORDER BY id") == [{"status": "active"}, {"status": "archived"}]
    assert await proposals(house) == []
    await house.call("POST", f"/proposals/{p['id']}/apply", status=404)
    # A single undo for both entries; an undone proposal does not come back.
    await house.call("POST", f"/operations/{op['id']}/undo", "carlo", status=404)
    await house.call("POST", f"/operations/{op['id']}/undo")
    assert mariadb.sql("SELECT text, status FROM entries") == [{"text": "Text", "status": "active"}] * 2


async def test_only_reading_and_propose(house, mariadb):
    a, b = await entry(house, "One thing"), await entry(house, "Two things")
    await house.configure()
    await night(house, ["tool", "save_entry", {"type": "note", "title": "X", "text": "x"}],
                ["tool", "find_entities", {"texts": ["light"]}], ["tool", "invoke_tool", {"name": "energy"}],
                ["tool", "search_archive", {"texts": ["thing"]}], ["tool", "leave_proposal", link(a, b)], ["text", "Done"])
    assert [r["isError"] for r in house.results()] == [True, True, True, False, False]
    # Meanwhile the spare process for the chats writes its tools in the same diary: look at those of the night.
    tools = [[t["name"] for t in c["tools"]] for c in house.commands("set_host_tools")]
    assert [n for n in tools if "leave_proposal" in n] == [
        ["search_archive", "read_entry", "list_due_dates", "archive_history", "leave_proposal"]]
    assert len(mariadb.sql("SELECT id FROM entries")) == 2 and not mariadb.sql("SELECT id FROM links")
    # In the chat `leave_proposal` does not exist.
    assert (await house.tool("leave_proposal", link(a, b)))[1]


async def test_the_language_of_the_household(house):
    a, b = await entry(house, "Uno"), await entry(house, "Due")
    await house.configure(language="it")
    await night(house, ["tool", "leave_proposal", link(a, b)], ["text", "Done"])
    arguments = next(x["arguments"] for x in house.diary() if "--no-tools" in x.get("arguments", []))
    assert "Italian" in arguments[arguments.index("--system-prompt") + 1]
    assert (await proposals(house))[0]["summary"].startswith("Collegata la voce")


async def test_entry_changed_and_proposal_ignored(house, mariadb):
    a, b = await entry(house, "One"), await entry(house, "Two")
    t = house.api.tidy_up
    first, second = await t.propose(merge(a, b)), await t.propose(link(a, b))
    with pytest.raises(Exception, match="already"):
        await t.propose(link(a, b))
    assert await house.call("POST", f"/proposals/{second}/ignore") == {"ignored": True}
    await house.call("POST", f"/proposals/{second}/ignore", status=404)
    with pytest.raises(Exception, match="already"):
        await t.propose(link(a, b) | {"reason": "Said in another way."})
    await house.api.archive.update_entry(ANNA, b, 1, text="New")
    assert await proposals(house) == []
    e = await house.call("POST", f"/proposals/{first}/apply", status=409)
    assert e["code"] == "proposal_outdated"
    assert mariadb.sql("SELECT version FROM entries ORDER BY id") == [{"version": 1}, {"version": 2}]
    assert mariadb.sql("SELECT status FROM proposals WHERE id = %s", first) == [{"status": "new"}]


async def test_a_due_date_moved_in_the_meantime(house):
    a = await entry(house, "Car service", due_date={"title": "Service the car", "next_date": NIGHT.date()})
    s = (await house.api.archive.read(a))["due_dates"][0]["id"]
    p = await house.api.tidy_up.propose({"type": "due_date", "reason": "It passed a month ago.", "entries": [a], "changes": [
        {"tool": "set_due_date", "arguments": {"due_date_id": s, "next_date": "2027-01-05"}}]})
    await house.api.archive.set_due_date(ANNA, due_date_id=s, next_date=datetime(2027, 6, 1).date())
    await house.call("POST", f"/proposals/{p}/apply", status=409)


async def test_two_people_together(house, mariadb):
    a, b = await entry(house, "One"), await entry(house, "Two")
    p = await house.api.tidy_up.propose(link(a, b))
    outcomes = await asyncio.gather(*(house.api.tidy_up.apply(Author(u), p) for u in ("anna", "carlo")), return_exceptions=True)
    assert sum(isinstance(e, dict) for e in outcomes) == 1 and len(mariadb.sql("SELECT id FROM links")) == 1


async def test_impossible_proposals(house, mariadb):
    a, b = await entry(house, "One"), await entry(house, "Two")
    base = link(a, b)

    def with_(tool, **arguments):
        return base | {"changes": [{"tool": tool, "arguments": arguments}]}
    for wrong in (
            with_("save_entry", type="note", title="X", text="x"), with_("link_entry", entry_id=a, entity_id="sensor.x"),
            with_("update_entry", id=a, version=9, text="x"), with_("update_entry", id=999, version=1, text="x"),
            with_("update_entry", id=a, version=1, attachments=[1]), with_("update_entry", id=a, version=1),
            with_("update_entry", id=a, version=1, text="password: Rover123"), base | {"type": "other"},
            base | {"changes": merge(a, a)["changes"]}, {}, "x"):
        with pytest.raises(Exception) as e:  # noqa: B017, PT011
            await house.api.tidy_up.propose(wrong)
        assert e.value.status in (400, 404, 409), wrong
    assert not mariadb.sql("SELECT id FROM proposals")
    assert mariadb.sql("SELECT DISTINCT version FROM entries") == [{"version": 1}]


async def test_when_it_does_not_start(house, mariadb):
    await entry(house, "One")
    await house.configure(monthly_limit_usd=0.1)
    mariadb.sql("INSERT INTO daily_usage (day, cost_usd) VALUES (UTC_DATE(), 0.1)")
    assert await night(house, ["text", "Done"]) == "spending_limit"
    await house.configure()
    mariadb.sql("UPDATE operations SET created_at = '2020-01-01'")
    # A failed round does not count: the next night it is tried again, then nothing until something changes.
    assert await night(house, ["error", 500], day=1) == "model_error"
    assert await night(house, ["text", "Done"], day=2) == "done"
    assert await night(house, ["text", "Done"], day=3) == "nothing new"
    mariadb.sql("UPDATE operations SET undone_at = UTC_TIMESTAMP(3) + INTERVAL 1 SECOND")
    assert await night(house, ["text", "Done"], day=4) == "done"


async def test_limit_of_the_night_and_fallback(house, mariadb):
    a, b = await entry(house, "One"), await entry(house, "Two")
    await house.configure()
    # 0.02 and then another one: the third does not start, because it would pass the 5 cents.
    assert await night(house, ["cost", 0.02], ["cost", 0.02], ["pause", 1], ["cost", 0.02]) == "spending_limit"
    assert abs(float(mariadb.sql("SELECT cost_usd c FROM tidy_ups")[0]["c"]) - 0.04) < 0.001
    await house.configure("mistral-key", provider="mistral", fallback={"provider": "google", "api_key": KEY})
    step = ["tool", "leave_proposal", link(a, b)]
    assert await night(house, {"mistral": [step, ["error", 503]], "google": [step, ["text", "Done"]]}, day=1) == "done"
    assert len(await proposals(house)) == 1
    # When the round is over the special process does not stay: the chat has its own tools.
    ev = await house.write(await house.chat(), "hello")
    assert ev[-1][0] == "done" and all(not p.busy for p in house.api.group.processes)


async def test_what_the_model_reads(house):
    old = await entry(house, "Old one")
    await entry(house, "Car tax", due_date={"title": "Pay the tax", "next_date": datetime(2026, 1, 1).date()})
    t = house.api.tidy_up
    everything = await t._text(datetime(2000, 1, 1), NIGHT)
    assert '"text": "Text"' in everything and "Pay the tax" in everything and "Old one" in everything
    nothing = await t._text(datetime(2100, 1, 1), NIGHT)
    assert '"text"' not in nothing and f'"id": {old}' in nothing
    assert languages.current.get().code == "en"
