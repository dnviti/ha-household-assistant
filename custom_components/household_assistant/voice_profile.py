"""What a speaker can see and control: this file decides, never the model.

There is one rule: everything that is enabled in Home Assistant, and nothing that is not. Enabled means exposed in Voice
assistants -> Expose, and with its switch on in the options of the speaker. What asks for a confirmation is told by
`risk.py`, as for the chat. Nobody knows who is speaking: guests, children and the television included.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any

from homeassistant.auth.models import User
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .cameras import visible_cameras
from .const import CAMERAS, COMMANDS, PRIVATE_DATA
from .risk import Risk, contents, risk_aloud

# Where people are: not read while "private data" is off.
_PEOPLE_DOMAINS = frozenset({"device_tracker", "geo_location", "person", "zone"})
_PEOPLE_CLASSES = frozenset({"motion", "occupancy", "presence"})
_PICTURE_DOMAINS = ("camera", "image")


class Profile:
    """The limits of one conversation with a speaker. It is also its identity: a "yes" only counts within the same profile."""

    def __init__(self, hass: HomeAssistant, permissions: Callable[[], Collection[str]]) -> None:
        """`permissions` gives the switches that are on at this moment: turning one off counts at once."""
        self._hass = hass
        self._permissions = permissions
        # The conversation is over: nothing starts from here any more.
        self.closed = False

    @property
    def permissions(self) -> list[str]:
        """The switches that are on, to tell the server."""
        return [] if self.closed else sorted(self._permissions())

    def _of_camera(self, entity_id: str) -> bool:
        """A camera, an entity of its device, or one of Frigate: its zones tell who passes too."""
        if entity_id.startswith(tuple(f"{d}." for d in _PICTURE_DOMAINS)):
            return True
        registry = er.async_get(self._hass)
        entry = registry.async_get(entity_id)
        if entry is not None and entry.platform == "frigate":
            return True
        if entry is None or entry.device_id is None or dr.async_get(self._hass).async_get(entry.device_id) is None:
            return False
        return any(
            e.domain == "camera"
            for e in er.async_entries_for_device(registry, entry.device_id, include_disabled_entities=True)
        )

    @callback
    def visible(self, entity_id: str) -> bool:
        """Only what is exposed, except what a switch keeps off."""
        state = self._hass.states.get(entity_id)
        if state is None or not async_should_expose(self._hass, "conversation", entity_id):
            return False
        permissions = self._permissions()
        if CAMERAS not in permissions and self._of_camera(entity_id):
            return False
        return PRIVATE_DATA in permissions or not (
            state.domain in _PEOPLE_DOMAINS
            or (state.domain == "binary_sensor" and state.attributes.get("device_class") in _PEOPLE_CLASSES)
        )

    @callback
    def risk(self, state: State) -> Risk:
        """How the entity behaves, with everything it moves."""
        permissions = self._permissions()
        if self.closed or COMMANDS not in permissions or not self.visible(state.entity_id):
            return Risk.NEVER
        # A group or a script cannot turn a camera off while cameras are excluded.
        if CAMERAS not in permissions and any(self._of_camera(e) for e in contents(self._hass, state)):
            return Risk.NEVER
        return risk_aloud(self._hass, state)

    def without_private(self) -> Profile:
        """To read after having been on the internet: no people, no private data, no cameras."""
        return Profile(self._hass, lambda: set(self._permissions()) - {PRIVATE_DATA, CAMERAS})

    @callback
    def reads_private(self, arguments: Any, data: dict[str, Any]) -> bool:
        """Among the entities asked for or found one tells where people are, or belongs to a camera."""
        without = self.without_private()
        asked = arguments if isinstance(arguments, dict) else {}
        ids = {
            asked.get("entity_id"),
            *asked.get("entity_ids", ()),
            *(e["entity_id"] for e in data.get("entities", ())),
        }
        return any(self.visible(e) and not without.visible(e) for e in ids if e)

    @callback
    def cameras(self, user: User) -> tuple[str, ...]:
        """The cameras that can be looked at: only the exposed ones."""
        if self.closed or CAMERAS not in self._permissions():
            return ()
        return visible_cameras(self._hass, user, self.visible)
