"""Commands through the chat: what runs at once, what waits for the yes, what never runs."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging

from conftest import start
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_risk import DOOR, GATE, LIGHT, THERMOSTAT, VACUUM, WALLBOX

from custom_components.household_assistant import commands as module
from custom_components.household_assistant.turn import Sorter
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er, label_registry as lr
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

CHAT = "11111111-2222-3333-4444-555555555555"
OTHER_CHAT = "99999999-2222-3333-4444-555555555555"
BASE = "/api/household_assistant"


class Home:
    """Home Assistant with fake devices, seen by the browser and by the model."""

    def __init__(self, hass, server, browser):
        self.hass, self.server, self.browser = hass, server, browser
        self.calls = []
        self.fault = None
        self.answers = True  # the device changes state after the command
        self.numbers = itertools.count(1)
        server.waits_for_ha = True

    def services(self):
        states = {"turn_on": "on", "turn_off": "off", "start": "cleaning", "unlock": "unlocked"}

        async def run(call):
            entity_id = call.data["entity_id"]
            self.calls.append((entity_id, call.service, call.context.user_id))
            if self.fault:
                await self.fault()
            state = self.hass.states.get(entity_id)
            if self.answers and call.service in states and state.domain != "scene":
                self.hass.states.async_set(entity_id, states[call.service], state.attributes)
            if self.answers and call.service == "set_temperature":
                new = {**state.attributes, "temperature": call.data["temperature"]}
                self.hass.states.async_set(entity_id, state.state, new)

        for domain, names in {
            "switch": ("turn_on", "turn_off"), "light": ("turn_on",), "vacuum": ("start",),
            "lock": ("unlock", "lock"), "climate": ("set_temperature",), "scene": ("turn_on",),
        }.items():  # fmt: skip
            for name in names:
                self.hass.services.async_register(domain, name, run)

    @property
    def sent(self):
        return [(e, s) for e, s, _ in self.calls]

    def asks(self, operation, arguments):
        """An event with which the model asks for something."""
        number = f"{next(self.numbers):032x}"
        return number, ("ha_request", lambda: {
            "id": number, "operation": operation, "arguments": arguments() if callable(arguments) else arguments})  # fmt: skip

    async def message(self, text, *requests, chat=CHAT, browser=None, attachments=(), language="en"):
        """Send a message; returns the events of the browser and the answers to the requests."""
        requests = [self.asks(*r) for r in requests]
        self.server.events = [*(e for _, e in requests), ("text", {"delta": "ok"}), ("done", {"message_id": 2})]
        response = await (browser or self.browser).post(
            f"{BASE}/conversations/{chat}/messages",
            json={"text": text, "attachments": list(attachments)},
            headers={"Accept-Language": language},
        )
        assert response.status == 200, await response.text()
        return events(await response.text()), [self.server.ha_answers[n] for n, _ in requests]

    async def control(self, *commands, text="do it", outside=False, **more):
        """A request for a command. Returns (data or text of the error, events)."""
        ev, (r,) = await self.message(text, command(*commands, outside=outside), **more)
        return r.get("data", r.get("message")), ev

    async def button(self, identifier, confirm=True, browser=None):
        r = await (browser or self.browser).post(f"{BASE}/commands/{identifier}", json={"confirm": confirm})
        return r.status, await r.json()

    def note(self):
        """What the server was told about the waiting command."""
        return self.server.calls("POST", f"/v1/conversations/{CHAT}/messages")[-1][1].get("confirmation")


def command(*commands, outside=False):
    items = [{"entity": e, "action": a, **({"values": v[0]} if v else {})} for e, a, *v in commands]
    return "control_home", {"commands": items, "outside_content": outside}


def events(text):
    out = []
    for block in text.split("\n\n"):
        if block.startswith("event: "):
            name, data = block.split("\n", 1)
            out.append((name[7:], json.loads(data[6:])))
    return out


def only(ev, name):
    return [d for n, d in ev if n == name]


@pytest.fixture
async def home(hass, server, entry, hass_client, monkeypatch):
    monkeypatch.setattr(module, "STATE_TIMEOUT", 0.05)
    await start(hass, entry)
    fake = Home(hass, server, await hass_client())
    fake.services()
    for entity_id, state, attributes in (
        (LIGHT, "off", {"friendly_name": "Porch lights"}),
        (WALLBOX, "on", {"friendly_name": "Wallbox Wallbox"}),
        (GATE, "off", {"friendly_name": "Gate Gate"}),
        (VACUUM, "docked", {"friendly_name": "Robot", "supported_features": 8192 | 16}),
        (DOOR, "locked", {"friendly_name": "Front door", "supported_features": 1}),
        (THERMOSTAT, "heat", {"friendly_name": "Living room", "min_temp": 14, "max_temp": 23, "temperature": 19.5,
                              "hvac_modes": ["off", "heat"], "supported_features": 401}),
    ):  # fmt: skip
        hass.states.async_set(entity_id, state, attributes)
    return fake


async def test_harmless_runs_at_once_as_the_real_user(home, hass_admin_user, caplog):
    caplog.set_level(logging.INFO)
    data, ev = await home.control((LIGHT, "turn_on"), (VACUUM, "start"), text="lights on, secret-word")
    assert data["result"] == "done" and not only(ev, "confirmation")
    assert sorted(home.calls) == [(LIGHT, "turn_on", hass_admin_user.id), (VACUUM, "start", hass_admin_user.id)]
    assert data["text"] == "Porch lights: on. Robot: cleaning."
    lines = [r.getMessage() for r in caplog.records if r.name.endswith("household_assistant.commands")]
    assert any(LIGHT in r and "turn_on" in r and "done" in r for r in lines)
    assert "secret-word" not in " ".join(lines)


@pytest.mark.parametrize(
    "asked",
    [(WALLBOX, "turn_off"), (GATE, "open"), (DOOR, "unlock"), (THERMOSTAT, "temperature", {"temperature": 21})],
)
async def test_risky_does_not_run_without_a_confirmation(home, asked):
    data, ev = await home.control(asked)
    (confirmation,) = only(ev, "confirmation")
    assert data["result"] == "needs_confirmation" and home.calls == []
    assert confirmation == {
        "id": data["id"], "question": data["question"], "warning": data["warning"], "expires_in": 120}  # fmt: skip


async def test_the_question_tells_what_happens(home):
    data, _ = await home.control((WALLBOX, "turn_off"))
    assert data["question"] == "Turn off “Wallbox” (now: on). Do you confirm?"
    assert data["warning"] == "The car stops charging."
    data, _ = await home.control((THERMOSTAT, "temperature", {"temperature": 20.5, "option": "heat"}))
    assert data["question"] == "Set “Living room” to 20.5 °C, heating (now: 19.5). Do you confirm?"


async def test_in_the_language_of_the_person(home):
    data, ev = await home.control((WALLBOX, "turn_off"), language="it-IT,it;q=0.9,en;q=0.8")
    assert data["question"] == "Spengo «Wallbox» (adesso: acceso). Confermi?"
    assert only(ev, "confirmation")[0]["warning"] == "L'auto smette di caricarsi."
    data, _ = await home.control((THERMOSTAT, "temperature", {"temperature": 20.5}), language="it")
    assert data["question"] == "Imposto «Living room» a 20,5 °C (adesso: 19,5). Confermi?"
    # The server answers in any language; the sentences written here fall back to English.
    data, _ = await home.control((WALLBOX, "turn_off"), language="de-DE")
    assert "Do you confirm?" in data["question"]
    headers = [h["X-User-Language"] for h, _ in home.server.calls("POST", f"/v1/conversations/{CHAT}/messages")]
    assert headers == ["it-IT", "it", "de-DE"]


async def test_the_question_tells_devices_apart(home):
    hass = home.hass
    entry = er.async_get(hass).async_get_or_create("switch", "test", "1", suggested_object_id="a1")
    er.async_get(hass).async_update_entity(entry.entity_id, area_id=ar.async_get(hass).async_create("Cellar").id)
    for entity_id, name in (
        ("switch.relay_aabbccddeeff", "relay-aabbccddeeff-0011-plus"), ("switch.a1", "Relay 0"), ("switch.a2", "Relay 0"),
    ):  # fmt: skip
        hass.states.async_set(entity_id, "on", {"friendly_name": name})

    async def question(entity_id):
        data, _ = await home.control((entity_id, "turn_off"))
        return data["question"].removeprefix("Turn off “").removesuffix("” (now: on). Do you confirm?")

    # A name that looks like a token is hidden: the identifier takes its place.
    assert await question("switch.relay_aabbccddeeff") == "relay aabbccddeeff"
    # Same name: the area tells them apart, and in any case the identifier.
    assert await question("switch.a1") == "Relay 0 (Cellar, a1)"
    assert await question("switch.a2") == "Relay 0 (a2)"


async def test_scenes_and_scripts_tell_what_they_open(home, hass):
    hass.states.async_set("scene.night", "unknown", {"friendly_name": "Night", "entity_id": [LIGHT, "scene.leaving"]})
    hass.states.async_set("scene.leaving", "unknown", {"friendly_name": "Leaving", "entity_id": [DOOR, GATE]})
    data, _ = await home.control(("scene.night", "activate"))
    assert data["warning"] == "It also includes “Front door”, “Gate”."
    # A script can name the device instead of the entity.
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("test", "door")})
    door = hass.states.get(DOOR)
    hass.states.async_remove(DOOR)
    er.async_get(hass).async_get_or_create(
        "lock", "test", "1", device_id=device.id, config_entry=entry, suggested_object_id="front_door")  # fmt: skip
    hass.states.async_set(DOOR, door.state, door.attributes)
    assert await async_setup_component(hass, "script", {"script": {"back": {"alias": "Back home", "sequence": [
        {"action": "lock.unlock", "target": {"device_id": device.id}}]}}})  # fmt: skip
    data, _ = await home.control(("script.back", "start"))
    assert data["warning"] == "It also includes “Front door”."


async def test_confirmed_with_the_button_only_once(home, hass_admin_user):
    data, _ = await home.control((WALLBOX, "turn_off"))
    results = await asyncio.gather(*(home.button(data["id"]) for _ in range(3)))
    assert sorted(s for s, _ in results) == [200, 404, 404]
    assert next(r for s, r in results if s == 200) == {"result": "done", "text": "Wallbox: off."}
    assert next(r for s, r in results if s == 404)["code"] == "not_found"
    assert home.calls == [(WALLBOX, "turn_off", hass_admin_user.id)]
    # Writing "yes" too does not run it again, and the server knows that it is done.
    _, (r,) = await home.message("yes", ("run_confirmed", {"id": data["id"]}))
    assert r["result"] == "error" and home.note()["result"] == "done" and len(home.calls) == 1


async def test_cancelled_with_the_button(home):
    data, _ = await home.control((WALLBOX, "turn_off"))
    for body in ({}, {"confirm": "true"}, {"confirm": 1}, []):
        r = await home.browser.post(f"{BASE}/commands/{data['id']}", json=body)
        assert (r.status, (await r.json())["code"]) == (400, "invalid_request")
    assert (await home.button(data["id"], False))[1]["result"] == "cancelled"
    assert (await home.button(data["id"]))[0] == 404 and home.calls == []


@pytest.mark.parametrize("text", ["yes", "Yes.", "yes, I confirm", "sì, confermo"])
async def test_confirmed_with_a_message(home, text):
    data, _ = await home.control((WALLBOX, "turn_off"))
    ev, (r,) = await home.message(text, ("run_confirmed", {"id": data["id"]}))
    assert home.sent == [(WALLBOX, "turn_off")] and r["data"]["result"] == "done"
    assert home.note() == {"id": data["id"], "question": data["question"], "result": "confirmed"}
    assert only(ev, "confirmation_closed") == [{"id": data["id"], "result": "done", "text": "Wallbox: off."}]
    # Used up: neither the model nor the button can use it again.
    _, (r,) = await home.message("yes", ("run_confirmed", {"id": data["id"]}))
    assert r["result"] == "error" and (await home.button(data["id"]))[0] == 404 and len(home.calls) == 1


@pytest.mark.parametrize("text", ["yes but first tell me how much it uses", "no", "what time is it?", "yes?"])
async def test_any_other_message_cancels(home, text):
    data, _ = await home.control((WALLBOX, "turn_off"))
    ev, (r,) = await home.message(text, ("run_confirmed", {"id": data["id"]}))
    assert r["result"] == "error" and home.note()["result"] == "cancelled"
    assert [d["result"] for d in only(ev, "confirmation_closed")] == ["cancelled"]
    _, (r,) = await home.message("yes", ("run_confirmed", {"id": data["id"]}))
    assert r["result"] == "error" and (await home.button(data["id"]))[0] == 404
    assert home.calls == []


async def test_a_yes_with_an_attachment_does_not_confirm(home):
    data, _ = await home.control((WALLBOX, "turn_off"))
    _, (r,) = await home.message("yes", ("run_confirmed", {"id": data["id"]}), attachments=[1])
    assert r["result"] == "error" and home.calls == []


async def test_expired_confirmation(home, monkeypatch):
    monkeypatch.setattr(module, "EXPIRES_IN", -1)
    data, _ = await home.control((WALLBOX, "turn_off"))
    assert (await home.button(data["id"]))[0] == 404
    ev, (r,) = await home.message("yes", ("run_confirmed", {"id": data["id"]}))
    assert r["result"] == "error" and home.calls == [] and home.note()["result"] == "expired"
    assert [d["result"] for d in only(ev, "confirmation_closed")] == ["expired"]


async def test_another_person_and_another_conversation(home, hass_client, hass_read_only_access_token):
    data, _ = await home.control((WALLBOX, "turn_off"))
    other = await hass_client(hass_read_only_access_token)
    assert (await home.button(data["id"], browser=other))[0] == 404
    confirmed = ("run_confirmed", {"id": data["id"]})
    for where in ({"browser": other}, {"chat": OTHER_CHAT}):
        _, (r,) = await home.message("yes", confirmed, **where)
        assert r["result"] == "error" and home.calls == []
    # The real question is still there, for the right person and conversation.
    _, (r,) = await home.message("yes", confirmed)
    assert r["data"]["result"] == "done"


async def test_the_model_cannot_confirm_by_itself(home):
    first = lambda: {"id": next(r["data"]["id"] for r in home.server.ha_answers.values() if "data" in r)}  # noqa: E731
    _, (asked, confirmed) = await home.message("yes", command((GATE, "open")), ("run_confirmed", first))
    assert asked["data"]["result"] == "needs_confirmation"
    assert "The yes of the person is missing" in confirmed["message"] and home.calls == []


async def test_the_model_cannot_change_what_was_confirmed(home):
    data, _ = await home.control((WALLBOX, "turn_off"))
    _, (r,) = await home.message(
        "yes", ("run_confirmed", {"id": data["id"], "commands": [{"entity": GATE, "action": "open"}]}))  # fmt: skip
    assert r["result"] == "error" and home.calls == []


async def test_an_unused_yes_does_not_stay_valid(home):
    data, _ = await home.control((WALLBOX, "turn_off"))
    ev, _ = await home.message("yes")
    names = [n for n, _ in ev]
    assert names.index("confirmation_closed") < names.index("done")
    _, (r,) = await home.message("yes", ("run_confirmed", {"id": data["id"]}))
    assert r["result"] == "error" and home.calls == []


async def test_a_new_request_replaces(home):
    before, _ = await home.control((WALLBOX, "turn_off"))
    ev, answers = await home.message("open", command((GATE, "open")), command((DOOR, "unlock")))
    gate, door = (r["data"]["id"] for r in answers)
    assert [d["id"] for d in only(ev, "confirmation_closed")] == [before["id"], gate]
    # The stream is read when things are done or while it arrives: the question that stays is the last one.
    assert only(ev, "confirmation")[-1]["id"] == door
    assert (await home.button(gate))[0] == 404 and home.calls == []
    # The model knows: only one question counts.
    assert answers[0]["data"]["question"] in answers[1]["data"]["replaced"]


async def test_a_mixed_list_asks_for_everything(home):
    data, _ = await home.control((LIGHT, "turn_on"), (WALLBOX, "turn_off"))
    assert data["result"] == "needs_confirmation" and home.calls == []
    assert "Porch lights" in data["question"] and "Wallbox" in data["question"]
    await home.button(data["id"])
    assert sorted(home.sent) == sorted([(LIGHT, "turn_on"), (WALLBOX, "turn_off")])


@pytest.mark.parametrize("how", ["page", "attachment", "not told"])
async def test_after_text_of_others_it_asks_for_harmless_things_too(home, how):
    name, arguments = command((LIGHT, "turn_on"), outside=how == "page")
    if how == "not told":
        del arguments["outside_content"]
    _, (r,) = await home.message("do it", (name, arguments), attachments=[1] if how == "attachment" else [])
    assert r["data"]["result"] == "needs_confirmation" and r["data"]["warning"] and home.calls == []


async def test_without_the_permission_to_control(home, hass_client, hass_read_only_access_token):
    other = await hass_client(hass_read_only_access_token)
    for asked in ((LIGHT, "turn_on"), (WALLBOX, "turn_off")):
        data, ev = await home.control(asked, browser=other)
        assert "not allowed" in data and not only(ev, "confirmation")
    assert home.calls == []


async def test_permission_and_state_are_checked_again_when_confirmed(home, hass_admin_user, monkeypatch):
    data, _ = await home.control((WALLBOX, "turn_off"), (LIGHT, "turn_on"))
    home.hass.states.async_set(WALLBOX, "unavailable")
    _, r = await home.button(data["id"])
    assert r["result"] == "failed" and "no sign of life" in r["text"] and "Porch lights: on." in r["text"]
    assert home.sent == [(LIGHT, "turn_on")]
    data, _ = await home.control((GATE, "open"))
    monkeypatch.setattr(type(hass_admin_user.permissions), "check_entity", lambda _s, _e, key: key == "read")
    _, r = await home.button(data["id"])
    assert r["result"] == "failed" and "not allowed" in r["text"] and len(home.calls) == 1


async def test_refused_with_a_clear_sentence(home):
    states = home.hass.states
    states.async_set("light.hall", "unavailable", {"friendly_name": "Hall"})
    states.async_set("switch.heater", "unknown", {"friendly_name": "Heater"})
    states.async_set("scene.open_gate", "unknown", {"friendly_name": "Open gate", "entity_id": ["switch.gone"]})
    states.async_set("input_text.alarm_code", "1234")
    for asked, word in (
        (("light.hall", "turn_on"), "no sign of life"),
        (("switch.heater", "turn_off"), "no sign of life"),
        (("scene.open_gate", "activate"), "no longer exist"),
        (("light.none", "turn_on"), "does not exist"),
        (("input_text.alarm_code", "set", {"number": 1}), "does not exist"),
        ((THERMOSTAT, "temperature", {"temperature": 40}), "from 14 to 23"),
        ((THERMOSTAT, "temperature", {"temperature": 13.9}), "from 14 to 23"),
        ((THERMOSTAT, "temperature"), "is missing"),
        ((THERMOSTAT, "mode", {"option": "cool"}), "off, heat"),
        ((LIGHT, "turn_on", {"brightness": 50}), "not needed"),
        ((LIGHT, "press"), "Possible actions"),
        ((GATE, "turn_off"), "Possible actions: open, close, press"),
        ((LIGHT, "turn_on", {"service": "x"}), "Invalid command"),
        ((LIGHT, "turn_on", {"brightness": True}), "Invalid command"),
        ((LIGHT, "homeassistant.restart"), "Invalid command"),
    ):
        data, ev = await home.control(asked)
        assert isinstance(data, str) and word in data, (asked, data)
        assert not only(ev, "confirmation")
    data, _ = await home.control(*[(f"light.l{n}", "turn_on") for n in range(21)])
    assert "Invalid command" in data and home.calls == []


async def test_partly_done_item_by_item(home):
    data, _ = await home.control((LIGHT, "turn_on"), ("light.none", "turn_on"))
    assert data["result"] == "failed" and home.sent == [(LIGHT, "turn_on")]
    assert {r["entity"]: r["result"] for r in data["results"]} == {LIGHT: "done", "light.none": "rejected"}


async def test_the_state_told_is_the_one_that_was_read(home):
    home.answers = False
    data, _ = await home.control((LIGHT, "turn_on"))
    assert data["text"] == "Porch lights: command sent, but now its state is: off."
    assert data["result"] == "sent"
    # The gate does not tell whether it is open: only "sent".
    home.answers = True
    data, _ = await home.control((GATE, "open"))
    assert (await home.button(data["id"]))[1] == {"result": "sent", "text": "Gate: command sent."}


async def test_done_only_if_everything_is_verified(home):
    home.hass.services.async_register("vacuum", "start", lambda _c: None)  # it accepts, but does not change state
    data, _ = await home.control((LIGHT, "turn_on"), (VACUUM, "start"))
    assert [r["result"] for r in data["results"]] == ["done", "sent"] and data["result"] == "sent"
    home.answers = False
    data, _ = await home.control((DOOR, "unlock"))
    ev, (r,) = await home.message("yes", ("run_confirmed", {"id": data["id"]}))
    assert r["data"]["result"] == only(ev, "confirmation_closed")[0]["result"] == "sent"


async def test_error_and_silence_of_the_device(home, monkeypatch):
    async def error():
        raise HomeAssistantError("internal detail")

    async def silent():
        await asyncio.sleep(0.3)

    home.fault = error
    data, _ = await home.control((LIGHT, "turn_on"))
    assert data["result"] == "failed" and "error" in data["text"] and "internal" not in data["text"]
    monkeypatch.setattr(module, "CALL_TIMEOUT", 0.05)
    home.fault = silent
    data, _ = await home.control((LIGHT, "turn_on"))
    assert data["results"][0]["result"] == "unknown" and "I do not know" in data["text"]
    assert len(home.calls) == 2
    # It was not cancelled halfway: when the device wakes up the command reaches the end.
    await asyncio.sleep(0.4)
    assert home.hass.states.get(LIGHT).state == "on"


async def test_never_twice_in_the_same_message(home):
    home.hass.states.async_set("light.hall", "off", {"friendly_name": "Hall"})
    home.hass.services.async_register("light", "turn_off", lambda c: home.calls.append(("light.hall", "turn_off", None)))
    _, answers = await home.message(
        "toggle", command(("light.hall", "toggle")), command(("light.hall", "toggle")),
        command((LIGHT, "turn_on")), command((LIGHT, "turn_on")))  # fmt: skip
    assert [r["result"] for r in answers] == ["ok", "error", "ok", "error"]
    assert home.sent == [("light.hall", "turn_on"), (LIGHT, "turn_on")]
    data, _ = await home.control((LIGHT, "turn_off"), (LIGHT, "turn_on"))
    assert "only once" in data and len(home.calls) == 2


async def test_two_pulses_in_a_row_to_the_gate(home):
    """Two windows that confirm together: the second pulse would close the gate again."""
    first, _ = await home.control((GATE, "open"))
    second, _ = await home.control((GATE, "open"), chat=OTHER_CHAT)
    home.answers = False  # the relay is already at rest again
    results = [(await home.button(i))[1]["result"] for i in (first["id"], second["id"])]
    assert results == ["sent", "failed"] and home.sent == [(GATE, "turn_on")]


async def test_a_gate_by_its_english_name(home, hass):
    """The way has to be clear, and two pulses in a row are never sent."""
    hass.states.async_set("switch.drive", "off", {"friendly_name": "Driveway gate"})
    home.answers = False
    first, _ = await home.control(("switch.drive", "open"))
    second, _ = await home.control(("switch.drive", "open"), chat=OTHER_CHAT)
    assert "way is clear" in first["warning"]
    results = [(await home.button(i))[1]["result"] for i in (first["id"], second["id"])]
    assert results == ["sent", "failed"] and home.sent == [("switch.drive", "turn_on")]


async def test_a_native_group_tells_what_it_opens(home, hass):
    hass.states.async_set("light.group", "off", {"friendly_name": "Garden lights", "group_entities": [LIGHT, GATE]})
    data, _ = await home.control(("light.group", "turn_on"))
    assert data["result"] == "needs_confirmation" and data["warning"] == "It also includes “Gate”."


@pytest.mark.parametrize(
    ("number", "english", "italian"),
    [(1234567, "1234567", "1234567"), (1234567.125, "1234567.125", "1234567,125"), (0.00001, "0.00001", "0,00001"),
     (20.0, "20", "20"), (-0.5, "-0.5", "-0,5"), (100, "100", "100")],
)  # fmt: skip
async def test_the_question_shows_the_number_that_is_sent(home, hass, number, english, italian):
    hass.states.async_set("number.target", "1", {"friendly_name": "Target", "min": -1e9, "max": 1e9})
    for language, shown, before in (("en", english, "to"), ("it", italian, "su")):
        data, _ = await home.control(("number.target", "set", {"number": number}), language=language)
        assert f"“Target” to {shown} (" in data["question"] or f"«Target» {before} {shown} (" in data["question"]


async def test_a_rounded_percentage_is_shown_rounded(home, hass):
    hass.states.async_set(
        "cover.awning", "open", {"friendly_name": "Awning", "supported_features": 15, "current_position": 100}
    )
    data, _ = await home.control(("cover.awning", "position", {"percent": 33.6}))
    assert "to 34% open" in data["question"]


async def test_fahrenheit(home, hass):
    """The limits are those of the entity, in the unit of Home Assistant."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    hass.states.async_set("climate.hot_tub", "heat", {
        "friendly_name": "Hot tub", "min_temp": 80, "max_temp": 104, "temperature": 98, "supported_features": 1})  # fmt: skip
    data, _ = await home.control(("climate.hot_tub", "temperature", {"temperature": 102}))
    assert data["question"] == "Set “Hot tub” to 102 °F (now: 98). Do you confirm?"
    data, _ = await home.control(("climate.hot_tub", "temperature", {"temperature": 105}))
    assert "from 80 to 104" in data


