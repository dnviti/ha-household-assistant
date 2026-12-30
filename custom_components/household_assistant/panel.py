"""The pages in the sidebar and the card for the dashboards."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback
from homeassistant.util.hass_dict import HassKey

from .const import (
    BAR_FILE,
    CONF_ADMIN_ONLY,
    CONF_FRIGATE_URL,
    CONF_SHOW_PANEL,
    CONF_SHOW_RECIPES,
    CONF_TITLE,
    DOMAIN,
    PANEL_ELEMENT,
    PANEL_FILE,
    PANEL_URL,
    RECIPES_ELEMENT,
    RECIPES_FILE,
    RECIPES_URL,
)
from .runtime import Runtime
from .texts import async_texts

WWW = Path(__file__).parent / "www"
_PATHS: HassKey[set[str]] = HassKey(f"{DOMAIN}_www")


def _version() -> str:
    """Fingerprint of all the files: it changes their address, so nobody uses old copies."""
    digest = hashlib.sha256()
    for file in sorted(WWW.glob("*.js")):
        digest.update(file.read_bytes())
    return digest.hexdigest()[:12]


async def async_settings(runtime: Runtime) -> dict[str, Any]:
    """What the pages and the card need to know. It never names provider or model."""
    options = runtime.entry.options
    texts = await async_texts(runtime.hass)
    recipes = options.get(CONF_SHOW_RECIPES, True)
    return {
        "title": options.get(CONF_TITLE) or texts("panel_title"),
        "panel_url": f"/{PANEL_URL}" if options.get(CONF_SHOW_PANEL, True) else None,
        "recipes_url": f"/{RECIPES_URL}" if recipes else None,
        "currency": runtime.hass.config.currency,
        "features": {
            "cameras": bool(options.get(CONF_FRIGATE_URL)),
            "dictation": True,
            "speaking": runtime.has_voice,
            "recipes": recipes,
        },
    }


async def async_register_panels(runtime: Runtime) -> None:
    """Show the pages chosen in the options, and offer the card."""
    hass = runtime.hass
    base = f"/{DOMAIN}/{await hass.async_add_executor_job(_version)}"
    registered = hass.data.setdefault(_PATHS, set())
    if base not in registered:
        await hass.http.async_register_static_paths([StaticPathConfig(base, str(WWW), True)])
        registered.add(base)
    settings = await async_settings(runtime)
    texts = await async_texts(hass)
    admin_only = runtime.entry.options.get(CONF_ADMIN_ONLY, False)
    for shown, url, element, title, icon, file in (
        (settings["panel_url"], PANEL_URL, PANEL_ELEMENT, settings["title"], "mdi:message-question-outline", PANEL_FILE),
        (settings["recipes_url"], RECIPES_URL, RECIPES_ELEMENT, texts("recipes_title"), "mdi:chef-hat", RECIPES_FILE),
    ):
        if shown:
            await panel_custom.async_register_panel(
                hass,
                frontend_url_path=url,
                webcomponent_name=element,
                sidebar_title=title,
                sidebar_icon=icon,
                module_url=f"{base}/{file}",
                config=settings,
                require_admin=admin_only,
            )
    await _async_register_card(hass, f"{base}/{BAR_FILE}")


@callback
def async_remove_panels(hass: HomeAssistant) -> None:
    """Take the pages out of the sidebar."""
    for url in (PANEL_URL, RECIPES_URL):
        frontend.async_remove_panel(hass, url, warn_if_unknown=False)


def _resources(hass: HomeAssistant) -> Any | None:
    """The dashboard resources, if they can be changed (not in YAML mode)."""
    resources = getattr(hass.data.get("lovelace"), "resources", None)
    return resources if hasattr(resources, "async_create_item") else None


async def _async_ours(resources: Any) -> list[dict[str, Any]]:
    await resources.async_get_info()  # it loads them, if needed
    return [r for r in resources.async_items() if r["url"].startswith(f"/{DOMAIN}/") and r["url"].endswith(f"/{BAR_FILE}")]


async def _async_register_card(hass: HomeAssistant, url: str) -> None:
    resources = _resources(hass)
    if resources is None:
        frontend.add_extra_js_url(hass, url)
        return
    item = {"res_type": "module", "url": url}
    first, *duplicates = await _async_ours(resources) or [None]
    if first is None:
        await resources.async_create_item(item)
    elif first["url"] != url:
        await resources.async_update_item(first["id"], item)
    for duplicate in duplicates:
        await resources.async_delete_item(duplicate["id"])


async def async_remove_card(hass: HomeAssistant) -> None:
    """When the integration is deleted."""
    if (resources := _resources(hass)) is not None:
        for resource in await _async_ours(resources):
            await resources.async_delete_item(resource["id"])
