"""Speakers: switches, archive, cameras, internet, no audio to Google, no work for nobody."""

import asyncio
import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import events, only, script, until
from test_archive import ENTRY
from test_attachments import upload
from test_cameras import EVENT, EVER, frigate  # noqa: F401
from test_chat import ADMIN
from test_commands import ASKS, COMMAND, DONE, LIGHT, Ha
from test_dictation import SAID, G, M, connect, providers, usage, wav  # noqa: F401
from test_fallback import questions
from test_ha import ACCOUNTS, BILLS
from test_speech import MP3, spent, voice  # noqa: F401
from test_speech import connect as connect_voice

from household_server.speaker import AFTER_INTERNET, AFTER_PRIVATE, NEVER, PERMISSIONS, REFUSAL, Limits
from household_server.tools import CAMERA_TOOLS, TOOLS

ALL = tuple(PERMISSIONS)
PLAIN = BILLS | {"name": "bin_days", "description": "When the bins go out.", "keywords": "bins rubbish", "speaker_permission": None}
OFFERED = [BILLS, ACCOUNTS, PLAIN]


async def ask(house, chat, steps, ha=None, status=200, permissions=ALL, **k):
    """A question from the speaker, with the switches in `permissions` on."""
    async with await house.open(chat, steps, "speaker", "/v1/voice/conversations", permissions=permissions, **k) as r:
        assert r.status == status, await r.text()
        if status != 200:
            return await r.json()
        raw = ""
        async for line in r.content:
            raw += line.decode()
            if ha and line.startswith(b"data: ") and "event: ha_request\n" in raw[-len(line) - 30:]:
                d = json.loads(line[6:])
                await house.call("POST", f"/ha-requests/{d['id']}", "speaker",
                                 json={"result": "ok", "data": ha(d["operation"], d["arguments"])})
        return events(raw)


async def use(house, name, arguments, ha=None, **k):
    """Makes the speaker call a tool: (text of the result, error?)."""
    await ask(house, await house.chat("speaker"), [["tool", name, arguments], ["text", "ok"]], ha, **k)
    r = house.results()[-1]
    return r["result"]["content"][0]["text"], r["isError"]


async def test_answer_and_instructions(house):
    await house.configure()
    chat = await house.chat("speaker")
    ev = await ask(house, chat, [["text", "Looking."], ["text", "Twenty-one degrees."]])
    assert ev[-1][0] == "done" and ev[-1][1]["text"] == "Looking.\n\nTwenty-one degrees."
    assert "1-3 short sentences" in questions(house, "google")[-1]
    # In the normal chat nothing changes.
    ev = await house.write(await house.chat(), "hello")
    assert "text" not in ev[-1][1] and "speaker" not in questions(house, "google")[-1]


READS = {"search_archive", "read_entry", "list_due_dates"}
WRITES = {"save_entry", "update_entry", "record_event", "set_due_date", "link_entry", "undo_change"}
SEES = {"camera_events", "camera_look", "camera_status"}
ALWAYS = {"find_entities", "read_entities", "entity_history", "statistics", "energy", "bin_days"}


@pytest.mark.parametrize(("permissions", "more"), [
    ((), set()), (("commands",), {"control_home", "run_confirmed"}), (("cameras",), SEES),
    (("archive_read",), READS), (("archive_edit",), set()), (("private_data",), {"bills"}),
    (("archive_read", "archive_edit"), READS | WRITES),
    (("archive_read", "private_data"), READS | {"archive_history", "read_attachment", "bills"}),
    (("internet",), set()), (("archive_read", "archive_edit", "internet"), READS | WRITES | {"save_recipe"}),
    (ALL, READS | WRITES | SEES | {"save_recipe", "control_home", "run_confirmed", "archive_history", "read_attachment", "bills"})])
def test_every_switch_opens_only_its_own(permissions, more):
    limits = Limits(frozenset(permissions), {"bills": "private_data", "bin_days": None})
    assert limits.tools == ALWAYS | more


