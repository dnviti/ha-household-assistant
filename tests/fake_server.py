"""A fake household server with the contract of `docs/server-api.md`. No AI, no database."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import copy
from datetime import UTC, datetime, timedelta
import hashlib
import ipaddress
import json
from pathlib import Path
import ssl
from typing import Any
import uuid

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

TOKEN = "test-token"
DELETED = "This conversation does not exist any more: it was deleted. Open a new one."


def make_certificate(folder: Path, name: str) -> tuple[ssl.SSLContext, str]:
    """A self-signed certificate and its SHA-256 fingerprint."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    file = folder / f"{name}.pem"
    file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(file)
    fingerprint = hashlib.sha256(certificate.public_bytes(serialization.Encoding.DER)).hexdigest()
    return context, fingerprint


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class FakeServer:
    """Records the requests and answers as in the contract."""

    def __init__(self, ssl_context: ssl.SSLContext) -> None:
        self.ssl_context = ssl_context
        self.port = 0
        self.token = TOKEN
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []
        self.configuration: dict[str, Any] | None = None
        # Why the next configuration is refused.
        self.refuses = ""
        self.voices = [{"id": "voice_it", "name": "Bruna", "language": "it"}]
        # Requests to Home Assistant: id -> answer
        self.ha_answers: dict[str, dict[str, Any]] = {}
        self.proposals: list[dict[str, Any]] = []
        # Proposals that can no longer be applied: an entry has changed.
        self.outdated: set[int] = set()
        self.media: dict[str, tuple[str, bytes]] = {}
        self.due_dates: list[dict[str, Any]] = []
        self.conversations: dict[str, dict[str, Any]] = {}
        self.deleted: set[str] = set()
        # Conversations that cannot be deleted: id -> (status, code, message)
        self.stubborn: dict[str, tuple[int, str, str]] = {}
        self.attachments: dict[int, tuple[str, str, bytes]] = {}
        # What a transcription gives back, and the recordings that arrived: (name, type, bytes).
        self.dictated = "Some dictated text."
        self.dictations: list[tuple[str, str, bytes]] = []
        # The parts of an answer read aloud in the chat.
        self.readings: list[bytes] = [b"ID3 first part", b"ID3 second part"]
        self.events: list[tuple[str, Any]] = [("text", {"delta": "Hello"}), ("done", {"message_id": 2})]
        # The speaker: the recordings and the MP3 of every part of the answer.
        self.heard: list[bytes] = []
        self.voice: list[bytes] = []
        # Requests to hold ("transcription", "speech:1") and those that Home Assistant gave up.
        self.held: set[str] = set()
        self.abandoned: list[str] = []
        self.pause = 0.0
        # Like the real server: after a request to Home Assistant the turn waits for the answer.
        self.waits_for_ha = False
        # If present, the turn stops after the first event until it is set.
        self.go_ahead: asyncio.Event | None = None
        self.stopped: list[str] = []
        # Recipes as in the detail, plus "active"; and what to put back when an operation is undone.
        self.recipes: dict[int, dict[str, Any]] = {}
        self.recipe_operations: dict[str, tuple[int, dict[str, Any] | None]] = {}
        self.on_turn: Callable[[dict[str, Any]], None] | None = None
        self._runner: web.AppRunner | None = None

    @property
    def url(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    async def start(self) -> None:
        app = web.Application(client_max_size=30 * 1024 * 1024, middlewares=[self._check])
        app.add_routes(
            [
                web.get("/v1/health", self._health),
                web.get("/v1/voices", self._voices),
                web.put("/v1/configuration", self._configure),
                web.post("/v1/ha-requests/{id}", self._ha_answer),
                web.get("/v1/media/{id}", self._media),
                web.get("/v1/proposals", self._list_proposals),
                web.post("/v1/proposals/{id}/{choice}", self._decide),
                web.get("/v1/due-dates", self._due_dates),
                web.get("/v1/conversations", self._list),
                web.post("/v1/conversations", self._new),
                web.delete("/v1/conversations/{id}", self._delete),
                web.get("/v1/conversations/{id}/messages", self._messages),
                web.post("/v1/conversations/{id}/messages", self._turn),
                web.post("/v1/conversations/{id}/stop", self._stop),
                web.post("/v1/conversations/{id}/messages/{mid}/speech", self._speech),
                web.post("/v1/operations/{id}/undo", self._undo),
                web.post("/v1/attachments", self._upload),
                web.get("/v1/attachments/{id}", self._download),
                web.post("/v1/transcription", self._transcription),
                web.post("/v1/voice/transcription", self._voice_transcription),
                web.post("/v1/voice/conversations/{id}/messages", self._turn),
                web.post("/v1/voice/conversations/{id}/messages/{mid}/speech", self._voice_speech),
                web.get("/v1/recipes", self._list_recipes),
                web.post("/v1/recipes", self._new_recipe),
                web.get("/v1/recipes/{id}", self._recipe),
                web.put("/v1/recipes/{id}", self._change_recipe),
                web.delete("/v1/recipes/{id}", self._archive_recipe),
            ]
        )
        self._runner = web.AppRunner(app, handler_cancellation=True, shutdown_timeout=1, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", self.port, ssl_context=self.ssl_context).start()
        self.port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    def calls(self, method: str, path: str) -> list[tuple[dict[str, str], Any]]:
        return [(h, b) for m, p, h, b in self.requests if (m, p) == (method, path)]

    @web.middleware
    async def _check(self, request: web.Request, handler: Any) -> web.StreamResponse:
        body = await request.json() if request.content_type == "application/json" else None
        self.requests.append((request.method, request.path, dict(request.headers), body))
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return _error(401, "wrong_token", "Access denied.")
        return await handler(request)

    async def _health(self, _request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "api": 1, "configured": self.configuration is not None})

    async def _voices(self, _request: web.Request) -> web.Response:
        return web.json_response({"voices": self.voices, "available": True})

    async def _configure(self, request: web.Request) -> web.Response:
        if self.refuses:
            return _error(400, "invalid_request", self.refuses)
        self.configuration = await request.json()
        return web.json_response({"configured": True})

    async def _ha_answer(self, request: web.Request) -> web.Response:
        self.ha_answers[request.match_info["id"]] = await request.json()
        return web.json_response({"accepted": True})

    async def _media(self, request: web.Request) -> web.StreamResponse:
        if request.match_info["id"] not in self.media:
            return _error(410, "media_expired", "Frigate has already deleted this video.")
        mime, content = self.media[request.match_info["id"]]
        if "thumbnail" in request.query:
            return web.Response(body=self.media["thumbnail"][1], content_type="image/jpeg")
        asked = request.http_range
        headers = {"Accept-Ranges": "bytes"}
        if asked.start is None and asked.stop is None:
            return web.Response(body=content, content_type=mime, headers=headers)
        if (asked.start or 0) >= len(content):
            return web.Response(status=416)
        start, stop, _ = asked.indices(len(content))
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{len(content)}"
        return web.Response(status=206, body=content[start:stop], content_type=mime, headers=headers)

    async def _list_proposals(self, _request: web.Request) -> web.Response:
        return web.json_response({"proposals": self.proposals})

    async def _decide(self, request: web.Request) -> web.Response:
        number = int(request.match_info["id"])
        found = next((p for p in self.proposals if p["id"] == number), None)
        if found is None:
            return _error(404, "not_found", "This proposal has already been decided.")
        if number in self.outdated and request.match_info["choice"] == "apply":
            return _error(409, "proposal_outdated", "The entry has changed: the proposal is no longer valid.")
        self.proposals.remove(found)
        if request.match_info["choice"] == "ignore":
            return web.json_response({"ignored": True})
        return web.json_response({"id": str(uuid.uuid4()), "summary": found["summary"]})

    async def _due_dates(self, _request: web.Request) -> web.Response:
        return web.json_response({"due_dates": self.due_dates})

    async def _list(self, _request: web.Request) -> web.Response:
        rows = [{k: v for k, v in c.items() if k != "messages"} for c in self.conversations.values()]
        return web.json_response({"conversations": rows, "currency": "EUR"})

    async def _new(self, _request: web.Request) -> web.Response:
        new = {"id": str(uuid.uuid4()), "title": "", "created_at": _now(), "updated_at": _now()}
        self.conversations = {new["id"]: {**new, "messages": []}, **self.conversations}
        return web.json_response(new, status=201)

    async def _delete(self, request: web.Request) -> web.Response:
        identifier = request.match_info["id"]
        if identifier in self.stubborn:
            return _error(*self.stubborn[identifier])
        if self.conversations.pop(identifier, None) is None:
            return _error(404, "not_found", DELETED)
        self.deleted.add(identifier)
        return web.json_response({"deleted": True})

    async def _messages(self, request: web.Request) -> web.Response:
        if not (conversation := self.conversations.get(request.match_info["id"])):
            return _error(404, "not_found", "Conversation not found.")
        return web.json_response(
            {"messages": conversation["messages"], "cost": conversation.get("cost", 0), "currency": "EUR"}
        )

    async def _turn(self, request: web.Request) -> web.StreamResponse:
        if self.configuration is None:
            return _error(409, "configuration_missing", "The configuration is missing.")
        if request.match_info["id"] in self.deleted:
            return _error(404, "not_found", DELETED)
        asked = await request.json()
        if self.on_turn:
            self.on_turn(asked)
        conversation = self.conversations.get(request.match_info["id"], {"messages": []})
        messages = conversation["messages"]
        attachments = [
            {"id": a, "name": self.attachments[a][0], "mime": self.attachments[a][1]}
            for a in asked.get("attachments", [])
            if a in self.attachments
        ]
        messages.append(
            {"id": len(messages) + 1, "role": "user", "text": asked["text"], "created_at": _now(),
             "data": {"attachments": attachments}}
        )  # fmt: skip
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        text, data_out = "", {}
        for index, (name, data) in enumerate(self.events):
            data = data() if callable(data) else data
            await response.write(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode())
            while self.waits_for_ha and name == "ha_request" and data["id"] not in self.ha_answers:
                await asyncio.sleep(0.01)
            text += data.get("delta", "") if name == "text" else ""
            if name == "cost":
                conversation["cost"] = data["cost"]
            if index == 0 and self.go_ahead is not None:
                await self.go_ahead.wait()
            await asyncio.sleep(self.pause)
        messages.append({"id": len(messages) + 1, "role": "assistant", "text": text, "created_at": _now(), "data": data_out})
        return response

    async def _stop(self, request: web.Request) -> web.Response:
        self.stopped.append(request.match_info["id"])
        return web.json_response({"stopped": True})

    def add_recipe(self, title: str, data: dict[str, Any], **more: Any) -> dict[str, Any]:
        number = max(self.recipes, default=0) + 1
        self.recipes[number] = {
            "id": number, "version": 1, "title": title, "description": "", "notes": "", "keywords": [],
            "data": data, "photo": None, "attachments": [], "created_at": _now(), "updated_at": _now(),
            "active": True, **more,
        }  # fmt: skip
        return self.recipes[number]

    def _active(self, request: web.Request) -> dict[str, Any] | None:
        recipe = self.recipes.get(int(request.match_info["id"]))
        return recipe if recipe and recipe["active"] else None

    def _operation(self, number: int, before: dict[str, Any] | None) -> str:
        identifier = str(uuid.uuid4())
        self.recipe_operations[identifier] = (number, before)
        return identifier

    @staticmethod
    def _detail(recipe: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in recipe.items() if k != "active"}

    async def _list_recipes(self, _request: web.Request) -> web.Response:
        rows = [
            {k: r[k] for k in ("id", "title", "description", "keywords", "photo", "created_at", "updated_at")}
            for r in self.recipes.values()
            if r["active"]
        ]
        return web.json_response({"recipes": rows})

    async def _recipe(self, request: web.Request) -> web.Response:
        if not (recipe := self._active(request)):
            return _error(404, "not_found", "Recipe not found.")
        return web.json_response(self._detail(recipe))

    async def _new_recipe(self, request: web.Request) -> web.Response:
        recipe = self.add_recipe(**await request.json())
        return web.json_response(
            {"recipe": self._detail(recipe), "operation_id": self._operation(recipe["id"], None)}, status=201
        )

    async def _change_recipe(self, request: web.Request) -> web.Response:
        if not (recipe := self._active(request)):
            return _error(404, "not_found", "Recipe not found.")
        body = await request.json()
        if body.pop("version") != recipe["version"]:
            return _error(409, "changed_meanwhile", "The recipe has changed in the meantime.")
        before = copy.deepcopy(recipe)
        recipe.update(body, version=recipe["version"] + 1)
        return web.json_response({"recipe": self._detail(recipe), "operation_id": self._operation(recipe["id"], before)})

    async def _archive_recipe(self, request: web.Request) -> web.Response:
        if not (recipe := self._active(request)):
            return _error(404, "not_found", "Recipe not found.")
        before = copy.deepcopy(recipe)
        recipe.update(active=False, version=recipe["version"] + 1)
        return web.json_response({"operation_id": self._operation(recipe["id"], before)})

    async def _undo(self, request: web.Request) -> web.Response:
        return web.json_response({"id": request.match_info["id"], "summary": "", "undone": True})

    async def _upload(self, request: web.Request) -> web.Response:
        part = await (await request.multipart()).next()
        content = bytes(await part.read())
        number = len(self.attachments) + 1
        mime = part.headers["Content-Type"]
        self.attachments[number] = (part.filename, mime, content)
        return web.json_response({"id": number, "name": part.filename, "mime": mime, "size": len(content)}, status=201)

    async def _transcription(self, request: web.Request) -> web.Response:
        part = await (await request.multipart()).next()
        content = bytes(await part.read())
        if self.configuration is None:
            return _error(409, "configuration_missing", "The configuration is missing.")
        self.dictations.append((part.filename, part.headers["Content-Type"], content))
        return web.json_response({"text": self.dictated})

    async def _hold(self, name: str) -> None:
        try:
            while name in self.held:
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            self.abandoned.append(name)
            raise

    async def _voice_transcription(self, request: web.Request) -> web.Response:
        part = await (await request.multipart()).next()
        content = bytes(await part.read())
        if self.configuration is None:
            return _error(409, "configuration_missing", "The configuration is missing.")
        self.heard.append(content)
        await self._hold("transcription")
        return web.json_response({"text": self.dictated})

    async def _voice_speech(self, request: web.Request) -> web.Response:
        part = (await request.json())["part"]
        await self._hold(f"speech:{part}")
        if part >= len(self.voice):
            return _error(502, "model_error", "I cannot answer right now.")
        return web.Response(body=self.voice[part], content_type="audio/mpeg", headers={"X-Parts": str(len(self.voice))})

    async def _speech(self, request: web.Request) -> web.Response:
        if self.configuration is None:
            return _error(409, "configuration_missing", "The configuration is missing.")
        conversation = self.conversations.get(request.match_info["id"], {"messages": []})
        number = int(request.match_info["mid"])
        if not any(m["id"] == number and m["role"] == "assistant" for m in conversation["messages"]):
            return _error(404, "not_found", "Message not found.")
        part = (await request.json())["part"]
        return web.Response(
            body=self.readings[part],
            content_type="audio/mpeg",
            headers={"X-Parts": str(len(self.readings)), "X-Cost": "0.001", "X-Currency": "EUR"},
        )

    async def _download(self, request: web.Request) -> web.Response:
        name, mime, content = self.attachments[int(request.match_info["id"])]
        return web.Response(
            body=content,
            headers={"Content-Type": mime, "Content-Disposition": f'inline; filename="{name}"'},
        )


def _error(status: int, code: str, message: str) -> web.Response:
    return web.json_response({"code": code, "message": message}, status=status)
