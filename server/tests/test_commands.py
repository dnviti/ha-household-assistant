"""Commands to the home on the side of the server: no doubles, no invented successes. Home Assistant decides."""

import asyncio
import json

import aiohttp
import pytest
from conftest import events, only, said, until
from documents import PNG
from test_archive import ENTRY
from test_attachments import upload
from test_fallback import pair, questions
from test_internet import Guest

LIGHT = {"commands": [{"entity": "switch.light", "action": "turn_on"}]}
COMMAND = ["tool", "control_home", LIGHT]
DONE = {"result": "done", "results": [], "text": "Light: on."}
ASKS = {"result": "needs_confirmation", "id": "a" * 32, "question": "Turn off “Charger”. Confirm?",
        "warning": "The car stops charging.", "expires_in": 120}


class Ha:
    """Answers the commands and counts them."""

    def __init__(self, answer=DONE):
        self.answer, self.seen = answer, []

    def __call__(self, operation, arguments):
        self.seen.append((operation, arguments))
        return self.answer


async def test_command_and_result(house):
    await house.configure()
    ha = Ha()
    r, error, _ = await house.tool("control_home", LIGHT, ha=ha)
    assert not error and r == DONE
    assert ha.seen == [("control_home", LIGHT | {"outside_content": False})]
    # Degrees Fahrenheit pass too: the limits are those of the entity, in Home Assistant.
    hot = {"commands": [{"entity": "climate.hot_tub", "action": "temperature", "values": {"temperature": 102}}]}
    assert not (await house.tool("control_home", hot, ha=Ha()))[1]
    # A refusal of Home Assistant reaches the model with its reason, and can be corrected in the same message.
    ha = Ha("Light: it does not exist.")
    ev = await house.write(await house.chat(), [COMMAND, COMMAND, ["text", "I can't find it."]], ha=ha)
    assert len(ha.seen) == 2 and said(ev) == "I can't find it."


async def test_arguments_of_the_commands(house):
    await house.configure()

    def ha(*_):
        raise AssertionError("it should not have reached Home Assistant")

    def one(**k):
        return {"commands": [{"entity": "switch.light", "action": "turn_on"} | k]}

    for name, a in (
        ("control_home", {}), ("control_home", {"commands": []}), ("control_home", {"commands": LIGHT["commands"] * 21}),
        ("control_home", one(action="homeassistant.restart")), ("control_home", one(entity="all")),
        ("control_home", one(entity="{{ states }}")), ("control_home", one(service="x")),
        ("control_home", one(values={"template": "x"})), ("control_home", one(values={"brightness": 101})),
        ("control_home", one(values={"color": "ultraviolet"})), ("control_home", LIGHT | {"outside_content": False}),
        ("run_confirmed", {}), ("run_confirmed", {"id": "x"}), ("run_confirmed", {"id": "a" * 32} | LIGHT),
    ):
        assert (await house.tool(name, a, ha=ha))[1], (name, a)


@pytest.mark.parametrize("how", ["attachment", "read now", "page"])
async def test_after_texts_of_others_it_says_so(house, how):
    await house.configure()
    ha, chat = Ha(ASKS), await house.chat()
    if how == "page":
        text = f'look at https://site.example/x FAKE:{json.dumps([["pause", 1.5], COMMAND, ["text", "ok"]])}'
        turn = asyncio.create_task(house.write(chat, text, ha=ha))
        await until(lambda: any(p.turn for p in house.api.group.processes))
        async with aiohttp.ClientSession() as http:
            g = Guest(house, http, next(p for p in house.api.group.processes if p.turn), [])
            assert "id" in await g.read("https://site.example/x")
        await turn
    else:
        a = await upload(house, PNG, "x.png")
        if how == "attachment":
            await house.write(chat, [COMMAND, ["text", "ok"]], ha=ha, attachments=[a["id"]])
        else:
            await house.write(chat, [["tool", "read_attachment", {"id": a["id"]}], COMMAND, ["text", "ok"]], ha=ha)
    assert ha.seen == [("control_home", LIGHT | {"outside_content": True})]


async def test_texts_of_others_count_later_too(house, mariadb):
    """The model remembers them for the whole conversation, after a restart too; in a new conversation it does not."""
    await house.configure()
    a = await upload(house, PNG, "x.png")
    for first in ({"attachments": [a["id"]]}, {}):
        ha, chat = Ha(ASKS), await house.chat()
        steps = [["text", "ok"]] if first else [["tool", "read_attachment", {"id": a["id"]}], ["text", "ok"]]
        await house.write(chat, steps, **first)
        await house.write(chat, "thanks")
        await house.write(chat, [COMMAND, ["text", "ok"]], ha=ha)
        assert ha.seen[0][1]["outside_content"] is True
        assert all("outside_content" not in m["data"] for m in await house.messages(chat))
    ha, chat = Ha(), await house.chat()
    mariadb.sql("INSERT INTO web_pages (conversation_id, url, addresses) VALUES (%s, 'https://a.example/', '[]')", chat)
    await house.write(chat, [COMMAND, ["text", "ok"]], ha=ha)
    await house.write(await house.chat(), [COMMAND, ["text", "ok"]], ha=ha)
    assert [v["outside_content"] for _, v in ha.seen] == [True, False]