async def test_personal_tools_never_aloud(house):
    """With every switch on, and even if the model insists: Home Assistant does not even receive the question."""
    seen = []

    def ha(operation, _):
        seen.append(operation)
        return {}

    await house.configure()
    assert await use(house, "accounts", {}, ha, tools=OFFERED) == (NEVER, True) and seen == []
    assert "switched on" not in NEVER and "switched on" in REFUSAL  # there is no permission to switch on
    assert not (await use(house, "bills", {}, ha, tools=OFFERED))[1] and seen == ["bills"]
    assert await use(house, "bills", {}, ha, tools=OFFERED, permissions=["commands"]) == (REFUSAL, True)
    assert not (await use(house, "bin_days", {}, ha, tools=OFFERED, permissions=[]))[1] and seen == ["bills", "bin_days"]
    # Without the field it is not open: only an explicit null is.
    silent = [{k: v for k, v in PLAIN.items() if k != "speaker_permission"}]
    assert await use(house, "bin_days", {}, ha, tools=silent, permissions=["commands"]) == (REFUSAL, True)
    assert not (await use(house, "bin_days", {}, ha, tools=silent, permissions=["private_data"]))[1]


async def test_after_a_personal_tool_no_internet_in_the_chat_either(house):
    await house.configure()
    turn = asyncio.create_task(house.write(await house.chat(), [["tool", "accounts", {}], ["pause", 1], ["text", "ok"]],
                                           ha=lambda *_: {"note": "ok"}, tools=OFFERED))
    await until(house.results)
    process = next(p for p in house.api.group.processes if p.turn)
    search = {"tool": "web_search", "arguments": {"query": "mortgages"}}
    assert (await house.api.proxy._respond(process, "/permit", search)).get("refusal") == AFTER_PRIVATE
    await turn


@pytest.mark.parametrize("permissions", [[], None, "commands", ["everything", "commands "], [["commands"]], {"commands": True}])
async def test_off_means_off(house, mariadb, permissions):
    """Even if the model insists, and even if Home Assistant sends something that cannot be understood."""
    await house.configure()
    names = sorted({s["name"] for s in TOOLS + CAMERA_TOOLS} - ALWAYS | {"undo_change"})
    await ask(house, await house.chat("speaker"),
              [*(["tool", name, {}] for name in names), ["tool", "save_entry", ENTRY], ["text", "ok"]], permissions=permissions)
    assert [(r["result"]["content"][0]["text"], r["isError"]) for r in house.results()] == [(REFUSAL, True)] * (len(names) + 1)
    assert not mariadb.sql("SELECT 1 FROM entries")


async def test_tools_of_others_never(house):
    await house.configure()
    for name, text in (("read", REFUSAL), ("web_search", REFUSAL), ("weather__forecast", NEVER)):
        assert await use(house, name, {}) == (text, True), name


async def test_only_the_allowed_ones_are_proposed(house):
    await house.configure()
    sentence = "remember to save the photo of the attachment and the due dates of the cameras, then undo"
    await ask(house, await house.chat("speaker"), sentence, permissions=["commands"])
    proposal = questions(house, "google")[-1].partition("[Tools that may serve")[2]
    assert not any(f'"{n}"' in proposal for n in ("read_attachment", "list_due_dates", "undo_change"))
    assert "From here you cannot" in questions(house, "google")[-1]
    text, _ = await use(house, "search_capabilities", {"query": "save remember attachment due date"}, permissions=[])
    assert {s["name"] for s in json.loads(text)["tools"]} <= ALWAYS
    await ask(house, await house.chat("speaker"), sentence)
    assert '"undo_change"' in questions(house, "google")[-1] and "From here you cannot" not in questions(house, "google")[-1]
    # In the chat undoing is a button.
    await house.write(await house.chat(), sentence)
    assert "undo_change" not in questions(house, "google")[-1]
    assert (await house.tool("undo_change", {}))[1]


