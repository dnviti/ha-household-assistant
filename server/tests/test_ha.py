import asyncio
import json
from datetime import date, timedelta

import pytest
from conftest import only

TODAY = date.today()


@pytest.fixture(autouse=True)
async def key(house):
    await house.configure()


async def test_question_and_answer(house):
    seen = []

    def ha(operation, arguments):
        seen.append((operation, arguments))
        return {"items": [{"item": "grid", "value": 143.27, "unit": "kWh", "cost": 41.06}]}

    r, error, op = await house.tool(
        "energy", {"start": str(TODAY.replace(day=1)), "end": str(TODAY + timedelta(days=20))}, ha=ha)
    assert not error and op is None and r["items"][0]["cost"] == 41.06
    # "This month" ends in the future: Home Assistant gets it until today.
    assert seen == [("energy", {"start": str(TODAY.replace(day=1)), "end": str(TODAY)})]
    r, error, _ = await house.tool("find_entities", {"texts": ["heater"]}, ha=lambda *_: "the sensor is gone")
    assert error and "the sensor is gone" in r


async def test_together_and_message_with_the_day(house):
    ev = await house.write(await house.chat(), [["together", ["energy", {"start": "2026-01-01", "end": "2026-01-31"}],
                                                 ["find_entities", {"texts": ["x"]}]], ["text", "ok"]], ha=lambda op, _: {"op": op})
    assert {d["operation"] for d in only(ev, "ha_request")} == {"energy", "find_entities"} and ev[-1][0] == "done"
    first = house.commands("prompt")[-1]["message"].splitlines()[0]
    assert first.split()[0][1:] in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    assert first.endswith(", from Anna, answer in English]")
    house.language = "it"
    await house.write(await house.chat(), "ciao")
    assert house.commands("prompt")[-1]["message"].splitlines()[0].endswith("answer in Italian]")


async def test_arguments_checked_first(house):
    def ha(*_):
        raise AssertionError("it should not have reached Home Assistant")

    for name, a in (
        ("energy", {}), ("energy", {"start": "yesterday", "end": "2026-01-01"}),
        ("energy", {"start": "2026-02-01", "end": "2026-01-01"}),
        ("energy", {"start": str(TODAY + timedelta(days=1)), "end": str(TODAY + timedelta(days=2))}),
        ("statistics", {"entity_ids": ["sensor.a"], "start": "2024-01-01", "end": "2025-12-31", "step": "hour"}),
        ("statistics", {"entity_ids": ["sensor.a"], "start": "2010-01-01", "end": "2025-12-31", "step": "month"}),
        ("statistics", {"entity_ids": ["{{ states }}"], "start": "2026-01-01", "end": "2026-01-02", "step": "hour"}),
        ("read_entities", {"entity_ids": []}), ("call_service", {"service": "light.turn_off"}),
    ):
        assert (await house.tool(name, a, ha=ha))[1], (name, a)


async def test_home_assistant_silent_or_turn_stopped(house, monkeypatch):
    find = {"texts": ["x"]}
    monkeypatch.setattr("household_server.ha.WAIT_S", 0.3)
    r, error, _ = await house.tool("find_entities", find)
    assert error and "did not answer in time" in r
    monkeypatch.setattr("household_server.ha.WAIT_S", 20)
    chat = await house.chat()
    async with await house.open(chat, [["tool", "find_entities", find], ["text", "ok"]]) as x:
        line = b""
        while not line.startswith(b"data: {\"id\""):
            line = await x.content.readline()
        key = json.loads(line[6:])["id"]
        await house.call("POST", f"/conversations/{chat}/stop")
        assert "interrupted" in (await asyncio.wait_for(x.read(), 5)).decode()
    # When the turn is over that request is no longer valid.
    await house.call("POST", f"/ha-requests/{key}", status=404, json={"result": "ok", "data": {}})


async def test_a_request_is_valid_once(house):
    ha, stopped, sent = house.api.ha, asyncio.Event(), []
    t = asyncio.create_task(ha.ask(lambda e, **d: sent.append(d), stopped, "energy", {}))
    await asyncio.sleep(0)
    path = f"/ha-requests/{sent[0]['id']}"
    await house.call("POST", path, status=400, json={"result": "ok"})
    await house.call("POST", path, json={"result": "ok", "data": {"a": 1}})
    await house.call("POST", path, status=404, json={"result": "ok", "data": {"a": 2}})
    assert await t == {"a": 1}


# --- tools of other integrations -----------------------------------------------------

BILLS = {"name": "bills", "description": "Electricity and gas bills with their amounts.", "keywords": "bill invoice electricity bolletta",
         "parameters": {"type": "object", "properties": {"year": {"type": "integer", "minimum": 2000}}},
         "private": False, "speaker_permission": "private_data"}
ACCOUNTS = {"name": "accounts", "description": "Personal accounts of who is asking.", "parameters": {"type": "object", "properties": {}}}


async def test_tools_of_other_integrations(house):
    seen = []

    def ha(operation, arguments):
        seen.append((operation, arguments))
        return {"bills": [{"amount": 41.06}]}

    chat = await house.chat()
    ev = await house.write(chat, [["tool", "bills", {"year": 2026}], ["text", "ok"]], ha=ha, tools=[BILLS, ACCOUNTS])
    assert seen == [("bills", {"year": 2026})] and only(ev, "tool") == [{"name": "bills"}]
    # Arguments are checked here too, and the right description comes back with the error.
    text, error, _ = await house.tool("bills", {"year": "x"}, ha=ha, tools=[BILLS])
    assert error and "Parameters of bills" in text and len(seen) == 1
    # They exist only in the message that carries them.
    assert (await house.tool("bills", {}, chat=chat, ha=ha))[1] and len(seen) == 1
    await house.write(await house.chat(), "how much was the last electricity bill?", tools=[BILLS, ACCOUNTS])
    prompt = house.commands("prompt")[-1]["message"]
    assert '{"name": "bills"' in prompt
    await house.write(await house.chat(), "show my accounts", tools=[ACCOUNTS])
    assert "Personal data of who is writing" in house.commands("prompt")[-1]["message"]  # private unless told otherwise


async def test_unusable_tools_are_ignored(house, caplog):
    wrong = [
        BILLS | {"name": "save_entry"}, BILLS | {"name": "x; DROP"}, BILLS | {"name": "invoke_tool"}, BILLS | {"name": "read"},
        BILLS | {"parameters": []},
        BILLS | {"parameters": {"type": "object", "properties": {"a": {"pattern": "("}}}}, BILLS | {"description": ""},
        BILLS | {"parameters": {"type": "object", "properties": {"a": {"type": ["x"]}}}},
        BILLS | {"parameters": {"type": "object", "properties": {"a": {"maxLength": "9"}}}}, "x", None]
    ev = await house.write(await house.chat(), "hello", tools=[*wrong, BILLS])
    assert ev[-1][0] == "done" and caplog.text.count("Tool of another integration ignored") == len(wrong)
    assert (await house.write(await house.chat(), "hello", tools="x"))[-1][0] == "done"


async def test_offered_tools_without_ratel(house):
    house.api.catalog._registry = None
    await house.configure("another-key")
    chat = await house.chat()
    r, error, _ = await house.tool("bills", {}, chat=chat, ha=lambda *_: {"bills": []}, tools=[BILLS])
    assert not error and "bills" in {t["name"] for t in house.commands("set_host_tools")[-1]["tools"]}
    await house.write(chat, "hello")
    assert "bills" not in {t["name"] for t in house.commands("set_host_tools")[-1]["tools"]}
