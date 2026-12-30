"""HTTPS API for Home Assistant (docs/server-api.md). Home Assistant authenticates people; here the shared token is checked."""

import asyncio
import hmac
import json
import logging
import re
import unicodedata
from datetime import datetime
from urllib.parse import quote, unquote

from aiohttp import web

from . import API, __version__, dictation, languages, recipes, speaker, speech
from .archive import Archive, Author
from .attachments import Attachments
from .cameras import Cameras
from .catalog import Catalog
from .chat import Chat, Turn
from .db import Database
from .errors import ServiceError, invalid, not_found
from .exchange import Exchange
from .ha import HaRequests
from .internet import Internet, Pages, Proxy
from .languages import say
from .mcp import ExtraServers
from .omp import Group
from .settings import VOICES, Home, ModelConfig, Settings
from .tidy_up import TidyUp
from .tools import CAMERA_TOOLS, TOOLS, Tools, offered

log = logging.getLogger(__name__)
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
KEEP_ALIVE_S = 15
# `image` is the address the photo was copied from: the page neither sees it nor changes it.
_FORM_FIELDS = tuple(f for f in recipes.FIELDS if f not in ("image", "description", "notes"))


def _error(status: int, code: str, message: str) -> web.Response:
    return web.json_response({"code": code, "message": message}, status=status)


@web.middleware
async def _errors(request: web.Request, handler):
    try:
        return await handler(request)
    except ServiceError as err:
        return _error(err.status, err.code, err.message)
    except web.HTTPException as err:
        code = {404: "not_found", 413: "request_too_large"}.get(err.status, "invalid_request")
        return _error(err.status, code, say("bad_request"))
    except (asyncio.CancelledError, ConnectionError):
        raise
    except Exception:
        log.exception("Unexpected error: %s %s", request.method, request.path)
        return _error(500, "internal_error", say("internal_error"))


async def _body(request: web.Request) -> dict:
    try:
        data = json.loads(await request.read())
    except (ValueError, RecursionError):
        raise invalid("The body must be JSON.") from None
    if not isinstance(data, dict):
        raise invalid("The body must be a JSON object.")
    return data


async def _chunks(part):
    while b := await part.read_chunk(65536):
        yield b


async def _recording(request: web.Request) -> bytearray:
    """The WAV of the dictation, all in memory: it does not end on disk."""
    if (request.content_length or 0) > dictation.MAX_WAV + 65_536:
        raise dictation.too_large()
    if not request.content_type.startswith("multipart/"):
        raise invalid("The recording is sent as multipart, field `file`.")
    try:
        async for part in await request.multipart():
            if getattr(part, "name", None) == "file":
                audio = bytearray()
                async for b in _chunks(part):
                    audio += b
                    if len(audio) > dictation.MAX_WAV:
                        raise dictation.too_large()
                return audio
            await part.release()
    except ValueError:
        raise invalid("Recording not readable.") from None
    raise invalid("The field `file` is missing.")