async def test_saving_and_undoing_aloud(house, mariadb):
    await house.configure()
    await house.tool("save_entry", ENTRY | {"title": "Anna's"})
    chat = await house.chat("speaker")
    for title in ("First", "Second"):
        ev = await ask(house, chat, [["tool", "save_entry", ENTRY | {"title": title}], ["text", "Saved."]])
        assert len(only(ev, "operation")) == 1

    def active():
        return {r["title"] for r in mariadb.sql("SELECT title FROM entries WHERE status = 'active'")}

    # One per message, from the most recent, in another conversation too; never those of the others.
    await ask(house, chat, [["tool", "undo_change", {}], ["tool", "undo_change", {}], ["text", "Done."]])
    assert active() == {"Anna's", "First"}
    assert not (await use(house, "undo_change", {}))[1] and active() == {"Anna's"}
    assert (await use(house, "undo_change", {}))[1] and active() == {"Anna's"}
    mariadb.sql("UPDATE operations SET undone_at = NULL, created_at = created_at - INTERVAL 2 DAY WHERE author = 'speaker'")
    assert "recent" in (await use(house, "undo_change", {}))[0]


async def test_archive_without_private_data(house):
    await house.configure()
    note, _, _ = await house.tool("save_entry", {"type": "note", "title": "Mosquito coils in the cellar", "text": "In the drawer."})
    contact, _, _ = await house.tool("save_entry", {"type": "contact", "title": "Mosquito Mark", "text": "Phone 555 0123."})
    await upload(house, b"Report with mosquito", "report.txt")
    search, without = {"texts": ["mosquito"]}, ("archive_read",)
    every = json.loads((await use(house, "search_archive", search))[0])
    assert {v["id"] for v in every["entries"]} == {note["id"], contact["id"]}
    text, error = await use(house, "search_archive", search, permissions=without)
    assert not error and [v["id"] for v in json.loads(text)["entries"]] == [note["id"]]
    assert "0123" not in text and "report" not in text and "attachments" not in text
    assert not (await use(house, "read_entry", {"id": note["id"]}, permissions=without))[1]
    text, error = await use(house, "read_entry", {"id": contact["id"]}, permissions=without)
    assert error and "0123" not in text
    assert not (await use(house, "read_entry", {"id": contact["id"]}))[1]


async def test_a_contact_does_not_leak(house, mariadb):
    """Without private data it is not found from its due dates, it is not changed, and the events have no names."""
    await house.configure()
    contact, _, _ = await house.tool("save_entry", {
        "type": "contact", "title": "Cardiologist of Anna 555 0199", "text": "Office.",
        "due_date": {"title": "Visit of Anna", "next_date": "2026-01-02"}})
    note, _, _ = await house.tool("save_entry", {
        "type": "note", "title": "Boiler", "text": "In the cellar.",
        "event": {"description": "Cleaned", "happened_on": "2026-01-02", "done_by": "Mark Smith 333"},
        "due_date": {"title": "Cleaning", "next_date": "2026-01-02"}})
    (due,) = mariadb.sql("SELECT id FROM due_dates WHERE entry_id = %s", contact["id"])
    without = ("archive_read", "archive_edit")
    for arguments in ({}, {"entry_id": contact["id"]}):
        text, error = await use(house, "list_due_dates", arguments, permissions=without)
        assert not error and "Anna" not in text and ("Cleaning" in text) is (not arguments)
    assert "Visit of Anna" in (await use(house, "list_due_dates", {}))[0]
    for name, arguments in (("read_entry", {"id": note["id"]}), ("search_archive", {"texts": ["boiler"]})):
        text, error = await use(house, name, arguments, permissions=without)
        assert not error and "Cleaned" in text and "Mark" not in text and "Anna" not in text
    before = mariadb.sql("SELECT COUNT(*) AS n FROM operations")
    one = contact["id"]
    for name, arguments in (
            ("record_event", {"entry_id": one, "description": "Called", "happened_on": "2026-01-02"}),
            ("record_event", {"entry_id": note["id"], "description": "Made", "happened_on": "2026-01-02", "due_date_id": due["id"]}),
            ("set_due_date", {"entry_id": one, "title": "Call again", "next_date": "2027-01-02"}),
            ("set_due_date", {"due_date_id": due["id"], "status": "cancelled"}),
            ("link_entry", {"entry_id": note["id"], "other_entry_id": one}), ("update_entry", {"id": one, "version": 1, "text": "X"})):
        assert await use(house, name, arguments, permissions=without) == ("Entry: it does not exist.", True), name
    assert mariadb.sql("SELECT COUNT(*) AS n FROM operations") == before
    event = {"entry_id": note["id"], "description": "Checked", "happened_on": "2026-01-02"}
    assert not (await use(house, "record_event", event, permissions=without))[1]
    assert await use(house, "undo_change", {}, permissions=without) == ('{"undone": true}', False)


