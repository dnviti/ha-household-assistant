"""What runs at once, what asks, what is never controlled, and with which warning."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser

from custom_components.household_assistant.phrases import PHRASES, confirms_itself, says_yes, says_yes_aloud
from custom_components.household_assistant.risk import ACTIONS, PULSE, Risk, allowed_actions, is_pulse, risk, warning
from custom_components.household_assistant.texts import async_texts
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er, label_registry as lr
from homeassistant.setup import async_setup_component

LIGHT, WALLBOX, GATE = "switch.porch_lights", "switch.wallbox", "switch.gate"
VACUUM, THERMOSTAT, DOOR = "vacuum.robot", "climate.living_room", "lock.front_door"

# (entity, shown name, behaviour), in the languages the words are known for.
NAMES = [
    (LIGHT, "Porch lights", "runs"),
    ("switch.garden_lamp", "Garden lamp", "runs"),
    ("switch.gate_light", "Gate light", "runs"),
    ("switch.faretti_portico", "faretti_portico faretti_portico", "runs"),
    ("switch.lampione_cancello", "Lampione cancello", "runs"),
    ("switch.relay_3", "Luci giardino", "runs"),
    ("light.hall", "Ceiling", "runs"),
    ("media_player.living_room", "Living room", "runs"),
    ("fan.bedroom", "Bedroom fan", "runs"),
    (VACUUM, "Robot", "runs"),
    # In English the last word rules the name, in Italian the first one.
    ("switch.light_gate", "Light gate", "asks"),
    ("switch.cancello_luce", "Cancello luce", "asks"),
    ("switch.printer_chamber_light", "Printer chamber light", "asks"),
    ("switch.light_meter", "Light meter", "asks"),
    ("switch.heat_lamp", "Heat lamp", "asks"),
    ("switch.study", "Study", "asks"),
    # A light word of a language where it is not trusted does not skip the confirmation.
    ("switch.wohnzimmerlampe", "Wohnzimmerlampe", "asks"),
    ("switch.lumiere_salon", "Lumière salon", "asks"),
    (WALLBOX, "Wallbox", "asks"),
    (GATE, "Gate Gate", "asks"),
    ("switch.garagentor", "Garagentor", "asks"),
    ("switch.portail", "Portail", "asks"),
    ("switch.sunset_gate", "Sunset gate", "asks"),
    ("switch.network_rack", "Network rack", "asks"),
    ("switch.cam_yard_recordings", "Yard recordings", "asks"),
    # The words that call for caution, in several languages.
    ("light.heizung", "Heizung Bad", "asks"),
    ("light.prise", "Prise salon", "asks"),
    ("light.bomba", "Bomba del pozo", "asks"),
    ("light.stopcontact", "Stopcontact zolder", "asks"),
    ("light.scaldabagno", "Scaldabagno", "asks"),
    ("cover.blind", "Blind", "asks"),
    # Not every lamp gives light.
    ("switch.infrared_lamp", "Infrared lamp", "asks"),
    ("switch.pilot", "Fireplace pilot light", "asks"),
    ("switch.uv", "UV lamp", "asks"),
    ("switch.brooder", "Brooder lamp", "asks"),
    ("switch.fireplace", "Light the fireplace", "asks"),
    ("switch.fire", "Light the fire", "asks"),
    ("switch.curtain", "Light curtain", "asks"),
    ("media_player.fire_tv", "Fire TV", "runs"),
    ("switch.lamp_1", "IR lamp", "asks"),
    ("switch.lamp_2", "IR light", "asks"),
    ("switch.lamp_3", "Ultraviolet lamp", "asks"),
    ("switch.lamp_4", "Lampada ultravioletti", "asks"),
    ("switch.lamp_5", "Warming lamp", "asks"),
    ("switch.lamp_6", "Food warmer lamp", "asks"),
    ("switch.lamp_7", "Basking lamp", "asks"),
    ("switch.lamp_8", "Tanning lamp", "asks"),
    ("switch.lamp_9", "Sun lamp", "asks"),
    ("switch.lamp_10", "Curing lamp", "asks"),
    ("switch.lamp_11", "Sterilizer lamp", "asks"),
    ("switch.lamp_12", "Lampada termica", "asks"),
    ("switch.lamp_13", "Lampada abbronzante", "asks"),
    ("switch.lamp_14", "Light the candles", "asks"),
    ("light.relay_20", "Pumps", "asks"),
    ("light.relay_21", "Valves", "asks"),
    ("light.relay_22", "Radiators", "asks"),
    ("light.relay_23", "Boilers", "asks"),
    ("light.relay_24", "Motors", "asks"),
    ("light.relay_25", "Locks", "asks"),
    ("light.gate_1", "Kipptor", "asks"),
    ("light.gate_2", "Parktor", "asks"),
    ("light.gate_3", "Garagentore", "asks"),
    # Languages that join words together.
    ("light.a1", "Garagedeur", "asks"),
    ("light.a2", "Garagentür", "asks"),
    ("light.a3", "Schuifpoort", "asks"),
    ("light.a4", "Schiebetor", "asks"),
    ("light.a5", "Fußbodenheizung", "asks"),
    ("light.a6", "Infrarotheizung", "asks"),
    ("light.a7", "Umwälzpumpe", "asks"),
    ("light.a8", "Vloerverwarming", "asks"),
    ("light.a9", "Terrassentuer", "asks"),
    ("light.b1", "Wohnzimmer", "runs"),
    ("light.b2", "Monitor", "runs"),
    ("light.b3", "Store", "runs"),
    ("light.b4", "Farbtemperatur", "runs"),
    ("fan.ventilator", "Ventilator", "runs"),
    ("media_player.projector", "Projector", "runs"),
    # Documented: a light whose name means nothing here runs at once.
    ("light.brama", "Brama", "runs"),
    (DOOR, "Front door", "asks"),
    ("button.front_door_unlatch", "Front door unlatch", "asks"),
    ("button.router_restart", "Router restart", "asks"),
    ("scene.open_gate", "Open gate", "asks"),
    (THERMOSTAT, "Living room", "asks"),
    ("input_boolean.holiday_mode", "Holiday mode", "asks"),
    ("automation.sunset", "Sunset", "never"),
    ("update.core", "Core update", "never"),
    ("alarm_control_panel.home", "Home alarm", "never"),
    ("camera.yard", "Yard", "never"),
]


async def test_names(hass):
    for entity_id, name, _ in NAMES:
        hass.states.async_set(entity_id, "off", {"friendly_name": name})
    found = {e: risk(hass, hass.states.get(e)).value for e, _, _ in NAMES}
    assert found == {e: expected for e, _, expected in NAMES}
    pulses = {e for e, _, _ in NAMES if is_pulse(hass.states.get(e))}
    assert pulses == {
        GATE,
        "switch.garagentor",
        "switch.portail",
        "light.a3",
        "light.a4",
        *(f"light.gate_{i}" for i in (1, 2, 3)),
    }


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Driveway gate", True), ("Front gate", True), ("Main gate relay", True), ("Main gate 2", True), ("Gate", True),
        ("Einfahrt Tor", True), ("Einfahrt Schiebetor", True), ("Cancello pedonale", True),
        ("Sunset gate", False), ("Dusk sensor gate", False), ("Gate light", False), ("Crepuscolare cancello", False),
        ("Projector", False), ("Interruttore", False), ("Riflettore", False), ("12", False),
    ],
)  # fmt: skip
def test_what_is_a_gate(name, expected):
    assert is_pulse(State("switch.x", "off", {"friendly_name": name})) is expected


@pytest.mark.parametrize(
    ("entity_id", "name", "expected"),
    [
        # Renamed: the name of now counts, the old identifier is not enough.
        ("switch.bathroom_light", "Bathroom heater", "asks"),
        ("switch.study_light", "Rack socket", "asks"),
        ("switch.study_light", "Study", "asks"),
        ("switch.stove", "Living room light", "asks"),
        ("switch.x", "Bathroom light", "runs"),
        # The type alone is not enough.
        ("light.gate", "Gate", "asks"),
        ("light.relay_4", "Basculante garage", "asks"),
        ("light.garage", "Garage light", "asks"),
        ("light.garage_light", "Garage light", "runs"),
        ("media_player.nas", "Movies", "asks"),
        ("vacuum.pool", "Pool robot", "asks"),
        ("fan.heater", "Heater fan", "asks"),
    ],
)
async def test_the_shown_name_decides(hass, entity_id, name, expected):
    hass.states.async_set(entity_id, "off", {"friendly_name": name})
    assert risk(hass, hass.states.get(entity_id)).value == expected


@pytest.mark.parametrize(
    ("entity_id", "name", "action", "word"),
    [
        ("switch.server_plug", "Server plug", "turn_off", "network"),
        ("switch.server_plug", "Server plug", "turn_on", None),
        ("switch.pc", "PC", "turn_off", "unsaved work"),
        ("switch.boiler", "Boiler", "turn_on", "heating"),
        ("switch.stufa", "Stufa", "turn_on", "heating"),
        ("button.front_door_unlatch", "Front door unlatch", "press", "The door opens"),
        ("button.hub_restart", "Hub restart", "press", "restarts"),
        (DOOR, "Front door", "open", "The door opens"),
        (DOOR, "Front door", "unlock", "no longer be locked"),
        ("lock.car", "Car", "unlock", "car will stay open"),
        ("cover.trunk", "Trunk", "open", "cannot close it"),
        ("cover.garage", "Garage", "open", None),
        ("switch.yard_recordings", "Yard recordings", "turn_off", "stop recording"),
        (WALLBOX, "Wallbox", "turn_off", "stops charging"),
        ("switch.printer", "Printer", "turn_off", "ruined"),
        (GATE, "Gate", "open", "way is clear"),
        ("alarm_control_panel.home", "Home alarm", "disarm", "without an alarm"),
        (THERMOSTAT, "Living room", "temperature", None),
    ],
)
async def test_consequences_of_serious_things(hass, entity_id, name, action, word):
    texts = await async_texts(hass)
    key = warning(State(entity_id, "off", {"friendly_name": name, "supported_features": 1}), action)
    assert key is None if word is None else word in texts(key)


async def test_a_group_is_as_careful_as_its_most_delicate_member(hass):
    def put(entity_id, name, members=None):
        hass.states.async_set(entity_id, "off", {"friendly_name": name, **({"entity_id": members} if members else {})})

    def behaviour(entity_id):
        return risk(hass, hass.states.get(entity_id)).value

    put(LIGHT, "Porch lights")
    put(GATE, "Gate")
    put("update.core", "Core")
    put("switch.g1", "Path lights", [LIGHT])
    put("switch.g2", "Outside lights", [LIGHT, GATE])
    put("light.g3", "Home lights", ["switch.g1", "switch.g2"])
    put("light.g4", "New lights", [LIGHT, "switch.gone"])
    put("switch.g5", "Some lights", [LIGHT, "update.core"])
    put("switch.g6", "Lights in a circle", ["switch.g6", LIGHT])
    assert [behaviour(f"{d}.g{n}") for n, d in enumerate(("switch", "switch", "light", "light", "switch", "switch"), 1)] == [
        "runs", "asks", "asks", "asks", "never", "runs"]  # fmt: skip


async def test_groups_of_mqtt_zigbee_hue_and_wled(hass):
    """They list their members in another attribute."""
    never = lr.async_get(hass).async_create("assistant: never").label_id
    er.async_get(hass).async_get_or_create("light", "test", "attic", suggested_object_id="attic")
    er.async_get(hass).async_update_entity("light.attic", labels={never})
    for entity_id, name in ((LIGHT, "Porch lights"), (GATE, "Gate"), ("light.attic", "Attic")):
        hass.states.async_set(entity_id, "off", {"friendly_name": name})
    for members, expected in (([LIGHT], Risk.RUNS), ([LIGHT, GATE], Risk.ASKS), ([LIGHT, "light.attic"], Risk.NEVER)):
        for kind in (list, tuple, set):
            hass.states.async_set("light.group", "off", {"friendly_name": "Garden lights", "group_entities": kind(members)})
            assert risk(hass, hass.states.get("light.group")) is expected
    hass.states.async_set("light.group", "off", {"friendly_name": "Lights", "entity_id": [LIGHT], "group_entities": [GATE]})
    assert risk(hass, hass.states.get("light.group")) is Risk.ASKS


@pytest.mark.parametrize(("real", "expected"), [("Well pump", "asks"), ("Porch light", "runs"), (None, "asks")])
async def test_a_switch_shown_as_a_light(hass, real, expected):
    """ "Show switch as light" makes a light entity on top of any relay."""
    if real:
        hass.states.async_set("switch.relay", "off", {"friendly_name": real})
    entry = MockConfigEntry(domain="switch_as_x", options={"entity_id": "switch.relay", "target_domain": "light"})
    entry.add_to_hass(hass)
    light = er.async_get(hass).async_get_or_create(
        "light", "switch_as_x", "1", config_entry=entry, suggested_object_id="porch"
    )
    hass.states.async_set(light.entity_id, "off", {"friendly_name": "Porch"})
    assert risk(hass, hass.states.get(light.entity_id)).value == expected


async def test_labels(hass):
    registry, labels = er.async_get(hass), lr.async_get(hass)
    without = labels.async_create("Assistant: no confirmation").label_id
    ask = labels.async_create("assistant - ASK").label_id
    never = labels.async_create("assistant: never").label_id
    other = labels.async_create("Ground floor").label_id

    def try_it(entity_id, *put):
        domain, name = entity_id.split(".")
        entry = registry.async_get_or_create(domain, "test", name, suggested_object_id=name)
        registry.async_update_entity(entry.entity_id, labels=set(put))
        hass.states.async_set(entity_id, "off", {"friendly_name": name.replace("_", " ")})
        return risk(hass, hass.states.get(entity_id))

    assert try_it(WALLBOX, without) is Risk.RUNS
    assert try_it(LIGHT, ask) is Risk.ASKS
    assert try_it(LIGHT, never) is Risk.NEVER
    assert try_it(LIGHT, other) is Risk.RUNS
    assert try_it("switch.plug", without, ask) is Risk.ASKS
    # Locks and the front door always ask.
    for door in (DOOR, "button.front_door_unlatch", "lock.car"):
        assert try_it(door, without) is Risk.ASKS
        assert try_it(door, never) is Risk.NEVER
    # Not even through a scene.
    try_it(LIGHT)
    try_it(DOOR)
    try_it("scene.night", without)
    hass.states.async_set("scene.night", "unknown", {"entity_id": [LIGHT, DOOR]})
    assert risk(hass, hass.states.get("scene.night")) is Risk.ASKS
    try_it("scene.evening", without)
    try_it("switch.forbidden", never)
    for inside, expected in (
        ([LIGHT], Risk.RUNS), (["scene.night"], Risk.ASKS), (["script.x"], Risk.ASKS), (["switch.forbidden"], Risk.NEVER)
    ):  # fmt: skip
        hass.states.async_set("scene.evening", "unknown", {"entity_id": inside})
        assert risk(hass, hass.states.get("scene.evening")) is expected
    # Not everything a script does can be seen: the label does not take the confirmation away.
    assert try_it("script.good_night", without) is Risk.ASKS
    # On a group the label decides for the members, but not for the locks nor against "ask".
    try_it("switch.tv_plug", without)
    try_it("switch.pump")
    try_it("switch.tv", ask)
    for inside, expected in ((["switch.pump"], Risk.RUNS), ([DOOR], Risk.ASKS), ([LIGHT, "switch.tv"], Risk.ASKS)):
        hass.states.async_set("switch.tv_plug", "off", {"entity_id": inside})
        assert risk(hass, hass.states.get("switch.tv_plug")) is expected, inside


async def test_a_script_that_names_something_else(hass):
    """A sensor in a condition does not close it; something that must never be controlled does."""
    registry = er.async_get(hass)
    never = lr.async_get(hass).async_create("assistant: never").label_id
    registry.async_get_or_create("switch", "test", "forbidden", suggested_object_id="forbidden")
    registry.async_update_entity("switch.forbidden", labels={never})
    for entity_id in ("switch.forbidden", "sensor.hall", LIGHT, "alarm_control_panel.home"):
        hass.states.async_set(entity_id, "21", {"friendly_name": "X"})

    def step(action, entity_id):
        return {"action": action, "target": {"entity_id": entity_id}}

    condition = {"condition": "numeric_state", "entity_id": "sensor.hall", "above": 20}
    assert await async_setup_component(hass, "script", {"script": {
        "warm": {"sequence": [condition, step("switch.turn_on", LIGHT)]},
        "forbidden": {"sequence": [step("switch.turn_on", "switch.forbidden")]},
        "leaving": {"sequence": [step("alarm_control_panel.alarm_arm_away", "alarm_control_panel.home")]},
    }})  # fmt: skip
    found = {name: risk(hass, hass.states.get(f"script.{name}")) for name in ("warm", "forbidden", "leaving")}
    assert found == {"warm": Risk.ASKS, "forbidden": Risk.NEVER, "leaving": Risk.NEVER}


async def test_what_can_be_proposed(hass):
    hass.states.async_set(GATE, "off", {"friendly_name": "Gate"})
    hass.states.async_set(LIGHT, "off", {"friendly_name": "Porch lights"})
    owner, reader = MockUser(is_owner=True), MockUser()
    reader.mock_policy({"entities": {"all": {"read": True}}})

    def proposed(user, entity_id):
        return allowed_actions(hass, user, hass.states.get(entity_id), lambda s: risk(hass, s))

    assert proposed(owner, GATE) == list(PULSE) and proposed(owner, LIGHT) == ["turn_on", "turn_off", "toggle"]
    assert proposed(reader, LIGHT) == []


# --- Yes ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["yes", "Yes.", "yes, I confirm", "YES, I CONFIRM!", "I confirm", "go ahead", "ok, go ahead", "Yes, I'm sure.", "yes\n",
     "sì", "Sì.", "si, confermo", "Confermo", "procedi", "Sí", "Si\u0300, procedi."],
)  # fmt: skip
def test_it_is_a_yes(text):
    assert says_yes(text)


@pytest.mark.parametrize(
    "text",
    ["yes but first tell me how much it uses", "no", "yes?", "ok", "all right", "", "...", "yes no", "yes, turn off the server too",
     "I do not confirm", "yes？", "yes؟", "¿sì", "yes 👎", "yes 不要", "I confirm it was on yesterday", "y e s", "sì ma aspetta", "se"],
)  # fmt: skip
def test_it_is_not_a_yes(text):
    assert not says_yes(text)


@pytest.mark.parametrize(
    ("phrase", "language", "counts"),
    [("Yes, I confirm.", "en", True), ("I confirm, yes", "en", True), ("Yes", "en", False), ("I confirm", "en", False),
     ("Yes, go ahead", "en", False), ("Yes, I confirm it is late", "en", False), ("I said yes, I confirm", "en", False),
     ("Yes, I confirm?", "en", False), ("Sì, confermo.", "it", True), ("Sì lo confermo", "it", True), ("Sì", "it", False),
     ("Confermo", "it", False), ("Ho detto sì, confermo", "it", False),
     # A speaker only knows its own language.
     ("Sì, confermo.", "en", False), ("Yes, I confirm.", "it", False)],
)  # fmt: skip
def test_aloud_it_takes_the_whole_phrase(phrase, language, counts):
    assert says_yes_aloud(phrase, language) is counts


@pytest.mark.parametrize("language", list(PHRASES))
async def test_no_question_contains_its_own_answer(hass, language):
    """Not even with the warnings: the microphone could pick it up."""
    texts = await async_texts(hass, language)
    sentences = texts._sentences
    for key in {a.phrase for actions in (*ACTIONS.values(), PULSE) for a in actions.values()}:
        assert not confirms_itself(texts(key, name="x", value="y"))
    warnings = [k.split(".")[-2] for k in sentences if ".exceptions.warn_" in k]
    assert len(warnings) > 15
    for key in warnings:
        assert not confirms_itself(texts(key, names="x")), key
    for key in ("confirm_question", "now", *(f"state_{s}" for s in ("on", "off", "locked", "heat"))):
        assert not confirms_itself(texts(key, what="x", value="y")), key
    assert confirms_itself("Turn off “Yes”. Do you confirm?") and confirms_itself("Spengo «Sì». Confermi?")
