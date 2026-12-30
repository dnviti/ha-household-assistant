"""The backend for H-Buddy: listening, answering, speaking, commands aloud."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from aiohttp import web
from conftest import start
from fake_server import _error
from h_buddy_backend import PERMISSIONS as SWITCHES, BackendError
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from test_commands import Home, command
from test_risk import DOOR, GATE, LIGHT, THERMOSTAT, VACUUM, WALLBOX
from test_tools import offer, tool
from test_voice_profile import put, register

from custom_components.household_assistant import commands as module, h_buddy
from custom_components.household_assistant.const import PERMISSIONS
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

STORE = "household_assistant.voice_chats"


class Speaker:
    """What H-Buddy tells about one of its speakers."""

    id = "aa:bb:cc:00:00:01"
    name = "Kitchen"

    def __init__(self, user, language="en"):
        self.user, self.language, self.closed = user, language, False
        self.switches = set(PERMISSIONS)

    def permissions(self):
        return frozenset(self.switches)


async def until(condition, timeout=3):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture
async def speaker(hass, hass_admin_user):
    user = await hass.auth.async_create_system_user("H-Buddy kitchen", group_ids=[GROUP_ID_USER], local_only=True)
    return Speaker(user)


@pytest.fixture
async def backend(hass, server, entry_with_fallback, monkeypatch):
    monkeypatch.setattr("custom_components.household_assistant.turn.STOP_TIMEOUT", 0.2)
    server.events = [("text", {"delta": "draft"}), ("done", {"message_id": 2, "text": "It is 21 degrees."})]
    await start(hass, entry_with_fallback)
    return await h_buddy.async_get_voice_backend(hass)


@pytest.fixture
async def session(backend, speaker):
    return await backend.async_open(speaker)


async def test_the_backend(hass, backend, entry_with_fallback):
    assert (backend.id, backend.name) == ("household_assistant", "Household Assistant")
    assert tuple(PERMISSIONS) == SWITCHES and backend.supported_permissions == set(SWITCHES)
    await hass.config_entries.async_unload(entry_with_fallback.entry_id)
    assert await h_buddy.async_get_voice_backend(hass) is None


async def test_a_question(server, session, speaker, caplog):
    answer = await session.async_ask("How warm is the kitchen?")
    assert (answer.text, answer.listen_again, answer.confirmation) == ("It is 21 degrees.", False, None)
    (chat,) = server.conversations
    ((headers, body),) = server.calls("POST", f"/v1/voice/conversations/{chat}/messages")
    assert body == {"text": "How warm is the kitchen?", "permissions": sorted(PERMISSIONS)}
    assert (headers["X-User-Id"], headers["X-User-Name"]) == (speaker.user.id, "H-Buddy%20kitchen")
    assert (headers["X-User-Language"], headers["X-User-Cameras"]) == ("en", "")
    assert not server.calls("POST", f"/v1/conversations/{chat}/messages")
    assert "degrees" not in caplog.text and "kitchen?" not in caplog.text
    # The same conversation for the next question; it is deleted when the session closes.
    server.events = [("done", {"message_id": 4, "text": "Which bathroom?"})]
    assert (await session.async_ask("And the bathroom?")).listen_again is True
    assert len(server.conversations) == 1
    await session.async_close()
    assert server.deleted == {chat}


async def test_listening(server, session, speaker):
    server.dictated = " Turn on the light. "
    server.configuration = None  # just restarted: it gets the key again
    assert await session.async_transcribe(b"RIFF voice") == "Turn on the light."
    assert server.heard == [b"RIFF voice"] and server.configuration is not None
    # Only the path without a fallback: the one of the chat can send the audio to another provider.
    assert server.dictations == [] and not server.calls("POST", "/v1/transcription")
    assert server.calls("POST", "/v1/voice/transcription")[-1][0]["X-User-Id"] == speaker.user.id
    server.dictated = "  "
    assert await session.async_transcribe(b"RIFF") == ""
    assert not server.conversations


async def test_speaking_one_part_at_a_time(server, session):
    server.voice = [b"one", b"two", b"three"]
    answer = await session.async_ask("hi")
    (chat,) = server.conversations

    def asked():
        return [b["part"] for _, b in server.calls("POST", f"/v1/voice/conversations/{chat}/messages/2/speech")]

    parts = session.speech(answer)
    assert await anext(parts) == b"one"
    await asyncio.sleep(0.05)
    assert asked() == [0]  # every part is paid for
    assert [p async for p in parts] == [b"two", b"three"] and asked() == [0, 1, 2]


async def test_a_voice_that_does_not_work(server, session):
    answer = await session.async_ask("hi")
    with pytest.raises(BackendError) as err:
        await anext(session.speech(answer))
    assert (err.value.code, err.value.message) == ("model_error", "I cannot answer right now.")
    await session.async_ask("hi again")
    with pytest.raises(BackendError):  # the answer of before is no longer there
        await anext(session.speech(answer))


async def test_errors_in_the_language_of_the_speaker(server, backend, speaker):
    speaker.language = "it-IT"
    session = await backend.async_open(speaker)
    server.events = [("error", {"message": "Riprova tra poco.", "code": "model_error", "rejected_keys": []})]
    with pytest.raises(BackendError) as err:
        await session.async_ask("ciao")
    assert (err.value.code, err.value.message) == ("model_error", "Riprova tra poco.")
    await server.stop()
    with pytest.raises(BackendError) as err:
        await session.async_ask("ciao")
    assert (err.value.code, err.value.message) == (
        "server_unreachable", "Il server di casa non risponde. Riprova tra poco.")  # fmt: skip


async def test_an_old_server_gets_no_audio(server, session, monkeypatch):
    """A server that does not know the limits answers 404: no normal dictation, no normal chat."""

    async def missing(_request):
        raise web.HTTPNotFound

    await server.stop()
    monkeypatch.setattr(server, "_voice_transcription", missing)
    await server.start()
    with pytest.raises(BackendError):
        await session.async_transcribe(b"RIFF")
    assert server.dictations == [] and not server.conversations


async def test_a_session_older_than_a_reload(hass, session, entry_with_fallback):
    """H-Buddy opens a new conversation when it hears `not_found`."""
    await hass.config_entries.async_reload(entry_with_fallback.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    for work in (session.async_ask("hi"), session.async_transcribe(b"")):
        with pytest.raises(BackendError) as err:
            await work
        assert err.value.code == "not_found"


@pytest.mark.parametrize(("status", "code"), [(404, "not_found"), (409, "conversation_busy")])
async def test_a_question_that_is_not_accepted(server, session, monkeypatch, status, code):
    async def refuse(_request):
        return _error(status, code, "No.")

    await server.stop()
    monkeypatch.setattr(server, "_turn", refuse)
    await server.start()
    with pytest.raises(BackendError) as err:
        await session.async_ask("hi")
    assert err.value.code == code


# --- Stopping -------------------------------------------------------------


async def test_cancel_while_it_transcribes(server, session):
    server.held = {"transcription"}
    task = asyncio.create_task(session.async_transcribe(b"RIFF"))
    await until(lambda: server.heard)
    task.cancel()
    await until(lambda: server.abandoned == ["transcription"])


async def test_cancel_while_it_thinks(server, session):
    server.go_ahead = asyncio.Event()
    task = asyncio.create_task(session.async_ask("hi"))
    await until(lambda: any(c["messages"] for c in server.conversations.values()))
    session.block()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The work on the server is stopped too: it would go on spending.
    assert server.stopped == list(server.conversations)
    server.go_ahead = None
    assert (await session.async_ask("and now?")).text == "It is 21 degrees."


async def test_cancel_while_it_speaks(server, session):
    server.voice, server.held = [b"one", b"two", b"three"], {"speech:1"}
    parts = session.speech(await session.async_ask("hi"))
    assert await anext(parts) == b"one"
    task = asyncio.create_task(anext(parts))
    await until(lambda: any(b == {"part": 1} for _, _, _, b in server.requests))
    task.cancel()
    await until(lambda: server.abandoned == ["speech:1"])
    assert not any(b == {"part": 2} for _, _, _, b in server.requests)


async def test_too_slow(server, session, monkeypatch):
    monkeypatch.setattr(h_buddy, "ANSWER_TIMEOUT", 0.1)
    server.go_ahead = asyncio.Event()
    with pytest.raises(BackendError) as err:
        await session.async_ask("hi")
    assert err.value.code == "timeout" and "too long" in err.value.message and server.stopped


async def test_conversations_to_delete_are_remembered(hass, server, session, hass_storage):
    """If the server does not let one be deleted, it is tried again: it is not forgotten there."""
    await session.async_ask("hi")
    (chat,) = server.conversations
    assert list(hass_storage[STORE]["data"]) == [chat]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not server.deleted  # still in use
    server.stubborn[chat] = (409, "conversation_busy", "Wait.")
    await session.async_close()
    assert list(hass_storage[STORE]["data"]) == [chat]
    server.stubborn.clear()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert server.deleted == {chat} and hass_storage[STORE]["data"] == {}


async def test_what_was_left_before_a_restart(hass, server, entry_with_fallback, hass_storage):
    chat = "11111111-2222-3333-4444-555555555555"
    server.conversations[chat] = {"id": chat, "messages": []}
    hass_storage[STORE] = {"version": 1, "data": {chat: {"id": "u1", "name": "H-Buddy", "language": "en"}}}
    await start(hass, entry_with_fallback)
    assert server.deleted == {chat} and server.calls("DELETE", f"/v1/conversations/{chat}")[0][0]["X-User-Id"] == "u1"


# --- Commands -------------------------------------------------------------


class Voice(Home):
    """The fake home, controlled aloud."""

    def __init__(self, hass, server, session, speaker):
        super().__init__(hass, server, None)
        self.session, self.speaker = session, speaker

    def model(self, *requests, text=None):
        """What the model will do; like the real server, a question for a confirmation becomes the answer."""
        requests = [self.asks(*r) for r in requests]

        def done():
            questions = [
                self.server.ha_answers[n]["data"]["question"] for n, _ in requests
                if self.server.ha_answers[n].get("data", {}).get("question")
            ]  # fmt: skip
            return {"message_id": 2, "text": text or " ".join(questions) or "Done."}

        self.server.events = [*(e for _, e in requests), ("done", done)]
        return [n for n, _ in requests]

    async def control(self, *commands, text=None, outside=False):
        """A sentence that starts a command: (data or refusal, answer)."""
        (number,) = self.model(command(*commands, outside=outside), text=text)
        answer = await self.session.async_ask("do it")
        r = self.server.ha_answers[number]
        return r.get("data", r.get("message")), answer

    async def says(self, identifier, phrase="Yes, I confirm."):
        """The person answers the question; the model tries to run it in any case."""
        (number,) = self.model(("run_confirmed", {"id": identifier}))
        await self.session.async_ask(phrase)
        return self.server.ha_answers[number]


@pytest.fixture
async def voice(hass, server, session, speaker, monkeypatch):
    monkeypatch.setattr(module, "STATE_TIMEOUT", 0.05)
    fake = Voice(hass, server, session, speaker)
    fake.services()
    put(hass, LIGHT, "Porch lights")
    put(hass, WALLBOX, "Wallbox", "on")
    put(hass, GATE, "Gate")
    put(hass, DOOR, "Front door", "locked", supported_features=1)
    put(hass, THERMOSTAT, "Living room", "heat", min_temp=5, max_temp=30, temperature=19.5,
        hvac_modes=["off", "heat"], supported_features=401)  # fmt: skip
    put(hass, "alarm_control_panel.home", "Home alarm", "armed_away", supported_features=2)
    put(hass, "camera.yard", "Yard", "recording", supported_features=1)
    for domain, name in (("alarm_control_panel", "alarm_disarm"), ("camera", "turn_off")):
        hass.services.async_register(
            domain, name, lambda c: fake.calls.append((c.data["entity_id"], c.service, c.context.user_id)))  # fmt: skip
    return fake


async def test_a_light_at_once_as_the_user_of_the_speaker(voice, speaker):
    data, answer = await voice.control((LIGHT, "turn_on"))
    assert data["result"] == "done" and voice.calls == [(LIGHT, "turn_on", speaker.user.id)]
    assert (answer.listen_again, answer.confirmation) == (False, None)


@pytest.mark.parametrize(
    ("asked", "expected", "words"),
    [((GATE, "open"), "turn_on", "way is clear"), ((DOOR, "unlock"), "unlock", "no longer be locked"),
     ((THERMOSTAT, "temperature", {"temperature": 26}), "set_temperature", "to 26 °C"),
     (("alarm_control_panel.home", "disarm"), "alarm_disarm", "without an alarm"),
     (("camera.yard", "turn_off"), "turn_off", "stop recording")],
)  # fmt: skip
async def test_delicate_things_with_the_confirmation(voice, asked, expected, words):
    data, answer = await voice.control(asked)
    assert words in data["question"] and voice.calls == [] and answer.confirmation == answer.text == data["question"]
    assert (await voice.says(data["id"]))["result"] == "ok" and voice.sent == [(asked[0], expected)]


async def test_gate_group_and_fahrenheit_aloud(voice, hass):
    """The same rules as in the chat, through the voice."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    put(hass, "switch.drive", "Driveway gate")
    put(hass, "light.group", "Garden lights", group_entities=[LIGHT, "switch.drive"])
    put(hass, "climate.hot_tub", "Hot tub", "heat", min_temp=80, max_temp=104, temperature=98, supported_features=1)
    put(hass, "number.target", "Target", "1", min=0, max=1e9)
    for asked, words in (
        (("switch.drive", "open"), "way is clear"),
        (("light.group", "turn_on"), "also includes “Driveway gate”"),
        (("climate.hot_tub", "temperature", {"temperature": 102}), "to 102 °F"),
        (("number.target", "set", {"number": 1234567}), "to 1234567 "),
    ):
        data, answer = await voice.control(asked)
        assert words in data["question"] and answer.confirmation == data["question"], asked
    assert voice.calls == []