async def test_cameras(house, frigate):  # noqa: F811
    """Only those Home Assistant tells; plates and names only with private data."""
    text, error = await use(house, "camera_events", EVER)
    assert not error and [e["plate"] for e in json.loads(text)["events"]] == ["AB 123 CD"]
    text, error = await use(house, "camera_events", EVER, permissions=["cameras"])
    assert not error and [e["camera"] for e in json.loads(text)["events"]] == ["gate"] and "AB 123" not in text
    assert (await use(house, "camera_events", EVER | {"plate": "AB123"}, permissions=["cameras"]))[1]
    assert not (await use(house, "camera_look", {"event_id": EVENT["id"]}))[1]
    assert (await use(house, "camera_look", {"camera": "lounge", "when": "now"}))[1]
    house.cameras = ""
    assert (await use(house, "camera_status", {}))[1]


async def test_the_name_of_the_speaker(house):
    await house.configure()
    chat = await house.chat("speaker")
    headers = house.headers("speaker") | {"X-User-Name": "Kitchen%20aa%3Abb%3Acc%3Add%3Aee%3Aff%5D"}
    async with house.http.post(f"/v1/voice/conversations/{chat}/messages", headers=headers, json={"text": "hello"}) as r:
        await r.read()
    assert ", from Kitchen aa:bb:cc:dd:ee:ff, answer in" in questions(house, "google")[-1]


async def browse(house, *steps, permissions=ALL, ha=None, text="https://site.example/x", **k):
    """A turn where OMP asks for a page and a search, and then makes `steps`: (permits obtained, events)."""
    chat = await house.chat("speaker")
    sentence = f"{text} {script(['pause', 1], *steps, ['text', 'ok'])}"
    turn = asyncio.create_task(ask(house, chat, sentence, ha, permissions=permissions, **k))
    await until(lambda: any(p.turn for p in house.api.group.processes))
    process = next(p for p in house.api.group.processes if p.turn)
    got = [await house.api.proxy._respond(process, "/permit", {"tool": name, "arguments": arguments})
           for name, arguments in (("read", {"path": "https://site.example/x"}), ("web_search", {"query": "weather in Springfield"}),
                                   ("read", {"path": "https://other.example/never-seen"}), ("read", {"path": "http://10.0.0.1/"}))]
    return got, await turn


async def test_internet_only_when_on(house):
    await house.configure()
    got, _ = await browse(house, permissions=[p for p in ALL if p != "internet"])
    assert [a.get("refusal") for a in got] == [REFUSAL] * 4
    # On, with the rules of the chat: only addresses said or found, never the home network.
    got, _ = await browse(house)
    assert ["id" in a for a in got] == [True, True, False, False]


async def test_after_a_page(house, frigate):  # noqa: F811
    """No private data and cameras in the same message, and Home Assistant knows that commands must be confirmed."""
    contact, _, _ = await house.tool("save_entry", {"type": "contact", "title": "Mark", "text": "Phone 555 0123."})
    seen = []

    def ha(operation, arguments):
        seen.append((operation, arguments.get("outside_content")))
        return DONE

    before = len(house.results())
    _, ev = await browse(house, ["tool", "bills", {}], ["tool", "camera_status", {}],
                         ["tool", "read_attachment", {"id": 1}], ["tool", "read_entry", {"id": contact["id"]}],
                         ["tool", "read_entities", {"entity_ids": ["person.anna"]}], COMMAND, ha=ha, tools=OFFERED)
    results = house.results()[before:]
    texts = [r["result"]["content"][0]["text"] for r in results]
    assert texts[:3] == [AFTER_INTERNET] * 3 and results[3]["isError"] and "0123" not in str(texts)
    assert seen == [("read_entities", None), ("control_home", True)]
    assert [d["private_allowed"] for d in only(ev, "ha_request") if d["operation"] == "read_entities"] == [False]
    # The archive only takes additions: aloud nobody sees what changed.
    opened = Limits(frozenset(ALL), read_internet=True).tools
    assert opened == ALWAYS - {"bin_days"} | READS | {"save_entry", "save_recipe", "control_home", "run_confirmed"}
    # With a separate question it reads again; commands stay to be confirmed for the whole conversation.
    assert not (await use(house, "read_entry", {"id": contact["id"]}))[1]


