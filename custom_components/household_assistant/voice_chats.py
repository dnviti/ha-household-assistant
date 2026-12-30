"""The conversations of the speakers on the server: they are deleted as soon as they end."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .client import Client, Person, ServerError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


def voice_chat_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """Conversations still to delete: they are remembered through a restart, or while the server is off."""
    return Store(hass, 1, f"{DOMAIN}.voice_chats", private=True)


class VoiceChats:
    """Which conversations of speakers exist on the server."""

    def __init__(self, hass: HomeAssistant, client: Client) -> None:
        """Load the list with `async_load`."""
        self._client = client
        self._store = voice_chat_store(hass)
        # Conversation -> whose it is.
        self._all: dict[str, dict[str, str]] = {}
        self._in_use: set[str] = set()

    async def async_load(self) -> None:
        """Those left by the previous run are all over."""
        self._all = await self._store.async_load() or {}

    async def async_open(self, person: Person) -> str:
        """A new conversation, written down before it is used."""
        data = await self._client.json("POST", "/v1/conversations", person=person, json={})
        conversation = str(data["id"]).lower()
        self._in_use.add(conversation)
        self._all[conversation] = {"id": person.id, "name": person.name, "language": person.language}
        await self._store.async_save(self._all)
        return conversation

    def release(self, conversation: str) -> None:
        """It is over: from now on it can be deleted."""
        self._in_use.discard(conversation)

    async def async_clean(self) -> None:
        """Delete the ones that are over. What does not work stays written down for the next time."""
        changed = False
        for conversation in [c for c in self._all if c not in self._in_use]:
            if (owner := self._all.get(conversation)) is None:
                continue  # deleted meanwhile
            try:
                await self._client.json("DELETE", f"/v1/conversations/{conversation}", person=Person(**owner))
            except ServerError as err:
                if err.code != "not_found":
                    _LOGGER.debug("A conversation of a speaker is not deleted yet: %s", err.code)
                    continue
            changed = self._all.pop(conversation, None) is not None or changed
        if changed:
            await self._store.async_save(self._all)
