"""Start, sync of the configuration, pages, diagnostics, removal, texts."""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import re
from string import Formatter

from conftest import GOOGLE_KEY, MISTRAL_KEY, start
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.household_assistant.const import DOMAIN, LANGUAGES
from custom_components.household_assistant.diagnostics import async_get_config_entry_diagnostics
from custom_components.household_assistant.panel import WWW
from homeassistant.util import dt as dt_util

FOLDER = Path(__file__).parents[1] / "custom_components" / DOMAIN


async def _a_minute_goes_by(hass):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done(wait_background_tasks=True)


# --- Configuration of the server -------------------------------------------


async def test_the_key_is_sent_once_and_never_logged(hass, server, entry, caplog):
    await start(hass, entry)
    await _a_minute_goes_by(hass)
    ((_, body),) = server.calls("PUT", "/v1/configuration")
    assert body == {
        "provider": "google", "api_key": GOOGLE_KEY, "model": "gemini-helium", "fallback": None,
        "language": hass.config.language, "time_zone": hass.config.time_zone, "currency": hass.config.currency,
        "monthly_limit_usd": 10, "reading_voice": "", "tidy_up": True, "frigate_url": "", "mcp_servers": [],
    }  # fmt: skip
    assert GOOGLE_KEY not in caplog.text
    assert server.token not in caplog.text


async def test_a_restarted_server_gets_the_key_again(hass, server, entry):
    await start(hass, entry)
    server.configuration = None
    await _a_minute_goes_by(hass)
    assert server.configuration["api_key"] == GOOGLE_KEY


async def test_a_change_in_home_assistant_reaches_the_server(hass, server, entry):
    await start(hass, entry)
    hass.config.currency = "NOK"
    await _a_minute_goes_by(hass)
    assert server.configuration["currency"] == "NOK"


async def test_a_refused_configuration_is_logged_once(hass, server, entry, caplog):
    server.refuses = "frigate_url is wrong"
    await start(hass, entry)
    await _a_minute_goes_by(hass)
    assert caplog.text.count("refuses the configuration: frigate_url is wrong") == 1


async def test_starts_with_the_server_off(hass, server, entry):
    await server.stop()
    await start(hass, entry)
    assert "household-assistant" in hass.data["frontend_panels"]
    await server.start()
    await _a_minute_goes_by(hass)
    assert server.configuration is not None


# --- Pages ------------------------------------------------------------------


@pytest.mark.skipif(not (WWW / "panel.js").exists(), reason="the pages are not there yet")
async def test_pages(hass, server, entry, hass_client):
    await start(hass, entry)
    browser = await hass_client()
    panels = hass.data["frontend_panels"]
    assistant, recipes = panels["household-assistant"], panels["household-recipes"]
    assert (assistant.sidebar_title, assistant.require_admin) == ("Assistant", False)
    assert (recipes.sidebar_title, recipes.sidebar_icon) == ("Recipes", "mdi:chef-hat")
    settings = await (await browser.get("/api/household_assistant/settings")).json()
    assert {k: v for k, v in assistant.config.items() if k != "_panel_custom"} == settings
    assert settings == {
        "title": "Assistant", "panel_url": "/household-assistant", "recipes_url": "/household-recipes",
        "currency": hass.config.currency,
        "features": {"cameras": False, "dictation": True, "speaking": False, "recipes": True},
    }  # fmt: skip
    bases = set()
    for panel, element in ((assistant, "household-assistant-panel"), (recipes, "household-recipes-panel")):
        module = panel.config["_panel_custom"]["module_url"]
        assert element in await (await browser.get(module)).text()
        bases.add(module.rsplit("/", 1)[0])
    # The same versioned folder for every file.
    (base,) = bases
    resources = hass.data["lovelace"].resources
    assert [r["url"] for r in resources.async_items()] == [f"{base}/bar.js"]
    assert "household-assistant-bar" in await (await browser.get(f"{base}/bar.js")).text()

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not {"household-assistant", "household-recipes"} & set(hass.data["frontend_panels"])
    response = await browser.get("/api/household_assistant/settings", headers={"Accept-Language": "it"})
    assert (response.status, (await response.json())["message"]) == (
        503,
        "Household Assistant non è attivo in Home Assistant.",
    )


async def test_pages_from_the_options(hass, server, entry_with_fallback):
    entry_with_fallback.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry_with_fallback, options={
        "title": "Jeeves", "show_recipes": False, "frigate_url": "http://frigate.example.org:5000"})  # fmt: skip
    await start(hass, entry_with_fallback)
    panels = hass.data["frontend_panels"]
    assert "household-recipes" not in panels
    panel = panels["household-assistant"]
    assert panel.sidebar_title == panel.config["title"] == "Jeeves"
    assert panel.config["recipes_url"] is None
    assert panel.config["features"] == {"cameras": True, "dictation": True, "speaking": True, "recipes": False}


async def test_removal_leaves_nothing(hass, server, entry, hass_storage):
    await start(hass, entry)
    hass_storage[f"{DOMAIN}.reminders"] = {"version": 1, "data": {}}
    hass_storage[f"{DOMAIN}.voice_chats"] = {"version": 1, "data": {}}
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not [key for key in hass_storage if key.startswith(DOMAIN)]
    assert hass.data["lovelace"].resources.async_items() == []


# --- Diagnostics -------------------------------------------------------------


async def test_diagnostics_hold_nothing_private(hass, server, entry_with_fallback):
    entry: MockConfigEntry = entry_with_fallback
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={
        "title": "Smith family", "notify": ["mobile_app_anna"], "never_entities": ["switch.anna_room"],
        "frigate_url": "http://frigate.example.org:5000", "admin_only": True})  # fmt: skip
    await start(hass, entry)
    data = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(data)
    for private in (
        GOOGLE_KEY,
        MISTRAL_KEY,
        server.token,
        server.url,
        entry.data["fingerprint"],
        "Smith",
        "anna",
        "example.org",
    ):
        assert private not in text
    assert data["providers_with_key"] == ["google", "mistral"] and data["options"]["never_entities"] == 1
    assert data["options"]["admin_only"] is True and data["server"]["status"] == "ok"


# --- Texts --------------------------------------------------------------------


def _flat(tree, prefix=""):
    for key, value in tree.items():
        if isinstance(value, dict):
            yield from _flat(value, f"{prefix}{key}.")
        else:
            yield f"{prefix}{key}", value


def test_translations_are_complete():
    files = {name: dict(_flat(json.loads((FOLDER / name).read_text()))) for name in (
        "strings.json", *(f"translations/{language}.json" for language in LANGUAGES))}  # fmt: skip
    english = files["strings.json"]
    assert files["translations/en.json"] == english
    for name, texts in files.items():
        assert set(texts) == set(english), name
        for key, text in texts.items():
            assert text == text.strip() and text, (name, key)
            fields = [{f for _, f, _, _ in Formatter().parse(t) if f} for t in (text, english[key])]
            assert fields[0] == fields[1], (name, key)


def test_every_sentence_used_exists():
    known = set(json.loads((FOLDER / "strings.json").read_text())["exceptions"])
    code = "\n".join(p.read_text() for p in FOLDER.glob("*.py"))
    used = set(re.findall(r'\b(?:texts|_texts)\(\s*"([a-z_]+)"', code))
    used |= set(re.findall(r'"((?:do|warn|cmd|confirm|error)_[a-z_]+)"', code)) - {"error_"}
    used |= {f"error_{code}" for code in re.findall(r'ServerError\(\s*"([a-z_]+)"\)', code)}
    assert len(used) > 80 and used - known == set()