@pytest.mark.parametrize(("name", "arguments", "data", "closes"), [
    ("read_entry", {"id": 1}, None, True), ("read_entry", {"id": 2}, None, False),
    ("search_archive", {"texts": ["cardiologist"]}, None, True), ("search_archive", {"texts": ["cake"]}, None, False),
    ("list_due_dates", {"entry_id": 1}, None, True), ("list_due_dates", {"entry_id": 2}, None, False),
    ("bills", {}, {"bills": []}, True), ("bin_days", {}, {"days": []}, False), ("camera_status", {}, None, True),
    ("read_entities", {"entity_ids": ["person.anna"]}, {"entities": [], "private": True}, True),
    ("read_entities", {"entity_ids": ["sensor.hall"]}, {"entities": []}, False)])
async def test_after_private_data_no_internet(house, frigate, name, arguments, data, closes):  # noqa: F811
    """The words searched leave the home: a page read before could make it put a phone number there."""
    for kind, title in (("contact", "Cardiologist"), ("note", "Cake")):
        await house.tool("save_entry", {"type": kind, "title": title, "text": "Text.",
                                        "due_date": {"title": "Call", "next_date": "2026-01-02"}})
    chat = await house.chat("speaker")
    steps = script(["tool", name, arguments], ["result"], ["pause", 1], ["text", "ok"])
    before = len(house.results())
    turn = asyncio.create_task(ask(house, chat, steps, lambda *_: dict(data or {}), tools=OFFERED))
    await until(lambda: len(house.results()) > before)
    assert "private" not in str(house.results()[-1])
    process = next(p for p in house.api.group.processes if p.turn)
    search = {"tool": "web_search", "arguments": {"query": "555 0199"}}
    permit = await house.api.proxy._respond(process, "/permit", search)
    assert (permit.get("refusal") == AFTER_PRIVATE) is closes and ("id" in permit) is (not closes)
    await turn


@pytest.mark.parametrize("written", ["Anything else?", f"{ASKS['question']} Or not?"])
@pytest.mark.parametrize("failure", [None, ["error", 503]])
async def test_only_the_question_is_spoken(house, written, failure):
    """Who listens hears the question decided by Home Assistant, not what the model put around it."""
    await house.configure()
    asks = ASKS | {"question": "The car stops charging. Turn off “Charger”. Confirm?", "warning": None}
    steps = [COMMAND, ["text", written], *([failure] if failure else [])]
    ev = await ask(house, await house.chat("speaker"), steps, Ha(asks))
    assert ev[-1][0] == "done" and ev[-1][1]["text"] == asks["question"]


async def test_command_and_confirmation(house):
    await house.configure()
    ha = Ha(DONE)
    ev = await ask(house, await house.chat("speaker"), [COMMAND, ["text", "It is on."]], ha)
    assert ha.seen == [("control_home", LIGHT | {"outside_content": False})] and ev[-1][1]["text"] == "It is on."
    await ask(house, await house.chat("speaker"), "yes", confirmation={"id": "a" * 32, "question": "X?", "result": "confirmed"})
    assert "run_confirmed with id " + "a" * 32 in questions(house, "google")[-1]


async def test_refused_questions(house):
    await house.configure()
    chat = await house.chat("speaker")
    for body in ("", "  ", "a" * 2001):
        assert (await ask(house, chat, body, status=400))["code"] == "invalid_request"
    assert (await ask(house, chat, "hello", status=400, attachments=[1]))["code"] == "invalid_request"
    # The conversation of someone else does not exist.
    assert (await ask(house, await house.chat("anna"), "hello", status=404))["code"] == "not_found"


# --- listening and speaking ---------------------------------------------------------


