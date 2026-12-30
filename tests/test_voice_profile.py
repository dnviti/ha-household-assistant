"""What a speaker can read and control: everything that is exposed and allowed, and nothing else."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_risk import DOOR, GATE, LIGHT, NAMES, THERMOSTAT, WALLBOX

from custom_components.household_assistant.const import PERMISSIONS
from custom_components.household_assistant.home_data import Readings
from custom_components.household_assistant.risk import Risk, is_light_or_music, risk
from custom_components.household_assistant.voice_profile import Profile
from homeassistant.components.homeassistant.exposed_entities import async_set_assistant_option
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    floor_registry as fr,
    label_registry as lr,
)
from homeassistant.setup import async_setup_component

RUNS, ASKS, NEVER = Risk.RUNS, Risk.ASKS, Risk.NEVER


@pytest.fixture
def permissions():
    return set(PERMISSIONS)


@pytest.fixture
async def profile(hass, permissions):
    assert await async_setup_component(hass, "homeassistant", {})
    return Profile(hass, lambda: permissions)


def put(hass, which, name, state="off", exposed=True, **attributes):
    hass.states.async_set(which, state, {"friendly_name": name, **attributes})
    async_set_assistant_option(hass, "conversation", which, "should_expose", exposed)
    return hass.states.get(which)


def register(hass, entity_id, *labels, platform="test", **more):
    domain, name = entity_id.split(".")
    registry, every = er.async_get(hass), lr.async_get(hass)
    registry.async_get_or_create(domain, platform, name, suggested_object_id=name, **more)
    names = [f"assistant: {label}" for label in labels]
    ids = {(every.async_get_label_by_name(n) or every.async_create(n)).label_id for n in names}
    registry.async_update_entity(entity_id, labels=ids)


async def test_like_the_chat_for_the_names(hass, profile):
    """Door, gate, garage and locks included: same behaviour, same confirmations."""
    for entity_id, name, _ in NAMES:
        state = put(hass, entity_id, name)
        if state.domain in ("scene", "alarm_control_panel", "camera"):
            assert profile.risk(state) is ASKS  # what a scene holds is not known; the others only work aloud
        else:
            assert profile.risk(state) is risk(hass, state), entity_id


@pytest.mark.parametrize(
    "entity_id",
    ["alarm_control_panel.home", "camera.yard", "cover.garage", DOOR, GATE, "script.good_night", "cover.blind"],
)
async def test_delicate_things_ask(hass, profile, entity_id):
    state = put(hass, entity_id, entity_id.split(".")[1])
    assert profile.risk(state) is ASKS
    # In the chat the alarm and the cameras stay closed.
    only_aloud = entity_id.startswith(("alarm_control_panel.", "camera."))
    assert risk(hass, state) is (NEVER if only_aloud else ASKS)


async def test_only_what_is_exposed(hass, profile):
    assert profile.risk(put(hass, LIGHT, "Porch lights", exposed=False)) is NEVER
    assert profile.risk(put(hass, LIGHT, "Porch lights")) is RUNS
    profile.closed = True
    assert profile.risk(hass.states.get(LIGHT)) is NEVER and profile.permissions == []


async def test_labels(hass, profile):
    for entity_id, name, label, expected in (
        (LIGHT, "Porch lights", "ask", ASKS), (LIGHT, "Porch lights", "never", NEVER),
        (WALLBOX, "Wallbox", "no confirmation", RUNS), ("cover.awning", "Awning", "no confirmation", RUNS),
        # These always ask, as in the chat.
        (DOOR, "Front door", "no confirmation", ASKS), ("script.evening", "Evening", "no confirmation", ASKS),
        ("button.front_door_unlatch", "Front door unlatch", "no confirmation", ASKS),
    ):  # fmt: skip
        register(hass, entity_id, label)
        assert profile.risk(put(hass, entity_id, name, "on")) is expected, (entity_id, label)


async def test_what_contains_other_things_counts_as_the_riskiest(hass, profile):
    containers = ("light.g2", "scene.g2", "scene.empty")
    for entity_id in containers:
        register(hass, entity_id)
    put(hass, LIGHT, "Porch lights")
    put(hass, "switch.study", "Study light", exposed=False)
    put(hass, GATE, "Gate")
    register(hass, "switch.forbidden", "never")
    put(hass, "switch.forbidden", "Forbidden light")
    put(hass, "script.open_all", "Open all")
    cases = {
        "g1": ([LIGHT], RUNS), "g2": ([LIGHT, GATE], ASKS), "g3": (["light.g2"], ASKS),
        "g4": ([LIGHT, "switch.gone"], ASKS), "g5": ([LIGHT, "switch.study"], RUNS),
        "g6": ([LIGHT, "script.open_all"], ASKS), "g7": ([LIGHT, "switch.forbidden"], NEVER),
    }  # fmt: skip
    for name, (members, _) in cases.items():
        for domain in ("light", "scene"):
            put(hass, f"{domain}.{name}", "Home lights", entity_id=members)
    for domain in ("light", "scene"):
        found = {n: profile.risk(hass.states.get(f"{domain}.{n}")) for n in cases}
        assert found == {n: expected for n, (_, expected) in cases.items()}, domain
    # The label on the container does not cover what is inside.
    for entity_id in containers:
        register(hass, entity_id, "no confirmation")
    put(hass, "scene.empty", "Relax", "unknown")
    assert {profile.risk(hass.states.get(e)) for e in containers} == {ASKS}


async def test_native_groups(hass, profile, permissions, frigate):
    """Groups of MQTT, Zigbee, Hue and WLED: members, microphones and cameras are seen there too."""
    register(hass, "light.attic", "never")
    register(hass, "switch.microphones", platform="h_buddy")
    for entity_id, name in (
        (LIGHT, "Porch lights"), (GATE, "Gate"), ("light.attic", "Attic"), ("switch.microphones", "Microphones")
    ):  # fmt: skip
        put(hass, entity_id, name)
    for members, expected in (
        ([LIGHT], RUNS), ([LIGHT, GATE], ASKS), (["light.attic"], NEVER), (["switch.microphones"], NEVER)
    ):  # fmt: skip
        state = put(hass, "light.group", "Garden lights", group_entities=members)
        assert profile.risk(state) is expected, members
        assert is_light_or_music(hass, state) is (members in ([LIGHT], ["light.attic"]))
    state = put(hass, "light.group", "Garden lights", group_entities=["switch.drive"])
    assert profile.risk(state) is not NEVER
    permissions.discard("cameras")
    assert profile.risk(state) is NEVER


async def test_disguises(hass, profile):
    put(hass, GATE, "Gate")
    entry = MockConfigEntry(domain="switch_as_x", options={"entity_id": GATE, "target_domain": "light"})
    entry.add_to_hass(hass)
    register(hass, "light.porch", platform="switch_as_x", config_entry=entry)
    assert profile.risk(put(hass, "light.porch", "Porch light")) is ASKS
    register(hass, "light.hall", platform="template")
    assert profile.risk(put(hass, "light.hall", "Hall light")) is ASKS
    register(hass, "light.hall", "no confirmation", platform="template")
    assert profile.risk(hass.states.get("light.hall")) is RUNS


async def test_a_script_that_names_something_else(hass, profile):
    """A sensor in a script does not close it; a "never" does, and so does the button of the speaker."""
    register(hass, "switch.forbidden", "never")
    register(hass, "button.h_buddy_talk", platform="h_buddy")
    put(hass, "switch.forbidden", "Forbidden")
    put(hass, "button.h_buddy_talk", "H-Buddy Talk")
    put(hass, "alarm_control_panel.home", "Alarm")

    def step(action, entity_id):
        return {"action": action, "target": {"entity_id": entity_id}}

    assert await async_setup_component(hass, "script", {"script": {
        "warm": {"sequence": [{"condition": "numeric_state", "entity_id": "sensor.hall", "above": 20},
                              step("switch.turn_on", LIGHT)]},
        "leaving": {"sequence": [step("alarm_control_panel.alarm_arm_away", "alarm_control_panel.home")]},
        "forbidden": {"sequence": [step("switch.turn_on", "switch.forbidden")]},
        "talk": {"sequence": [step("button.press", "button.h_buddy_talk")]}}})  # fmt: skip
    put(hass, "sensor.hall", "Hall", "21")
    expected = {"warm": ASKS, "leaving": ASKS, "forbidden": NEVER, "talk": NEVER}
    for name, behaviour in expected.items():
        async_set_assistant_option(hass, "conversation", f"script.{name}", "should_expose", True)
        assert profile.risk(hass.states.get(f"script.{name}")) is behaviour, name


async def test_without_commands(hass, profile, permissions, hass_admin_user):
    state = put(hass, LIGHT, "Porch lights")
    readings = Readings(hass, hass_admin_user, profile)
    assert (await readings.async_run("read_entities", {"entity_ids": [LIGHT]}))["entities"][0]["actions"]
    permissions.discard("commands")
    assert profile.risk(state) is NEVER
    # It can still be read, but no actions are proposed.
    (read,) = (await readings.async_run("read_entities", {"entity_ids": [LIGHT]}))["entities"]
    assert read["state"] == "off" and "actions" not in read


async def test_the_button_announced_through_mqtt(hass, profile):
    """The same board announces "Talk" there too: its MAC counts. Its other buttons can still be pressed."""
    mac, other = ("mac", "aa:bb:cc:00:00:01"), ("mac", "aa:bb:cc:00:00:99")
    devices = {}
    for domain, which, connection in (("h_buddy", "ours", mac), ("mqtt", "its", mac), ("mqtt", "stranger", other)):
        entry = MockConfigEntry(domain=domain)
        entry.add_to_hass(hass)
        devices[which] = entry, dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(domain, which)}, connections={connection})  # fmt: skip
    expected = {("its", "x_button"): NEVER, ("its", "x_restart"): ASKS, ("stranger", "y_button"): ASKS}
    for (which, unique_id), behaviour in expected.items():
        entry, device = devices[which]
        entity = er.async_get(hass).async_get_or_create(
            "button", "mqtt", unique_id, config_entry=entry, device_id=device.id, suggested_object_id=unique_id)  # fmt: skip
        state = put(hass, entity.entity_id, "Speaker", "unknown")
        assert profile.risk(state) is risk(hass, state) is behaviour, unique_id


@pytest.fixture
def frigate(hass):
    """Two cameras with a switch each; only the one of the drive is exposed."""
    entry = MockConfigEntry(domain="frigate")
    entry.add_to_hass(hass)
    for name in ("drive", "hall"):
        device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("frigate", name)})
        for domain, key in (("camera", f"x:camera:{name}"), ("switch", f"x:light:{name}")):
            er.async_get(hass).async_get_or_create(
                domain, "frigate", key, config_entry=entry, device_id=device.id, suggested_object_id=name)  # fmt: skip
            put(hass, f"{domain}.{name}", f"{name} light", "on", exposed=name == "drive")


async def test_cameras(hass, profile, permissions, frigate, hass_admin_user):
    assert profile.cameras(hass_admin_user) == ("drive",)
    camera, switch = hass.states.get("camera.drive"), hass.states.get("switch.drive")
    assert profile.risk(camera) is ASKS
    put(hass, "light.all", "Drive lights", entity_id=["switch.drive"])
    register(hass, "sensor.zone_people", platform="frigate")
    put(hass, "sensor.zone_people", "People in the street", "2")
    assert profile.visible("sensor.zone_people")
    permissions.discard("cameras")
    # The count of a zone belongs to a device without a camera.
    assert not profile.visible("sensor.zone_people")
    assert profile.cameras(hass_admin_user) == ()
    # Not even a switch of the camera that is called "light", alone or in a group.
    assert not profile.visible("camera.drive") and not profile.visible("switch.drive")
    assert {profile.risk(s) for s in (camera, switch, hass.states.get("light.all"))} == {NEVER}


async def test_private_data(hass, profile, permissions, hass_admin_user):
    people = {"person.anna": {}, "device_tracker.anna": {}, "binary_sensor.hall": {"device_class": "occupancy"}}
    others = {"sensor.hall": {}, DOOR: {}, "alarm_control_panel.home": {}, "binary_sensor.p": {"device_class": "door"}}
    for entity_id, attributes in (people | others).items():
        put(hass, entity_id, "Hall", "home", **attributes)
    put(hass, "sensor.diary", "Diary", "x", exposed=False)
    put(hass, "sensor.alarm_code", "Alarm code", "1234")
    readings = Readings(hass, hass_admin_user, profile)
    everything = {"entity_ids": [*people, *others, "sensor.diary", "sensor.alarm_code"]}

    async def read():
        return {e["entity_id"] for e in (await readings.async_run("read_entities", everything))["entities"]}

    # Codes and passwords never, whatever is switched on: it is the rule of the chat.
    assert await read() == set(people | others)
    assert not readings._readable_statistic("external:consumption")
    permissions.discard("private_data")
    assert await read() == set(others)


async def test_thermostat(hass, profile):
    assert profile.risk(put(hass, THERMOSTAT, "Living room", "heat")) is ASKS


async def test_light_or_music(hass, profile):
    cases = {LIGHT: ("Porch lights", True), "media_player.hall": ("Hall TV", True), "vacuum.r": ("Robot", False),
             "switch.plug": ("Plug", False), "scene.lights": ("Lights", False), "light.garage": ("Garage", False)}  # fmt: skip
    found = {e: is_light_or_music(hass, put(hass, e, name)) for e, (name, _) in cases.items()}
    assert found == {e: expected for e, (_, expected) in cases.items()}
    assert not is_light_or_music(hass, None)


async def test_microphones_announced_through_mqtt(hass, profile, hass_admin_user):
    """Recognised by the MAC: aloud only turning them off is proposed, in the chat the label does not skip the confirmation."""
    mac = ("mac", "aa:bb:cc:00:00:01")
    for domain, which in (("h_buddy", "ours"), ("mqtt", "its")):
        entry = MockConfigEntry(domain=domain)
        entry.add_to_hass(hass)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(domain, which)}, connections={mac})  # fmt: skip
    entity_id = (
        er.async_get(hass)
        .async_get_or_create(
            "switch", "mqtt", "x_microphones", config_entry=entry, device_id=device.id, suggested_object_id="microphones"
        )
        .entity_id
    )
    without = lr.async_get(hass).async_create("assistant: no confirmation").label_id
    er.async_get(hass).async_update_entity(entity_id, labels={without})
    state = put(hass, entity_id, "Microphones", "off")
    assert profile.risk(state) is risk(hass, state) is ASKS
    asked = {"entity_ids": [entity_id]}
    aloud, in_chat = [
        (await Readings(hass, hass_admin_user, p).async_run("read_entities", asked))["entities"][0]["actions"]
        for p in (profile, None)]  # fmt: skip
    assert aloud == ["turn_off"] and set(in_chat) == {"turn_on", "turn_off", "toggle"}
    # Inside something else it is not known whether it turns them on again.
    assert profile.risk(put(hass, "scene.x", "Evening", "unknown", entity_id=[entity_id])) is NEVER


@pytest.mark.parametrize("how", ["entity", "device", "area", "area_of_the_device", "floor", "label", "label_of_the_device",
                                 "label_of_the_area", "all", "everything", "by_name", "scene_on_the_fly", "nested"])  # fmt: skip
@pytest.mark.parametrize("forbidden", ["microphones", "never", "camera"])
async def test_a_script_however_it_names_them(hass, profile, permissions, how, forbidden):
    """Aloud it does not turn microphones on, does not move a "never" and, without cameras, not even a camera."""
    floor = fr.async_get(hass).async_create("Ground").floor_id
    area = ar.async_get(hass).async_create("Hall", floor_id=floor).id
    label = lr.async_get(hass).async_create("group").label_id
    platform = {"microphones": "h_buddy", "never": "test", "camera": "frigate"}[forbidden]
    entry = MockConfigEntry(domain=platform)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("x", "x")})
    register(hass, "switch.x", *(["never"] if forbidden == "never" else []), platform=platform, config_entry=entry,
             device_id=device.id)  # fmt: skip
    put(hass, "switch.x", "X", "off")
    if forbidden == "camera":
        permissions.discard("cameras")
    entities, devices = er.async_get(hass), dr.async_get(hass)
    if how == "area":
        # Home Assistant gives an area of its own only to entities with a name of their own.
        entities.async_update_entity("switch.x", name="X", area_id=area)
    if how in ("area_of_the_device", "floor", "label_of_the_area"):
        devices.async_update_device(device.id, area_id=area)
    if how == "label":
        entities.async_update_entity("switch.x", labels=entities.async_get("switch.x").labels | {label})
    if how == "label_of_the_device":
        devices.async_update_device(device.id, labels={label})
    if how == "label_of_the_area":
        ar.async_get(hass).async_update(area, labels={label})
    turn_on = {"action": "switch.turn_on"}
    direct = {**turn_on, "target": {"entity_id": "switch.x"}}
    step = {
        "entity": direct, "device": {**turn_on, "target": {"device_id": device.id}},
        "floor": {**turn_on, "target": {"floor_id": floor}}, "all": {**turn_on, "target": {"entity_id": "all"}},
        "everything": {"action": "homeassistant.turn_on", "data": {"entity_id": "all"}}, "by_name": {"action": "script.other"},
        "scene_on_the_fly": {"action": "scene.apply", "data": {"entities": {"switch.x": "on"}}},
        "nested": {"parallel": [{"repeat": {"count": 1, "sequence": [{"action": "script.other"}]}}]},
        **{key: {**turn_on, "target": {"area_id": area}} for key in ("area", "area_of_the_device")},
        **{key: {**turn_on, "target": {"label_id": label}} for key in ("label", "label_of_the_device", "label_of_the_area")},
    }[how]  # fmt: skip
    assert await async_setup_component(hass, "script", {"script": {
        "trial": {"sequence": [step]}, "other": {"sequence": [direct]},
        "light": {"sequence": [{**turn_on, "target": {"entity_id": LIGHT}}]}}})  # fmt: skip
    for name, expected in (("trial", NEVER), ("light", ASKS)):
        async_set_assistant_option(hass, "conversation", f"script.{name}", "should_expose", True)
        assert profile.risk(hass.states.get(f"script.{name}")) is expected, name
