"""What a script can move, however it names it: entities, devices, areas, floors, labels, "all", other scripts.

Jinja templates and MQTT messages cannot be read from here: that is why a script always asks for a confirmation.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from homeassistant.components.script import (
    DOMAIN as SCRIPT,
    areas_in_script,
    devices_in_script,
    entities_in_script,
    floors_in_script,
    labels_in_script,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er

# The other `script.something` actions are scripts called by name.
_SCRIPT_ACTIONS = frozenset({"reload", "toggle", "turn_off", "turn_on"})


def entities_of_script(hass: HomeAssistant, entity_id: str) -> set[str]:
    """Better one too many than one too few."""
    entities, devices, areas = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)
    found = set(entities_in_script(hass, entity_id)) - {"all", "none"}
    found_devices = set(devices_in_script(hass, entity_id))
    found_areas = set(areas_in_script(hass, entity_id))
    for floor in floors_in_script(hass, entity_id):
        found_areas |= {a.id for a in ar.async_entries_for_floor(areas, floor)}
    for label in labels_in_script(hass, entity_id):
        found |= {e.entity_id for e in er.async_entries_for_label(entities, label)}
        found_devices |= {d.id for d in dr.async_entries_for_label(devices, label)}
        found_areas |= {a.id for a in ar.async_entries_for_label(areas, label)}
    for area in found_areas:
        found |= {e.entity_id for e in er.async_entries_for_area(entities, area)}
        found_devices |= {d.id for d in dr.async_entries_for_area(devices, area)}
    for device in found_devices:
        found |= {e.entity_id for e in er.async_entries_for_device(entities, device)}
    component = hass.data.get(SCRIPT)
    script = getattr(component.get_entity(entity_id) if component else None, "script", None)
    for step in _steps(script.sequence if script else ()):
        found |= _from_action(hass, step)
    return found


def _steps(value: Any) -> Iterator[dict[str, Any]]:
    """Every dictionary of the sequence, at any depth: choices, repeats, parallel steps."""
    if isinstance(value, dict):
        yield value
        value = value.values()
    elif not isinstance(value, (list, tuple)):
        return
    for inner in value:
        yield from _steps(inner)


def _from_action(hass: HomeAssistant, step: dict[str, Any]) -> set[str]:
    """What Home Assistant does not list by itself: scripts called by name, "all" and the entities of an ad hoc scene."""
    action = step.get("action") or step.get("service")
    if not isinstance(action, str):
        return set()
    domain, _, name = action.partition(".")
    found = {action} if domain == SCRIPT and name not in _SCRIPT_ACTIONS else set()
    for data in (step.get("target"), step.get("data"), step.get("data_template")):
        if not isinstance(data, dict):
            continue
        asked = data.get("entity_id")
        if asked == "all" or (isinstance(asked, (list, tuple)) and "all" in asked):
            found |= set(hass.states.async_entity_ids(None if domain == "homeassistant" else domain))
        if isinstance(entities := data.get("entities"), dict):
            found |= {e for e in entities if isinstance(e, str)}
    return found