async def hear(house, status=200):
    form = aiohttp.FormData()
    form.add_field("file", wav(), filename="question.wav", content_type="audio/wav")
    async with house.http.post("/v1/voice/transcription", headers=house.headers("speaker"), data=form) as r:
        body = await r.json()
        assert r.status == status, body
        return body


async def test_listening_only_with_mistral(house, providers, monkeypatch):  # noqa: F811
    monkeypatch.setattr("household_server.dictation.WAIT", aiohttp.ClientTimeout(total=0.5))
    await connect(house, providers)
    assert await hear(house) == {"text": SAID}
    for failure in ((503, {}), (401, {}), (200, {"nothing": 1}), "silent"):
        providers.mistral = failure
        assert "text" not in await hear(house, 502)
    house.api.group.main_failed(house.api.group.model, "credit")
    await hear(house, 502)
    assert set(providers.who()) == {"mistral"}


async def test_listening_with_google_as_main(house, providers):  # noqa: F811
    await house.configure(G, base_url=providers.url + "/g")
    error = await hear(house, 409)
    assert (error["code"], error["message"]) == ("listening_unavailable", ADMIN) and not providers.calls
    await house.configure(G, base_url=providers.url + "/g",
                          fallback={"provider": "mistral", "api_key": M, "base_url": providers.url + "/m"})
    assert await hear(house) == {"text": SAID} and providers.who() == ["mistral"]


async def leave(house, path, **k):
    """A request left half way, as when Home Assistant cancels."""
    with pytest.raises(TimeoutError):
        async with aiohttp.ClientSession() as http, http.post(
                house.http.make_url(path), headers=house.headers("speaker"), timeout=aiohttp.ClientTimeout(total=0.6), **k) as r:
            await r.read()


async def test_cancelling_stops_mistral(house, mariadb):
    """Who asks goes away: the request to the provider stops, and what is perhaps paid is counted."""
    stopped = []

    async def slow(request):
        try:
            await request.read()
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.append(request.path)
            raise

    app = web.Application(client_max_size=20 * 1024 * 1024)
    app.add_routes([web.post("/m/{x:.*}", slow)])
    async with TestServer(app, handler_cancellation=True, shutdown_timeout=0.1) as server:
        await house.configure(M, provider="mistral", base_url=str(server.make_url("/m")))
        form = aiohttp.FormData()
        form.add_field("file", wav(60), filename="d.wav", content_type="audio/wav")
        await leave(house, "/v1/voice/transcription", data=form)
        await until(lambda: stopped == ["/m/audio/transcriptions"])
        await until(lambda: usage(mariadb) == [(0, 0, 0.0035)])

        chat = await house.chat("speaker")
        mariadb.sql("INSERT INTO messages (conversation_id, role, text) VALUES (%s, 'assistant', 'Hello everybody.')", chat)
        mid = mariadb.sql("SELECT MAX(id) AS id FROM messages")[0]["id"]
        await leave(house, f"/v1/voice/conversations/{chat}/messages/{mid}/speech", json={"part": 0})
        await until(lambda: stopped[1:] == ["/m/audio/speech"])
        await until(lambda: spent(mariadb, chat)[1] == round(len("Hello everybody.") * 13 / 1_000_000, 6))


async def test_speaking(house, mariadb, voice):  # noqa: F811
    await connect_voice(house, voice)
    chat = await house.chat("speaker")
    await ask(house, chat, [["text", "Hello."]])
    mid = mariadb.sql("SELECT MAX(id) AS id FROM messages")[0]["id"]
    for user, status in (("speaker", 200), ("anna", 404)):
        async with house.http.post(f"/v1/voice/conversations/{chat}/messages/{mid}/speech", headers=house.headers(user),
                                   json={"part": 0}) as r:
            assert r.status == status
            if status == 200:
                assert (await r.read(), r.headers["X-Parts"]) == (MP3, "1")


async def test_leaving_the_question_stops_the_model(house):
    await house.configure()
    chat = await house.chat("speaker")
    await leave(house, f"/v1/voice/conversations/{chat}/messages", json={"text": script(["pause", 15], ["text", "ok"])})
    await until(lambda: house.commands("abort"))
