# Household server API

The contract between the household server (`server/`) and its only client, the Home Assistant integration
(`custom_components/household_assistant/`). Browsers and speakers never talk to the server.

Version: `api` in `GET /v1/health`, now `1`.

## Connection

HTTPS on port 8765 with a self-signed certificate. The client pins the SHA-256 fingerprint of the certificate; host name and
expiry are not checked. Every request carries `Authorization: Bearer <token>`; a wrong token answers 401 `wrong_token`.

How the integration gets address, token and fingerprint:

- **App (Supervisor discovery):** service `household_assistant`, `config`:
  `{"host": "a1b2c3d4-household-assistant", "port": 8765, "token": "...", "fingerprint": "<64 lower-case hex>"}`.
- **Docker Compose:** the person copies them from `docker compose exec server household-pairing`, which prints
  `Address`, `Token` and `Fingerprint` (upper-case hex with colons, like `openssl x509 -fingerprint -sha256`).

### Headers

| Header | When | Value |
|---|---|---|
| `X-User-Id` | every request marked **user** | Home Assistant user id, `[A-Za-z0-9._-]{1,64}` |
| `X-User-Name` | same | display name, UTF-8, percent-encoded; at most 60 characters are kept |
| `X-User-Language` | every request | language of the person, `en`, `it`, `pt-BR`, ...; missing: the configured language |
| `X-User-Cameras` | conversations and media | comma-separated Frigate camera names this person may see; missing: none |

Answers of the assistant are written in the language of the request. Texts made by the server itself (error messages,
summaries of operations, labels in recipes) exist in English and Italian; any other language gets English.

### Errors

Status 4xx/5xx with `{"code": "...", "message": "..."}`. `message` can be shown to the person: it never names provider or
model. The technical reason is a warning in the server log.

| Code | Status | Meaning |
|---|---|---|
| `wrong_token` | 401 | |
| `invalid_request` | 400 | malformed or refused content |
| `user_missing` | 400 | `X-User-Id` missing or malformed |
| `recipe_incomplete` | 400 | title, ingredients or steps missing |
| `spending_limit` | 402 | monthly limit reached |
| `not_found` | 404 | does not exist, or belongs to someone else |
| `configuration_missing` | 409 | the server restarted (or the provider refused the only key): send `PUT /v1/configuration`, then repeat the request once. Nothing was saved |
| `conversation_busy` | 409 | an answer is still arriving in this conversation |
| `conflict` | 409 | two writes at the same instant: repeat |
| `changed_meanwhile` | 409 | the entry or recipe has a newer version |
| `changed_since` | 409 | cannot undo: something was changed again later |
| `already_undone` | 409 | |
| `already_exists` | 409 | an entry with the same title and type exists |
| `proposal_outdated` | 409 | the entries of a tidy-up proposal changed |
| `speaking_unavailable` | 409 | reading aloud needs Mistral as provider or fallback |
| `voice_missing` | 409 | there is no reading voice for this language |
| `listening_unavailable` | 409 | listening from a speaker needs Mistral as provider or fallback |
| `media_expired` | 410 | Frigate no longer has the recording |
| `attachment_too_large`, `recording_too_large`, `request_too_large`, `media_too_large` | 413 | |
| `format_not_allowed` | 415, 422 | file type of an attachment; format of a recording |
| `recording_too_long` | 422 | more than 180 seconds |
| `nothing_to_read` | 422 | the answer contains nothing to pronounce |
| `pdf_protected`, `pdf_unreadable` | 422 | |
| `invalid_key` | 502 | the provider refuses the key |
| `model_not_allowed` | 502 | the subscription does not include the model, or the model is unknown |
| `model_error` | 502 | any other provider failure |
| `timeout` | 502 | no answer in time |
| `busy` | 503 | all processes are working |
| `database_unavailable` | 503 | |
| `cameras_unavailable` | 503 | Frigate does not answer |
| `internal_error` | 500 | |

Only in the event stream: `agent_interrupted` (the assistant process died) and `interrupted` (stopped by the person), plus
`invalid_key`, `model_not_allowed`, `model_error`, `timeout`, `spending_limit`, `configuration_missing`,
`database_unavailable`, `not_found`. No code is longer than 23 characters.

## Configuration

`PUT /v1/configuration` replaces everything. The server keeps it **only in memory**: after a restart `configured` is `false` in
`GET /v1/health` and the integration sends it again. Answers in progress finish with the provider they started with.