async def test_the_assistant_does_not_press_its_own_button(voice, hass):
    """Not even if it is exposed and the model insists."""
    register(hass, "button.h_buddy_talk", platform="h_buddy")
    put(hass, "button.h_buddy_talk", "H-Buddy Talk", "unknown")
    data, _ = await voice.control(("button.h_buddy_talk", "press"))
    assert "cannot be controlled from this H-Buddy" in data and voice.calls == []


async def test_confirmed_aloud(voice, speaker):
    data, answer = await voice.control((WALLBOX, "turn_off"))
    question = "The car stops charging. Turn off “Wallbox” (now: on). Do you confirm?"
    assert (data["question"], data["warning"]) == (question, None) and voice.calls == []
    assert answer.confirmation == question and answer.listen_again is True
    assert (await voice.says(data["id"]))["data"]["result"] == "done"
    assert voice.calls == [(WALLBOX, "turn_off", speaker.user.id)]
    # Only once.
    assert (await voice.says(data["id"]))["result"] == "error" and len(voice.calls) == 1


async def test_confirmed_in_italian(voice, backend, speaker):
    speaker.language = "it"
    voice.session = await backend.async_open(speaker)
    data, answer = await voice.control((WALLBOX, "turn_off"))
    assert answer.confirmation == "L'auto smette di caricarsi. Spengo «Wallbox» (adesso: acceso). Confermi?"
    assert (await voice.says(data["id"], "Sì, confermo."))["data"]["text"] == "Wallbox: spento."


