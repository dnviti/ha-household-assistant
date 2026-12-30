"""Setup: link with the household server, confirmed certificate, provider of the model and preferences."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import re
from typing import Any

import voluptuous as vol
from yarl import URL

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.hassio import HassioServiceInfo

from .client import (
    Client,
    ServerError,
    async_read_fingerprint,
    normalize_url,
    parse_fingerprint,
    readable_fingerprint,
)
from .const import (
    CONF_API_KEY,
    CONF_APP,
    CONF_FALLBACK,
    CONF_FINGERPRINT,
    CONF_KEYS,
    CONF_LANGUAGE,
    CONF_MATCHES,
    CONF_MODEL,
    CONF_MODELS,
    CONF_MONTHLY_LIMIT,
    CONF_PROVIDER,
    CONF_READING_VOICE,
    CONF_TIDY_UP,
    CONF_TOKEN,
    CONF_TOOLS,
    CONF_URL,
    DEFAULT_MONTHLY_LIMIT,
    DEFAULT_PROVIDER,
    DOMAIN,
    NAME,
    NO_FALLBACK,
    PROVIDERS,
    REJECTED_KEY,
    SUBENTRY_MCP_SERVER,
)
from .options_flow import AssistantOptionsFlow
from .runtime import build_configuration

_LOGGER = logging.getLogger(__name__)

SECRET = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))
ADDRESS = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.URL))
KNOWN_ERRORS = {"server_unreachable", "different_certificate", "wrong_token"}
MAX_MCP_SERVERS = 10
# The server refuses the whole configuration when one of these is wrong: the same limits as in `docs/server-api.md`.
MAX_MCP_TOOLS = 50
_MCP_NAME = re.compile(r"[a-z0-9]{1,30}")
_MCP_URL = re.compile(r"https?://[\x21-\x7e]{1,500}")
_MCP_TOKEN = re.compile(r"[\x21-\x7e]{0,3900}")
_MCP_TOOL = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _valid_mcp_url(text: str) -> bool:
    try:
        url = URL(text)
    except ValueError:
        return False
    return _MCP_URL.fullmatch(text) is not None and bool(url.host) and not url.user


def _error(err: ServerError) -> dict[str, str]:
    return {"base": err.code if err.code in KNOWN_ERRORS else "server_error"}


def _choice(options: list[str]) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.LIST, translation_key="provider")
    )


def _key_fields(models: Mapping[str, str], provider: str) -> dict[Any, Any]:
    default = models.get(provider, PROVIDERS[provider].model)
    return {
        vol.Optional(CONF_API_KEY): SECRET,
        vol.Optional(CONF_MODEL, default=default): selector.TextSelector(),
    }


def _with_key(
    keys: Mapping[str, str],
    models: Mapping[str, str],
    provider: str,
    data: Mapping[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    """Add what was written; an empty key keeps the saved one."""
    keys, models = dict(keys), dict(models)
    if key := data.get(CONF_API_KEY, "").strip():
        keys[provider] = key
    models[provider] = data.get(CONF_MODEL, "").strip() or PROVIDERS[provider].model
    return keys, models


def _describe(provider: str) -> dict[str, str]:
    return {"provider": PROVIDERS[provider].name, "keys_page": PROVIDERS[provider].keys_page}


class AssistantConfigFlow(ConfigFlow, domain=DOMAIN):
    """The token leaves only after the person has confirmed the certificate."""

    VERSION = 1

    def __init__(self) -> None:
        """Data collected between one step and the next."""
        self._url = ""
        self._token = ""
        self._fingerprint = ""
        self._app_name = ""
        self._link: dict[str, Any] = {}
        self._provider = DEFAULT_PROVIDER
        self._choices: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Reminders, devices, cameras and pages."""
        return AssistantOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        """Other servers with tools for the assistant."""
        return {SUBENTRY_MCP_SERVER: McpServerFlow}

    # --- Link with the server ---------------------------------------------

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """First setup, by hand."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return await self._async_address("user", user_input)

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> ConfigFlowResult:
        """The Home Assistant app gives address, token and fingerprint by itself."""
        config = discovery_info.config
        try:
            self._url = normalize_url(str(URL.build(scheme="https", host=config["host"], port=int(config["port"]))))
            self._token = str(config["token"])
            self._fingerprint = parse_fingerprint(str(config["fingerprint"]))
        except KeyError, TypeError, ValueError:
            return self.async_abort(reason="invalid_discovery_info")
        self._app_name = discovery_info.name
        self._link = {
            CONF_URL: self._url,
            CONF_TOKEN: self._token,
            CONF_FINGERPRINT: self._fingerprint,
            CONF_APP: discovery_info.slug,
        }
        existing = await self.async_set_unique_id(DOMAIN)
        # An entry made by hand, or by another app, is not touched.
        updates = self._link if existing and existing.data.get(CONF_APP) == discovery_info.slug else None
        self._abort_if_unique_id_configured(updates=updates)
        self.context["title_placeholders"] = {"name": discovery_info.name}
        return await self.async_step_hassio_confirm()

    async def async_step_hassio_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The Supervisor vouches for the certificate: there is nothing to compare."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                await self._async_try(self._url, self._token, self._fingerprint)
            except ServerError as err:
                errors = _error(err)
            else:
                return await self.async_step_provider()
        return self.async_show_form(
            step_id="hassio_confirm", description_placeholders={"app": self._app_name}, errors=errors
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Link, provider and preferences are changed separately."""
        return self.async_show_menu(step_id="reconfigure", menu_options=["provider", "preferences", "connection"])

    async def async_step_connection(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """New address, new token or new certificate."""
        if not self._url:
            self._url = self._get_reconfigure_entry().data[CONF_URL]
        return await self._async_address("connection", user_input)

    async def _async_address(
        self, step: str, data: dict[str, Any] | None, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        errors = errors or {}
        reconfigures = step == "connection"
        if data is not None:
            self._url = data[CONF_URL].strip()
            self._token = data.get(CONF_TOKEN, "").strip()
            if reconfigures and not self._token:
                self._token = self._get_reconfigure_entry().data[CONF_TOKEN]
            try:
                self._url = normalize_url(self._url)
                self._fingerprint = await async_read_fingerprint(self._url)
            except ValueError:
                errors[CONF_URL] = "invalid_url"
            except ServerError as err:
                errors = _error(err)
            else:
                return await self.async_step_certificate()
        token_field = vol.Optional if reconfigures else vol.Required
        return self.async_show_form(
            step_id=step,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_URL, default=self._url or "https://"): ADDRESS,
                    token_field(CONF_TOKEN): SECRET,
                }
            ),
            description_placeholders={"example": "https://server.example.org:8765"},
            errors=errors,
        )

    async def async_step_certificate(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the fingerprint and pin it only if the person confirms it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input[CONF_MATCHES]:
                errors[CONF_MATCHES] = "not_confirmed"
            else:
                reconfigures = self.source == SOURCE_RECONFIGURE
                try:
                    await self._async_try(self._url, self._token, self._fingerprint)
                except ServerError as err:
                    return await self._async_address("connection" if reconfigures else "user", None, _error(err))
                link = {CONF_URL: self._url, CONF_TOKEN: self._token, CONF_FINGERPRINT: self._fingerprint}
                if reconfigures:
                    entry = self._get_reconfigure_entry()
                    # Chosen by hand: from now on the app no longer updates it.
                    kept = {k: v for k, v in entry.data.items() if k != CONF_APP}
                    return self.async_update_reload_and_abort(entry, data={**kept, **link})
                self._link = link
                return await self.async_step_provider()
        return self.async_show_form(
            step_id="certificate",
            data_schema=vol.Schema({vol.Required(CONF_MATCHES, default=False): selector.BooleanSelector()}),
            description_placeholders={"fingerprint": readable_fingerprint(self._fingerprint)},
            errors=errors,
        )

    async def _async_try(self, url: str, token: str, fingerprint: str) -> None:
        client = Client(async_get_clientsession(self.hass), url, token, fingerprint)
        await client.json("GET", "/v1/health")

    # --- Provider ---------------------------------------------------------

    @property
    def _saved(self) -> Mapping[str, Any]:
        """Data already saved; nothing in the first setup."""
        if self.source == SOURCE_RECONFIGURE:
            return self._get_reconfigure_entry().data
        return {}

    async def async_step_provider(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The provider first: key and model depend on it."""
        if user_input is not None:
            self._provider = user_input[CONF_PROVIDER]
            return await self.async_step_key()
        current = self._saved.get(CONF_PROVIDER, DEFAULT_PROVIDER)
        return self.async_show_form(
            step_id="provider",
            data_schema=vol.Schema({vol.Required(CONF_PROVIDER, default=current): _choice(list(PROVIDERS))}),
        )

    async def async_step_key(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Key and model of the chosen provider. A saved key is never shown."""
        keys = self._saved.get(CONF_KEYS, {})
        models = self._saved.get(CONF_MODELS, {})
        errors: dict[str, str] = {}
        if user_input is not None:
            keys, models = _with_key(keys, models, self._provider, user_input)
            if self.source == SOURCE_RECONFIGURE and not keys.get(self._provider):
                # Changing to a provider without a key would turn the assistant off.
                errors[CONF_API_KEY] = "key_empty"
            else:
                self._choices = {CONF_PROVIDER: self._provider, CONF_KEYS: keys, CONF_MODELS: models}
                return await self.async_step_fallback()
        return self.async_show_form(
            step_id="key",
            data_schema=vol.Schema(_key_fields(models, self._provider)),
            description_placeholders=_describe(self._provider),
            errors=errors,
        )

    async def async_step_fallback(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The other provider can take over when the main one does not answer."""
        other = next(code for code in PROVIDERS if code != self._provider)
        keys, models = self._choices[CONF_KEYS], self._choices[CONF_MODELS]
        errors: dict[str, str] = {}
        if user_input is not None:
            keys, models = _with_key(keys, models, other, user_input)
            fallback = other if user_input[CONF_FALLBACK] == other else ""
            if fallback and not keys.get(fallback):
                errors[CONF_API_KEY] = "fallback_key_empty"
            else:
                self._choices |= {CONF_KEYS: keys, CONF_MODELS: models, CONF_FALLBACK: fallback}
                if self.source != SOURCE_RECONFIGURE:
                    return await self.async_step_preferences()
                if not (errors := await self._async_check(self._choices)):
                    return self.async_update_reload_and_abort(self._get_reconfigure_entry(), data_updates=self._choices)
        saved = self._saved
        if CONF_FALLBACK in saved and saved[CONF_PROVIDER] == self._provider:
            proposed = bool(saved[CONF_FALLBACK])
        else:
            proposed = bool(keys.get(other))
        return self.async_show_form(
            step_id="fallback",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FALLBACK, default=other if proposed else NO_FALLBACK): _choice([other, NO_FALLBACK]),
                    **_key_fields(models, other),
                }
            ),
            description_placeholders={**_describe(other), "main": PROVIDERS[self._provider].name},
            errors=errors,
        )

    # --- Preferences ------------------------------------------------------

    async def async_step_preferences(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Language, voice and how much can be spent."""
        saved = {**self._saved, **self._link, **(user_input or {})}
        errors: dict[str, str] = {}
        if user_input is not None:
            chosen = {**user_input, CONF_READING_VOICE: user_input.get(CONF_READING_VOICE, "").strip()}
            if not (errors := await self._async_check({**self._link, **self._choices, **chosen})):
                if self.source == SOURCE_RECONFIGURE:
                    return self.async_update_reload_and_abort(self._get_reconfigure_entry(), data_updates=chosen)
                return self.async_create_entry(title=NAME, data={**self._link, **self._choices, **chosen})
        voices = await self._async_voices(saved)
        return self.async_show_form(
            step_id="preferences",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_LANGUAGE, default=saved.get(CONF_LANGUAGE) or self.hass.config.language
                    ): selector.LanguageSelector(),
                    vol.Optional(
                        CONF_READING_VOICE, description={"suggested_value": saved.get(CONF_READING_VOICE, "")}
                    ): selector.SelectSelector(selector.SelectSelectorConfig(options=voices, custom_value=True)),
                    vol.Required(
                        CONF_MONTHLY_LIMIT, default=saved.get(CONF_MONTHLY_LIMIT, DEFAULT_MONTHLY_LIMIT)
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0.5,
                            max=10_000,
                            step=0.5,
                            mode=selector.NumberSelectorMode.BOX,
                            unit_of_measurement="USD",
                        )
                    ),
                    vol.Required(CONF_TIDY_UP, default=saved.get(CONF_TIDY_UP, True)): selector.BooleanSelector(),
                }
            ),
            errors=errors,
        )

    def _client(self, data: Mapping[str, Any]) -> Client:
        return Client(async_get_clientsession(self.hass), data[CONF_URL], data[CONF_TOKEN], data[CONF_FINGERPRINT])

    async def _async_voices(self, data: Mapping[str, Any]) -> list[selector.SelectOptionDict]:
        """The voices the server knows; without it one can still be written by hand."""
        try:
            voices = (await self._client(data).json("GET", "/v1/voices"))["voices"]
            return [selector.SelectOptionDict(value=str(v["id"]), label=f"{v['name']} ({v['language']})") for v in voices]
        except (ServerError, KeyError, TypeError) as err:
            _LOGGER.debug("The voices could not be read: %s", err)
            return []

    async def _async_check(self, changes: Mapping[str, Any]) -> dict[str, str]:
        """Give the whole configuration to the server: it says at once whether something is wrong."""
        options = self._get_reconfigure_entry().options if self.source == SOURCE_RECONFIGURE else {}
        data = {**self._saved, **changes}
        if not data[CONF_KEYS].get(data[CONF_PROVIDER]):
            return {}  # the key will come later
        try:
            await self._client(data).json("PUT", "/v1/configuration", json=build_configuration(self.hass, data, options))
        except ServerError as err:
            if err.code != "invalid_request":
                return _error(err)
            _LOGGER.error("The household server refuses the configuration: %s", err.message)
            return {"base": "configuration_refused"}
        return {}

    # --- New token or key -------------------------------------------------

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The server refused the token, or the provider refused its key."""
        if provider := entry_data.get(REJECTED_KEY):
            self._provider = provider
            return await self.async_step_reauth_key()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask only for the new token; address and certificate do not change."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            token = user_input[CONF_TOKEN].strip()
            try:
                await self._async_try(entry.data[CONF_URL], token, entry.data[CONF_FINGERPRINT])
            except ServerError as err:
                errors = _error(err)
            else:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_TOKEN: token})
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): SECRET}),
            errors=errors,
        )

    async def async_step_reauth_key(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask only for the new key of the provider that refused it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if key := user_input[CONF_API_KEY].strip():
                entry = self._get_reauth_entry()
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_KEYS: {**entry.data[CONF_KEYS], self._provider: key}}
                )
            errors[CONF_API_KEY] = "key_empty"
        return self.async_show_form(
            step_id="reauth_key",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): SECRET}),
            description_placeholders=_describe(self._provider),
            errors=errors,
        )


class McpServerFlow(ConfigSubentryFlow):
    """Another server whose tools the assistant may use in the chat."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Add one."""
        servers = self._get_entry().get_subentries_of_type(SUBENTRY_MCP_SERVER)
        if len(servers) >= MAX_MCP_SERVERS:
            return self.async_abort(reason="too_many_servers", description_placeholders={"limit": str(MAX_MCP_SERVERS)})
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = self._checked(user_input, {s.unique_id for s in servers})
            if not errors:
                return self.async_create_entry(title=data[CONF_NAME], data=data, unique_id=data[CONF_NAME])
        return self._form("user", user_input or {}, errors)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Change one."""
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            others = {
                s.unique_id
                for s in self._get_entry().get_subentries_of_type(SUBENTRY_MCP_SERVER)
                if s.subentry_id != subentry.subentry_id
            }
            data, errors = self._checked(user_input, others)
            if not errors:
                return self.async_update_and_abort(
                    self._get_entry(), subentry, data=data, title=data[CONF_NAME], unique_id=data[CONF_NAME]
                )
        return self._form("reconfigure", user_input or subentry.data, errors)

    @staticmethod
    def _checked(user_input: dict[str, Any], taken: set[str | None]) -> tuple[dict[str, Any], dict[str, str]]:
        errors = {}
        data = {
            **user_input,
            CONF_URL: user_input[CONF_URL].strip(),
            CONF_TOKEN: user_input.get(CONF_TOKEN, "").strip(),
            CONF_TOOLS: list(dict.fromkeys(t.strip() for t in user_input[CONF_TOOLS] if t.strip())),
        }
        if not _MCP_NAME.fullmatch(data[CONF_NAME]):
            errors[CONF_NAME] = "invalid_name"
        elif data[CONF_NAME] in taken:
            errors[CONF_NAME] = "name_taken"
        if not _valid_mcp_url(data[CONF_URL]):
            errors[CONF_URL] = "invalid_server_url"
        if not _MCP_TOKEN.fullmatch(data[CONF_TOKEN]):
            errors[CONF_TOKEN] = "invalid_token"
        if not data[CONF_TOOLS]:
            errors[CONF_TOOLS] = "no_tools"
        elif len(data[CONF_TOOLS]) > MAX_MCP_TOOLS or not all(map(_MCP_TOOL.fullmatch, data[CONF_TOOLS])):
            errors[CONF_TOOLS] = "invalid_tools"
        return data, errors

    def _form(self, step: str, values: Mapping[str, Any], errors: dict[str, str]) -> SubentryFlowResult:
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME): selector.TextSelector(),
                vol.Required(CONF_URL): ADDRESS,
                vol.Optional(CONF_TOKEN): SECRET,
                vol.Required(CONF_TOOLS): selector.TextSelector(selector.TextSelectorConfig(multiple=True)),
            }
        )
        # The saved token is not shown: it has to be written again.
        shown = {k: v for k, v in values.items() if k != CONF_TOKEN}
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(schema, shown),
            description_placeholders={"example": "http://server.example.org:9000/mcp"},
            errors=errors,
        )
