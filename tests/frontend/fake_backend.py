"""The pages of the assistant on a web server of their own: a fake `hass` and the views of `docs/panel-api.md`.

No Home Assistant, no household server, no AI.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import copy
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any
import uuid

from aiohttp import web

WWW = Path(__file__).parents[2] / "custom_components/household_assistant/www"
API = "/api/household_assistant"
UNREACHABLE = "The household server does not answer. Try again in a moment."
DELETED = "This conversation no longer exists: it was deleted. Open a new one."
ALL_FEATURES = {"cameras": True, "dictation": True, "speaking": True, "recipes": True}

LIGHT = {
    "--primary-background-color": "#fafafa", "--card-background-color": "#ffffff",
    "--primary-text-color": "#141414", "--secondary-text-color": "#5e5e5e",
    "--divider-color": "#e0e0e0", "--primary-color": "#009ac7", "--error-color": "#db4437",
    "--app-header-background-color": "#009ac7", "--app-header-text-color": "#ffffff",
}
DARK = {
    **LIGHT, "--primary-background-color": "#111111", "--card-background-color": "#1c1c1c",
    "--primary-text-color": "#e1e1e1", "--secondary-text-color": "#9b9b9b",
    "--divider-color": "#383838", "--app-header-background-color": "#101e24",
    "--app-header-text-color": "#e1e1e1",
}

PAGE = """<!doctype html><html lang=en><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>html{@STYLE@}html,body{height:100%;margin:0}</style><body><script type=module>
import "/www/@FILE@";
const panel = document.createElement("@ELEMENT@");
panel.narrow = @NARROW@;
panel.panel = { config: @SETTINGS@ };
panel.hass = { connected: true, language: "@LANGUAGE@", themes: { darkMode: @DARK@ }, user: { id: "u1", name: "Alex" },
  locale: { language: "@LANGUAGE@", number_format: "language", time_format: "language", time_zone: "local" },
  config: { time_zone: "UTC" }, panels: {},
  states: { "camera.x": { attributes: { camera_name: "x" } } },
  fetchWithAuth: (url, options) => fetch(url, options),
  callWS: async (message) => {
    if (!message.type.startsWith("frontend/")) return { path: message.path + "?authSig=test" };
    // The data of the user survive a reload; `window.brake` makes them wait, `window.refused` fail.
    const saved = localStorage.getItem(message.key);
    await window.brake;
    if (window.refused) throw { code: "unknown_error" };
    if (message.type === "frontend/set_user_data") localStorage.setItem(message.key, JSON.stringify(message.value));
    return { value: JSON.parse(saved) };
  } };
