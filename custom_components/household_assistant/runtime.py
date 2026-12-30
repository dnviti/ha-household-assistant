"""State of the integration while it is active."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .client import Client, ServerError
from .commands import Commands
from .const import (
    CONF_FALLBACK,
    CONF_FINGERPRINT,
    CONF_FRIGATE_URL,
    CONF_KEYS,
    CONF_LANGUAGE,
    CONF_MODELS,
    CONF_MONTHLY_LIMIT,
    CONF_PROVIDER,
    CONF_READING_VOICE,
    CONF_TIDY_UP,
    CONF_TOKEN,
    CONF_TOOLS,
    CONF_URL,
    DEFAULT_MONTHLY_LIMIT,
    DOMAIN,
    PROVIDERS,
    REJECTED_KEY,
    SUBENTRY_MCP_SERVER,
)
from .turn import Turn
from .voice_chats import VoiceChats

_LOGGER = logging.getLogger(__name__)

CERTIFICATE_ISSUE = "different_certificate"

type AssistantConfigEntry = ConfigEntry[Runtime]


def usable_fallback(data: Mapping[str, Any]) -> str:
    """The fallback provider, only if it has a key of its own."""
    fallback = data.get(CONF_FALLBACK, "")
    return fallback if data[CONF_KEYS].get(fallback) else ""


def build_configuration(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    mcp_servers: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """What the server has to know, from the saved entry. Every key travels with the name of its provider."""

    def _model(provider: str) -> dict[str, str]:
        return {
            "provider": provider,
            "api_key": data[CONF_KEYS][provider],
            "model": data[CONF_MODELS][provider],
        }

    fallback = usable_fallback(data)
    return {
        **_model(data[CONF_PROVIDER]),
        "fallback": _model(fallback) if fallback else None,
        "language": data.get(CONF_LANGUAGE) or hass.config.language,
        "time_zone": hass.config.time_zone,
        "currency": hass.config.currency,
        "monthly_limit_usd": data.get(CONF_MONTHLY_LIMIT, DEFAULT_MONTHLY_LIMIT),
        "reading_voice": data.get(CONF_READING_VOICE, ""),
        "tidy_up": data.get(CONF_TIDY_UP, True),
        "frigate_url": options.get(CONF_FRIGATE_URL, ""),
        "mcp_servers": [
            {
                "name": server[CONF_NAME],
                "url": server[CONF_URL],
                "headers": {"Authorization": f"Bearer {server[CONF_TOKEN]}"} if server.get(CONF_TOKEN) else {},
                "tools": list(server[CONF_TOOLS]),
            }
            for server in mcp_servers
        ],
    }


class Runtime:
    """Keep the server up to date and remember the answers in progress."""

    def __init__(self, hass: HomeAssistant, entry: AssistantConfigEntry) -> None:
        """Nothing is sent yet."""
        self.hass = hass
        self.entry = entry
        self.client = Client(
            async_create_clientsession(hass),
            entry.data[CONF_URL],
            entry.data[CONF_TOKEN],
            entry.data[CONF_FINGERPRINT],
            self._on_outcome,
        )
        # Empty = no answer yet: the first success also removes the old issue.
        self._last_outcome: str | None = ""
        # As it was accepted by the server.
        self._configuration_sent: dict[str, Any] | None = None
        self._last_refusal = ""
        self._sync_lock = asyncio.Lock()
        # Last answer of /v1/health, for the diagnostics.
        self.health: dict[str, Any] | None = None
        # (user, conversation) -> answer in progress
        self.turns: dict[tuple[str, str], Turn] = {}
        self.commands = Commands(hass)
        self.voice_chats = VoiceChats(hass, self.client)

    @callback
    def _on_outcome(self, code: str | None) -> None:
        if code == self._last_outcome:
            return
        self._last_outcome = code
        if code == "different_certificate":
            _LOGGER.error("The certificate of the household server is not the confirmed one")
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                CERTIFICATE_ISSUE,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=CERTIFICATE_ISSUE,
            )
            return
        if code == "wrong_token":
            self.entry.async_start_reauth(self.hass)
        elif code == "server_unreachable":
            _LOGGER.warning("The household server does not answer")
            return
        # Any answer proves that the certificate is right.
        ir.async_delete_issue(self.hass, DOMAIN, CERTIFICATE_ISSUE)

    # --- Provider and keys ------------------------------------------------

    @property
    def provider(self) -> str:
        """The chosen provider."""
        return self.entry.data[CONF_PROVIDER]

    @property
    def _key(self) -> str:
        return self.entry.data[CONF_KEYS].get(self.provider, "")

    def require_key(self) -> None:
        """The key can also be added after the first setup."""
        if not self._key:
            _LOGGER.warning(
                "The %s key is missing: add it in Settings → Devices & services → Household Assistant → Reconfigure",
                PROVIDERS[self.provider].name,
            )
            raise ServerError("key_missing", status=409)

    @property
    def has_voice(self) -> bool:
        """One of the configured providers can read aloud and listen to a speaker."""
        providers = (self._key and self.provider, usable_fallback(self.entry.data))
        return any(p and PROVIDERS[p].voice for p in providers)

    def _configuration(self) -> dict[str, Any]:
        servers = [s.data for s in self.entry.get_subentries_of_type(SUBENTRY_MCP_SERVER)]
        return build_configuration(self.hass, self.entry.data, self.entry.options, servers)

    async def async_send_configuration(self) -> None:
        """The server keeps the keys only in memory: it always gets them from here."""
        self.require_key()
        configuration = self._configuration()
        await self.client.json("PUT", "/v1/configuration", json=configuration)
        self._configuration_sent = configuration

    async def async_with_key[T](self, send: Callable[[], Awaitable[T]]) -> T:
        """If the server has restarted and has no key any more, send it again and retry once."""
        try:
            return await send()
        except ServerError as err:
            if err.code != "configuration_missing":
                raise
        await self.async_send_configuration()
        return await send()

    @callback
    def key_rejected(self, provider: str) -> None:
        """Home Assistant asks for the new key; meanwhile the other provider answers."""
        # A turn that began before a change says nothing about the new key.
        if (
            self.entry.runtime_data is self
            and self._configuration_sent is not None
            and provider in (self.provider, usable_fallback(self.entry.data))
        ):
            self.entry.async_start_reauth(self.hass, data={REJECTED_KEY: provider})

    # --- Sync -------------------------------------------------------------

    async def async_sync(self, _now: Any = None) -> None:
        """The configuration goes again when the server restarts, or when something it depends on has changed."""
        if self._sync_lock.locked():
            return
        async with self._sync_lock:
            try:
                self.health = await self.client.json("GET", "/v1/health")
                if self._key and not (self.health.get("configured") and self._configuration_sent == self._configuration()):
                    await self.async_send_configuration()
                self._last_refusal = ""
                await self.voice_chats.async_clean()
            except ServerError as err:
                if err.code == "invalid_request" and str(err) != self._last_refusal:
                    self._last_refusal = str(err)
                    _LOGGER.error("The household server refuses the configuration: %s", err.message)
                _LOGGER.debug("Sync postponed: %s", err)
