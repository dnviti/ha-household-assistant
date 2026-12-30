<img src="custom_components/household_assistant/brand/icon.png" alt="" width="96">

# Household Assistant

A shared memory for the household and an assistant for the home, inside Home Assistant.

People write (or dictate) in a chat: "the plumber changed the boiler valve today, 120 euro", "how did we unblock the washing
machine last time?", "how much electricity did we use in November?", "open the gate". The assistant searches the shared archive, answers
naming the entry and its date, stores new facts, reads Home Assistant and controls devices, asking first when it matters.

- **Archive** of recipes, maintenance, problems and how they were solved, procedures, items, contacts, places and notes, with photos and
  documents. Everybody in the household shares it; every change can be undone. A nightly tidy-up looks for duplicates and leaves proposals.
- **Due dates** with reminders on phones.
- **Recipes**: a page to search, write and correct them, also taken from cooking sites or photos.
- **Home Assistant data**: states, history, statistics and the Energy dashboard. Totals are computed by code, not by the model.
- **Commands** with the permissions of the person who asks. Clear lights, media players, fans and vacuums run at once; everything else
  waits for a yes.
- **Cameras** through [Frigate](https://frigate.video) (optional): search events and look at the pictures.
- **Internet**: opens the links it is given and searches when asked to, with guards against pages that try to give it orders.
- **Voice**: hold the microphone to dictate; answers can be read aloud. It can also be the voice of an
  [H-Buddy](https://github.com/dnviti/h-buddy) speaker, together with the [H-Buddy integration](https://github.com/dnviti/ha-h-buddy).
- **Card** for the dashboards: an ask bar that opens the chat where you are.
- **Other integrations** can add things to read: see [docs/extension-tools.md](docs/extension-tools.md).

The interface is in English and Italian; answers come in the language of each person's Home Assistant profile.

![The chat, opened from a dashboard: a question about the ventilation filters and what was saved](docs/images/chat.png)

| Ask bar on a dashboard | Recipes |
|---|---|
| ![A dashboard with the ask bar above the cards](docs/images/bar.png) | ![The recipes page with search and categories](docs/images/recipes.png) |

## What you need

1. Home Assistant 2026.12 or later.
2. The **household server**, which keeps the archive and runs the assistant. It comes as a Home Assistant app (add-on) or as Docker
   containers. It needs about 2 GB of memory, on amd64 or aarch64.
3. An API key of **Mistral** or **Google Gemini**. Both are paid by use; you set a monthly limit. Reading aloud and listening to a
   speaker need Mistral, as provider or as fallback.

## Installation

### 1. The server

**Home Assistant OS or Supervised**: in Settings → Apps → App store → ⋮ → Repositories add
`https://github.com/dnviti/ha-household-assistant`, then install and start **Household Assistant**.

**Docker (Container or Core)**: use [docker-compose.yml](docker-compose.yml) of this repository, then read address, token and
fingerprint with `docker compose exec server household-pairing`. Details in [docs/server.md](docs/server.md).

### 2. The integration

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dnviti&repository=ha-household-assistant&category=integration)

Or in HACS → ⋮ → Custom repositories add `https://github.com/dnviti/ha-household-assistant` as an integration. Install it and restart Home
Assistant.

### 3. Setup

With the app, Home Assistant shows **Household Assistant** among the discovered devices: press Add. Otherwise:

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=household_assistant)

1. **Server** (not asked with the app): address, for example `https://server.example.org:8765`, and token.
2. **Certificate** (not asked with the app): compare the fingerprint with the one printed on the server. From then on any other certificate
   is refused, so nobody on your network can pretend to be the server.
3. **Provider**: Mistral or Google Gemini, then its key and model. The recommended model is already filled in.
4. **Fallback** (optional): the other provider answers when the first one does not.
5. **Preferences**: language of the household, reading voice, monthly limit in dollars, nightly tidy-up.

**Assistant** and **Recipes** appear in the sidebar. For the ask bar, edit a dashboard, add a card,
choose **By card** and look for **Assistant bar**. Its editor has the text shown in the bar and, for masonry views where it is the first card, "Center below the
badges".

### Options

Settings → Devices & services → Household Assistant → Configure:

- **What can be controlled**: entities that run at once, that always ask, that can never be controlled.
- **Reminders**: whom to notify, when, how many days before.
- **Cameras**: address of Frigate, as the server reaches it.
- **Pages and access**: what is in the sidebar and with which name; everybody or administrators only.

**Reconfigure** changes provider, keys, preferences and the connection. **Add an MCP server** lets the chat use tools of other servers.

## Commands and confirmations

What is risky is decided by the code of this integration, never by the model. Commands run as the Home Assistant user who asked:
their permissions count and their name is in the logbook.

