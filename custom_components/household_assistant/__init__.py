"""Household Assistant: the shared memory of a household and an assistant for its home, inside Home Assistant."""

from __future__ import annotations

from collections.abc import Iterable

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_track_time_change, async_track_time_interval

from .const import CONF_RUN_ENTITIES, DOMAIN, SYNC_INTERVAL
from .panel import async_register_panels, async_remove_card, async_remove_panels
from .reminders import Reminders, reminder_store
from .risk import CHOICES, CHOSEN
from .runtime import CERTIFICATE_ISSUE, AssistantConfigEntry, Runtime
from .tools import async_setup_tools
from .views import async_register_views
from .voice_chats import voice_chat_store


async def async_setup_entry(hass: HomeAssistant, entry: AssistantConfigEntry) -> bool:
    """It starts even when the server is off: the panel explains what is wrong and tries again."""
    runtime = Runtime(hass, entry)
    reminders = Reminders(hass, entry, runtime.client)
    await reminders.async_load()
    await runtime.voice_chats.async_load()
    entry.runtime_data = runtime

    _read_choices(hass, entry)

    @callback
    def _registry_updated(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        entity_id = event.data["entity_id"]
        if event.data["action"] == "remove":
            # Whatever takes its identifier later has not been chosen by anybody. The careful choices stay.
            if entity_id in entry.options.get(CONF_RUN_ENTITIES, ()):
                _replace_choice(hass, entry, entity_id, None, (CONF_RUN_ENTITIES,))
        elif (old := event.data.get("old_entity_id")) in hass.data[CHOSEN]:
            _replace_choice(hass, entry, old, entity_id, CHOICES)

    entry.async_on_unload(hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _registry_updated))
    await async_setup_tools(hass)
    async_register_views(hass)
    await async_register_panels(runtime)

    entry.async_on_unload(async_track_time_interval(hass, runtime.async_sync, SYNC_INTERVAL))
    entry.async_on_unload(async_track_time_change(hass, reminders.async_check, second=0))
    entry.async_create_background_task(hass, runtime.async_sync(), f"{DOMAIN} start")
    return True


@callback
def _read_choices(hass: HomeAssistant, entry: AssistantConfigEntry) -> None:
    """The entities chosen in the options; one that is in two lists gets the most careful behaviour."""
    chosen = hass.data[CHOSEN] = {}
    for option, behaviour in CHOICES.items():  # from the least to the most careful
        chosen.update(dict.fromkeys(entry.options.get(option, ()), behaviour))


@callback
def _replace_choice(
    hass: HomeAssistant, entry: AssistantConfigEntry, old: str, new: str | None, options: Iterable[str]
) -> None:
    """An entity keeps its behaviour under its new identifier; None takes it off the lists."""
    lists = {
        option: [
            new if entity_id == old else entity_id
            for entity_id in entry.options[option]
            if entity_id != old or new is not None
        ]
        for option in options
        if option in entry.options
    }
    hass.config_entries.async_update_entry(entry, options={**entry.options, **lists})
    _read_choices(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: AssistantConfigEntry) -> bool:
    """Take the pages away; timers and tasks stop by themselves."""
    async_remove_panels(hass)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: AssistantConfigEntry) -> None:
    """Leave nothing behind in Home Assistant."""
    ir.async_delete_issue(hass, DOMAIN, CERTIFICATE_ISSUE)
    await async_remove_card(hass)
    await reminder_store(hass).async_remove()
    await voice_chat_store(hass).async_remove()