@pytest.mark.parametrize(
    "phrase",
    ["No.", "Yes but wait", "What time is it?", "I confirm.", "Confirmed.", "Ok, I confirm.", "Yes.", "I said yes, I confirm",
     "Sì, confermo."],
)  # fmt: skip
async def test_only_the_whole_phrase(voice, phrase):
    data, _ = await voice.control((WALLBOX, "turn_off"))
    assert (await voice.says(data["id"], phrase))["result"] == "error"
    assert (await voice.says(data["id"]))["result"] == "error" and voice.calls == []


async def test_after_a_bare_yes_it_explains(voice, server):
    data, _ = await voice.control((WALLBOX, "turn_off"))
    await voice.says(data["id"], "Yes.")
    (chat,) = server.conversations
    note = server.calls("POST", f"/v1/voice/conversations/{chat}/messages")[-1][1]["confirmation"]
    assert note["result"] == "cancelled" and "“yes, I confirm”" in note["text"]


@pytest.mark.parametrize("how", ["forgotten", "expired", "closed", "new session"])
async def test_the_command_is_cancelled(voice, backend, speaker, monkeypatch, how):
    """H-Buddy forgets it when the question was not heard to the end, or the answer did not come at once."""
    if how == "expired":
        monkeypatch.setattr(module, "EXPIRES_IN", -1)
    data, _ = await voice.control((WALLBOX, "turn_off"))
    if how == "forgotten":
        voice.session.forget_pending()
    if how == "closed":
        await voice.session.async_close()
        with pytest.raises((BackendError, KeyError)):
            await voice.says(data["id"])
        assert not voice.calls
    if how in ("closed", "new session"):
        voice.session = await backend.async_open(speaker)
    assert (await voice.says(data["id"]))["result"] == "error" and voice.calls == []


