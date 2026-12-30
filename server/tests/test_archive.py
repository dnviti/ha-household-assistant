import asyncio
from datetime import date, timedelta

import pytest
from conftest import only, said

ENTRY = {"type": "maintenance", "title": "Kitchen filter", "text": "Change the filter every six months.",
         "keywords": ["hood", "extractor"], "place": "kitchen", "data": {"model": "F12"}}


@pytest.fixture(autouse=True)
async def key(house):
    await house.configure()


async def new(house, **more):
    r, error, op = await house.tool("save_entry", ENTRY | more)
    assert not error, r
    return r["id"], op


async def undo(house, op, status=200, user="anna"):
    return await house.call("POST", f"/operations/{op}/undo", user, status)


async def test_change_undo_and_history(house):
    entry, create = await new(house)
    r, error, op = await house.tool("update_entry", {
        "id": entry, "version": 1, "append_text": "Buy the wide kind.", "status": "resolved", "place": ""})
    assert not error and r["version"] == 2
    read, _, _ = await house.tool("read_entry", {"id": entry})
    assert read["text"].endswith("months.\n\nBuy the wide kind.") and read["place"] is None
    assert read["created_by"] == "Anna"
    await undo(house, op)
    read, _, _ = await house.tool("read_entry", {"id": entry})
    assert (read["text"], read["status"], read["place"], read["data"], read["version"]) == (
        ENTRY["text"], "active", "kitchen", {"model": "F12"}, 3)
    history, _, _ = await house.tool("archive_history", {"entry_id": entry})
    assert [(v["version"], v["action"]) for v in history["versions"]] == [(3, "undo"), (2, "update"), (1, "create")]
    assert history["versions"][1]["changed_fields"] == ["text", "status", "place"]
    old, _, _ = await house.tool("archive_history", {"entry_id": entry, "version": 2})
    assert old["content"]["status"] == "resolved"
    # With the later changes undone the creation can be undone too: the entry stays, archived.
    await undo(house, create)
    found, _, _ = await house.tool("search_archive", {"texts": ["filter"]})
    assert found["entries"] == []
    found, _, _ = await house.tool("search_archive", {"texts": ["filter"], "include_archived": True})
    assert found["entries"][0]["status"] == "archived"


async def test_undo_twice(house):
    _, op = await new(house)
    answers = await asyncio.gather(*(house.http.post(f"/v1/operations/{op}/undo", headers=house.headers("anna")) for _ in range(2)))
    assert sorted(r.status for r in answers) == [200, 409]
    assert (await undo(house, op, 409))["code"] == "already_undone"


async def test_undo_after_a_later_change(house, mariadb):
    entry, create = await new(house)
    _, _, before = await house.tool("update_entry", {"id": entry, "version": 1, "text": "Anna's"})
    _, _, after = await house.tool("update_entry", {"id": entry, "version": 2, "text": "Bruno's"}, user="bruno")
    for op in (before, create):
        r = await undo(house, op, 409)
        assert r["code"] == "changed_since" and "Kitchen filter" in r["message"]
    assert mariadb.sql("SELECT text, version FROM entries") == [{"text": "Bruno's", "version": 3}]
    assert mariadb.sql("SELECT COUNT(*) n FROM operations WHERE undone_at IS NOT NULL") == [{"n": 0}]
    await undo(house, after, user="bruno")
    await undo(house, before)
    assert mariadb.sql("SELECT text FROM entries") == [{"text": ENTRY["text"]}]


async def test_a_creation_with_later_events_is_not_undone(house):
    entry, create = await new(house)
    _, _, ev = await house.tool("record_event", {"entry_id": entry, "description": "Changed", "happened_on": "2026-05-03"})
    assert "events" in (await undo(house, create, 409))["message"]
    await undo(house, ev)
    await undo(house, create)


async def test_two_people_together(house, mariadb):
    entry, _ = await new(house)
    chats = {u: await house.chat(u) for u in ("anna", "bruno")}
    ev = await asyncio.gather(*(house.write(c, [
        ["tool", "update_entry", {"id": entry, "version": 1, "text": f"By {u}"}], ["result"]], u) for u, c in chats.items()))
    assert sum(bool(only(x, "operation")) for x in ev) == 1
    assert "Read it again" in said(next(x for x in ev if not only(x, "operation")))
    assert mariadb.sql("SELECT version FROM entries") == [{"version": 2}]
    # Two new entries with the same title too: only one is born.
    ev = await asyncio.gather(*(house.write(c, [
        ["tool", "save_entry", ENTRY | {"title": "Boiler"}], ["text", "ok"]], u) for u, c in chats.items()))
    assert sum(bool(only(x, "operation")) for x in ev) == 1
    assert mariadb.sql("SELECT COUNT(*) n FROM entries WHERE title = 'boiler'") == [{"n": 1}]


