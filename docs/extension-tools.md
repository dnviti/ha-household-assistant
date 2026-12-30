# Tools from other integrations

Any Home Assistant integration can give the assistant something more to read: bills, a pantry, a school timetable. Household
Assistant finds it by itself; neither integration needs the other.

## How

Add a module called `household_assistant.py` to your integration, with one function:

```python
"""What the assistant can read from Water Club."""

from __future__ import annotations

from typing import Any

from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.household_assistant.tools import AssistantTool


async def _bills(hass: HomeAssistant, user: User, arguments: dict[str, Any]) -> dict[str, Any]:
    entries = hass.config_entries.async_loaded_entries("water_club")
    if not entries:
        raise HomeAssistantError("Water Club is not set up.")
    return {"bills": entries[0].runtime_data.bills(arguments.get("year")), "currency": hass.config.currency}


async def async_get_tools(hass: HomeAssistant) -> list[AssistantTool]:
    """Asked at every message: it must be quick."""
    return [
        AssistantTool(
            name="water_club_bills",
            description="Water bills of the household: period, cubic metres and amount of each one.",
            parameters={
                "type": "object",
                "properties": {"year": {"type": "integer", "description": "Only the bills of this year"}},
                "additionalProperties": False,
            },
            keywords="water bill acqua bolletta",
            handler=_bills,
        )
    ]
```

Home Assistant imports the module only when Household Assistant is installed too, so the import at the top is safe. Add
`"after_dependencies": ["household_assistant"]` to your manifest only if you need it for something else.

## Fields of `AssistantTool`

| Field | Meaning |
|---|---|
| `name` | `^[a-z][a-z0-9_]{2,39}$`, starting with the domain of your integration and an underscore |
| `description` | In English, for the model: what it returns and when to use it |
| `parameters` | JSON schema of an object with `"additionalProperties": false`, at most 10,000 characters |
| `keywords` | More words people use for it, in the languages you support. The server chooses the tools for each question by words |
| `private` | `True` for personal things: never available from a speaker, and after a call the internet stays closed for the rest of that message |
| `speaker_permission` | The switch of the speaker it needs: `commands`, `cameras`, `archive_read`, `archive_edit`, `private_data` (default) or `internet`. `None`: always possible. Ignored when `private` is `True` |
| `handler` | `async (hass, user, arguments) -> dict` |

## Rules

- **Read only.** A tool must never control a device or change data: it would skip every confirmation. Commands go through the
  assistant's own rules.
- **Check the person.** `user` is the Home Assistant user who asked, or the technical user of a speaker. If your data belongs to
  somebody, check it and raise `HomeAssistantError` with a sentence for the person.
- **Check the arguments.** Unknown and missing ones are refused before your handler; the values are not checked here.
- **Say what the numbers are.** Compute totals yourself, with units, currency and period: the model repeats numbers, it should not
  make them. Say what is estimated and what is missing.
- **Limits.** An answer is a JSON object of at most 60,000 characters, within 18 seconds. At most 40 tools altogether. An integration
  that takes more than 3 seconds to list its tools is left out of that message.
- **What leaves the house.** The answer goes to the household server and from there to the provider of the model. Leave out
  identifiers, account numbers and anything else the answer does not need.

An exception other than `HomeAssistantError` is logged, and the person is only told that the data could not be read.
