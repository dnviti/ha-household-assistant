"""Options: reminders, devices, cameras and pages."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from yarl import URL

from homeassistant.config_entries import ConfigFlowResult, OptionsFlowWithReload
from homeassistant.helpers import selector

from .const import (
    CONF_ADMIN_ONLY,
    CONF_ASK_ENTITIES,
    CONF_DAYS_BEFORE,
    CONF_FRIGATE_URL,
    CONF_NEVER_ENTITIES,
    CONF_NOTIFY,
    CONF_RUN_ENTITIES,
    CONF_SHOW_PANEL,
    CONF_SHOW_RECIPES,
    CONF_TIME,
    CONF_TITLE,
    DEFAULT_DAYS_BEFORE,
    DEFAULT_TIME,
)
from .risk import ACTIONS, CHOICES
from .texts import async_texts

# Actions of `notify` that are not somebody to tell.
_NOT_TARGETS = {"send_message", "notify"}


def _frigate_url(text: str) -> str:
    """http(s)://host[:port], or nothing; ValueError otherwise."""
    if not text.strip():
        return ""
    url = URL(text.strip())
    if url.scheme not in ("http", "https") or not url.host or url.user or url.path not in ("", "/") or url.query_string:
        raise ValueError("not the address of a Frigate server")
    return str(url.origin())


class AssistantOptionsFlow(OptionsFlowWithReload):
    """Every page changes its own part and keeps the rest."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """What to change."""
        return self.async_show_menu(step_id="init", menu_options=["control", "reminders", "cameras", "pages"])

    def _save(self, changes: dict[str, Any]) -> ConfigFlowResult:
        return self.async_create_entry(data={**self.config_entry.options, **changes})

    async def async_step_control(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The entities that do not follow the usual rules."""
        errors: dict[str, str] = {}
        if user_input is not None:
            lists = {option: user_input.get(option, []) for option in CHOICES}
            chosen = [entity_id for entities in lists.values() for entity_id in entities]
            if len(chosen) == len(set(chosen)):
                return self._save(lists)
            errors["base"] = "entity_twice"
        entities = selector.EntitySelector(selector.EntitySelectorConfig(domain=list(ACTIONS), multiple=True))
        current = user_input or self.config_entry.options
        return self.async_show_form(
            step_id="control",
            data_schema=vol.Schema(
                {
                    vol.Optional(option, default=current.get(option, [])): entities
                    for option in (CONF_RUN_ENTITIES, CONF_ASK_ENTITIES, CONF_NEVER_ENTITIES)
                }
            ),
            errors=errors,
        )

    async def async_step_reminders(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Whom to remind and when."""
        if user_input is not None:
            return self._save(
                {
                    CONF_NOTIFY: user_input.get(CONF_NOTIFY, []),
                    CONF_TIME: user_input[CONF_TIME],
                    CONF_DAYS_BEFORE: int(user_input[CONF_DAYS_BEFORE]),
                }
            )
        options = self.config_entry.options
        chosen = options.get(CONF_NOTIFY, [])
        targets = {name: name for name in self.hass.services.async_services_for_domain("notify")}
        targets |= {s.entity_id: s.name for s in self.hass.states.async_all("notify")}
        for name in _NOT_TARGETS:
            targets.pop(name, None)
        # A phone that is off can be missing now: if it was chosen, it stays in the list.
        targets = dict.fromkeys(chosen) | targets
        return self.async_show_form(
            step_id="reminders",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_NOTIFY, default=chosen): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=target, label=name or target)
                                for target, name in sorted(targets.items(), key=lambda t: (t[1] or t[0]).casefold())
                            ],
                            multiple=True,
                        )
                    ),
                    vol.Required(CONF_TIME, default=options.get(CONF_TIME, DEFAULT_TIME)): selector.TimeSelector(),
                    vol.Required(
                        CONF_DAYS_BEFORE, default=options.get(CONF_DAYS_BEFORE, DEFAULT_DAYS_BEFORE)
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(min=0, max=60, step=1, mode=selector.NumberSelectorMode.BOX)
                    ),
                }
            ),
        )

    async def async_step_cameras(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Where Frigate is, for the server."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                return self._save({CONF_FRIGATE_URL: _frigate_url(user_input.get(CONF_FRIGATE_URL, ""))})
            except ValueError:
                errors[CONF_FRIGATE_URL] = "invalid_frigate_url"
        current = (user_input or self.config_entry.options).get(CONF_FRIGATE_URL, "")
        return self.async_show_form(
            step_id="cameras",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_FRIGATE_URL, description={"suggested_value": current}): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                    )
                }
            ),
            description_placeholders={"example": "http://frigate.example.org:5000"},
            errors=errors,
        )

    async def async_step_pages(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """What appears in the sidebar, and for whom."""
        if user_input is not None:
            return self._save({**user_input, CONF_TITLE: user_input.get(CONF_TITLE, "").strip()})
        options = self.config_entry.options
        title = options.get(CONF_TITLE) or (await async_texts(self.hass))("panel_title")
        return self.async_show_form(
            step_id="pages",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SHOW_PANEL, default=options.get(CONF_SHOW_PANEL, True)): selector.BooleanSelector(),
                    vol.Optional(CONF_TITLE, description={"suggested_value": title}): selector.TextSelector(),
                    vol.Required(
                        CONF_SHOW_RECIPES, default=options.get(CONF_SHOW_RECIPES, True)
                    ): selector.BooleanSelector(),
                    vol.Required(CONF_ADMIN_ONLY, default=options.get(CONF_ADMIN_ONLY, False)): selector.BooleanSelector(),
                }
            ),
        )