| | |
|---|---|
| Run at once | lights, unless their name says that they are something else; switches whose name plainly says that they are lights (in English or Italian); media players; fans; vacuums |
| Ask first | everything else: locks, doors, gates, covers, plugs, heating, chargers, restarts, scenes, scripts, settings, and every other switch whose name is not recognised |
| Never | valves, water heaters, humidifiers, sirens, lawn mowers, remotes, automations, updates, texts, dates and every other type not listed above; in the chat also alarms and cameras; what you chose; what the person cannot control in Home Assistant |

- **When in doubt it asks.** A "light" called Gate, Heater or Plug asks. A group counts as its most delicate member. Renaming a device can
  change how it behaves.
- **Relays shown as lights.** A `light` entity whose name means nothing to the assistant **runs at once**. Names of gates, doors, heating
  and appliances are recognised in English, Italian, German, French, Spanish, Portuguese and Dutch, not in every form. If a relay shown as
  a light moves something else, put it under **Always ask** in Configure → What can be controlled.
- **Your choices**: in the options, or with the labels `assistant: no confirmation`, `assistant: ask` and `assistant: never` on the
  entity. With more than one, the most careful wins. Locks, front doors and scripts always ask.
- **The question** tells what will happen and, for serious things, the consequence. It is valid for 2 minutes, once, for that person and
  conversation. Answer with the button or with a message that is only a yes; "ok" is not enough and any other message cancels.
- **After reading text written by others** (a page, an attachment, a picture) it asks for harmless things too, until a new conversation.
- **Nothing is repeated by itself.** It says "done" only when the new state was read, otherwise "sent".

From a speaker, nobody knows who is talking. So it only sees entities exposed to Assist, each speaker has its own switches, and confirming
takes the whole phrase "yes, I confirm". Lights made with a template ask too, because what they really move cannot be seen.

## Privacy: what leaves the house, and to whom

| What | To whom |
|---|---|
| Questions, the entries and Home Assistant data needed to answer them, attached pictures and documents, camera pictures it looks at | the provider you chose (Mistral or Google), or the fallback when it takes over |
| Recordings of dictation | the provider or the fallback |
| Recordings from a speaker, and the text of answers read aloud | Mistral only |
| Words searched on the internet, addresses of opened pages | the search engines and those sites |
| The request for the daily exchange rate, without any data of yours | European Central Bank |

- The archive, conversations and attachments stay on your server. Recordings are never saved.
- Provider keys stay in Home Assistant; the server keeps them in memory only.
- Names of entities, states and history reach the model when it reads them. Coordinates, tokens, addresses, public IPs and entities that
  look like codes or passwords are removed first. This is a check on names and shapes: it recognises the common ones, not all of them.
- Every person only sees their own conversations and what they can see in Home Assistant. **The archive is shared by everybody.**
- Read the terms of your provider about the use of your data: models in preview may not allow you to opt out of data collection.
- To delete everything when you stop using it, see [Deleting everything](docs/server.md#deleting-everything).
- No telemetry. The diagnostics you can download for a bug report hold no keys, addresses or names.

## Troubleshooting

- **"The household server does not answer"**: check that the app or the container is running, and that Home Assistant reaches its port.
- **"The certificate is not the confirmed one"**: if you reinstalled the server, use Reconfigure → Connection with the server and
  confirm the new fingerprint. If you changed nothing, find out why before confirming.
- **Home Assistant asks for a new key**: the provider refused it. Meanwhile the fallback answers.
- **The microphone does not start**: browsers allow it only on HTTPS addresses.
- **An entity is not found**: the person must be able to see it in Home Assistant; codes and passwords are hidden on purpose.
- **The energy answer is empty**: configure the Energy dashboard; the numbers come from there.
- **Logs**: add `custom_components.household_assistant: debug` to the logger. Messages and answers are never logged.

## Limits

- One household for each Home Assistant.
- The cost shown is an estimate; the last answer can go slightly over the monthly limit. Set a limit with the provider too.
- A model can be wrong. Check what matters, and do not rely on it for safety: use Home Assistant automations.
- What a script does through templates or MQTT cannot be seen: that is why scripts always ask.

## Honest notes

Most of this code was written with the help of AI. The automatic tests run the integration inside Home Assistant 2026.12 with a fake
server and fake devices. Not tested on the real thing so far: most brands of locks, alarms, covers and vacuums, screen readers, and
device names in languages other than English and Italian.

## Development

```bash
uv venv --python 3.14 && uv pip install -r requirements_test.txt --override requirements_override.txt
ruff check . && python -m pytest
```

The pages are checked in a real browser, with Google Chrome. The argument is a folder for the screenshots; the last check starts Home
Assistant on port 18123:

```bash
uv pip install -r requirements_browser.txt --override requirements_override.txt
python tests/frontend/check_recipes.py /tmp/shots
python tests/frontend/check_panel.py /tmp/shots
python tests/frontend/check_bar.py /tmp/shots
```

Interfaces: [browser ↔ integration](docs/panel-api.md), [integration ↔ server](docs/server-api.md),
[tools of other integrations](docs/extension-tools.md).

## License

[MIT](LICENSE)