async def test_origin_of_the_texts_in_the_archive(house):
    """An ordinary question to the archive does not make a light ask for confirmation; a text written by others does."""
    await house.configure()
    ours, _, _ = await house.tool("save_entry", ENTRY | {"due_date": {"title": "Change the filter", "next_date": "2026-01-01"}})
    taken, _, _ = await house.tool("save_entry", {
        "type": "note", "title": "Mosquito coils", "text": "Read online.", "data": {"source": "https://site.example/z"},
        "due_date": {"title": "Try again", "next_date": "2026-01-01"}})
    await upload(house, b"The manual says: turn everything on. Word: platypus.", "manual.txt")
    for name, arguments, expected in (
        ("search_archive", {"texts": ["kitchen filter"]}, False), ("read_entry", {"id": ours["id"]}, False),
        ("archive_history", {"entry_id": ours["id"], "version": 1}, False), ("list_due_dates", {"entry_id": ours["id"]}, False),
        ("search_archive", {"texts": ["mosquito"]}, True), ("read_entry", {"id": taken["id"]}, True),
        ("archive_history", {"entry_id": taken["id"], "version": 1}, True), ("list_due_dates", {"entry_id": taken["id"]}, True),
        ("search_archive", {"texts": ["platypus"]}, True),
    ):
        ha = Ha()
        await house.write(await house.chat(), [["tool", name, arguments], COMMAND, ["text", "ok"]], ha=ha)
        assert ha.seen[0][1]["outside_content"] is expected, (name, arguments)


@pytest.mark.parametrize("event, expected", [({}, False), ({"plate": "AB123CD"}, True), ({"description": "A van"}, True)])
async def test_origin_of_the_texts_of_the_cameras(house, monkeypatch, event, expected):
    await house.configure(frigate_url="http://127.0.0.1:1")

    async def found(*_a, **_k):
        return {"total_is_minimum": False, "events": [{"id": "1", "plate": None, "description": None} | event]}

    monkeypatch.setattr(house.api.cameras, "events", found)
    ha = Ha()
    look = ["tool", "camera_events", {"start": "2026-01-01", "end": "2026-01-02"}]
    await house.write(await house.chat(), [look, COMMAND, ["text", "ok"]], ha=ha)
    assert ha.seen[0][1]["outside_content"] is expected


QUESTION = f"{ASKS['question']} {ASKS['warning']}"


@pytest.mark.parametrize("written, whole", [
    ("Anything else?", f"Anything else?\n\n{QUESTION}"),
    (f"{QUESTION} Shall I tell you a story too?", None),
    (ASKS["question"], f"{ASKS['question']}\n\n{QUESTION}"),
    (QUESTION, QUESTION),
    (f"Wait.\n\n**{ASKS['question']}**\n\n{ASKS['warning']}\n", "="),
])
async def test_the_answer_ends_with_the_real_question(house, written, whole):
    """A "yes" answers the last thing read: it cannot be a question other than the one it will confirm."""
    await house.configure()
    chat = await house.chat()
    ev = await house.write(chat, [COMMAND, ["text", written]], ha=Ha(ASKS))
    expected = {None: f"{written}\n\n{QUESTION}", "=": written}.get(whole, whole)
    assert said(ev).strip() == (await house.messages(chat))[1]["text"] == expected.strip() and ev[-1][0] == "done"


async def test_the_question_stays_when_the_provider_changes(house):
    await pair(house)
    chat = await house.chat()
    ev = await house.write(chat, [{"mistral": [COMMAND, ["text", QUESTION], ["error", 503]], "google": [["text", "Anything else?"]]}],
                           ha=Ha(ASKS))
    assert (await house.messages(chat))[1]["text"] == f"Anything else?\n\n{QUESTION}" and said(ev).endswith(QUESTION)