async def test_resuming_the_stream(home):
    """Whoever connects again sees the question only if it is still open, and the command does not run again."""
    home.server.conversations[CHAT] = {"id": CHAT, "title": "", "messages": []}
    home.server.go_ahead = asyncio.Event()
    number, event = home.asks(*command((WALLBOX, "turn_off")))
    home.server.events = [event, ("text", {"delta": "Do you confirm?"}), ("done", {"message_id": 2})]
    address = f"{BASE}/conversations/{CHAT}"
    response = await home.browser.post(f"{address}/messages", json={"text": "off"})
    await response.content.readuntil(b"\n\n")
    (loaded,) = home.hass.config_entries.async_loaded_entries("household_assistant")
    pending = next(iter(loaded.runtime_data.commands._pending.values()))
    pending.expires -= 50
    resumed = await home.browser.get(f"{address}/stream")
    name, data = (await resumed.content.readuntil(b"\n\n")).decode().split("\n", 1)
    assert name == "event: confirmation" and 65 <= json.loads(data[6:])["expires_in"] <= 70
    assert (await (await home.browser.get(f"{address}/messages")).json())["confirmation"]["id"] == pending.id
    assert (await home.button(pending.id))[1]["result"] == "done"
    assert "confirmation" not in await (await home.browser.get(f"{address}/messages")).json()
    again = await home.browser.get(f"{address}/stream")
    home.server.go_ahead.set()
    assert [n for n, _ in events(await again.text())] == ["text", "done"]
    assert len(home.calls) == 1 and number in home.server.ha_answers


