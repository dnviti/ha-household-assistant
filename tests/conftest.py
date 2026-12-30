"""Common tools: a real Home Assistant, a fake household server."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

from fake_server import TOKEN, FakeServer, make_certificate
import h_buddy_backend
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

# pytest-aiohttp has fixtures with the same names, and which plugin loads last depends on the machine.
from pytest_homeassistant_custom_component.plugins import aiohttp_client, aiohttp_client_cls  # noqa: F401

from custom_components.household_assistant.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

# `h_buddy.py` takes its types from the H-Buddy integration: here there is only a copy of that file.
_package = ModuleType("custom_components.h_buddy")
_package.__path__ = []
sys.modules["custom_components.h_buddy"] = _package
sys.modules["custom_components.h_buddy.backend"] = h_buddy_backend

GOOGLE_KEY = "fake-google-key"
MISTRAL_KEY = "fake-mistral-key"


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations: None, socket_enabled: None) -> None:
    """Load custom_components and allow local connections."""


@pytest.fixture(scope="session")
def certificates(tmp_path_factory: pytest.TempPathFactory) -> list[tuple[Any, str]]:
    folder: Path = tmp_path_factory.mktemp("certificates")
    return [make_certificate(folder, name) for name in ("right", "stranger")]


@pytest.fixture
async def server(certificates: list[tuple[Any, str]]) -> AsyncGenerator[FakeServer]:
    fake = FakeServer(certificates[0][0])
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
def entry(server: FakeServer, certificates: list[tuple[Any, str]]) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={
            "url": server.url,
            "token": TOKEN,
            "fingerprint": certificates[0][1],
            "provider": "google",
            "keys": {"google": GOOGLE_KEY},
            "models": {"google": "gemini-helium"},
        },
    )


@pytest.fixture
def entry_with_fallback(entry: MockConfigEntry) -> MockConfigEntry:
    """Mistral first, Gemini as the fallback."""
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={
            **entry.data,
            "provider": "mistral",
            "fallback": "google",
            "keys": {"google": GOOGLE_KEY, "mistral": MISTRAL_KEY},
            "models": {"google": "gemini-helium", "mistral": "mistral-5-flash"},
        },
    )


async def start(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Start the integration and wait for the first sync."""
    assert await async_setup_component(hass, "homeassistant", {})
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
