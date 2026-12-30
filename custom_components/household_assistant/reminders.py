"""Reminders of the due dates on the phones. No AI: only dates."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .client import Client, ServerError
from .const import (
    CONF_DAYS_BEFORE,
    CONF_NOTIFY,
    CONF_SHOW_PANEL,
    CONF_TIME,
    DEFAULT_DAYS_BEFORE,
    DEFAULT_TIME,
    DOMAIN,
    PANEL_URL,
)
from .texts import Texts, async_texts

_LOGGER = logging.getLogger(__name__)

RETRY_AFTER = timedelta(minutes=10)
KEEP_SENT = timedelta(days=400)
MAX_LINES = 8


def reminder_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """What was already sent: it survives a restart."""
    return Store(hass, 1, f"{DOMAIN}.reminders")


class Reminders:
    """One check a day; if the server or a phone is missing, try again."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: Client) -> None:
        """Read the options; they do not change without a reload."""
        self._hass = hass
        self._client = client
        # Names of notify actions ("mobile_app_phone") or notify entities ("notify.phone").
        self._targets: list[str] = entry.options.get(CONF_NOTIFY, [])
        self._time = time.fromisoformat(entry.options.get(CONF_TIME, DEFAULT_TIME))
        self._before = timedelta(days=int(entry.options.get(CONF_DAYS_BEFORE, DEFAULT_DAYS_BEFORE)))
        self._opens_panel = entry.options.get(CONF_SHOW_PANEL, True)
        self._store = reminder_store(hass)
        self._checked: str | None = None
        # "id|date|phase" -> targets already told
        self._sent: dict[str, list[str]] = {}
        self._retry_from: datetime | None = None
        self._lock = asyncio.Lock()

    async def async_load(self) -> None:
        """Read what was sent before the restart."""
        data = await self._store.async_load() or {}
        self._checked = data.get("checked")
        self._sent = data.get("sent", {})

    async def async_check(self, _now: datetime | None = None) -> None:
        """Called every minute: it does something only if today's check is missing."""
        now = dt_util.now()
        today = now.date()
        if (
            not self._targets
            or not self._hass.is_running
            or self._checked == today.isoformat()
            or now.time() < self._time
            or (self._retry_from is not None and now < self._retry_from)
            or self._lock.locked()
        ):
            return
        async with self._lock:
            if await self._async_remind(today):
                self._checked = today.isoformat()
                self._retry_from = None
                self._forget_old(today)
                await self._async_save()
            else:
                self._retry_from = now + RETRY_AFTER

    async def _async_remind(self, today: date) -> bool:
        limit = today + self._before
        try:
            data = await self._client.json("GET", "/v1/due-dates", params={"within_days": max(1, self._before.days)})
            due = [
                (int(d["id"]), str(d["title"]), when)
                for d in data["due_dates"]
                if (when := date.fromisoformat(d["next_date"])) <= limit
            ]
        except ServerError as err:
            _LOGGER.warning("The due dates could not be read, trying again later: %s", err)
            return False
        except KeyError, TypeError, ValueError:
            _LOGGER.error("The server sent due dates in an unknown format")
            return False

        due.sort(key=lambda d: d[2])
        texts = await async_texts(self._hass)
        all_sent = True
        for target in self._targets:
            new = {key: item for item in due if target not in self._sent.get(key := _key(item, today), [])}
            if new and not await self._async_notify(texts, target, new, today):
                all_sent = False
        return all_sent

    async def _async_notify(self, texts: Texts, target: str, new: dict[str, tuple[int, str, date]], today: date) -> bool:
        is_entity = target.startswith("notify.")
        if is_entity:
            exists = self._hass.states.get(target) is not None
        else:
            exists = self._hass.services.has_service("notify", target)
        if not exists:
            _LOGGER.warning("The notification target %s does not exist (yet)", target)
            return False
        # Written to disk BEFORE sending: a restart in between does not repeat it.
        for key in new:
            self._sent.setdefault(key, []).append(target)
        await self._async_save()

        lines = [_line(texts, title, when, today) for _, title, when in new.values()]
        if len(lines) > MAX_LINES:
            lines = [*lines[:MAX_LINES], texts("reminder_more", count=len(lines) - MAX_LINES)]
        message: dict[str, Any] = {"title": texts("reminder_title"), "message": "\n".join(lines)}
        if is_entity:
            message["entity_id"] = target
        elif target.startswith("mobile_app_") and self._opens_panel:
            message["data"] = {"url": f"/{PANEL_URL}", "clickAction": f"/{PANEL_URL}"}
        try:
            async with asyncio.timeout(30):
                await self._hass.services.async_call(
                    "notify", "send_message" if is_entity else target, message, blocking=True
                )
        except TimeoutError:
            # It may have been sent: a doubt is better than a duplicate.
            _LOGGER.warning("%s did not confirm the notification", target)
        except (HomeAssistantError, vol.Invalid) as err:
            _LOGGER.warning("The reminder was not sent with %s: %s", target, err)
            for key in new:
                self._sent[key].remove(target)
            await self._async_save()
            return False
        return True

    def _forget_old(self, today: date) -> None:
        threshold = (today - KEEP_SENT).isoformat()
        self._sent = {key: targets for key, targets in self._sent.items() if targets and key.split("|")[1] >= threshold}

    async def _async_save(self) -> None:
        await self._store.async_save({"checked": self._checked, "sent": self._sent})


def _key(item: tuple[int, str, date], today: date) -> str:
    """At most two reminders for each date: one in advance, one when it is due."""
    phase = "advance" if item[2] > today else "due"
    return f"{item[0]}|{item[2].isoformat()}|{phase}"


def _line(texts: Texts, title: str, when: date, today: date) -> str:
    days = (when - today).days
    if days == 0:
        return texts("reminder_today", title=title)
    if days == 1:
        return texts("reminder_tomorrow", title=title)
    if days > 1:
        return texts("reminder_in_days", title=title, days=days, date=texts.date(when))
    return texts("reminder_overdue", title=title, date=f"{texts.date(when)} {when.year}")
