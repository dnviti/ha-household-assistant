"""Other MCP servers, chosen by the household in Home Assistant. Usually there are none.

Only MCP over HTTP, and only the listed tools. A server that does not answer is tried again now and then and stops nothing.
"""

import asyncio
import itertools
import json
import logging
import re

import aiohttp

from . import __version__
from .errors import ServiceError
from .settings import McpServer

log = logging.getLogger(__name__)
WAIT_S = 20
RETRY_S = 300
MAX_ANSWER = 1_000_000
PROTOCOL = "2025-06-18"
PROBLEMS = (aiohttp.ClientError, OSError, TimeoutError, ValueError, KeyError, TypeError, AttributeError)


class SessionExpired(ConnectionError):
    """The server no longer knows the session, so it did not run the request."""


class _Client:
    def __init__(self, server: McpServer):
        self.server = server
        self._headers = dict(server.headers)
        self._session: str | None = None
        self._numbers = itertools.count(1)

    async def _send(self, http: aiohttp.ClientSession, method: str, params: dict, notification: bool = False) -> dict:
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            body["id"] = next(self._numbers)
        headers = self._headers | {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        async with http.post(self.server.url, json=body, headers=headers, allow_redirects=False,
                             timeout=aiohttp.ClientTimeout(total=WAIT_S)) as r:
            if r.status == 404 and self._session:
                self._session = None
                raise SessionExpired
            if r.status >= 300:
                raise ConnectionError(f"HTTP {r.status}")
            self._session = r.headers.get("Mcp-Session-Id", self._session)
            if notification:
                return {}
            read = 0
            block = b""
            async for b in r.content.iter_any():
                read += len(b)
                if read > MAX_ANSWER:
                    raise ConnectionError("answer too large")
                block += b
                if r.content_type == "text/event-stream":
                    # The server may keep the stream open: we stop at the right answer.
                    *events, block = re.split(rb"\r?\n\r?\n", block)
                    for e in events:
                        data = b"".join(x[5:].lstrip() for x in e.splitlines() if x.startswith(b"data:"))
                        if data and (m := json.loads(data)).get("id") == body["id"]:
                            return self._result(m)
            if r.content_type == "text/event-stream":
                raise ConnectionError("the stream ended without an answer")
            return self._result(json.loads(block))

    @staticmethod
    def _result(m: dict) -> dict:
        if "result" not in m:
            raise ConnectionError(f"MCP error {(m.get('error') or {}).get('code')}")
        return m["result"]

    async def connect(self, http: aiohttp.ClientSession) -> list[dict]:
        """The cards of the allowed tools, named `server__tool`."""
        self._session = None
        await self._send(http, "initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                              "clientInfo": {"name": "household-assistant", "version": __version__}})
        await self._send(http, "notifications/initialized", {}, notification=True)
        cards, cursor = [], None
        for _ in range(20):
            page = await self._send(http, "tools/list", {"cursor": cursor} if cursor else {})
            for t in page.get("tools", []):
                schema = t.get("inputSchema") or {"type": "object", "properties": {}}
                if t["name"] in self.server.tools and len(json.dumps(schema)) < 10_000:
                    name = f"{self.server.name}__{t['name']}"
                    cards.append({"name": name, "label": name, "loadMode": "essential", "parameters": schema,
                                  "description": str(t.get("description") or t["name"])[:1000]})
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return cards

    async def call(self, http: aiohttp.ClientSession, tool: str, arguments: dict) -> tuple[list[dict], bool]:
        request = {"name": tool, "arguments": arguments}
        try:
            r = await self._send(http, "tools/call", request)
        except SessionExpired:
            await self.connect(http)
            r = await self._send(http, "tools/call", request)
        out = [{"type": "text", "text": str(c.get("text", ""))[:60_000]} for c in r.get("content", [])
               if c.get("type") == "text"]
        return out or [{"type": "text", "text": "(no text)"}], bool(r.get("isError"))


class ExtraServers:
    def __init__(self):
        self._clients: dict[str, _Client] = {}
        self._http: aiohttp.ClientSession | None = None
        self._tasks: list[asyncio.Task] = []
        self.cards: dict[str, dict] = {}  # what can be called now

    def configure(self, servers: tuple[McpServer, ...]) -> None:
        if servers == tuple(c.server for c in self._clients.values()):
            return
        for t in self._tasks:
            t.cancel()
        self.cards = {}
        self._clients = {s.name: _Client(s) for s in servers}
        self._tasks = [asyncio.create_task(self._keep(c)) for c in self._clients.values()]

    async def _keep(self, client: _Client) -> None:
        self._http = self._http or aiohttp.ClientSession()
        while True:
            try:
                cards = await client.connect(self._http)
                self.cards |= {c["name"]: c for c in cards}
                log.info("MCP %s: %d tools", client.server.name, len(cards))
                return
            except PROBLEMS as err:
                log.warning("MCP %s cannot be reached (%s)", client.server.name, type(err).__name__)
                await asyncio.sleep(RETRY_S)

    async def call(self, name: str, arguments: dict) -> tuple[list[dict], bool]:
        server, _, tool = name.partition("__")
        try:
            return await self._clients[server].call(self._http, tool, arguments)
        except PROBLEMS as err:
            log.warning("MCP %s: %s", server, type(err).__name__)
            raise ServiceError(503, "mcp_unavailable", f"{server} does not answer: it is not known whether the request was "
                               "carried out.") from err

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._http:
            await self._http.close()