async def test_the_chat_does_not_confirm_the_commands_of_a_speaker(voice, server, speaker, entry_with_fallback):
    """Not even the same user from a browser: only that session counts."""
    commands = entry_with_fallback.runtime_data.commands
    data, _ = await voice.control((WALLBOX, "turn_off"))
    (chat,) = server.conversations
    texts = voice.session._texts
    assert await commands.async_decide(texts, speaker.user, data["id"], True) is None
    assert commands.waiting(speaker.user.id, chat) is None

    class FromBrowser:
        user, conversation, has_attachments, sent, profile = speaker.user, chat, False, set(), None

        def __init__(self):
            self.texts = texts

        def inject(self, *_):
            pass

    assert commands.message(FromBrowser(), "yes, I confirm")["result"] == "cancelled" and voice.calls == []


async def test_the_answer_must_end_with_the_question(voice):
    """If the text that is read is not the real question, a yes would answer something else."""
    data, answer = await voice.control((WALLBOX, "turn_off"), text="Would you like a coffee?")
    assert data["result"] == "needs_confirmation"
    assert (answer.confirmation, answer.listen_again) == (None, True)
    assert (await voice.says(data["id"]))["result"] == "error" and voice.calls == []


async def test_a_name_that_would_count_as_the_answer(voice, hass):
    put(hass, "switch.pump_yes", "Pump yes", "on")
    data, _ = await voice.control(("switch.pump_yes", "turn_off"))
    assert "changing the name" in data