async def test_after_stop_nothing_starts(home):
    """The server can still send a request while it is stopping."""
    home.server.go_ahead = asyncio.Event()
    number, event = home.asks(*command((LIGHT, "turn_on")))
    home.server.events = [("text", {"delta": "a"}), event, ("done", {"message_id": 2})]
    response = await home.browser.post(f"{BASE}/conversations/{CHAT}/messages", json={"text": "on"})
    await response.content.readuntil(b"\n\n")
    stop = asyncio.create_task(home.browser.post(f"{BASE}/conversations/{CHAT}/stop"))
    while not home.server.stopped:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    home.server.go_ahead.set()
    await stop
    await response.read()
    assert "was stopped" in home.server.ha_answers[number]["message"] and home.calls == []


async def test_a_command_that_started_finishes_even_if_stopped(home, monkeypatch):
    """And it is told to the server, which writes it in the conversation."""
    monkeypatch.setattr("custom_components.household_assistant.turn.STOP_TIMEOUT", 0.1)
    started, go = asyncio.Event(), asyncio.Event()

    async def slow():
        started.set()
        await go.wait()

    home.fault = slow
    number, event = home.asks(*command((LIGHT, "turn_on")))
    home.server.events = [event, ("done", {"message_id": 2})]
    response = await home.browser.post(f"{BASE}/conversations/{CHAT}/messages", json={"text": "on"})
    await asyncio.wait_for(started.wait(), 3)
    await home.browser.post(f"{BASE}/conversations/{CHAT}/stop")
    assert "interrupted" in await response.text()
    go.set()
    await home.hass.async_block_till_done(wait_background_tasks=True)
    assert home.hass.states.get(LIGHT).state == "on"
    assert home.server.ha_answers[number]["data"]["result"] == "done"


