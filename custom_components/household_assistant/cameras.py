"""Which Frigate cameras a person may see."""

from __future__ import annotations

from collections.abc import Callable
import re

from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

FRIGATE_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


@callback
def visible_cameras(hass: HomeAssistant, user: User, visible: Callable[[str], bool] = lambda _: True) -> tuple[str, ...]:
    """Frigate names, taken from the camera entities the person can read."""
    names = set()
    for entry in er.async_get(hass).entities.values():
        if entry.platform != "frigate" or entry.domain != "camera" or entry.disabled_by:
            continue
        # Frigate's identifier is "<entry>:camera:<name>"; Birdseye shows all of them together.
        _, _, name = entry.unique_id.partition(":camera:")
        if (
            name != "birdseye"
            and FRIGATE_NAME.fullmatch(name)
            and user.permissions.check_entity(entry.entity_id, POLICY_READ)
            and visible(entry.entity_id)
        ):
            names.add(name)
    return tuple(sorted(names))