@pytest.mark.parametrize("how", ["closed", "blocked"])
async def test_link_cut_while_a_command_waits_for_the_model(voice, speaker, how):
    """From then on nothing starts any more, even if the server insists."""
    (number,) = voice.model(command((LIGHT, "turn_on")))
    real = voice.server.events[0][1]

    def cut():
        if how == "closed":
            speaker.closed = True
        else:
            voice.session.block()
        return real()

    voice.server.events[0] = ("ha_request", cut)
    await voice.session.async_ask("on")
    assert voice.server.ha_answers[number]["result"] == "error" and voice.calls == []


async def test_a_switch_turned_off_counts_at_once(voice, speaker, server):
    speaker.switches -= {"commands", "private_data"}
    data, _ = await voice.control((LIGHT, "turn_on"))
    assert "cannot be controlled from this H-Buddy" in data and voice.calls == []
    (chat,) = server.conversations
    sent = server.calls("POST", f"/v1/voice/conversations/{chat}/messages")[-1][1]["permissions"]
    assert sent == ["archive_edit", "archive_read", "cameras", "internet"]


@pytest.mark.parametrize(
    ("entity_id", "action", "at_once"),
    [(LIGHT, "turn_on", True), (VACUUM, "start", False), ("light.gate", "open", False), ("light.all", "turn_on", False)],
)
async def test_after_a_page_of_the_internet(voice, hass, entity_id, action, at_once):
    """Real lights and music still run alone, not what a label calls "no confirmation"."""
    register(hass, "light.gate", "no confirmation")
    put(hass, "light.all", "Outside lights", entity_id=[LIGHT, "light.gate"])
    put(hass, VACUUM, "Robot", "docked", supported_features=8192)
    for outside in (False, True):
        voice.calls.clear()
        put(hass, "light.gate", "Gate")
        data, _ = await voice.control((entity_id, action), outside=outside)
        runs = at_once or not outside
        assert (data["result"] != "needs_confirmation") is runs and bool(voice.calls) is runs