async def test_tools_in_parallel(house, mariadb):
    entry, _ = await new(house)
    ev = await house.write(await house.chat(), [["together", *(
        ["record_event", {"entry_id": entry, "description": f"Job {i}", "happened_on": "2026-01-01"}] for i in range(8))],
        ["text", "ok"]])
    assert len(only(ev, "operation")) == 8
    assert mariadb.sql("SELECT COUNT(*) n FROM events") == [{"n": 8}]


async def test_due_dates(house):
    entry, _ = await new(house)
    today = date.today()

    async def due(query=""):
        return (await house.call("GET", "/due-dates" + query))["due_dates"]

    r, error, create = await house.tool("set_due_date", {
        "entry_id": entry, "title": "Filter change", "next_date": str(today - timedelta(days=2)), "every_days": 180})
    assert not error
    (s,) = await due("?within_days=5")
    assert s["overdue"] is True and s["entry_title"] == "Kitchen filter"
    r, _, done = await house.tool("record_event", {
        "entry_id": entry, "description": "Filter changed", "happened_on": str(today), "cost": 12.5, "done_by": "Mark",
        "due_date_id": r["id"]})
    assert r["due_date"]["next_date"] == str(today + timedelta(days=180))
    assert await due("?within_days=5") == []
    assert (await undo(house, create, 409))["code"] == "changed_since"
    await undo(house, done)
    assert (await due())[0]["next_date"] == str(today - timedelta(days=2))
    read, _, _ = await house.tool("read_entry", {"id": entry})
    assert read["events"] == [] and len(read["due_dates"]) == 1
    await undo(house, create)
    assert await due() == []
    await house.call("GET", "/due-dates?within_days=-1", status=400)


async def test_entry_event_and_due_date_together(house, mariadb):
    event = {"description": "Changed", "happened_on": str(date.today()), "cost": 24.9}
    due_date = {"title": "Filter change", "next_date": str(date.today()), "every_months": 6}
    entry, op = await new(house, event=event, due_date=due_date)
    r, _, _ = await house.tool("search_archive", {"texts": ["filter"]})
    found = r["entries"][0]
    assert found["text"] == ENTRY["text"] and found["version"] == 1
    assert found["events"][0]["cost"] == 24.9 and found["due_dates"][0]["every_months"] == 6
    # A single undo for everything; if something else came later it refuses and touches nothing.
    _, _, later = await house.tool("record_event", {"entry_id": entry, "description": "Cleaned", "happened_on": str(date.today())})
    await undo(house, op, 409)
    assert mariadb.sql("SELECT COUNT(*) n FROM events WHERE NOT undone") == [{"n": 2}]
    await undo(house, later)
    await undo(house, op)
    assert mariadb.sql("SELECT (SELECT COUNT(*) FROM events WHERE NOT undone) e, (SELECT status FROM due_dates) s, "
                       "(SELECT status FROM entries) v") == [{"e": 0, "s": "cancelled", "v": "archived"}]
    # All or nothing when writing too.
    for wrong in ({"event": event | {"happened_on": "2999-01-01"}}, {"event": {"description": "xx"}},
                  {"event": event, "due_date": due_date | {"every_days": 3}},
                  {"event": event | {"description": "New alarm code 4821"}}):
        assert (await house.tool("save_entry", ENTRY | {"title": "Other"} | wrong))[1], wrong
    assert mariadb.sql("SELECT COUNT(*) n FROM entries") == [{"n": 1}]


async def test_links(house):
    a, _ = await new(house)
    b, _ = await new(house, title="Hood")
    _, error, op = await house.tool("link_entry", {"entry_id": a, "other_entry_id": b, "relation": "part of"})
    assert not error
    assert (await house.tool("link_entry", {"entry_id": a, "other_entry_id": b, "relation": "part of"}))[1]
    read, _, _ = await house.tool("read_entry", {"id": b})
    assert read["links"][0]["title"] == "Kitchen filter"
    await undo(house, op)
    assert (await house.tool("read_entry", {"id": b}))[0]["links"] == []

    def ha(operation, arguments):
        assert operation == "read_entities"
        return {"entities": [], "missing": [e for e in arguments["entity_ids"] if e != "sensor.hood_power"]}

    assert (await house.tool("link_entry", {"entry_id": a, "entity_id": "sensor.invented"}, ha=ha))[1]
    assert not (await house.tool("link_entry", {"entry_id": a, "entity_id": "sensor.hood_power"}, ha=ha))[1]