```json
{
  "provider": "mistral",
  "api_key": "...",
  "model": "mistral-5-flash",
  "fallback": {"provider": "google", "api_key": "...", "model": "gemini-helium"},
  "language": "it",
  "time_zone": "Europe/Rome",
  "currency": "EUR",
  "monthly_limit_usd": 10,
  "tidy_up": true,
  "reading_voice": "",
  "frigate_url": "",
  "mcp_servers": [
    {"name": "weather", "url": "http://192.0.2.5:9000/mcp", "headers": {"Authorization": "Bearer ..."}, "tools": ["forecast"]}
  ]
}
```

| Field | Default | Notes |
|---|---|---|
| `provider` | required | `mistral` or `google` |
| `api_key` | required | 8 to 500 printable characters |
| `model` | the provider's default | `mistral-5-flash`, `gemini-helium`. A model without a known price is refused when used (`model_not_allowed`). Dictation always uses the default model of the provider, whose price is known |
| `fallback` | `null` | same three fields, the other provider. Takes over when the first one fails |
| `language` | `en` | household language: nightly tidy-up and requests without `X-User-Language` |
| `time_zone` | `UTC` | IANA name |
| `currency` | `USD` | ISO 4217, for costs shown. Without an ECB rate for it costs stay in USD, and `currency` in the answers says so |
| `monthly_limit_usd` | `10` | 0.1 to 10000, calendar month in UTC. Providers bill in USD, so the limit is in USD |
| `tidy_up` | `true` | nightly proposals, between 03:15 and 05:00 |
| `reading_voice` | `""` | a voice id of `GET /v1/voices` or of the Mistral account. It is used for its own language; empty, or another language: the default voice of the person's language |
| `frigate_url` | `""` | `http(s)://host[:port]`, without credentials. Empty: no cameras |
| `mcp_servers` | `[]` | at most 10, MCP over HTTP. `name` `[a-z0-9]{1,30}`; only the listed `tools` can be used |

Unknown fields are ignored. Answer: `{"configured": true}`; 400 `invalid_request` otherwise, with a `message` in English that
says which field is wrong (for the config flow log; never contains keys).

`GET /v1/health`:

```json
{
  "status": "ok", "api": 1, "version": "0.1.1", "configured": true, "database": true,
  "provider": "mistral", "model": "mistral-5-flash", "fallback": "google", "last_fallback_reason": "",
  "processes": 1, "month_cost_usd": 0.42, "monthly_limit_usd": 10, "cameras": false
}
```

`status` is `degraded` when the database does not answer; `month_cost_usd` is then `null`. `provider`, `model`, `fallback`
are empty strings when not configured. `last_fallback_reason`: `quota`, `credit`, `invalid_key`, `model_not_allowed`,
`overload`, `network`, `timeout`, `model_error` or empty.

`GET /v1/voices`: `{"voices": [{"id": "voice_482", "name": "Lorenzo", "language": "it"}], "available": true}`. The list is
fixed and works before the configuration; `available` says whether Mistral is configured as provider or fallback. The first voice of a
language is its default.

## Conversations (user)

Personal: each person sees only their own. `{id}` is a lower-case UUID, `{mid}` a number.

| Request | Answer |
|---|---|
| `GET /v1/conversations` | `{conversations: [{id, title, created_at, updated_at, cost}], currency}`, newest first, at most 200 |
| `POST /v1/conversations` | 201 `{id, title, created_at, updated_at}` |
| `DELETE /v1/conversations/{id}` | `{deleted: true}`; can take 10 seconds |
| `GET /v1/conversations/{id}/messages` | `{messages: [message], cost, currency}`, oldest first, at most 500 |
| `POST /v1/conversations/{id}/messages` | event stream, below |
| `POST /v1/conversations/{id}/stop` | `{stopped: bool}` |
| `POST /v1/conversations/{id}/messages/{mid}/speech` `{part}` | `audio/mpeg`, headers `X-Parts` (how many parts the answer has), `X-Cost` and `X-Currency` (conversation total, when known). `part` starts at 0 |
| `POST /v1/operations/{id}/undo` | `{id, summary, undone: true}`; only the author, once |

Times are UTC, `2026-05-03T08:15:00.000Z`; dates `YYYY-MM-DD`. Costs are numbers in `currency`.

`message`: `{id, role: "user" or "assistant", text, data, created_at}`. Fields of `data`, each present only when it applies:

| Field | In | Content |
|---|---|---|
| `name` | user | who wrote |
| `attachments` | user | `[{id, name, mime}]` |
| `operations` | assistant | `[{id, summary, recipe_id?, undone}]` |
| `media` | assistant | `[media]`, like the event; only cameras in `X-User-Cameras` |
| `fallback` | assistant | `{provider, model, reason}` when the fallback answered |
| `interrupted` | assistant | `true` when the answer is incomplete |

