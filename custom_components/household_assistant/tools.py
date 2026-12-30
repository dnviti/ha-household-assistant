"""Extra things the assistant can read, offered by other integrations.

An integration offers them by having a module called `household_assistant.py` with

    async def async_get_tools(hass: HomeAssistant) -> list[AssistantTool]

See `docs/extension-tools.md`. Tools only read: nothing here can control a device.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
import json
import logging
import re
from types import ModuleType
from typing import Any

from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.integration_platform import async_process_integration_platforms
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, PERMISSIONS, PRIVATE_DATA
from .home_data import MAX_ANSWER, DataError

_LOGGER = logging.getLogger(__name__)

MAX_TOOLS = 40
MAX_PARAMETERS = 10_000
# It is asked at every message: whoever is slow is left out of that one.
LIST_TIMEOUT = 3
_NAME = re.compile(r"[a-z][a-z0-9_]{2,39}")
_PLATFORMS: HassKey[dict[str, ModuleType]] = HassKey(f"{DOMAIN}_tool_platforms")


@dataclass(frozen=True, slots=True, kw_only=True)
class AssistantTool:
    """Something another integration can tell the assistant."""

    # ^[a-z][a-z0-9_]{2,39}$, starting with the domain of the integration: "energy_bills_summary".
    name: str
    # In English, for the model.
    description: str
    # JSON schema of the arguments: an object with additionalProperties false.
    parameters: dict[str, Any]
    # Reads and answers. The text of a HomeAssistantError is shown to the person.
    handler: Callable[[HomeAssistant, User, dict[str, Any]], Awaitable[dict[str, Any]]]
    # Extra words people use for it, in the languages of the household: they help to find the tool.
    keywords: str = ""
    # Personal: never from a speaker, and it closes the internet for that message.
    private: bool = False
    # The switch of the speaker it needs; None = always possible. It does not count for a private tool.
    speaker_permission: str | None = PRIVATE_DATA

    def definition(self) -> dict[str, Any]:
        """What the household server is told."""
        return {
            "name": self.name,
            "description": self.description,
            "keywords": self.keywords,
            "parameters": self.parameters,
            "private": self.private,
            "speaker_permission": self.speaker_permission,
        }

    def allowed_aloud(self, permissions: Collection[str]) -> bool:
        """A speaker with these switches can use it."""
        return not self.private and (self.speaker_permission is None or self.speaker_permission in permissions)


async def async_setup_tools(hass: HomeAssistant) -> None:
    """Find the integrations that offer tools, those loaded later too. Once: it cannot be undone."""
    if _PLATFORMS in hass.data:
        return
    platforms = hass.data[_PLATFORMS] = {}

    async def _add(_hass: HomeAssistant, domain: str, platform: ModuleType) -> None:
        if hasattr(platform, "async_get_tools"):
            platforms[domain] = platform

    await async_process_integration_platforms(hass, DOMAIN, _add)


def _fault(domain: str, tool: Any) -> str | None:
    """Why this definition cannot be used."""
    if not isinstance(tool, AssistantTool):
        return "not an AssistantTool"
    if not all(isinstance(text, str) for text in (tool.name, tool.description, tool.keywords)):
        return "name, description and keywords must be text"
    if type(tool.private) is not bool or not callable(tool.handler):
        return "private must be a boolean and handler a function"
    if not _NAME.fullmatch(tool.name) or not tool.name.startswith(f"{domain}_"):
        return f"the name must start with {domain}_ and have at most 40 lower-case letters, digits and underscores"
    if tool.speaker_permission is not None and tool.speaker_permission not in PERMISSIONS:
        return f"unknown permission {tool.speaker_permission}"
    parameters = tool.parameters
    if (
        not isinstance(parameters, dict)
        or parameters.get("type") != "object"
        or parameters.get("additionalProperties") is not False
        or not isinstance(parameters.get("properties", {}), dict)
        or not isinstance(parameters.get("required", []), list)
    ):
        return "the parameters must be an object schema with additionalProperties false"
    try:
        size = len(json.dumps(parameters))
    except TypeError, ValueError:
        return "the parameters are not JSON"
    return "the parameters are too long" if size > MAX_PARAMETERS else None


async def _async_from(hass: HomeAssistant, domain: str, platform: ModuleType) -> list[AssistantTool]:
    try:
        async with asyncio.timeout(LIST_TIMEOUT):
            offered = [(tool, _fault(domain, tool)) for tool in await platform.async_get_tools(hass)]
    except Exception:
        _LOGGER.exception("The tools of %s cannot be used now", domain)
        return []
    good = []
    for tool, fault in offered:
        if fault:
            _LOGGER.warning("A tool of %s was ignored: %s", domain, fault)
        else:
            good.append(tool)
    return good


async def async_available_tools(hass: HomeAssistant) -> list[AssistantTool]:
    """What the other integrations offer right now."""
    lists = await asyncio.gather(*(_async_from(hass, d, p) for d, p in hass.data.get(_PLATFORMS, {}).items()))
    return [tool for tools in lists for tool in tools][:MAX_TOOLS]


async def async_run_tool(hass: HomeAssistant, user: User, tool: AssistantTool, arguments: Any) -> dict[str, Any]:
    """Run a tool for this person; DataError with the reason when it does not work."""
    if arguments is None:
        arguments = {}
    known = tool.parameters.get("properties", {})
    if (
        not isinstance(arguments, dict)
        or set(arguments) - set(known)
        or set(tool.parameters.get("required", ())) - set(arguments)
    ):
        raise DataError("Invalid arguments.")
    try:
        data = await tool.handler(hass, user, arguments)
    except HomeAssistantError as err:
        raise DataError(str(err)) from err
    try:
        size = len(json.dumps(data, ensure_ascii=False))
    except (TypeError, ValueError) as err:
        raise DataError(f"{tool.name} answered something that is not JSON.") from err
    if not isinstance(data, dict) or size > MAX_ANSWER:
        raise DataError(f"{tool.name} answered too much, or not an object.")
    return data
