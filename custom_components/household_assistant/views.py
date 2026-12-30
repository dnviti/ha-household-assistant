"""Authenticated bridge: the browser only talks to Home Assistant. See `docs/panel-api.md`."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
import json
import re
from typing import Any
from urllib.parse import quote

import aiohttp
from aiohttp import BodyPartReader, web

from homeassistant.auth.models import User
from homeassistant.components.http import KEY_HASS, KEY_HASS_USER, HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.util.hass_dict import HassKey

from .cameras import visible_cameras
from .client import Person, ServerError
from .const import (
    CONF_ADMIN_ONLY,
    DOMAIN,
    MAX_ATTACHMENT,
    MAX_ATTACHMENTS_PER_MESSAGE,
    MAX_RECIPE,
    MAX_RECORDING,
    MAX_TEXT,
)
from .panel import async_settings
from .runtime import Runtime
from .texts import Texts, async_texts
from .tools import async_available_tools
from .turn import Turn

BASE = f"/api/{DOMAIN}"
UUID = "[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
NUMBER = "[0-9]{1,18}"
HEX = "[0-9a-f]{32}"
# Everything else is downloaded: an HTML page opened from here would have the powers of the panel.
INLINE_TYPES = frozenset({"application/pdf", "image/gif", "image/jpeg", "image/png", "image/webp"})
MEDIA_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "video/mp4"})
MEDIA_HEADERS = ("Accept-Ranges", "Content-Range", "ETag", "Last-Modified")
SPEECH_HEADERS = ("X-Parts", "X-Cost", "X-Currency")
FORBIDDEN_CHARACTERS = re.compile(r"[\x00-\x1f\x7f/\\\"]")
_LANGUAGE = re.compile(r"\s*([A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2})\s*(?:[,;]|$)")
# The server may have to wait until a process leaves the conversation before removing its files.
DELETE_TIMEOUT = aiohttp.ClientTimeout(total=45, connect=15)
FILE_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=15, sock_read=120)
# The server gives one minute to the main provider and one to the fallback.
TRANSCRIPTION_TIMEOUT = aiohttp.ClientTimeout(total=150, connect=15)
# The server gives one minute to every part read aloud.
SPEECH_TIMEOUT = aiohttp.ClientTimeout(total=75, connect=15)

_REGISTERED: HassKey[bool] = HassKey(f"{DOMAIN}_views")


@dataclass(frozen=True, slots=True)
class Caller:
    """Who is asking, and with what."""

    request: web.Request
    runtime: Runtime
    user: User
    person: Person
    texts: Texts

    async def json(self, method: str, path: str, **options: Any) -> dict[str, Any]:
        """A call to the server for this person."""
        return await self.runtime.client.json(method, path, person=self.person, **options)

    async def body(self) -> dict[str, Any]:
        """The JSON object that was sent."""
        try:
            data = await self.request.json()
        except (ValueError, RecursionError) as err:
            raise self.invalid() from err
        if not isinstance(data, dict):
            raise self.invalid()
        return data

    def invalid(self, key: str = "error_invalid_request", **values: Any) -> ServerError:
        """The request is not what the contract says."""
        return ServerError("invalid_request", self.texts(key, **values), 400)


type Handler = Callable[..., Awaitable[web.StreamResponse]]


def _language(request: web.Request) -> str | None:
    found = _LANGUAGE.match(request.headers.get("Accept-Language", ""))
    return found[1] if found else None


def _bridge(handler: Handler) -> Handler:
    """Find the active integration and the real user; turn the errors into JSON."""

    async def _handle(view: HomeAssistantView, request: web.Request, **parameters: str) -> web.StreamResponse:
        hass = request.app[KEY_HASS]
        user: User = request[KEY_HASS_USER]
        language = _language(request) or hass.config.language
        texts = await async_texts(hass, language)
        try:
            entries = hass.config_entries.async_loaded_entries(DOMAIN)
            if not entries:
                raise ServerError("not_loaded")
            runtime: Runtime = entries[0].runtime_data
            if runtime.entry.options.get(CONF_ADMIN_ONLY, False) and not user.is_admin:
                raise ServerError("admin_only", status=403)
            person = Person(user.id, user.name or "", language, visible_cameras(hass, user))
            return await handler(view, Caller(request, runtime, user, person, texts), **parameters)
        except ServerError as err:
            return view.json({"code": err.code, "message": err.message or texts.error(err.code)}, err.status)

    return _handle


class SettingsView(HomeAssistantView):
    """What the dashboard card has to know."""

    url = f"{BASE}/settings"
    name = f"api:{DOMAIN}:settings"

    @_bridge
    async def get(self, caller: Caller) -> web.Response:
        """The same settings the panels get."""
        return self.json(await async_settings(caller.runtime))


class ConversationsView(HomeAssistantView):
    """List and creation."""

    url = f"{BASE}/conversations"
    name = f"api:{DOMAIN}:conversations"

    @_bridge
    async def get(self, caller: Caller) -> web.Response:
        """The conversations of this person."""
        return self.json(await caller.json("GET", "/v1/conversations"))

    @_bridge
    async def post(self, caller: Caller) -> web.Response:
        """A new conversation."""
        return self.json(await caller.json("POST", "/v1/conversations", json={}), 201)


class ConversationView(HomeAssistantView):
    """Deletion of a conversation."""

    url = f"{BASE}/conversations/{{conversation:{UUID}}}"
    name = f"api:{DOMAIN}:conversation"

    @_bridge
    async def delete(self, caller: Caller, conversation: str) -> web.Response:
        """The conversation disappears; what it stored stays in the archive."""
        conversation = conversation.lower()
        result = await caller.json("DELETE", f"/v1/conversations/{conversation}", timeout=DELETE_TIMEOUT)
        caller.runtime.commands.forget(caller.user.id, conversation)
        return self.json(result)


class MessagesView(HomeAssistantView):
    """Reading the messages and sending one, with a live answer."""

    url = f"{BASE}/conversations/{{conversation:{UUID}}}/messages"
    name = f"api:{DOMAIN}:messages"

    @_bridge
    async def get(self, caller: Caller, conversation: str) -> web.Response:
        """The messages, whether an answer is arriving and whether a command waits for a yes."""
        conversation = conversation.lower()
        data = await caller.json("GET", f"/v1/conversations/{conversation}/messages")
        data["in_progress"] = (caller.user.id, conversation) in caller.runtime.turns
        if confirmation := caller.runtime.commands.waiting(caller.user.id, conversation):
            data["confirmation"] = confirmation
        return self.json(data)

    @_bridge
    async def post(self, caller: Caller, conversation: str) -> web.StreamResponse:
        """Start the turn and pass its events on as soon as they arrive."""
        runtime = caller.runtime
        message = await _read_message(caller)
        runtime.require_key()
        tools = await async_available_tools(runtime.hass)
        key = (caller.user.id, conversation.lower())
        if key in runtime.turns:
            raise ServerError("conversation_busy", status=409)
        turn = Turn(runtime, caller.user, caller.person, key[1], message, caller.texts, tools)
        runtime.turns[key] = turn
        await turn.async_accepted()
        return await _send_stream(caller.request, turn)


class StreamView(HomeAssistantView):
    """Resume an answer in progress, from another window or after closing it."""

    url = f"{BASE}/conversations/{{conversation:{UUID}}}/stream"
    name = f"api:{DOMAIN}:stream"

    @_bridge
    async def get(self, caller: Caller, conversation: str) -> web.StreamResponse:
        """All the events of the turn, from the first."""
        turn = caller.runtime.turns.get((caller.user.id, conversation.lower()))
        if turn is None:
            raise ServerError("not_found", caller.texts("error_no_answer"), 404)
        return await _send_stream(caller.request, turn)


async def _send_stream(request: web.Request, turn: Turn) -> web.StreamResponse:
    """If the browser leaves only this sending stops: the turn goes on."""
    response = web.StreamResponse(
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-store, no-transform",
            "X-Accel-Buffering": "no",
        }
    )
    await response.prepare(request)
    async for chunk in turn.async_read():
        await response.write(chunk)
    return response


async def _read_message(caller: Caller) -> dict[str, Any]:
    data = await caller.body()
    text, attachments = data.get("text", ""), data.get("attachments", [])
    if not isinstance(text, str):
        raise caller.invalid()
    if len(text) > MAX_TEXT:
        raise caller.invalid("error_text_too_long", limit=MAX_TEXT)
    if not isinstance(attachments, list) or any(type(a) is not int for a in attachments):
        raise caller.invalid()
    if len(attachments) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise caller.invalid("error_too_many_attachments", limit=MAX_ATTACHMENTS_PER_MESSAGE)
    if not text.strip() and not attachments:
        raise caller.invalid("error_empty_message")
    return {"text": text, "attachments": attachments}


class StopView(HomeAssistantView):
    """The Stop button."""

    url = f"{BASE}/conversations/{{conversation:{UUID}}}/stop"
    name = f"api:{DOMAIN}:stop"

    @_bridge
    async def post(self, caller: Caller, conversation: str) -> web.Response:
        """Stop the answer in progress."""
        conversation = conversation.lower()
        turn = caller.runtime.turns.get((caller.user.id, conversation))
        try:
            return self.json(await caller.json("POST", f"/v1/conversations/{conversation}/stop"))
        finally:
            # Even if the server does not answer: closing the stream stops it anyway.
            if turn is not None:
                await turn.async_stop()


class CommandView(HomeAssistantView):
    """Confirm or cancel a command that waits."""

    url = f"{BASE}/commands/{{command:{HEX}}}"
    name = f"api:{DOMAIN}:command"

    @_bridge
    async def post(self, caller: Caller, command: str) -> web.Response:
        """The server has no part in this: the command is all here."""
        confirm = (await caller.body()).get("confirm")
        if type(confirm) is not bool:
            raise caller.invalid()
        result = await caller.runtime.commands.async_decide(caller.texts, caller.user, command, confirm)
        if result is None:
            raise ServerError("not_found", caller.texts("error_command_gone"), 404)
        return self.json(result)


class UndoView(HomeAssistantView):
    """The Undo button of something that was saved."""

    url = f"{BASE}/operations/{{operation:{UUID}}}/undo"
    name = f"api:{DOMAIN}:undo"

    @_bridge
    async def post(self, caller: Caller, operation: str) -> web.Response:
        """Put things back as they were."""
        return self.json(await caller.json("POST", f"/v1/operations/{operation.lower()}/undo"))


async def _read_recipe(caller: Caller, with_version: bool = False) -> dict[str, Any]:
    """Only the fields of the contract, of the right type; the server checks the content."""
    too_long = ServerError("request_too_large", caller.texts("error_recipe_too_long"), 413)
    if (caller.request.content_length or 0) > MAX_RECIPE:
        raise too_long
    raw = bytearray()
    async for chunk in caller.request.content.iter_chunked(65_536):
        raw += chunk
        if len(raw) > MAX_RECIPE:
            raise too_long
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as err:
        raise caller.invalid() from err
    types = {"title": str, "description": str, "notes": str, "keywords": list, "data": dict}
    if with_version:
        types["version"] = int
    if (
        not isinstance(data, dict)
        or any(type(data.get(field)) is not kind for field, kind in types.items())
        or type(data.get("photo")) not in (int, type(None))
    ):
        raise caller.invalid()
    return {field: data.get(field) for field in (*types, "photo")}


class RecipesView(HomeAssistantView):
    """The recipes page: list and new recipe, without going through the assistant."""

    url = f"{BASE}/recipes"
    name = f"api:{DOMAIN}:recipes"

    @_bridge
    async def get(self, caller: Caller) -> web.Response:
        """All the recipes of the household."""
        return self.json(await caller.json("GET", "/v1/recipes"))

    @_bridge
    async def post(self, caller: Caller) -> web.Response:
        """Save a recipe written in the page."""
        recipe = await _read_recipe(caller)
        return self.json(await caller.json("POST", "/v1/recipes", json=recipe), 201)


class RecipeView(HomeAssistantView):
    """One recipe: reading, changing and archiving."""

    url = f"{BASE}/recipes/{{recipe:{NUMBER}}}"
    name = f"api:{DOMAIN}:recipe"

    @_bridge
    async def get(self, caller: Caller, recipe: str) -> web.Response:
        """The whole recipe."""
        return self.json(await caller.json("GET", f"/v1/recipes/{recipe}"))

    @_bridge
    async def put(self, caller: Caller, recipe: str) -> web.Response:
        """Change it, unless someone else did in the meantime."""
        new = await _read_recipe(caller, with_version=True)
        return self.json(await caller.json("PUT", f"/v1/recipes/{recipe}", json=new))

    @_bridge
    async def delete(self, caller: Caller, recipe: str) -> web.Response:
        """Archive it: Undo brings it back."""
        return self.json(await caller.json("DELETE", f"/v1/recipes/{recipe}"))


class ProposalsView(HomeAssistantView):
    """Nightly tidy-up: what the server suggests to put in order."""

    url = f"{BASE}/proposals"
    name = f"api:{DOMAIN}:proposals"

    @_bridge
    async def get(self, caller: Caller) -> web.Response:
        """Proposals still to decide."""
        return self.json(await caller.json("GET", "/v1/proposals"))


class ProposalView(HomeAssistantView):
    """Nothing changes in the archive until someone presses Apply."""

    url = f"{BASE}/proposals/{{proposal:{NUMBER}}}/{{choice:apply|ignore}}"
    name = f"api:{DOMAIN}:proposal"

    @_bridge
    async def post(self, caller: Caller, proposal: str, choice: str) -> web.Response:
        """Apply (like something saved, it can be undone) or ignore."""
        return self.json(await caller.json("POST", f"/v1/proposals/{proposal}/{choice}"))


class UploadView(HomeAssistantView):
    """Sending photos and PDFs, without keeping them in memory."""

    url = f"{BASE}/attachments"
    name = f"api:{DOMAIN}:attachments"

    @_bridge
    async def post(self, caller: Caller) -> web.Response:
        """Pass the file to the server while it arrives."""
        request = caller.request
        too_large = ServerError("attachment_too_large", status=413)
        # Some room for the headers of the form; the exact count is on the bytes that are read.
        if (request.content_length or 0) > MAX_ATTACHMENT + 65_536:
            raise too_large
        try:
            part = await (await request.multipart()).next()
        except (AssertionError, ValueError) as err:
            raise caller.invalid("error_file_missing") from err
        if not isinstance(part, BodyPartReader) or part.name != "file" or not part.filename:
            raise caller.invalid("error_file_missing")

        exceeded = False

        async def _chunks() -> AsyncIterator[bytes]:
            nonlocal exceeded
            count = 0
            while chunk := await part.read_chunk(65_536):
                count += len(chunk)
                if count > MAX_ATTACHMENT:
                    exceeded = True
                    raise ValueError("file too large")
                yield chunk

        form = aiohttp.FormData(quote_fields=False)
        form.add_field(
            "file",
            _chunks(),
            filename=FORBIDDEN_CHARACTERS.sub("_", part.filename)[-200:],
            content_type=part.headers.get("Content-Type", "application/octet-stream"),
        )
        try:
            return self.json(await caller.json("POST", "/v1/attachments", timeout=FILE_TIMEOUT, data=form), 201)
        except (ServerError, ValueError, aiohttp.ClientError, OSError) as err:
            if exceeded:
                raise too_large from err
            if isinstance(err, ServerError):
                raise
            raise ServerError("server_unreachable") from err


async def _read_recording(caller: Caller) -> bytearray:
    """The WAV of a dictation, in memory: it is needed whole if it has to be sent again."""
    too_large = ServerError("recording_too_large", status=413)
    if (caller.request.content_length or 0) > MAX_RECORDING + 65_536:
        raise too_large
    audio = bytearray()
    try:
        part = await (await caller.request.multipart()).next()
        if not isinstance(part, BodyPartReader) or part.name != "file":
            raise caller.invalid("error_file_missing")
        while chunk := await part.read_chunk(65_536):
            audio += chunk
            if len(audio) > MAX_RECORDING:
                raise too_large
    except (AssertionError, ValueError) as err:
        raise caller.invalid("error_file_missing") from err
    return audio


class TranscriptionView(HomeAssistantView):
    """Dictation: the voice becomes text. The recording is not kept."""

    url = f"{BASE}/transcription"
    name = f"api:{DOMAIN}:transcription"

    @_bridge
    async def post(self, caller: Caller) -> web.Response:
        """The words that were said."""
        caller.runtime.require_key()
        audio = await _read_recording(caller)

        async def _send() -> dict[str, Any]:
            form = aiohttp.FormData(quote_fields=False)
            form.add_field("file", audio, filename="dictation.wav", content_type="audio/wav")
            return await caller.json("POST", "/v1/transcription", timeout=TRANSCRIPTION_TIMEOUT, data=form)

        return self.json(await caller.runtime.async_with_key(_send))


class SpeechView(HomeAssistantView):
    """A part of an answer read aloud. The audio is not kept."""

    url = f"{BASE}/conversations/{{conversation:{UUID}}}/messages/{{message:{NUMBER}}}/speech"
    name = f"api:{DOMAIN}:speech"

    @_bridge
    async def post(self, caller: Caller, conversation: str, message: str) -> web.Response:
        """The server takes the text: the browser only sends the number of the part."""
        part = (await caller.body()).get("part")
        if type(part) is not int or part < 0:
            raise caller.invalid()
        caller.runtime.require_key()

        async def _send() -> web.Response:
            source = await caller.runtime.client.open(
                "POST",
                f"/v1/conversations/{conversation.lower()}/messages/{message}/speech",
                person=caller.person,
                timeout=SPEECH_TIMEOUT,
                json={"part": part},
            )
            try:
                if source.content_type != "audio/mpeg":
                    raise ServerError("invalid_answer")
                audio = await source.read()
            except (aiohttp.ClientError, OSError, TimeoutError) as err:
                raise ServerError("server_unreachable") from err
            finally:
                source.close()
            return web.Response(
                body=audio,
                headers={
                    **{n: source.headers[n] for n in SPEECH_HEADERS if n in source.headers},
                    "Content-Type": "audio/mpeg",
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        return await caller.runtime.async_with_key(_send)


async def _pass_on(request: web.Request, source: aiohttp.ClientResponse, headers: dict[str, str]) -> web.StreamResponse:
    """Send a file chunk by chunk, as it arrives from the server."""
    response = web.StreamResponse(
        status=source.status,
        headers={
            **headers,
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
        },
    )
    response.content_length = source.content_length
    await response.prepare(request)
    async for chunk in source.content.iter_any():
        await response.write(chunk)
    return response


class AttachmentView(HomeAssistantView):
    """Reading an attachment."""

    url = f"{BASE}/attachments/{{attachment:{NUMBER}}}"
    name = f"api:{DOMAIN}:attachment"

    @_bridge
    async def get(self, caller: Caller, attachment: str) -> web.StreamResponse:
        """Unsafe types can only be downloaded."""
        source = await caller.runtime.client.open(
            "GET", f"/v1/attachments/{attachment}", person=caller.person, timeout=FILE_TIMEOUT
        )
        try:
            inline = source.content_type in INLINE_TYPES
            disposition = source.content_disposition
            name = (disposition and disposition.filename) or f"attachment-{attachment}"
            return await _pass_on(
                caller.request,
                source,
                {
                    "Content-Type": source.content_type if inline else "application/octet-stream",
                    "Content-Disposition": (
                        f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(name, safe='')}"
                    ),
                },
            )
        finally:
            source.close()


class MediaView(HomeAssistantView):
    """Pictures and clips of the cameras; the permission is checked again every time."""

    url = f"{BASE}/media/{{media:{HEX}}}"
    name = f"api:{DOMAIN}:media"
    thumbnail = False

    @_bridge
    async def get(self, caller: Caller, media: str) -> web.StreamResponse:
        """With byte ranges: without them an iPhone does not play videos."""
        headers = caller.request.headers
        source = await caller.runtime.client.open(
            "GET",
            f"/v1/media/{media}",
            person=caller.person,
            timeout=FILE_TIMEOUT,
            params={"thumbnail": "1"} if self.thumbnail else {},
            extra={n: headers[n] for n in ("Range", "If-Range") if n in headers},
        )
        try:
            if source.content_type not in MEDIA_TYPES:
                raise ServerError("invalid_answer")
            return await _pass_on(
                caller.request,
                source,
                {
                    **{n: source.headers[n] for n in MEDIA_HEADERS if n in source.headers},
                    "Content-Type": source.content_type,
                },
            )
        finally:
            source.close()


class ThumbnailView(MediaView):
    """A small picture, for clips too."""

    url = f"{MediaView.url}/thumbnail"
    name = f"api:{DOMAIN}:media:thumbnail"
    thumbnail = True


@callback
def async_register_views(hass: HomeAssistant) -> None:
    """HTTP views cannot be removed: they are registered only once."""
    if hass.data.get(_REGISTERED):
        return
    for view in (
        SettingsView,
        ConversationsView,
        ConversationView,
        MessagesView,
        StreamView,
        StopView,
        CommandView,
        UndoView,
        RecipesView,
        RecipeView,
        ProposalsView,
        ProposalView,
        UploadView,
        TranscriptionView,
        SpeechView,
        AttachmentView,
        MediaView,
        ThumbnailView,
    ):
        hass.http.register_view(view)
    hass.data[_REGISTERED] = True
