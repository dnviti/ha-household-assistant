# Panel API

What the pages in `custom_components/household_assistant/www/` get from the integration. The browser only ever talks to
Home Assistant; the integration talks to the household server (`docs/server-api.md`).

Payloads marked **relayed** are the server's, unchanged: their fields are in `docs/server-api.md`.

## Files and elements

| File | Defines | Used for |
|---|---|---|
| `www/panel.js` | `household-assistant-panel` | sidebar page, chat |
| `www/recipes.js` | `household-recipes-panel` | sidebar page, recipes |
| `www/bar.js` | `household-assistant-bar`, `household-assistant-bar-editor`, an entry in `window.customCards` | dashboard card |
| `www/chat.js` | shared module imported by the others | the chat itself |

All `www/*.js` files are served from `/household_assistant/<content hash>/<file>`, so relative imports (`./chat.js`) work and
no old copy is ever used. `bar.js` is loaded on every dashboard as a Lovelace resource (extra module when the resources are
managed in YAML).

Page addresses: `/household-assistant` and `/household-recipes`. Do not hard code them in the bar: read `panel_url` and
`recipes_url` from the settings below.

## Settings

The panels receive them in `this.panel.config`; the bar reads `GET /api/household_assistant/settings`. Same object:

```json
{
  "title": "Assistant",
  "panel_url": "/household-assistant",
  "recipes_url": "/household-recipes",
  "currency": "EUR",
  "features": {
    "cameras": true,
    "dictation": true,
    "speaking": true,
    "recipes": true
  }
}
```

- `title`: name chosen in the options, shown in the sidebar and in the header.
- `panel_url`, `recipes_url`: `null` when that page is not in the sidebar. The recipes page can be off; the chat page can be
  off while the bar still works (the chat then opens in the bar's own dialog).
- `currency`: Home Assistant's currency, the one costs are shown in.
- `features.cameras`: a Frigate address is configured. `features.speaking`: answers can be read aloud (a voice exists for the
  configured provider). `features.dictation`: speech can be transcribed. `features.recipes`: the recipes page is on.

## Requests

Base: `/api/household_assistant`. Use `hass.fetchWithAuth` (or `hass.callApi` for plain JSON). Always send
`Accept-Language: <hass.language>`: questions, warnings and results of commands, and error messages, are written in that
language (en, it; anything else falls back to English). Without it Home Assistant's own language is used.

`{id}` of conversations and operations is a UUID; of messages, attachments, recipes and proposals a number; of commands and
media 32 hexadecimal characters.

| Request | Body | Answer |
|---|---|---|
| `GET /settings` | | the object above |
| `GET /conversations` | | relayed list |
| `POST /conversations` | | 201, relayed conversation |
| `DELETE /conversations/{id}` | | relayed |
| `GET /conversations/{id}/messages` | | relayed, plus `in_progress` (bool: an answer is arriving, see `/stream`) and, only while a command waits, `confirmation` (same fields as the event) |
| `POST /conversations/{id}/messages` | `{text, attachments: [id]}`: at most 20,000 characters and 5 attachments, not both empty | event stream |
| `GET /conversations/{id}/stream` | | event stream of the answer in progress, from its first event; 404 `not_found` if there is none |
| `POST /conversations/{id}/stop` | | relayed; the stream ends with an `error` event, code `interrupted` |
| `POST /conversations/{id}/messages/{id}/speech` | `{part}` from 0 | one MP3 part (`audio/mpeg`), with headers `X-Parts` and, when known, `X-Cost` and `X-Currency` (it can differ from `currency` in the settings). Every part is paid for: never use this address as an `<audio>` source |
| `POST /commands/{id}` | `{confirm: true \| false}` | `{result, text}`, see Confirmations; 404 `not_found` when it expired, was used or belongs to someone else |
| `POST /operations/{id}/undo` | | relayed |
| `POST /attachments` | multipart, field `file`, 25 MB | 201, relayed attachment |
| `GET /attachments/{id}` | | the file. Images and PDFs open inline, the rest downloads |
| `POST /transcription` | multipart, field `file`: WAV PCM 16 bit mono 16 kHz, 8 MB, 180 seconds | relayed `{text}`, empty when nobody speaks |
| `GET /media/{id}` | | camera picture or clip; supports `Range` |
| `GET /media/{id}/thumbnail` | | JPEG |
| `GET /recipes` | | relayed list |
| `POST /recipes` | recipe without `version` | 201, relayed |
| `GET`, `PUT`, `DELETE /recipes/{id}` | `PUT`: recipe with `version` | relayed; 409 when someone else changed it meanwhile |
| `GET /proposals` | | relayed list of tidy-up proposals |
| `POST /proposals/{id}/apply`, `POST /proposals/{id}/ignore` | | relayed |

`GET` of files and media needs an authenticated address: fetch it as a blob, or sign the path with the WebSocket command
`auth/sign_path`.

A recipe sent by the page has exactly `title`, `description`, `notes` (strings), `keywords` (list), `data` (object),
`photo` (attachment id or `null`) and, for `PUT`, `version` (number); the content is checked by the server. At most 200 kB.

## Event stream

`text/event-stream`, one `event:` line and one `data:` line with JSON per event; lines starting with `:` are keep-alives.
Closing the connection does **not** stop the answer: only `/stop` does. Whoever connects later gets everything again.

Relayed events keep the server's name and fields. `ha_request` is internal and never reaches the browser. The integration
adds two:

| Event | Data |
|---|---|
| `confirmation` | `{id, question, warning, expires_in}`: a command waits; `warning` may be `null`, `expires_in` is in seconds and counts from now |
| `confirmation_closed` | `{id, result, text}`: it was run, cancelled or expired; `text` tells how it went |

The stream ends after one of the server's two final events (`done` or `error`). When the connection with the server breaks,
the integration itself writes the final `error` event, `{code, message}`.

## Confirmations

At most one command waits per person and conversation, for 120 seconds, usable once. The person confirms with the button
(`POST /commands/{id}`) or by sending a message that is only a yes; any other message cancels it.

`result` is one of `done` (verified), `sent` (left, not verified), `cancelled`, `failed`, `expired`. `text` is ready to show.

## Errors

Every failed request answers `{"code": "...", "message": "..."}`; `message` is already translated and safe to show. A 401 only
ever comes from Home Assistant itself. Codes made by the integration (others are relayed):

| Code | Status | Meaning |
|---|---|---|
| `not_loaded` | 503 | the integration is not running |
| `admin_only` | 403 | the options reserve the assistant to administrators |
| `key_missing` | 409 | no provider key yet: an administrator must finish the setup |
| `server_unreachable` | 503 | the server does not answer |
| `different_certificate` | 503 | the certificate is not the confirmed one |
| `wrong_token` | 503 | the server refuses the token |
| `invalid_answer` | 503 | the server answered something unexpected |
| `invalid_request` | 400 | malformed body |
| `request_too_large` | 413 | recipe too long |
| `attachment_too_large` | 413 | over 25 MB |
| `recording_too_large` | 413 | over 8 MB |
| `conversation_busy` | 409 | the previous answer is still arriving |
| `not_found` | 404 | no answer in progress, command no longer waiting |
| `interrupted` | in the stream | the person stopped the answer |

## Per-person preference

`frontend/get_user_data` and `frontend/set_user_data` with key `household_assistant`, value `{"read_aloud": true}`: answers are
read aloud. Missing means off.
