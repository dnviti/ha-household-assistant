import json

import pytest

from household_server.archive import Author
from household_server.load import Loader, parse

ENTRIES = {"entries": [
    {"key": "stove", "type": "problem", "title": "Stove warning", "text": "Pellets finished: fill the tank.", "keywords": ["pellet"],
     "entities": [{"entity_id": "sensor.stove", "relation": "state"}, {"entity_id": "switch.stove"}]},
    {"key": "boiler", "type": "maintenance", "title": "Boiler", "text": "Bleed the radiators in autumn.", "data": {"model": "B1"}},
    {"key": "meter", "type": "place", "title": "Water meter", "text": "Under the stairs.", "place": "hall"}]}


def entries():
    return parse(json.dumps(ENTRIES))


async def test_repeatable_and_undoable(house, mariadb):
    loader = Loader(house.api.db)

    async def load(dry_run):
        return await loader.load(entries(), dry_run, lambda *_: None)

    def picture():
        return [mariadb.sql(f"SELECT * FROM {t}") for t in ("entries", "links", "operations")]

    assert (await load(True))["new"] == 3
    assert picture() == [(), (), ()]
    assert (await load(False))["new"] == 3
    before = picture()
    assert [len(x) for x in before] == [3, 2, 3]
    # Even if changed or undone, the entries already loaded are not touched.
    assert await load(False) == {"new": 0, "already there": 3, "skipped": 0}
    assert picture() == before
    r = await house.api.archive.search(Author("anna"), ["finished pellets"])
    assert r["entries"][0]["title"] == "Stove warning" and r["entries"][0]["created_by"] == "Import"
    await house.api.archive.update_entry(Author("anna"), r["entries"][0]["id"], 1, data={}, title="Changed")
    assert await loader.undo("all", lambda *_: None) == 2
    assert (await load(False))["new"] == 0
    assert mariadb.sql("SELECT title FROM entries WHERE status = 'active'") == [{"title": "Changed"}]


async def test_a_title_already_written_by_the_household(house):
    await house.api.archive.save_entry(Author("anna"), "problem", "Stove warning", "Mine")
    count = await Loader(house.api.db).load(entries()[:2], False, lambda *_: None)
    assert count == {"new": 1, "already there": 0, "skipped": 1}


@pytest.mark.parametrize("wrong", [{"text": None}, {"type": "other"}, {"type": "recipe"}, {"entities": [{"entity_id": "x"}]}, {"what": 1},
                                   {"title": "Boiler"}, {"key": "boiler"}])
def test_a_wrong_file(wrong):
    every = json.loads(json.dumps(ENTRIES))
    every["entries"][2] |= wrong
    with pytest.raises(Exception) as e:  # noqa: B017, PT011
        parse(json.dumps(every))
    assert every["entries"][2]["key"] in e.value.message