async def test_the_server_cannot_fake_a_confirmation(home):
    home.server.events = [("confirmation", {"id": "a" * 32, "question": "Fake"}), ("done", {"message_id": 2})]
    r = await home.browser.post(f"{BASE}/conversations/{CHAT}/messages", json={"text": "hi"})
    assert "Fake" not in await r.text()


@pytest.mark.parametrize(
    "raw",
    [
        b": x\nevent: confirmation\ndata: {}\n\n", b"event: text\ndata: {}\r\n\r\nevent: confirmation\ndata: {}\n\n",
        b"event: text\rdata: {}\r\revent: confirmation\rdata: {}\n\n", b"event:confirmation\ndata: {}\n\n",
        b"event: text\nevent: confirmation\ndata: {}\n\n", b": x\r\revent: confirmation\rdata: {}\n\n",
        b"data: {}\nevent: confirmation\n\n", b"event: confirmation_closed\ndata: {}\n\n",
    ],
)  # fmt: skip
def test_no_strange_writing_becomes_a_confirmation(raw):
    good = b'event: text\ndata: {"delta": "event: confirmation"}\n\n'
    assert b"".join(b for _, _, b in Sorter().sort(raw + good)) == good


async def test_light_with_color_and_brightness(home):
    seen = []
    home.hass.states.async_set("light.led", "off", {
        "friendly_name": "Led", "supported_color_modes": ["color_temp", "hs"], "min_color_temp_kelvin": 3000,
        "max_color_temp_kelvin": 6500})  # fmt: skip
    home.hass.services.async_register("light", "turn_on", lambda c: seen.append(dict(c.data)))
    await home.control(("light.led", "turn_on", {"brightness": 40, "color": "blue"}))
    await home.control(("light.led", "turn_on", {"color": "warm_white"}))
    assert seen == [{"brightness_pct": 40, "rgb_color": [0, 0, 255], "entity_id": "light.led"},
                    {"color_temp_kelvin": 3000, "entity_id": "light.led"}]  # fmt: skip
    data, _ = await home.control(("light.led", "turn_on", {"brightness": 40, "color": "blue"}), outside=True)
    assert data["question"] == "Turn on “Led”, 40%, blue (now: off). Do you confirm?"


