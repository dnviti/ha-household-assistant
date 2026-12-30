"""Constants of Household Assistant."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Final

DOMAIN: Final = "household_assistant"
NAME: Final = "Household Assistant"
# Languages of the sentences written by this integration. The answers of the assistant are in any language.
LANGUAGES: Final = ("en", "it")

CONF_URL: Final = "url"
CONF_TOKEN: Final = "token"
CONF_FINGERPRINT: Final = "fingerprint"
CONF_MATCHES: Final = "matches"

CONF_PROVIDER: Final = "provider"
CONF_API_KEY: Final = "api_key"
CONF_MODEL: Final = "model"
# In the saved entry: provider -> key and provider -> model.
CONF_KEYS: Final = "keys"
CONF_MODELS: Final = "models"
# The provider that takes over when the main one does not answer; empty = none.
CONF_FALLBACK: Final = "fallback"
NO_FALLBACK: Final = "none"
CONF_MONTHLY_LIMIT: Final = "monthly_limit_usd"
DEFAULT_MONTHLY_LIMIT: Final = 10
CONF_LANGUAGE: Final = "language"
CONF_READING_VOICE: Final = "reading_voice"
CONF_TIDY_UP: Final = "tidy_up"
# The Home Assistant app the entry comes from: only that one can update its address and token.
CONF_APP: Final = "app"
# Another server with tools for the assistant.
SUBENTRY_MCP_SERVER: Final = "mcp_server"
CONF_TOOLS: Final = "tools"
# Tells the new authentication which provider refused its key.
REJECTED_KEY: Final = "rejected_key"

# Options.
CONF_NOTIFY: Final = "notify"
CONF_TIME: Final = "time"
CONF_DAYS_BEFORE: Final = "days_before"
DEFAULT_TIME: Final = "09:00:00"
DEFAULT_DAYS_BEFORE: Final = 3
CONF_RUN_ENTITIES: Final = "run_entities"
CONF_ASK_ENTITIES: Final = "ask_entities"
CONF_NEVER_ENTITIES: Final = "never_entities"
CONF_FRIGATE_URL: Final = "frigate_url"
CONF_SHOW_PANEL: Final = "show_panel"
CONF_TITLE: Final = "title"
CONF_SHOW_RECIPES: Final = "show_recipes"
CONF_ADMIN_ONLY: Final = "admin_only"


@dataclass(frozen=True, slots=True)
class Provider:
    """Who runs the model."""

    name: str
    model: str
    keys_page: str
    # It can also read answers aloud and listen to a speaker.
    voice: bool


PROVIDERS: Final = {
    "mistral": Provider("Mistral", "mistral-5-flash", "https://console.mistral.ai", True),
    "google": Provider("Google Gemini", "gemini-helium", "https://aistudio.google.com", False),
}
DEFAULT_PROVIDER: Final = "mistral"

SYNC_INTERVAL: Final = timedelta(seconds=60)
MAX_ATTACHMENT: Final = 25 * 1024 * 1024
# A recording for dictation: 180 seconds of WAV at 16 kHz are less than 6 MB.
MAX_RECORDING: Final = 8 * 1024 * 1024
MAX_TEXT: Final = 20_000
MAX_ATTACHMENTS_PER_MESSAGE: Final = 5
# A whole recipe with its notes: more than this is a mistake.
MAX_RECIPE: Final = 200_000

PANEL_URL: Final = "household-assistant"
PANEL_ELEMENT: Final = "household-assistant-panel"
PANEL_FILE: Final = "panel.js"
RECIPES_URL: Final = "household-recipes"
RECIPES_ELEMENT: Final = "household-recipes-panel"
RECIPES_FILE: Final = "recipes.js"
BAR_FILE: Final = "bar.js"

# The switches of a speaker. Same names as in `h_buddy.backend` and in the household server.
COMMANDS: Final = "commands"
CAMERAS: Final = "cameras"
ARCHIVE_READ: Final = "archive_read"
ARCHIVE_EDIT: Final = "archive_edit"
PRIVATE_DATA: Final = "private_data"
INTERNET: Final = "internet"
PERMISSIONS: Final = (COMMANDS, CAMERAS, ARCHIVE_READ, ARCHIVE_EDIT, PRIVATE_DATA, INTERNET)
