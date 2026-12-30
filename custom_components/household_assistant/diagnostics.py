"""What can be attached to a bug report: no keys, no addresses, no names, no text of the household."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import (
    CONF_FINGERPRINT,
    CONF_FRIGATE_URL,
    CONF_KEYS,
    CONF_NOTIFY,
    CONF_TITLE,
    CONF_TOKEN,
    CONF_URL,
    SUBENTRY_MCP_SERVER,
)
from .risk import CHOICES
from .runtime import AssistantConfigEntry
from .tools import async_available_tools

TO_REDACT = {CONF_URL, CONF_TOKEN, CONF_FINGERPRINT, CONF_KEYS, CONF_FRIGATE_URL, CONF_TITLE, CONF_NOTIFY}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: AssistantConfigEntry) -> dict[str, Any]:
    """Settings, state of the link and number of things in progress."""
    runtime = entry.runtime_data
    options = async_redact_data(dict(entry.options), TO_REDACT)
    # Entity identifiers often hold the names of people: only how many there are.
    options |= {option: len(entry.options[option]) for option in CHOICES if option in entry.options}
    return {
        "data": async_redact_data(dict(entry.data), TO_REDACT),
        "providers_with_key": sorted(p for p, key in entry.data[CONF_KEYS].items() if key),
        "options": options,
        "mcp_servers": len(entry.get_subentries_of_type(SUBENTRY_MCP_SERVER)),
        "server": runtime.health,
        "answers_in_progress": len(runtime.turns),
        "tools": [tool.name for tool in await async_available_tools(hass)],
    }