### Sending a message

```json
{
  "text": "Turn on the porch light",
  "attachments": [12],
  "confirmation": {"id": "<32 hex>", "question": "...", "result": "confirmed", "text": "..."},
  "tools": [
    {
      "name": "energy_bills_summary", "description": "...", "keywords": "bill bolletta",
      "parameters": {"type": "object", "properties": {}, "additionalProperties": false},
      "private": false, "speaker_permission": "private_data"
    }
  ]
}
```

- `text` at most 20,000 characters, `attachments` at most 5 ids; not both empty.
- `confirmation` (optional) says what happened to the command that was waiting in this conversation. The integration decides, not
  the model. `result`: `confirmed` (the message is a yes: the model must call `run_confirmed` with `id`), `cancelled`,
  `expired`, or how it already ended by button: `done`, `sent`, `failed`. `text` tells how it went, for all but `confirmed`.
- `tools` (optional, at most 40): the assistant tools other integrations offer to **this** person now. They are treated as read-only
  Home Assistant tools: a call becomes a `ha_request` with `operation` = `name`. A definition that is not valid, or takes the name
  of a built-in tool, is ignored and logged. `name` `^[a-z][a-z0-9_]{2,39}$`; `parameters` a JSON schema of type object, at most
  10,000 characters. The server checks arguments against `type`, `properties`, `required`, `additionalProperties`, `enum`, `pattern`,
  lengths and limits; the integration must still validate.
  `private` (missing means `true`): after a call internet is closed for the rest of that message, and the model is told not to store the
  result in the shared archive.

### Events

`text/event-stream`. Each event is exactly `event: <name>\ndata: <one-line JSON>\n\n`. A line `: waiting` arrives after 15 seconds of
silence. Closing the connection stops the answer.

