"""Reminders of the due dates."""

from __future__ import annotations

from conftest import start
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service

from custom_components.household_assistant.reminders import reminder_store
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util


def _set(hass, entry, *targets, **more):
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, options={"notify": list(targets), "time": "09:00:00", "days_before": 3, **more}
    )


def _due(number, title, next_date):
    return {"id": number, "entry_id": 1, "title": title, "next_date": next_date, "overdue": False}


async def _at(hass, freezer, when):
    freezer.move_to(when)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize(
    ("language", "first", "second"),
    [("en", "Filters: today\nBoiler: in 2 days (26 Dec)", "Boiler: today"),
     ("it", "Filters: oggi\nBoiler: tra 2 giorni (26 dic)", "Boiler: oggi")],
)  # fmt: skip
async def test_a_reminder_at_the_chosen_time_and_no_duplicates(hass, server, entry, freezer, language, first, second):
    _set(hass, entry, "mobile_app_phone")
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    hass.config.language = language
    await hass.config.async_set_time_zone("Europe/Berlin")
    server.due_dates = [
        _due(1, "Filters", "2026-12-24"), _due(2, "Boiler", "2026-12-26"), _due(3, "Far away", "2027-01-20")
    ]  # fmt: skip
    freezer.move_to("2026-12-24 08:58:00+01:00")
    await start(hass, entry)
    await _at(hass, freezer, "2026-12-24 08:59:00+01:00")
    assert sent == []

    await _at(hass, freezer, "2026-12-24 09:00:00+01:00")
    assert len(sent) == 1
    assert sent[0].data["message"] == first
    assert sent[0].data["data"]["url"] == "/household-assistant"

    # Restarted on the same day: the state is read again from the disk.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _at(hass, freezer, "2026-12-24 09:05:00+01:00")
    await _at(hass, freezer, "2026-12-25 09:00:00+01:00")
    assert len(sent) == 1

    # On the day it is due comes the second and last one.
    await _at(hass, freezer, "2026-12-26 09:00:00+01:00")
    assert [a.data["message"] for a in sent[1:]] == [second]


async def test_overdue_and_long_lists(hass, server, entry, freezer):
    _set(hass, entry, "phone")
    sent = async_mock_service(hass, "notify", "phone")
    await hass.config.async_set_time_zone("Europe/Berlin")
    server.due_dates = [_due(0, "Tax", "2025-12-01"), *(_due(n, f"Thing {n}", "2026-12-25") for n in range(1, 11))]
    freezer.move_to("2026-12-24 09:30:00+01:00")
    await start(hass, entry)
    await _at(hass, freezer, "2026-12-24 09:31:00+01:00")
    lines = sent[0].data["message"].split("\n")
    assert (lines[0], lines[1], lines[-1]) == ("Tax: was due on 1 Dec 2025", "Thing 1: tomorrow", "…and 3 more")
    assert len(lines) == 9 and "data" not in sent[0].data


async def test_notify_entities(hass, server, entry, freezer):
    """The newer way to notify: an entity instead of an action."""
    _set(hass, entry, "notify.tablet")
    sent = async_mock_service(hass, "notify", "send_message")
    await hass.config.async_set_time_zone("Europe/Berlin")
    server.due_dates = [_due(1, "Filters", "2026-12-24")]
    freezer.move_to("2026-12-24 09:30:00+01:00")
    await start(hass, entry)
    await _at(hass, freezer, "2026-12-24 09:31:00+01:00")
    assert sent == []  # not there yet
    hass.states.async_set("notify.tablet", "unknown")
    await _at(hass, freezer, "2026-12-24 09:42:00+01:00")
    assert sent[0].data == {"title": "Household due dates", "message": "Filters: today", "entity_id": "notify.tablet"}


async def test_switched_off_while_sending_does_not_repeat(hass, server, entry, freezer):
    """If Home Assistant falls while it reminds, the mark is already on the disk."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    _set(hass, entry, "test")
    server.due_dates = [_due(1, "Filters", "2026-12-24")]
    on_disk = []

    async def notify(_call):
        on_disk.append(await reminder_store(hass).async_load())

    hass.services.async_register("notify", "test", notify)
    freezer.move_to("2026-12-24 09:30:00+01:00")
    await start(hass, entry)
    await _at(hass, freezer, "2026-12-24 09:31:00+01:00")
    assert on_disk[0]["sent"] == {"1|2026-12-24|due": ["test"]}
    assert on_disk[0]["checked"] is None


async def test_tries_again_if_server_or_phone_do_not_answer(hass, server, entry, freezer):
    await hass.config.async_set_time_zone("Europe/Berlin")
    _set(hass, entry, "a", "b")
    arrived = async_mock_service(hass, "notify", "a")
    broken = async_mock_service(hass, "notify", "b", raise_exception=HomeAssistantError("no"))
    server.due_dates = [_due(1, "Filters", "2026-12-24")]
    freezer.move_to("2026-12-24 08:00:00+01:00")
    await start(hass, entry)

    await server.stop()
    await _at(hass, freezer, "2026-12-24 09:00:00+01:00")
    assert arrived == []
    await server.start()
    await _at(hass, freezer, "2026-12-24 09:01:00+01:00")
    assert arrived == []
    await _at(hass, freezer, "2026-12-24 09:10:00+01:00")
    assert (len(arrived), len(broken)) == (1, 1)

    works = async_mock_service(hass, "notify", "b")
    await _at(hass, freezer, "2026-12-24 09:20:00+01:00")
    assert (len(arrived), len(works)) == (1, 1)