def _user(request: web.Request) -> tuple[str, str]:
    uid = request.headers.get("X-User-Id", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", uid):
        raise ServiceError(400, "user_missing", say("user_missing"))
    name = unquote(request.headers.get("X-User-Name", ""))
    # It ends in the first line of the message to the model: one line only, without brackets.
    name = "".join(c for c in name if unicodedata.category(c)[0] in "LMN" or c in " .'-:")
    return uid, " ".join(name.split())[:60]


def _cameras(request: web.Request) -> frozenset[str]:
    """The cameras Home Assistant lets this person see. Header missing: none."""
    return frozenset(filter(None, (n.strip() for n in request.headers.get("X-User-Cameras", "").split(","))))


def _recipe_from_page(body: dict) -> dict:
    """The form of the page is the whole recipe: a field that is not there is empty."""
    title, keywords, data, photo = body.get("title"), body.get("keywords") or [], body.get("data") or {}, body.get("photo")
    description, notes = body.get("description") or "", body.get("notes") or ""
    if not isinstance(title, str) or len(title) > 255:
        raise invalid(say("title_too_long"))
    if not (isinstance(keywords, list) and len(keywords) <= 40 and all(isinstance(w, str) and len(w) <= 60 for w in keywords)):
        raise invalid(say("keywords_limit"))
    if not isinstance(data, dict) or set(data) - set(_FORM_FIELDS):
        raise invalid(f"`data` has only: {', '.join(_FORM_FIELDS)}.")
    if photo is not None and (type(photo) is not int or not 0 < photo < 2**63):
        raise invalid("The photo is the id of an attachment.")
    return {"title": title, "data": dict.fromkeys(_FORM_FIELDS) | data | {"description": description, "notes": notes},
            "keywords": list(dict.fromkeys(w for w in (" ".join(w.split()) for w in keywords) if w)), "photo": photo}


class Api:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._token = settings.token.encode()
        self.db = Database(settings)
        self.ha = HaRequests()
        self.catalog = Catalog([*TOOLS, *CAMERA_TOOLS], settings.direct_tools, (speaker.UNDO,))
        self.extra = ExtraServers()
        self.group = Group(settings, self.catalog, lambda: self.chat.tools_now())
        self.archive = Archive(self.db)
        self.attachments = Attachments(self.db, settings.attachments)
        self.exchange = Exchange(settings)
        self.cameras = Cameras(settings, self.db)
        pages = Pages(self.db)
        self.proxy = self.group.proxy = Proxy(lambda: self.group.processes, self.group.trusted, Internet(pages).respond)
        tools = Tools(self.archive, self.attachments, self.cameras, pages, self.proxy.image)
        self.chat = Chat(settings, self.db, self.archive, self.attachments, tools, self.group, self.ha, self.catalog, self.extra,
                         self.exchange)
        self.tidy_up = TidyUp(settings, self.db, self.archive, tools, self.chat)

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._language, _errors, self._authenticate], client_max_size=300_000)
        app.add_routes([
            web.put("/v1/configuration", self.configure),
            web.get("/v1/health", self.health),
            web.get("/v1/voices", self.voices),
            web.get("/v1/conversations", self.conversations),
            web.post("/v1/conversations", self.new_conversation),
            web.delete(f"/v1/conversations/{{id:{UUID}}}", self.delete),
            web.get(f"/v1/conversations/{{id:{UUID}}}/messages", self.messages),
            web.post(f"/v1/conversations/{{id:{UUID}}}/messages", self.write),
            web.post(f"/v1/conversations/{{id:{UUID}}}/stop", self.stop),
            web.post(f"/v1/conversations/{{id:{UUID}}}/messages/{{mid:\\d{{1,18}}}}/speech", self.speech),
            web.post(f"/v1/operations/{{id:{UUID}}}/undo", self.undo),
            web.post("/v1/attachments", self.upload),
            web.get(r"/v1/attachments/{id:\d{1,18}}", self.download),
            web.post("/v1/transcription", self.transcription),
            web.post("/v1/voice/transcription", self.voice_transcription),
            web.post(f"/v1/voice/conversations/{{id:{UUID}}}/messages", self.voice_write),
            web.post(f"/v1/voice/conversations/{{id:{UUID}}}/messages/{{mid:\\d{{1,18}}}}/speech", self.voice_speech),
            web.get("/v1/media/{id:[0-9a-f]{32}}", self.media),
            web.get("/v1/due-dates", self.due_dates),
            web.get("/v1/recipes", self.recipes),
            web.post("/v1/recipes", self.new_recipe),
            web.get(r"/v1/recipes/{id:\d{1,18}}", self.recipe),
            web.put(r"/v1/recipes/{id:\d{1,18}}", self.change_recipe),
            web.delete(r"/v1/recipes/{id:\d{1,18}}", self.archive_recipe),
            web.get("/v1/proposals", self.proposals),
            web.post(r"/v1/proposals/{id:\d{1,18}}/apply", self.apply),
            web.post(r"/v1/proposals/{id:\d{1,18}}/ignore", self.ignore),
            web.post("/v1/ha-requests/{id:[0-9a-f]{32}}", self.ha_answer),
        ])
        app.on_startup.append(self._start)
        app.on_shutdown.append(self._close)
        return app

    async def _start(self, _app) -> None:
        for folder in (self._settings.attachments, self._settings.sessions):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db.start()
        await self.catalog.start()
        await self.proxy.start()
        self.group.start()
        self.exchange.start()
        self.cameras.start()
        self.tidy_up.start()

    async def _close(self, _app) -> None:
        await self.tidy_up.close()
        await self.chat.close()
        await self.exchange.close()
        await self.proxy.close()
        await self.extra.close()
        await self.cameras.close()
        await self.db.close()

    @web.middleware
    async def _language(self, request: web.Request, handler):
        wanted = request.headers.get("X-User-Language", "")
        languages.current.set(languages.get(wanted if languages.valid(wanted) else self._settings.home.language))
        return await handler(request)

    @web.middleware
    async def _authenticate(self, request: web.Request, handler):
        given = request.headers.get("Authorization", "").encode("utf-8", "surrogateescape")
        if not hmac.compare_digest(given, b"Bearer " + self._token):
            return _error(401, "wrong_token", say("wrong_token"))
        return await handler(request)

    # --- configuration -------------------------------------------------------

    async def configure(self, request: web.Request) -> web.Response:
        body = await _body(request)
        models, home = ModelConfig.pair_from_json(body, self._settings.test_addresses), Home.from_json(body)
        self._settings.home = home
        self.extra.configure(home.mcp_servers)
        self.group.configure(*models)
        self.exchange.household_changed()
        return web.json_response({"configured": True})

    async def health(self, _request: web.Request) -> web.Response:
        try:
            cost = round(await self.chat.month_cost(), 4)
        except ServiceError:
            cost = None
        model, fallback = self.group.model, self.group.fallback
        return web.json_response({
            "status": "degraded" if cost is None else "ok", "api": API, "version": __version__, "configured": model is not None,
            "database": cost is not None, "provider": model.provider if model else "", "model": model.model if model else "",
            "fallback": fallback.provider if fallback else "", "last_fallback_reason": self.group.last_reason,
            "processes": len(self.group.processes), "month_cost_usd": cost, "monthly_limit_usd": self.chat.limit_usd,
            "cameras": self.cameras.active,
        })

    async def voices(self, _request: web.Request) -> web.Response:
        available = any(m and m.provider == "mistral" for m in (self.group.model, self.group.fallback))
        return web.json_response({"voices": VOICES, "available": available})

    # --- conversations ---------------------------------------------------------

    async def conversations(self, request: web.Request) -> web.Response:
        uid, _ = _user(request)
        return web.json_response(await self.chat.conversations(uid))

    async def new_conversation(self, request: web.Request) -> web.Response:
        uid, _ = _user(request)
        return web.json_response(await self.chat.new(uid), status=201)

    async def delete(self, request: web.Request) -> web.Response:
        uid, name = _user(request)
        await self.chat.delete(uid, name, request.match_info["id"])
        return web.json_response({"deleted": True})

    async def messages(self, request: web.Request) -> web.Response:
        uid, _ = _user(request)
        return web.json_response(await self.chat.messages(uid, request.match_info["id"], _cameras(request)))

    async def write(self, request: web.Request) -> web.StreamResponse:
        uid, name = _user(request)
        body = await _body(request)
        return await self._stream(request, await self.chat.begin(
            uid, name, request.match_info["id"], body.get("text", ""), body.get("attachments") or [], _cameras(request),
            body.get("confirmation"), offered(body.get("tools"))))

    async def voice_write(self, request: web.Request) -> web.StreamResponse:
        uid, name = _user(request)
        body = await _body(request)
        question, limits, tools = speaker.check_question(body), speaker.check_permissions(body), offered(body.get("tools"))
        # Personal tools are never used aloud, whatever is switched on.
        tools = {n: t for n, t in tools.items() if not t.private}
        limits.offered = {n: t.speaker_permission for n, t in tools.items()}
        return await self._stream(request, await self.chat.begin(
            uid, name, request.match_info["id"], question, [], _cameras(request), body.get("confirmation"), tools, limits))

    @staticmethod
    async def _stream(request: web.Request, turn: Turn) -> web.StreamResponse:
        stream = web.StreamResponse(headers={
            "Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        try:
            await stream.prepare(request)
            event, silence = "", 0
            while event not in ("done", "error"):
                try:
                    async with asyncio.timeout(1):
                        event, body = await turn.queue.get()
                except TimeoutError:
                    # Once a second it looks whether someone is still on the other side.
                    if request.transport is None or request.transport.is_closing():
                        raise ConnectionResetError from None
                    silence += 1
                    if silence % KEEP_ALIVE_S == 0:
                        await stream.write(b": waiting\n\n")
                    continue
                silence = 0
                await stream.write(f"event: {event}\ndata: {json.dumps(body, ensure_ascii=False)}\n\n".encode())
            await stream.write_eof()
        except (ConnectionError, asyncio.CancelledError):
            turn.stop("interrupted")
            raise
        return stream

    async def stop(self, request: web.Request) -> web.Response:
        uid, _ = _user(request)
        return web.json_response({"stopped": await self.chat.stop(uid, request.match_info["id"])})

    async def undo(self, request: web.Request) -> web.Response:
        uid, name = _user(request)
        return web.json_response(await self.archive.undo(Author(uid, name), request.match_info["id"]))

    async def speech(self, request: web.Request) -> web.Response:
        uid, _ = _user(request)
        part = (await _body(request)).get("part")
        if type(part) is not int or part < 0:
            raise invalid("`part` is the number of the part, from 0.")
        conversation = request.match_info["id"]
        audio, parts = await speech.speak(self.chat, self._settings.home.reading_voice, uid, conversation,
                                          int(request.match_info["mid"]), part)
        headers = {"Content-Type": "audio/mpeg", "Cache-Control": "no-store", "X-Parts": str(parts)}
        try:
            total = await self.chat.cost(uid, conversation)
            headers |= {"X-Cost": str(total["cost"]), "X-Currency": total["currency"]}
        except ServiceError:
            pass  # the audio is paid: it is delivered even without knowing the total
        return web.Response(body=audio, headers=headers)

    async def voice_speech(self, request: web.Request) -> web.Response:
        return await speaker.while_listening(request, self.speech(request))

    # --- files and dictation -----------------------------------------------------

    async def upload(self, request: web.Request) -> web.Response:
        uid, _ = _user(request)
        if not request.content_type.startswith("multipart/"):
            raise invalid("The file is sent as multipart, field `file`.")
        try:
            async for part in await request.multipart():
                if getattr(part, "name", None) == "file":
                    saved = await self.attachments.save(uid, unquote(part.filename or ""), _chunks(part))
                    return web.json_response(saved, status=201)
                await part.release()
        except ValueError:
            raise invalid("File not readable.") from None
        raise invalid("The field `file` is missing.")

    async def download(self, request: web.Request) -> web.StreamResponse:
        uid, _ = _user(request)
        row = await self.attachments.row(uid, int(request.match_info["id"]))
        if not row["file"].is_file():
            raise not_found("file")
        # Only images open in the page; the type comes from the content, not from who uploaded it.
        how = "inline" if row["mime"].startswith("image/") else "attachment"
        mime = "text/plain; charset=utf-8" if row["mime"] == "text/plain" else row["mime"]
        return web.FileResponse(row["file"], headers={
            "Content-Type": mime, "Content-Disposition": f"{how}; filename*=UTF-8''{quote(row['name'], safe='')}",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600"})

    async def transcription(self, request: web.Request) -> web.Response:
        _user(request)
        audio = await _recording(request)
        return web.json_response({"text": await dictation.transcribe(self.chat, audio)})

    async def voice_transcription(self, request: web.Request) -> web.Response:
        _user(request)
        audio = await _recording(request)
        return web.json_response({"text": await speaker.while_listening(
            request, dictation.transcribe(self.chat, audio, mistral_only=True))})

    async def media(self, request: web.Request) -> web.StreamResponse:
        uid, _ = _user(request)
        mime, content = await self.cameras.open(uid, _cameras(request), request.match_info["id"],
                                                request.query.get("thumbnail") == "1")
        headers = {"Content-Type": mime, "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=600"}
        if isinstance(content, bytes):
            return web.Response(body=content, headers=headers)
        return web.FileResponse(content, headers=headers)  # it handles by itself the requests for a part

    # --- archive -------------------------------------------------------------------

    async def due_dates(self, request: web.Request) -> web.Response:
        days = request.query.get("within_days", "30")
        if not re.fullmatch(r"[0-9]{1,4}", days) or int(days) > 3660:
            raise invalid("within_days must be a number from 0 to 3660.")
        today = datetime.now(self._settings.home.zone).date()
        return web.json_response({"due_dates": await self.archive.due_dates(int(days), today)})

    async def recipes(self, request: web.Request) -> web.Response:
        _user(request)
        return web.json_response({"recipes": await self.archive.recipes()})

    async def recipe(self, request: web.Request) -> web.Response:
        _user(request)
        return web.json_response(await self.archive.recipe(int(request.match_info["id"])))

    async def new_recipe(self, request: web.Request) -> web.Response:
        uid, name = _user(request)
        fields = _recipe_from_page(await _body(request))
        try:
            made, op = await self.archive.save_entry(Author(uid, name), "recipe", **fields)
        except ServiceError as err:
            if err.code != "already_exists":
                raise
            raise ServiceError(409, "already_exists", say("entry_exists")) from None
        return web.json_response({"recipe": await self.archive.recipe(made["id"]), "operation_id": op.id}, status=201)

    async def change_recipe(self, request: web.Request) -> web.Response:
        uid, name = _user(request)
        body = await _body(request)
        fields = _recipe_from_page(body)
        version = body.get("version")
        if type(version) is not int:
            raise invalid("The version of the recipe is missing.")
        entry_id = int(request.match_info["id"])
        await self.archive.recipe(entry_id)  # only recipes not archived
        try:
            _, op = await self.archive.update_entry(Author(uid, name), entry_id, version, **fields)
        except ServiceError as err:
            if err.code != "changed_meanwhile":
                raise
            raise ServiceError(409, err.code, say("recipe_changed")) from None
        return web.json_response({"recipe": await self.archive.recipe(entry_id), "operation_id": op.id})

    async def archive_recipe(self, request: web.Request) -> web.Response:
        uid, name = _user(request)
        entry_id = int(request.match_info["id"])
        version = (await self.archive.recipe(entry_id))["version"]
        _, op = await self.archive.update_entry(Author(uid, name), entry_id, version, status="archived")
        return web.json_response({"operation_id": op.id})

    async def proposals(self, request: web.Request) -> web.Response:
        _user(request)
        return web.json_response({"proposals": await self.tidy_up.waiting()})

    async def apply(self, request: web.Request) -> web.Response:
        uid, name = _user(request)
        return web.json_response(await self.tidy_up.apply(Author(uid, name), int(request.match_info["id"])))

    async def ignore(self, request: web.Request) -> web.Response:
        _user(request)
        await self.tidy_up.ignore(int(request.match_info["id"]))
        return web.json_response({"ignored": True})

    async def ha_answer(self, request: web.Request) -> web.Response:
        self.ha.answer(request.match_info["id"], await _body(request))
        return web.json_response({"accepted": True})