@pytest.mark.parametrize("allowed", [True, False, None, "true"])
async def test_only_the_server_opens_private_data(voice, hass, allowed):
    """After the internet the server says no; if it says nothing, it is a no."""
    put(hass, "person.anna", "Anna", "home")
    put(hass, "sensor.hall", "Hall", "21")
    number, (name, data) = voice.asks("read_entities", {"entity_ids": ["person.anna", "sensor.hall"]})
    more = {} if allowed is None else {"private_allowed": allowed}
    voice.server.events = [(name, lambda: data() | more), ("done", {"message_id": 2, "text": "Here."})]
    await voice.session.async_ask("who is there?")
    read = {e["entity_id"] for e in voice.server.ha_answers[number]["data"]["entities"]}
    assert read == ({"person.anna", "sensor.hall"} if allowed is True else {"sensor.hall"})
    # The server must know that it has private data in front of it: from there on it closes the internet.
    assert ("private" in voice.server.ha_answers[number]["data"]) is (allowed is True)


async def test_the_microphones(voice, hass):
    """They are turned off at once; turning them on is not possible, not even with toggle, a scene or a group."""
    entity_id = er.async_get(hass).async_get_or_create(
        "switch", "h_buddy", "aa_microphones", suggested_object_id="microphones").entity_id  # fmt: skip
    put(hass, entity_id, "H-Buddy Microphones", "on")
    put(hass, "scene.morning", "Morning", "unknown", entity_id=[entity_id, LIGHT])
    put(hass, "light.all", "Lights", entity_id=[entity_id, LIGHT])
    data, _ = await voice.control((entity_id, "turn_off"))
    assert data["result"] == "done" and voice.sent == [(entity_id, "turn_off")]
    voice.calls.clear()
    for asked in ((entity_id, "turn_on"), (entity_id, "toggle"), ("scene.morning", "activate"), ("light.all", "turn_on")):
        data, _ = await voice.control(asked)
        assert isinstance(data, str) and voice.calls == [], asked


async def test_tools_aloud(voice, hass, speaker, server):
    """A personal tool never; the others only with their switch, and not after the internet."""
    await offer(hass, tool("water_club_bills"), tool("water_club_personal", private=True),
                tool("water_club_level", speaker_permission=None))  # fmt: skip

    async def use(name, **more):
        number, (event, data) = voice.asks(name, {})
        server.events = [(event, lambda: data() | more), ("done", {"message_id": 2, "text": "Here."})]
        await voice.session.async_ask("water?")
        (chat,) = server.conversations
        body = server.calls("POST", f"/v1/voice/conversations/{chat}/messages")[-1][1]
        return [t["name"] for t in body.get("tools", [])], server.ha_answers[number]

    offered, answer = await use("water_club_bills", private_allowed=True)
    assert offered == ["water_club_bills", "water_club_level"]
    assert answer == {"result": "ok", "data": {"total": 12, "private": True}}
    assert (await use("water_club_bills"))[1]["result"] == "error"
    assert (await use("water_club_personal", private_allowed=True))[1]["result"] == "error"
    assert (await use("water_club_level"))[1] == {"result": "ok", "data": {"total": 12}}
    speaker.switches.discard("private_data")
    offered, answer = await use("water_club_bills", private_allowed=True)
    assert offered == ["water_club_level"] and answer["result"] == "error"