async def test_search(house):
    a, _ = await new(house)
    b, _ = await new(house, title="Boiler locked", type="problem", keywords=["heating off"],
                     text="When water is missing E10 appears: bring the pressure back to 1.5 bar. Why? A leak in the café.")
    await house.tool("record_event", {"entry_id": b, "description": "Technician: valve replaced", "happened_on": "2026-02-01"})
    for texts, expected in ((["the filters of the hood"], a), (["extractors"], a), (["the boiler does not start", "locks"], b),
                            (["error E10"], b), (["CAFE leaks"], b)):
        r, _, _ = await house.tool("search_archive", {"texts": texts})
        assert r["entries"] and r["entries"][0]["id"] == expected, texts
    r, _, _ = await house.tool("search_archive", {"texts": ["valves"]})
    assert r["events"][0]["entry_id"] == b
    # FULLTEXT and SQL operators are only text.
    for strange in ('+-><()~*"@', "' OR 1=1 --", "%_", "boiler* +( \"", "😀"):
        assert not (await house.tool("search_archive", {"texts": [strange]}))[1]


async def test_search_in_the_language_of_the_person(house):
    house.language = "it"
    a, _ = await new(house, title="Filtro cucina", text="Cambiare il filtro. Perché? Dell'acqua sporca.", keywords=["cappa"])
    for texts in (["i filtri della cappa"], ["dell'acqua"], ["PERCHE è sporca"]):
        r, _, _ = await house.tool("search_archive", {"texts": texts})
        assert r["entries"][0]["id"] == a, texts


async def test_refused_arguments(house, mariadb):
    entry, _ = await new(house)
    cases = [
        ("bash", {"command": "id"}), ("read", {"path": "/etc/passwd"}), ("search_archive", {"texts": []}), ("search_archive", "x"),
        ("search_archive", {"texts": ["a"], "sql": "x"}), ("read_entry", {"id": "1"}), ("read_entry", {"id": True}),
        ("read_entry", {"id": 999}),
        ("save_entry", ENTRY | {"type": "other"}), ("save_entry", ENTRY | {"title": "   "}),
        ("save_entry", {"type": "note"}), ("save_entry", ENTRY),
        ("record_event", {"entry_id": entry, "description": "xx", "happened_on": "2999-01-01"}),
        ("record_event", {"entry_id": entry, "description": "xx", "happened_on": "yesterday"}),
        ("set_due_date", {"entry_id": entry, "title": "xx"}),
        ("link_entry", {"entry_id": entry, "entity_id": "x; DROP"}), ("read_attachment", {"id": 1}),
    ]
    for name, arguments in cases:
        text, error, op = await house.tool(name, arguments)
        assert error and op is None, (name, arguments, text)
    assert mariadb.sql("SELECT COUNT(*) n FROM operations") == [{"n": 1}]


async def test_no_secrets_in_the_archive(house, mariadb):
    for text in ("The wifi password is Rover", "password: house2024", "Alarm code 4821", "PIN of the bank card 12345",
                 "card 4111 1111 1111 1111", "key sk-abcdefghijklmnop1234", "The combination of the safe: 12-34-56",
                 "Safe combination: left right left", "Combination is 48 21 33", "Combinazione della cassaforte: 12-34-56",
                 "La password del wifi è Pippo", "il codice dell'antifurto e' 9911"):
        r, error, _ = await house.tool("save_entry", ENTRY | {"text": text})
        assert error and "password manager" in r, text
    _, error, _ = await house.tool("save_entry", ENTRY | {"data": {"password": "verysecret"}})
    assert error
    assert mariadb.sql("SELECT COUNT(*) n FROM entries") == [{"n": 0}]
    for i, text in enumerate(("Change the router password every 6 months", "The password is in the family manager",
                              "Sensor on pin 5, display on pin D4", "Error code E10, spare part 87186643010",
                              "Call 555 0123 456 about the alarm", "The combination boiler is noisy",
                              "Combination boiler: Acme 30i", "Combination oven serial 12345", "Combination of colours: red, blue",
                              "Caldaia a combinazione: Acme", "Cambiare la password del router ogni 6 mesi")):
        r, error, _ = await house.tool("save_entry", ENTRY | {"title": f"Entry {i}", "text": text})
        assert not error, (text, r)
