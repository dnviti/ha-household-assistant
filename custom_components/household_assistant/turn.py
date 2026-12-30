"""A turn of the conversation that goes on even if the browser is closed.

Home Assistant reads it to the end: whoever connects later gets everything from the beginning.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Iterator
import contextlib
import json
import logging
import re
from typing import TYPE_CHECKING, Any

import aiohttp

from homeassistant.auth.models import User

from .client import STREAM_TIMEOUT, Person, ServerError
from .commands import OPERATIONS as COMMANDS
from .const import CAMERAS, DOMAIN, PRIVATE_DATA
from .home_data import SCHEMAS, DataError, Readings
from .texts import Texts
from .tools import AssistantTool, async_run_tool
from .voice_profile import Profile

if TYPE_CHECKING:
    from .runtime import Runtime

_LOGGER = logging.getLogger(__name__)

REQUEST_ID = re.compile(r"[0-9a-f]{32}")
# The server waits for 20 seconds: a clear error before the silence is better.
READ_TIMEOUT = 18
READS_TOGETHER = 4
STOP_TIMEOUT = 5

# Only Home Assistant creates these: they are not accepted from the server.
OWN_EVENTS = frozenset({"confirmation", "confirmation_closed"})
EVENT = re.compile(rb"event: ([a-z_]{1,40})\ndata: ([^\r\n]*)")


class Sorter:
    """Split the stream into events: the browser gets everything except the internal requests.

    The text of the model is only inside `text` events, so it cannot fake one.
    """

    def __init__(self) -> None:
        """Start with nothing left over."""
        self._rest = b""

    def sort(self, chunk: bytes) -> Iterator[tuple[str, dict[str, Any] | None, bytes]]:
        """For every event, in order: name, data if it is about Home Assistant, bytes for the browser."""
        *events, self._rest = (self._rest + chunk).split(b"\n\n")
        for event in events:
            if event.startswith(b":") and b"\n" not in event and b"\r" not in event:
                yield "", None, event + b"\n\n"  # keep-alive
                continue
            # The server always writes like this. A browser is more tolerant: what is not in this form it could read as one of
            # our own events, so it is dropped.
            if (form := EVENT.fullmatch(event)) is None:
                _LOGGER.warning("An event of the server in an unknown form was ignored")
                continue
            name = form[1].decode()
            ours = None
            if name in ("ha_request", "fallback", "error"):
                with contextlib.suppress(ValueError):
                    data = json.loads(form[2])
                    ours = data if isinstance(data, dict) else None
            internal = name == "ha_request" or name in OWN_EVENTS
            yield name, ours, b"" if internal else event + b"\n\n"


def _event(name: str, data: dict[str, Any]) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


class Turn:
    """Question, incoming answer, readings and commands asked for by the model."""

    def __init__(
        self,
        runtime: Runtime,
        user: User,
        person: Person,
        conversation: str,
        message: dict[str, Any],
        texts: Texts,
        tools: Iterable[AssistantTool] = (),
        profile: Profile | None = None,
    ) -> None:
        """Start at once. `message` has `text` and, only in the chat, `attachments`."""
        self._runtime = runtime
        self._person = person
        self.user = user
        self.conversation = conversation
        self.texts = texts
        self.has_attachments = bool(message.get("attachments"))
        self.sent: set[str] = set()
        self.profile = profile
        self._readings = Readings(runtime.hass, user, profile)
        self._without_private = profile and Readings(runtime.hass, user, profile.without_private())
        if profile is not None:
            tools = [t for t in tools if t.allowed_aloud(profile.permissions)]
        self._tools = {t.name: t for t in tools}
        # A question for a confirmation is written when it is read: the seconds left change.
        self._chunks: list[bytes | Callable[[], bytes]] = []
        self._news = asyncio.Event()
        self._finished = False
        self._stopped = False
        self._requests: set[asyncio.Task[None]] = set()
        self._together = asyncio.Semaphore(READS_TOGETHER)
        self._message = dict(message)
        if note := runtime.commands.message(self, message["text"]):
            self._message["confirmation"] = note
        if self._tools:
            self._message["tools"] = [t.definition() for t in self._tools.values()]
        if profile is not None:
            # The switches of now: if they change, the turn is cancelled.
            self._message["permissions"] = profile.permissions
        self._accepted: asyncio.Future[None] = runtime.hass.loop.create_future()
        self._task = runtime.entry.async_create_background_task(runtime.hass, self._follow(), f"{DOMAIN} turn")

    async def async_accepted(self) -> None:
        """Wait until the server accepts the message, or raise its refusal."""
        await asyncio.shield(self._accepted)

    async def async_read(self) -> AsyncIterator[bytes]:
        """The whole stream from the beginning, then what arrives."""
        index = 0
        while True:
            news = self._news
            while index < len(self._chunks):
                index += 1
                chunk = self._chunks[index - 1]
                if callable(chunk):
                    chunk = chunk()
                if chunk:
                    yield chunk
            if self._finished:
                return
            await news.wait()

    async def async_text(self) -> tuple[str, int]:
        """For a speaker: the finished answer and its number, or the error to tell."""
        async for chunk in self.async_read():
            if (form := EVENT.fullmatch(chunk.removesuffix(b"\n\n"))) is None:
                continue
            with contextlib.suppress(ValueError):
                data = json.loads(form[2])
                text, number = data.get("text"), data.get("message_id")
                if form[1] == b"done" and isinstance(text, str) and type(number) is int:
                    return text, number
                if form[1] == b"error":
                    raise ServerError(str(data.get("code")), str(data.get("message")))
        raise ServerError("invalid_answer")

    @property
    def finished(self) -> bool:
        """The server has closed the stream."""
        return self._finished

    def block(self) -> None:
        """From now on no command starts any more, even if the server does not know it yet."""
        self._stopped = True

    async def async_stop(self) -> None:
        """After /stop the server closes by itself; if it does not, the stream is cut."""
        self._stopped = True
        _, running = await asyncio.wait({self._task}, timeout=STOP_TIMEOUT)
        if running:
            self._task.cancel()
            await asyncio.wait({self._task})

    def inject(self, event: str, data: dict[str, Any] | Callable[[], dict[str, Any] | None]) -> None:
        """Add an event of Home Assistant to the stream; when `data` gives None it does not count any more."""
        if callable(data):
            self._add(lambda: _event(event, d) if (d := data()) else b"")
        else:
            self._add(_event(event, data))

    def _add(self, chunk: bytes | Callable[[], bytes]) -> None:
        if chunk:
            self._chunks.append(chunk)
        news, self._news = self._news, asyncio.Event()
        news.set()

    async def _follow(self) -> None:
        source: aiohttp.ClientResponse | None = None
        complete = False
        try:
            source = await self._open()
            self._accepted.set_result(None)
            self._runtime.commands.delivered(self)
            sorter = Sorter()
            async for chunk in source.content.iter_any():
                for name, data, browser in sorter.sort(chunk):
                    if name in ("done", "error"):
                        # After these the browser does not read any more.
                        self._runtime.commands.finished(self, True)
                    self._add(browser)
                    if data is not None:
                        self._handle(name, data)
            complete = True
        except ServerError as err:
            if not self._accepted.done():
                self._accepted.set_exception(err)
                # If the browser is already gone nobody will read it: that is not a fault.
                self._accepted.exception()
        except aiohttp.ClientError, OSError, TimeoutError:
            _LOGGER.debug("The server interrupted the stream")
        finally:
            for request in self._requests:
                request.cancel()
            if source is not None:
                # Closing the stream stops the work on the server too.
                source.close()
            self._runtime.commands.finished(self, source is not None)
            if not self._accepted.done():
                self._accepted.set_exception(ServerError("server_unreachable"))
                self._accepted.exception()
            if not complete:
                code = "interrupted" if self._stopped else "server_unreachable"
                self._chunks.append(_event("error", {"code": code, "message": self.texts.error(code)}))
            self._finished = True
            self._runtime.turns.pop((self._person.id, self.conversation), None)
            self._add(b"")

    async def _open(self) -> aiohttp.ClientResponse:
        async def _send() -> aiohttp.ClientResponse:
            return await self._runtime.client.open(
                "POST",
                # A path of its own: a server that does not know the limits of a speaker answers 404.
                f"/v1{'/voice' if self.profile else ''}/conversations/{self.conversation}/messages",
                person=self._person,
                timeout=STREAM_TIMEOUT,
                json=self._message,
            )

        # When the server has restarted it has no key any more; the message was not saved.
        return await self._runtime.async_with_key(_send)

    def _handle(self, name: str, data: dict[str, Any]) -> None:
        if name == "ha_request":
            work = self._reply(data)
            if data.get("operation") in COMMANDS:
                # A command that was sent finishes and is told, even if the turn closes earlier.
                self._runtime.hass.async_create_background_task(work, f"{DOMAIN} command")
            else:
                self._start(work)
            return
        for provider in data.get("rejected_keys") or []:
            self._runtime.key_rejected(provider)

    def _start(self, work: Coroutine[Any, Any, None]) -> None:
        task = self._runtime.hass.async_create_background_task(work, f"{DOMAIN} reading")
        self._requests.add(task)
        task.add_done_callback(self._requests.discard)

    async def _reply(self, request: dict[str, Any]) -> None:
        """Run a request of the model and send the result to the server."""
        identifier = request.get("id")
        if not isinstance(identifier, str) or not REQUEST_ID.fullmatch(identifier):
            return
        operation, arguments = str(request.get("operation")), request.get("arguments")
        result: dict[str, Any]
        try:
            if operation in COMMANDS:
                data = await self._command(operation, arguments)
            else:
                data = await self._read(operation, arguments, request.get("private_allowed") is True)
            result = {"result": "ok", "data": data}
        except DataError as err:
            result = {"result": "error", "message": str(err)[:500]}
        except TimeoutError:
            result = {"result": "error", "message": "It takes too long: ask for a shorter period."}
        except Exception:
            # Without an answer the model would wait for nothing; the details stay in the log.
            _LOGGER.exception("Request failed: %s", operation)
            result = {"result": "error", "message": "Home Assistant could not read it."}
        try:
            await self._runtime.client.json("POST", f"/v1/ha-requests/{identifier}", person=self._person, json=result)
        except ServerError as err:
            _LOGGER.debug("The server did not accept the answer: %s", err.code)

    async def _read(self, operation: str, arguments: Any, private_allowed: bool) -> dict[str, Any]:
        """One of the fixed readings, or a tool of another integration."""
        async with asyncio.timeout(READ_TIMEOUT), self._together:
            if operation not in SCHEMAS:
                return await self._use_tool(operation, arguments, private_allowed)
            if self.profile is None:
                return await self._readings.async_run(operation, arguments)
            if not private_allowed:
                return await self._without_private.async_run(operation, arguments)
            data = await self._readings.async_run(operation, arguments)
            if self.profile.reads_private(arguments, data):
                data["private"] = True  # from here on the server closes the internet
            return data

    async def _use_tool(self, name: str, arguments: Any, private_allowed: bool) -> dict[str, Any]:
        """Only the tools offered with this message, and aloud only what is still allowed now."""
        if (tool := self._tools.get(name)) is None:
            raise DataError("Unknown operation.")
        if self.profile is None:
            return await async_run_tool(self._runtime.hass, self.user, tool, arguments)
        sensitive = tool.speaker_permission in (PRIVATE_DATA, CAMERAS)
        if not tool.allowed_aloud(self.profile.permissions) or (sensitive and not private_allowed):
            raise DataError("This cannot be read aloud now.")
        data = await async_run_tool(self._runtime.hass, self.user, tool, arguments)
        return {**data, "private": True} if sensitive else data

    async def _command(self, operation: str, arguments: Any) -> dict[str, Any]:
        if self._stopped or self._finished or (self.profile is not None and self.profile.closed):
            raise DataError("The answer was stopped: the command was not sent.")
        try:
            return await self._runtime.commands.async_run(self, operation, arguments)
        except DataError:
            raise
        except Exception:
            # It cannot be called "failed": something could have been sent.
            _LOGGER.exception("A command was interrupted by an error")
            return {"result": "failed", "text": self.texts("cmd_outcome_unknown")}