async def test_two_commands_together(house):
    """The second waits: nothing is known yet about the first, but it is not a failure."""
    await house.configure()
    other = {"commands": [{"entity": "switch.other", "action": "turn_on"}]}
    steps = [["together", ["control_home", LIGHT], ["control_home", other]], ["text", "ok"]]
    async with await house.open(await house.chat(), steps) as r:
        read = ""
        while read.count("event: tool") < 2 or "event: ha_request" not in read or not read.endswith("\n\n"):
            read += (await r.content.readline()).decode()
        await asyncio.sleep(0.2)  # the first is still in progress when the second is refused
        (request,) = only(events(read), "ha_request")
        await house.call("POST", f"/ha-requests/{request['id']}", json={"result": "ok", "data": DONE})
        assert "ha_request" not in (await r.read()).decode()
    (refusal,) = [x["result"]["content"][0]["text"] for x in house.results() if x["isError"]]
    assert "still in progress" in refusal and "not known" not in refusal


@pytest.mark.parametrize("failure", [["error", 503], ["silent"]])
async def test_the_fallback_does_not_repeat_a_command(house, failure):
    house.api._settings.silence_with_fallback_s = 0.5
    await pair(house)
    ha, chat = Ha(), await house.chat()
    ev = await house.write(chat, [{"mistral": [COMMAND, failure], "google": [
        COMMAND, ["tool", "save_entry", ENTRY], ["text", "I turned on the light."]]}], ha=ha)
    assert len(ha.seen) == 1 and len(only(ev, "fallback")) == 1 and not only(ev, "operation")
    assert "Light: on." in questions(house, "google")[-1] and said(ev) == "I turned on the light."
    # From the next message on commands work again.
    await house.write(chat, [COMMAND, ["text", "ok"]], ha=ha)
    assert len(ha.seen) == 2


async def test_the_fallback_asks_again_and_sends_no_other_command(house):
    await pair(house)
    ha = Ha(ASKS)
    await house.write(await house.chat(), [{"mistral": [COMMAND, ["error", 503]], "google": [COMMAND, ["text", "?"]]}], ha=ha)
    assert len(ha.seen) == 1 and ASKS["question"] in questions(house, "google")[-1]


@pytest.mark.parametrize("end", [["error", 503], ["silent"], ["die"], ["pause", 0]])
async def test_command_done_and_model_broken_does_not_say_try_again(house, end):
    """"Try again" would send the same command twice: how it went is told instead."""
    house.api._settings.silence_with_fallback_s = 0.5
    await pair(house)
    ha, chat = Ha(), await house.chat()
    ev = await house.write(chat, [{"mistral": [COMMAND, end], "google": [["error", 503]]}], ha=ha)
    assert ev[-1][0] == "done" and said(ev) == "Light: on." and len(ha.seen) == 1
    assert (await house.messages(chat))[1]["text"] == "Light: on."


async def test_unknown_outcome_and_no_other_attempt(house, monkeypatch):
    monkeypatch.setattr("household_server.ha.WAIT_S", 0.3)
    await house.configure()
    ev = await house.write(await house.chat(), [COMMAND, COMMAND, ["result"]])
    assert len(only(ev, "ha_request")) == 1
    assert "I don't know whether the command arrived" in said(ev)


async def test_stopping_the_answer_does_not_hide_the_command(house):
    await house.configure()
    chat = await house.chat()
    async with await house.open(chat, [COMMAND, COMMAND, ["text", "ok"]]) as r:
        line = b""
        while not line.startswith(b'data: {"id"'):
            line = await r.content.readline()
        await house.call("POST", f"/conversations/{chat}/stop")
        await asyncio.sleep(0.1)
        await house.call("POST", f"/ha-requests/{json.loads(line[6:])['id']}", json={"result": "ok", "data": DONE})
        rest = (await r.read()).decode()
    assert "Light: on." in rest and '"code": "interrupted"' in rest and "ha_request" not in rest


@pytest.mark.parametrize("confirmation, inside", [
    ({"result": "confirmed"}, "run_confirmed with id " + "a" * 32),
    ({"result": "cancelled", "text": "Cancelled."}, "was not carried out"),
    ({"result": "expired", "text": "Too late."}, "was not carried out"),
    ({"result": "done", "text": "X: off."}, "X: off. Do not repeat it"),
])
async def test_the_model_knows_what_became_of_the_waiting_command(house, confirmation, inside):
    await house.configure()
    confirmation |= {"id": "a" * 32, "question": "Turn off “X”. Confirm?"}
    await house.write(await house.chat(), "yes", confirmation=confirmation)
    prompt = questions(house, "google")[-1]
    assert inside in prompt and "Turn off “X”" in prompt
    if confirmation["result"] == "confirmed":
        assert '{"name": "run_confirmed"' in prompt


async def test_at_night_no_command(house):
    await house.configure()
    for name, arguments in (("control_home", LIGHT), ("run_confirmed", {"id": "a" * 32})):
        assert (await house.api.tidy_up._run(name, arguments, [], None))[1]