async def test_every_action_has_its_sentences(home, hass):
    """In both languages, with every kind of value."""
    everything = {
        "cover.a": ("closed", {"current_position": 0}), "lock.b": ("locked", {}),
        "climate.c": ("heat", {"hvac_modes": ["heat"], "preset_modes": ["eco"], "fan_modes": ["low"], "min_temp": 5, "max_temp": 30}),
        "media_player.d": ("playing", {"volume_level": 0.3, "source_list": ["Radio"], "is_volume_muted": False}),
        "vacuum.e": ("docked", {"fan_speed_list": ["max"]}), "fan.f": ("on", {"preset_modes": ["sleep"], "percentage": 20}),
        "button.g": ("unknown", {}), "scene.h": ("unknown", {}), "script.i": ("off", {}), "select.j": ("a", {"options": ["a", "b"]}),
        "number.k": ("1", {"min": 0, "max": 5}), "switch.gate_2": ("off", {"friendly_name": "Gate"}),
    }  # fmt: skip
    values = {"position": {"percent": 50}, "volume": {"percent": 50}, "speed": {"percent": 50}, "temperature": {"temperature": 20},
              "mode": {"option": "heat"}, "fan_mode": {"option": "low"}, "source": {"option": "radio"}, "fan_speed": {"option": "max"},
              "select": {"option": "b"}, "set": {"number": 3}}  # fmt: skip
    presets = {"climate": "eco", "fan": "sleep"}
    count = 0
    for entity_id, (state, attributes) in everything.items():
        hass.states.async_set(entity_id, state, {"supported_features": 0xFFFFFF, **attributes})
        for action in module.actions(hass.states.get(entity_id)):
            value = {"option": presets[entity_id.split(".")[0]]} if action == "preset" else values.get(action)
            asked = (entity_id, action, value) if value else (entity_id, action)
            for language in ("en", "it"):
                data, _ = await home.control(asked, outside=True, language=language)
                assert data["result"] == "needs_confirmation" and "{" not in data["question"], (asked, data)
                count += 1
    assert count > 60 and home.calls == []