| Event | Data |
|---|---|
| `text` | `{delta}`: append it |
| `tool` | `{name}`: a tool started. Names are in [Tools](#tools), plus `open_page`, `search_web`, names of `tools` and `<mcp server>__<tool>` |
| `waiting` | `{seconds}`: the model has been silent for this long |
| `operation` | `{id, summary, recipe_id?}`: something was saved in the archive |
| `media` | `{id, type: "image" or "clip", camera, start, end, label}`; `end` can be `null` |
| `fallback` | `{provider, model, reason, restart, rejected_keys}`. `restart: true`: discard the text received so far |
| `cost` | `{cost, currency}`: conversation total so far |
| `ha_request` | `{id, operation, arguments, private_allowed?}`: for the integration, never for the browser. See below |
| `done` | `{message_id}`, last event. On the voice routes also `text`, the final answer |
| `error` | `{code, message, rejected_keys}`, last event |

`rejected_keys` lists the providers that refused their key: the integration asks for a new one.
A write that has started always finishes and stays in the conversation with its undo.

## Requests to Home Assistant

The answer goes to `POST /v1/ha-requests/{id}` (`id` 32 hex, valid once, 20 seconds):
`{"result": "ok", "data": {...}}` or `{"result": "error", "message": "..."}` (at most 500 characters, read by the model). The server
answers `{accepted: true}`, or 404 `not_found` when nobody waits any more.

For commands `error` means **nothing was sent**. If it is not known, answer `ok` with a `text` that says so.

`private_allowed` (bool) is only present on voice routes, for every operation except commands: when it is not `true` the integration must
leave out people, presence, cameras and anything else private.

### Reading

Dates are `YYYY-MM-DD` in the household time zone, both days included. `nature` is `measured`, `estimated` or `billed`. Fields marked `?` can be
missing. _period_ stands for `start`, `end`, `data_from` (first day with data or `null`), `partial` (bool), `note?` (text).

**`find_entities`** `{texts: [1..6 strings], domain?, area?, device_class?}` →
`{found, entities: [{entity_id, name, area, device, state, unit, nature, device_class, has_statistics, energy_role, actions?}]}`.
`found` counts all matches, the list holds the best 25. `actions`: what the person may ask for now; missing when it cannot be
controlled. `energy_role`: `grid`, `export`, `solar`, `battery`, `gas`, `water` or `null`.

**`read_entities`** `{entity_ids: [1..20]}` →
`{entities: [{entity_id, name, area, state, unit, nature, actions?, changed_at, attributes}], missing: [entity_id]}`. The server uses
`missing` to check an entity before linking it.

**`entity_history`** `{entity_id, start, end}` →
`{entity_id, name, unit, nature, by_state: [{state, times, hours}]|null, turned_on, hours_on, min, mean, max,
by_action?, recent_changes: [{at, state}], ...period}`.

**`statistics`** `{entity_ids: [1..10], start, end, step: "hour"|"day"|"week"|"month"}` →
`{step, series: [{entity_id, name, unit, type: "meter"|"measurement", nature, total? | min?, mean?, max?,
values: [{start, change? | min?, mean?, max?}], ...period}], missing: [entity_id], ...period}`. `step` in the answer can be wider than
requested. At most one year by hour, five years otherwise.

**`energy`** `{start, end}` →
`{items: [{item, name, value, unit, nature, cost?, income?, cost_origin?, includes?, sources: [statistic id]}], currency,
missing: [text], ...period}`. `item`: `grid_import`, `grid_export`, `solar`, `battery_charge`, `battery_discharge`, `gas`, `water`,
`self_consumption`, `home_consumption`.

**Names in `tools`** `{...}` checked against `parameters` → any object of at most 60,000 characters.

Any reading may add `"private": true` on voice routes: it contained something private, so the server closes internet for the rest of
the message. The field is removed before the model sees the result.

### Commands

**`control_home`** `{commands: [1..20 {entity, action, values?}], outside_content: bool}`. `outside_content`: this conversation contains text written by
others (pages, attachments, images, other MCP servers): the integration asks for confirmation for everything.

`action`: `turn_on`, `turn_off`, `toggle`, `open`, `close`, `stop`, `position`, `lock`, `unlock`, `temperature`, `mode`, `preset`,
`fan_mode`, `play`, `pause`, `next`, `previous`, `volume`, `mute`, `unmute`, `source`, `arm_away`, `arm_home`, `arm_night`, `disarm`,
`start`, `return_to_base`, `fan_speed`, `speed`, `press`, `activate`, `select`, `set`.

`values`: `brightness` (1-100), `color` (`red`, `orange`, `yellow`, `green`, `light_blue`, `blue`, `purple`, `pink`, `white`,
`warm_white`, `cool_white`), `percent` (0-100, for `position`, `volume`, `speed`), `temperature` (in the unit of Home Assistant; the entity's own limits apply), `number` (for
`set`), `option` (for `select`, `mode`, `preset`, `fan_mode`, `source`, `fan_speed`; also the mode together with `temperature`).

Answers:

- `{result: "needs_confirmation", id: "<32 hex>", question, warning, expires_in, rejected?, replaced?, instructions}`: nothing was sent.
  The answer of the assistant always ends with `question` followed by a space and `warning` (when present): the server adds it if the
  model did not write it.
- `{result: "done"|"sent"|"failed", text, results: [{entity, result, text}], instructions?}`: `done` only if every state was verified. Per entity: `done`, `sent`, `rejected`, `error`, `unknown`.
  `text` is shown if the model fails to report it.

**`run_confirmed`** `{id}` → same answers as an executed `control_home`.

The server never repeats a command. After a command whose outcome is unknown it sends no other command for that message.

## Attachments and dictation (user)

| Request | Answer |
|---|---|
| `POST /v1/attachments`, multipart, field `file`, 25 MB | 201 `{id, name, mime, size}`. JPEG, PNG, WebP, GIF, PDF, text; the type is read from the content |
| `GET /v1/attachments/{id}` | the file, with `Content-Disposition` |
| `POST /v1/transcription`, multipart, field `file`, WAV PCM 16 bit mono 16 kHz, 8 MB, 180 seconds | `{text}`, empty when nobody speaks. Up to 60 seconds per provider |
| `GET /v1/media/{id}` (32 hex), `?thumbnail=1` | `image/jpeg` or `video/mp4`, with `Range` for clips |

An attachment is personal until it is linked to an entry; from then on everybody can open it.

## Recipes (user)

Shared by the household.

| Request | Answer |
|---|---|
| `GET /v1/recipes` | `{recipes: [{id, title, description, category, cuisine, diet, servings, times, ingredients, keywords, photo, created_at, updated_at}]}`; missing values are `""`, `[]` or `{}`, `photo` is `null` |
| `GET /v1/recipes/{id}` | `recipe` |
| `POST /v1/recipes` | 201 `{recipe, operation_id}` |
| `PUT /v1/recipes/{id}`, with `version` | `{recipe, operation_id}`; 409 `changed_meanwhile` |
| `DELETE /v1/recipes/{id}` | `{operation_id}`: archives it, undo brings it back |

`recipe`: `{id, version, title, description, notes, keywords: [text], data, photo, attachments: [{id, name, mime}], created_at,
updated_at}`. Body of `POST` and `PUT`: `title` (1-255), `description`, `notes`, `keywords` (at most 40 of 60 characters), `data`,
`photo` (id of an own image attachment, or `null`). It is the whole recipe: a missing field is emptied. At least one ingredient and
one step.

`data`, all optional but `ingredients` and `steps`:

| Field | Type |
|---|---|
| `servings`, `category`, `cuisine`, `author`, `source` | text, 2,000 characters |
| `published` | text, 100 |
| `times` | `{prep?, cook?, total?}`, texts such as `"20 minutes"` |
| `ingredients` | up to 100 lines of 300 characters |
| `steps` | up to 100 of 2,000 |
| `diet`, `tools` | up to 30 of 300 |
| `nutrition` | up to 30 pairs name → text, names in the language of who saved it |

`description` and `notes` are never inside `data` here. The address a photo was copied from is not shown.

## Due dates and proposals

| Request | Answer |
|---|---|
| `GET /v1/due-dates?within_days=30` (0-3660, no user needed) | `{due_dates: [{id, entry_id, entry_title, entry_type, title, next_date, every_days, every_months, overdue, from_internet?}]}`, past ones included |
| `GET /v1/proposals` (user) | `{proposals: [{id, type, summary, reason, entries: [{id, title}], changes: [{entry_id, field, before, after}], created_at}]}`; `type`: `duplicate`, `contradiction`, `link`, `due_date` |
| `POST /v1/proposals/{id}/apply` (user) | `{id, summary}` of the operation, undone like any other; 409 `proposal_outdated`; 404 when already decided |
| `POST /v1/proposals/{id}/ignore` (user) | `{ignored: true}` |

## Voice routes (user)

For the speaker backend. The user is the technical user of the speaker. A server that does not know these routes answers 404 instead of
treating a speaker as a person.

| Request | Answer |
|---|---|
| `POST /v1/voice/transcription` | like `/v1/transcription`, but only with Mistral; 409 `listening_unavailable` |
| `POST /v1/voice/conversations/{id}/messages` `{text, permissions, confirmation?, tools?}` | events as above; `done` carries `text`. `text` 1 to 2,000 characters, no attachments |
| `POST /v1/voice/conversations/{id}/messages/{mid}/speech` `{part}` | like `/speech` |

Conversations are created, stopped and deleted with the normal routes. When the client closes one of these requests, the server stops the
work, and its cost, within a second.

`permissions` lists the switches that are on **now**; a missing or unknown name opens nothing:

| Name | Opens |
|---|---|
| `commands` | `control_home`, `run_confirmed` |
| `cameras` | camera tools |
| `archive_read` | search, read, due dates |
| `archive_edit` | save, correct, undo by voice; needs `archive_read` |
| `private_data` | contacts, attachments, history, plates and recognised names, who is at home, tools that ask for it |
| `internet` | search and read pages; with `archive_edit` also save a recipe found |

A tool of `tools` can be called when `private` is false and `speaker_permission` is `null` or switched on (missing means
`private_data`). After internet was used in a
message, `cameras` and `private_data` count as off for the rest of it; after private data or cameras were read, internet is closed.

## Entries

What the archive holds, as the model sees it. The integration does not need it, except in `changes` of proposals.

- `entry`: `{id, type, title, text, data, status, place, keywords, version, created_by, created_at, updated_at}`. `type`: `recipe`,
  `maintenance`, `problem`, `procedure`, `item`, `contact`, `place`, `note`. `status`: `active`, `resolved`, `archived`.
- `event`: `{id, entry_id, description, happened_on, done_by, cost, author}`, `cost` in the household currency.
- `due date`: `{id, entry_id, title, next_date, every_days, every_months, status}`; `status`: `active`, `completed`, `cancelled`.
- `link`: to another entry or to an `entity_id`.

## Tools

Names that can appear in the `tool` event:

- archive: `search_archive`, `read_entry`, `save_entry`, `save_recipe`, `update_entry`, `record_event`, `set_due_date`,
  `list_due_dates`, `link_entry`, `archive_history`, `read_attachment`, and `undo_change` (voice only);
- Home Assistant: `find_entities`, `read_entities`, `entity_history`, `statistics`, `energy`, `control_home`, `run_confirmed`;
- cameras: `camera_events`, `camera_look`, `camera_status`;
- internet: `open_page`, `search_web`;
- other: names in `tools`, and `<server>__<tool>` of the extra MCP servers.