document.body.append(panel);
</script>"""


def now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def error(status: int, code: str, message: str) -> web.Response:
    return web.json_response({"message": message, "code": code}, status=status)


class Turn:
    """An answer on its way."""

    def __init__(self) -> None:
        self.pieces: list[bytes] = []
        self.over = False
        self.task: asyncio.Task[None] | None = None


class FakeBackend:
    """Keeps the requests and answers as the integration does."""

    def __init__(self) -> None:
        self.port = 0
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []
        self.settings: dict[str, Any] = {
            "title": "Assistant", "panel_url": "/household-assistant", "recipes_url": "/household-recipes",
            "currency": "EUR", "features": dict(ALL_FEATURES),
        }
        # Nothing answers; the connection is cut half-way through an answer.
        self.down = False
        self.cut = False
        self.proposals: list[dict[str, Any]] = []
        # Proposals that can no longer be applied: an entry changed.
        self.outdated: set[int] = set()
        self.media: dict[str, tuple[str, bytes]] = {}
        self.conversations: dict[str, dict[str, Any]] = {}
        self.deleted: set[str] = set()
        # Conversations that refuse to be deleted: id -> (status, code, message)
        self.stubborn: dict[str, tuple[int, str, str]] = {}
        self.attachments: dict[int, tuple[str, str, bytes]] = {}
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.pause = 0.0
        # If set, an answer stops after its first event until this is released.
        self.go_ahead: asyncio.Event | None = None
        self.turns: dict[str, Turn] = {}
        self.stopped: list[str] = []
        # Recipes as in the detail, plus "active"; and what to put back when an operation is undone.
        self.recipes: dict[int, dict[str, Any]] = {}
        self.recipe_operations: dict[str, tuple[int, dict[str, Any] | None]] = {}
        # Called for every message: makes what the AI would have saved appear.
        self.on_message: Callable[[dict[str, Any]], None] | None = None
        self._runner: web.AppRunner | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        app = web.Application(client_max_size=30 * 1024 * 1024, middlewares=[self._middleware])
        app.router.add_static("/www", WWW)
        app.router.add_get("/", self._page)
        app.router.add_get("/household-recipes{rest:.*}", self._page)
        for method, path, handler in (
            ("GET", "/settings", self._settings),
            ("GET", "/conversations", self._list),
            ("POST", "/conversations", self._create),
            ("DELETE", "/conversations/{id}", self._delete),
            ("GET", "/conversations/{id}/messages", self._messages),
            ("POST", "/conversations/{id}/messages", self._message),
            ("GET", "/conversations/{id}/stream", self._stream),
            ("POST", "/conversations/{id}/stop", self._stop),
            ("POST", "/operations/{id}/undo", self._undo),
            ("GET", "/proposals", self._proposals),
            ("POST", "/proposals/{id}/{choice}", self._decide),
            ("POST", "/attachments", self._upload),
            ("GET", "/attachments/{id}", self._attachment),
            ("GET", "/media/{id}", self._media),
            ("GET", "/media/{id}/thumbnail", self._thumbnail),
            ("GET", "/recipes", self._recipe_list),
            ("POST", "/recipes", self._create_recipe),
            ("GET", "/recipes/{id}", self._recipe),
            ("PUT", "/recipes/{id}", self._change_recipe),
            ("DELETE", "/recipes/{id}", self._archive_recipe),
        ):
            app.router.add_route(method, API + path, handler)
        self._runner = web.AppRunner(app, handler_cancellation=True, shutdown_timeout=1, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        self.port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    def calls(self, method: str, path: str) -> list[tuple[dict[str, str], Any]]:
        return [(h, b) for m, p, h, b in self.requests if (m, p) == (method, API + path)]

    def sent(self) -> list[dict[str, Any]]:
        """The messages that arrived."""
        return [b for m, p, _h, b in self.requests if m == "POST" and p.endswith("/messages")]

    @web.middleware
    async def _middleware(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if not request.path.startswith(API):
            return await handler(request)
        body = await request.json() if request.content_type == "application/json" else None
        self.requests.append((request.method, request.path, dict(request.headers), body))
        if self.down:
            return error(503, "server_unreachable", UNREACHABLE)
        return await handler(request)

    async def _page(self, request: web.Request) -> web.Response:
        """`?theme=dark&narrow=true&language=it`, for either page."""
        dark = request.query.get("theme") == "dark"
        recipes = request.path != "/"
        page = PAGE
        for name, value in {
            "STYLE": ";".join(f"{k}:{v}" for k, v in (DARK if dark else LIGHT).items()),
            "FILE": "recipes.js" if recipes else "panel.js",
            "ELEMENT": "household-recipes-panel" if recipes else "household-assistant-panel",
            "NARROW": request.query.get("narrow", "false"),
            "SETTINGS": json.dumps(self.settings),
            "LANGUAGE": request.query.get("language", "en"),
            "DARK": str(dark).lower(),
        }.items():
            page = page.replace(f"@{name}@", value)
        return web.Response(text=page, content_type="text/html")

    async def _settings(self, _request: web.Request) -> web.Response:
        return web.json_response(self.settings)

    # Conversations

    def add_conversation(self, identifier: str, title: str, messages: list[dict[str, Any]] | None = None,
                         updated: str = "2026-05-20T10:00:00Z", **more: Any) -> None:
        self.conversations[identifier] = {
            "id": identifier, "title": title, "created_at": "2026-05-20T10:00:00Z", "updated_at": updated,
            "messages": messages if messages is not None else [
                {"id": 1, "role": "user", "text": f"Question: {title}", "data": {}, "created_at": updated}],
            **more,
        }

    async def _list(self, _request: web.Request) -> web.Response:
        rows = [{k: v for k, v in c.items() if k != "messages"} for c in self.conversations.values()]
        return web.json_response({"conversations": rows, "currency": "EUR"})

    async def _create(self, _request: web.Request) -> web.Response:
        new = {"id": str(uuid.uuid4()), "title": "", "created_at": now(), "updated_at": now()}
        self.conversations = {new["id"]: {**new, "messages": []}, **self.conversations}
        return web.json_response(new, status=201)

    async def _delete(self, request: web.Request) -> web.Response:
        identifier = request.match_info["id"]
        if identifier in self.stubborn:
            return error(*self.stubborn[identifier])
        if self.conversations.pop(identifier, None) is None:
            return error(404, "not_found", DELETED)
        self.deleted.add(identifier)
        return web.json_response({"deleted": True})

    async def _messages(self, request: web.Request) -> web.Response:
        if not (conversation := self.conversations.get(request.match_info["id"])):
            return error(404, "not_found", "Conversation not found.")
        return web.json_response({
            "messages": conversation["messages"], "cost": conversation.get("cost"), "currency": "EUR",
            "in_progress": bool((turn := self.turns.get(conversation["id"])) and not turn.over)})

    async def _message(self, request: web.Request) -> web.StreamResponse:
        if request.match_info["id"] in self.deleted:
            return error(404, "not_found", DELETED)
        body = await request.json()
        if self.on_message:
            self.on_message(body)
        conversation = self.conversations.get(request.match_info["id"], {"messages": []})
        messages = conversation["messages"]
        attachments = [{"id": a, "name": self.attachments[a][0], "mime": self.attachments[a][1]}
                       for a in body["attachments"] if a in self.attachments]
        messages.append({"id": len(messages) + 1, "role": "user", "text": body["text"], "created_at": now(),
                         "data": {"attachments": attachments}})
        conversation["title"] = conversation.get("title") or body["text"][:60]
        turn = Turn()
        self.turns[request.match_info["id"]] = turn
        turn.task = asyncio.create_task(self._answer(turn, conversation, messages))
        return await self._follow(request, turn)

    async def _answer(self, turn: Turn, conversation: dict[str, Any], messages: list[dict[str, Any]]) -> None:
        """It goes on even if nobody listens, like the real one."""
        text, operations, media = "", [], []
        for index, (name, data) in enumerate(self.events):
            turn.pieces.append(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode())
            if name == "text":
                text += data["delta"]
            elif name == "fallback":
                text = "" if data["restart"] else text
            elif name == "operation":
                operations.append({**data, "undone": False})
            elif name == "media":
                media.append(data)
            elif name == "cost":
                conversation["cost"] = data["cost"]
            if index == 0 and self.go_ahead is not None:
                await self.go_ahead.wait()
            await asyncio.sleep(self.pause)
        messages.append({"id": len(messages) + 1, "role": "assistant", "text": text, "created_at": now(),
                         "data": {"operations": operations, "media": media}})
        turn.over = True

    async def _stream(self, request: web.Request) -> web.StreamResponse:
        turn = self.turns.get(request.match_info["id"])
        if turn is None or turn.over:
            return error(404, "not_found", "No answer in progress.")
        return await self._follow(request, turn)

    async def _follow(self, request: web.Request, turn: Turn) -> web.StreamResponse:
        """All the events, from the first."""
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        sent = 0
        while not turn.over or sent < len(turn.pieces):
            if sent == len(turn.pieces):
                await asyncio.sleep(0.01)
                continue
            if self.cut:
                self.cut = False
                await response.write(turn.pieces[sent][:-4])
                request.transport.abort()
                break
            await response.write(turn.pieces[sent])
            sent += 1
        return response

    async def _stop(self, request: web.Request) -> web.Response:
        self.stopped.append(request.match_info["id"])
        return web.json_response({"stopped": True})

    # Proposals

    async def _proposals(self, _request: web.Request) -> web.Response:
        return web.json_response({"proposals": self.proposals})

    async def _decide(self, request: web.Request) -> web.Response:
        number = int(request.match_info["id"])
        found = next((p for p in self.proposals if p["id"] == number), None)
        if found is None:
            return error(404, "not_found", "This suggestion was already decided.")
        if number in self.outdated and request.match_info["choice"] == "apply":
            return error(409, "proposal_outdated", "The entry changed: the suggestion is no longer valid.")
        self.proposals.remove(found)
        if request.match_info["choice"] == "ignore":
            return web.json_response({"ignored": True})
        return web.json_response({"id": str(uuid.uuid4()), "summary": found["summary"]})

    # Files

    async def _upload(self, request: web.Request) -> web.Response:
        part = await (await request.multipart()).next()
        content = bytes(await part.read())
        number = len(self.attachments) + 1
        mime = part.headers["Content-Type"]
        self.attachments[number] = (part.filename, mime, content)
        return web.json_response(
            {"id": number, "name": part.filename, "mime": mime, "size": len(content)}, status=201)

    async def _attachment(self, request: web.Request) -> web.Response:
        name, mime, content = self.attachments[int(request.match_info["id"])]
        return web.Response(body=content, headers={
            "Content-Type": mime, "Content-Disposition": f'inline; filename="{name}"'})

    async def _media(self, request: web.Request) -> web.Response:
        if request.match_info["id"] not in self.media:
            return error(410, "media_expired", "The recorder has already deleted this video.")
        mime, content = self.media[request.match_info["id"]]
        return web.Response(body=content, content_type=mime)

    async def _thumbnail(self, request: web.Request) -> web.Response:
        if request.match_info["id"] not in self.media:
            return error(410, "media_expired", "The recorder has already deleted this video.")
        return await self._media(request)

    # Recipes

    def add_recipe(self, title: str, data: dict[str, Any], **more: Any) -> dict[str, Any]:
        number = max(self.recipes, default=0) + 1
        self.recipes[number] = {
            "id": number, "version": 1, "title": title, "description": "", "notes": "", "keywords": [],
            "data": data, "photo": None, "attachments": [], "created_at": now(), "updated_at": now(),
            "active": True, **more,
        }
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

    def _refuse(self, body: dict[str, Any], number: int | None = None) -> web.Response | None:
        data = body["data"]
        if not body["title"].strip() or not data.get("ingredients") or not data.get("steps"):
            return error(400, "recipe_incomplete", "Title, ingredients and steps are needed.")
        if any(r["active"] and r["id"] != number and r["title"].lower() == body["title"].lower()
               for r in self.recipes.values()):
            return error(409, "already_exists", "There is already a recipe with this title.")
        if body["photo"] is not None and body["photo"] not in self.attachments:
            return error(404, "not_found", "Attachment not found.")
        return None

    async def _recipe_list(self, _request: web.Request) -> web.Response:
        rows = [
            {
                **{k: r[k] for k in ("id", "title", "description", "keywords", "photo", "created_at", "updated_at")},
                **{k: r["data"].get(k, empty) for k, empty in (
                    ("category", ""), ("cuisine", ""), ("diet", []), ("servings", ""), ("times", {}),
                    ("ingredients", []))},
            }
            for r in sorted(self.recipes.values(), key=lambda r: r["title"].lower())
            if r["active"]
        ]
        return web.json_response({"recipes": rows})

    async def _recipe(self, request: web.Request) -> web.Response:
        if not (recipe := self._active(request)):
            return error(404, "not_found", "Recipe not found.")
        return web.json_response(self._detail(recipe))

    async def _create_recipe(self, request: web.Request) -> web.Response:
        body = await request.json()
        if refused := self._refuse(body):
            return refused
        recipe = self.add_recipe(**body)
        return web.json_response(
            {"recipe": self._detail(recipe), "operation_id": self._operation(recipe["id"], None)}, status=201)

    async def _change_recipe(self, request: web.Request) -> web.Response:
        if not (recipe := self._active(request)):
            return error(404, "not_found", "Recipe not found.")
        body = await request.json()
        if body.pop("version") != recipe["version"]:
            return error(409, "changed_meanwhile", "The recipe changed meanwhile.")
        if refused := self._refuse(body, recipe["id"]):
            return refused
        if all(recipe[k] == v for k, v in body.items()):
            return error(400, "invalid_request", "Nothing to save.")
        before = copy.deepcopy(recipe)
        recipe.update(body, version=recipe["version"] + 1)
        return web.json_response(
            {"recipe": self._detail(recipe), "operation_id": self._operation(recipe["id"], before)})

    async def _archive_recipe(self, request: web.Request) -> web.Response:
        if not (recipe := self._active(request)):
            return error(404, "not_found", "Recipe not found.")
        before = copy.deepcopy(recipe)
        recipe.update(active=False, version=recipe["version"] + 1)
        return web.json_response({"operation_id": self._operation(recipe["id"], before)})

    async def _undo(self, request: web.Request) -> web.Response:
        identifier = request.match_info["id"]
        if identifier in self.recipe_operations:
            number, before = self.recipe_operations.pop(identifier)
            if before is None:
                self.recipes[number]["active"] = False
            else:
                self.recipes[number] = {**before, "version": self.recipes[number]["version"] + 1}
        return web.json_response({"id": identifier, "summary": "", "undone": True})