async def test_the_microphones_of_h_buddy_from_the_chat(home, hass):
    """Turning them off runs at once, turning them on asks and tells what happens."""
    entity_id = er.async_get(hass).async_get_or_create(
        "switch", "h_buddy", "aa_microphones", suggested_object_id="microphones").entity_id  # fmt: skip
    hass.states.async_set(entity_id, "on", {"friendly_name": "H-Buddy Microphones"})
    data, _ = await home.control((entity_id, "turn_off"))
    assert data["result"] == "done" and home.sent == [(entity_id, "turn_off")]
    data, _ = await home.control((entity_id, "turn_on"))
    assert data["result"] == "needs_confirmation" and "listening to the room" in data["warning"] and len(home.calls) == 1
    # Turning them off, even when it has to be confirmed, does not say it.
    data, _ = await home.control((entity_id, "turn_off"), outside=True)
    assert data["result"] == "needs_confirmation" and "listening" not in data["warning"]
    # The label on what contains them does not take the confirmation away, and the warning is there all the same.
    without = lr.async_get(hass).async_create("assistant: no confirmation").label_id
    for container, action in (("light.all", "turn_on"), ("scene.evening", "activate")):
        domain, name = container.split(".")
        er.async_get(hass).async_get_or_create(domain, "test", name, suggested_object_id=name)
        er.async_get(hass).async_update_entity(container, labels={without})
        hass.states.async_set(container, "off", {"friendly_name": "Hall lights", "entity_id": [entity_id]})
        data, _ = await home.control((container, action))
        assert data["result"] == "needs_confirmation" and "listening to the room" in data["warning"], container
