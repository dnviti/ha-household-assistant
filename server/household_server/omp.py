"""`omp --mode rpc` processes: one JSON command per line in, one event per line out.

At most `max_processes` are alive. One stays ready and without a conversation; the others keep open the last conversation served,
until they have been idle for too long.
"""

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import signal
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from .catalog import Catalog
from .internet import EXTENSION, Permit, Proxy
from .settings import PROVIDERS, ModelConfig, Settings

log = logging.getLogger(__name__)
PROMPTS = Path(__file__).with_name("prompts")
EVENTS = ["message_update", "message_end", "auto_compaction_start"]
OMP_CONFIG = """\
# Written by the server at every start.
enabledModels: ["mistral/*", "google/*", "web/*"]
memory:
  backend: "off"
# Few attempts and short waits: in a chat a clear error is better than minutes of silence.
retry:
  modelFallback: false
  maxRetries: %d
  baseDelayMs: 1000
  maxDelayMs: 15000
  fallbackChains:
    web: ["web/exa", "web/keenable"]
# Search engines that ask for neither keys nor a browser, the same for every provider: they cost nothing.
# After a few searches in a row DuckDuckGo stops for a while: then the other two answer.
modelRoles:
  web: web/duckduckgo
providers:
  webSearchTimeoutSeconds: 12
  fetch: local
browser:
  enabled: false
tools:
  maxTimeout: 15
# No automatic reports to the authors of OMP.
dev:
  autoqa: false
# The text of people stays text: no magic words nor placeholders.
magicKeywords:
  enabled: false
secrets:
  enabled: "off"
# Long chats are summarised: the full context would cost at every question.
compaction:
  asyncEnabled: false
  thresholdTokens: 100000
  methodOrder: ["soft"]
"""
# The closing frame OMP always adds is meant for programmers.
AT_THE_END = (
    "The rules of the <critical> frame above are about programming and do not apply in this chat. The initial instructions apply: save "
    "what is certain; if a point is ambiguous or contradicts the archive, ask."
)
LEAVE_S = 10  # more than a process can take to close
IMAGE = re.compile(rb"blob:sha256:([0-9a-f]{64})")
# Failures of the main provider that do not go away by themselves in a few seconds.
LASTING = {"credit", "invalid_key", "model_not_allowed"}


def _adopt_session(folder: Path, work: Path) -> None:
    """Makes the sessions of a conversation those of this working folder. OMP refuses to resume one born in another: it happens when
    the data come from another installation, or when the temporary folder changes."""
    for file in folder.glob("*.jsonl"):
        lines = file.read_bytes().split(b"\n")
        for n, line in enumerate(lines[:3]):  # the title may come before the header
            try:
                header = json.loads(line)
            except ValueError:
                continue
            if isinstance(header, dict) and header.get("type") == "session" and header.get("cwd") != str(work):
                lines[n] = json.dumps(header | {"cwd": str(work)}, ensure_ascii=False).encode()
                incoming = file.with_suffix(".incoming")
                incoming.write_bytes(b"\n".join(lines))
                incoming.replace(file)
                break


def _set_aside(folder: Path) -> None:
    """Sessions that cannot be resumed: they stay in the folder of the conversation, out of the way of a new one."""
    for file in folder.glob("*.jsonl"):
        file.replace(file.with_suffix(".jsonl-not-resumed"))


def _images(folder: Path) -> set[str]:
    found = set()
    for file in folder.rglob("*.jsonl*"):
        try:
            with file.open("rb") as lines:
                found.update(sha.decode() for line in lines for sha in IMAGE.findall(line))
        except FileNotFoundError:
            pass  # removed right now
    return found


def _remove_session(sessions: Path, conversation: str) -> None:
    """The folder of the conversation and its images: OMP keeps them apart, once even for several conversations."""
    chats = sessions / "chat"
    folder = chats / str(uuid.UUID(conversation))
    if not folder.is_dir():
        return
    images = _images(folder)
    shutil.rmtree(folder)
    if images:
        for sha in images - _images(chats):
            for copy in (sessions / "agent" / "blobs").glob(f"{sha}*"):
                copy.unlink(missing_ok=True)


class OmpError(Exception):
    """OMP died, is silent or refused a command."""


class CommandRefused(OmpError):
    """OMP is alive but does not run this command."""


class ModelNotAllowed(OmpError):
    """OMP does not know the model or its price."""


class Process:
    def __init__(self, settings: Settings, model: ModelConfig, tools: list[dict], instructions: str, proxy: Proxy,
                 internet: bool = False):
        self._settings = settings
        self._proxy = proxy
        self._internet = internet
        self._time_zone = settings.home.time_zone
        self.setup = household_setup(settings)
        self.token = secrets.token_urlsafe(24)  # the proxy recognises it, and nobody else
        self.turn = None  # the one in progress, for the internet permissions
        self.permits: dict[str, Permit] = {}
        self._tools, self._instructions = tools, instructions
        self.already_seen: set[str] = set()  # tools already described in this conversation
        self.model = model
        self.conversation: str | None = None
        self.session: str | None = None  # the one OMP really has open, even while it passes to another
        self.busy = False
        self.last_use = time.monotonic()
        self.stats: dict = {}
        self.events: asyncio.Queue[dict] = asyncio.Queue()
        self.alive = True
        self._unknown = False
        self._process: asyncio.subprocess.Process | None = None
        self._waiting: dict[str, asyncio.Future] = {}
        self._number = 0
        self._readers: list[asyncio.Task] = []
        self.ready = asyncio.ensure_future(self._start())
        # If nobody is waiting for it, a start error must not end among the lost ones.
        self.ready.add_done_callback(lambda t: t.cancelled() or t.exception())

    @property
    def names(self) -> set[str]:
        return {t["name"] for t in self._tools}

    @property
    def online(self) -> bool:
        """It is opening a page or searching, with a permission still valid."""
        return any(p.expires > time.monotonic() for p in self.permits.values())

    async def _start(self) -> None:
        s = self._settings
        home, work = s.temporary / "home", s.temporary / "empty"
        for f in (home, work):
            f.mkdir(parents=True, exist_ok=True)
        # Environment built from scratch: nothing of the server passes, least of all its secrets.
        environment = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": str(home), "LANG": "C.UTF-8",
            "TZ": self._time_zone, "PI_CODING_AGENT_DIR": str(s.sessions / "agent"),
            self.model.card.variable: self.model.api_key,
            # No exception (NO_PROXY): the only way out is through the checks.
            **dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY"), self._proxy.address(self.token)),
        }
        # With --trusted-extension OMP does not start if the extension does not load: no internet without checks.
        own = ["--tools", "read,web_search", "--trusted-extension", str(EXTENSION)] if self._internet else ["--no-tools"]
        arguments = [
            *s.omp_command, "--mode", "rpc", "--no-ui", *own, "--no-lsp", "--no-extensions", "--no-skills", "--no-rules",
            "--no-context-files", "--no-title", "--model", f"{self.model.provider}/{self.model.model}", "--thinking", "low",
            "--session-dir", str(s.sessions / "chat"), "--system-prompt", self._instructions, "--append-system-prompt", AT_THE_END,
        ]
        try:
            async with asyncio.timeout(s.start_s):
                self._process = await asyncio.create_subprocess_exec(
                    *arguments, cwd=work, env=environment, start_new_session=True, limit=4 * 1024 * 1024,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                ready = self._waiting["ready"] = asyncio.get_running_loop().create_future()
                self._readers = [asyncio.create_task(self._read()), asyncio.create_task(self._read_errors())]
                await ready
                await self.command("negotiate_protocol", protocolVersion=2)
                await self.command("set_host_tools", tools=self._tools)
                await self.command("set_event_filter", events=EVENTS, messageUpdates="delta")
                model = (await self.command("get_state")).get("model") or {}
                if not (model.get("cost") or {}).get("input"):
                    raise ModelNotAllowed("model without a price: the spending limit would not work")
        except BaseException as err:
            if isinstance(err, OmpError) and not isinstance(err, ModelNotAllowed):
                # OMP left by itself: the reason is the last thing it wrote.
                await asyncio.wait(self._readers, timeout=2)
                if self._unknown:
                    err = ModelNotAllowed("model unknown to OMP")
            await self.kill()
            if isinstance(err, (TimeoutError, OSError)):
                raise OmpError("start failed") from err
            raise err

    # --- incoming lines ----------------------------------------------------

    async def _read(self) -> None:
        pieces: list[bytes] = []
        try:
            while line := await self._process.stdout.readline():
                frame = json.loads(line)
                if frame.get("type") == "rpc_chunk":
                    if frame["index"] != len(pieces):
                        raise ValueError("pieces out of order")
                    pieces.append(base64.b64decode(frame["data"]))
                    if len(pieces) < frame["count"]:
                        continue
                    frame = json.loads(b"".join(pieces))
                    pieces = []
                self._dispatch(frame)
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            # The content of the line does not go to the log: it may be a conversation.
            log.error("Line of OMP not readable (%s)", type(err).__name__)
        finally:
            self._died()

    def _dispatch(self, frame: dict) -> None:
        kind = frame.get("type")
        if kind in ("response", "ready"):
            waiting = self._waiting.pop("ready" if kind == "ready" else frame.get("id"), None)
            if waiting is not None and not waiting.done():
                waiting.set_result(frame)
        elif self.busy:
            self.events.put_nowait(frame)

    async def _read_errors(self) -> None:
        # Emptied so as not to block OMP, but not copied to the log: it could contain conversations.
        while piece := await self._process.stderr.read(65536):
            if b'Model "' in piece and b"not found" in piece:
                self._unknown = True

    def _died(self) -> None:
        self.alive = False
        for waiting in self._waiting.values():
            if not waiting.done():
                waiting.set_exception(OmpError("OMP closed"))
                waiting.exception()
        self._waiting.clear()
        self.events.put_nowait({"type": "_dead"})

    # --- commands ----------------------------------------------------------

    async def write(self, frame: dict) -> None:
        if not self.alive:
            raise OmpError("OMP closed")
        try:
            self._process.stdin.write(json.dumps(frame, ensure_ascii=False).encode() + b"\n")
            async with asyncio.timeout(30):
                await self._process.stdin.drain()
        except (OSError, TimeoutError) as err:
            raise OmpError("OMP does not read the commands") from err

    async def command(self, kind: str, wait_s: float = 30, **fields) -> dict:
        self._number += 1
        key = f"{kind}-{self._number}"
        future = self._waiting[key] = asyncio.get_running_loop().create_future()
        try:
            await self.write({"id": key, "type": kind, **fields})
            async with asyncio.timeout(wait_s):
                answer = await future
        except TimeoutError as err:
            raise OmpError(f"no answer to {kind}") from err
        finally:
            self._waiting.pop(key, None)
        if not answer.get("success"):
            raise CommandRefused(f"command {kind} refused")
        return answer.get("data") or {}

    async def use_tools(self, tools: list[dict]) -> None:
        """Only when the model gets all the tools directly: those of other integrations change with the person."""
        if tools != self._tools:
            await self.command("set_host_tools", tools=tools)
            self._tools = tools

    async def open(self, conversation: str, rewind_from: str | None = None) -> bool:
        """Ties the process to a conversation. When it changes, OMP leaves the earlier one completely.

        False when OMP has no history of it: it is new, or its session was lost or cannot be resumed.
        With `rewind_from` it goes back to before the message that arrived from that instant: the fallback starts from a clean chat,
        without the question twice nor the answer left half way.
        """
        resumed = True
        if self.conversation != conversation:
            self.conversation = None
            self.already_seen.clear()
            resumed = await self._open_session(conversation)
            self.conversation = self.session = conversation
            if rewind_from:
                await self._rewind(rewind_from)
            self.stats = await self.command("get_session_stats")
        while not self.events.empty():
            self.events.get_nowait()
        return resumed

    async def _open_session(self, conversation: str) -> bool:
        folder = self._settings.sessions / "chat" / conversation

        async def attempt() -> dict:
            try:
                return await self.command("open_session", sessionDir=str(folder), sessionId=conversation,
                                          provider=self.model.provider, modelId=self.model.model)
            except CommandRefused:  # a damaged file
                return {"cancelled": True}

        # `cancelled`: OMP kept the session it had, which is of someone else or empty.
        if (r := await attempt()).get("cancelled"):
            await asyncio.to_thread(_adopt_session, folder, (self._settings.temporary / "empty").resolve())
            r = await attempt()
            if r.get("cancelled"):
                log.warning("OMP does not resume a session: it is set aside")
                await asyncio.to_thread(_set_aside, folder)
                r = await attempt()
            if r.get("cancelled"):
                raise OmpError("session not opened")
        return bool(r.get("resumed"))

    async def _rewind(self, since: str) -> None:
        entries = (await self.command("get_entries")).get("entries") or []
        questions = [e["id"] for e in entries if e.get("type") == "message" and e.get("timestamp", "") >= since
                     and (e.get("message") or {}).get("role") == "user"]
        if questions:
            await self.command("navigate_tree", entryId=questions[-1])

    async def summaries(self, since: str) -> list[dict]:
        """Usage of the requests made to summarise the chat: the session account of OMP does not include them."""
        entries = (await self.command("get_entries")).get("entries") or []
        return [e["usage"] for e in entries if e.get("type") == "model_usage" and e.get("timestamp", "") >= since]

    async def kill(self) -> None:
        self.alive = False
        if self._process is None:
            return
        try:
            os.killpg(self._process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await self._process.wait()
        for t in self._readers:
            t.cancel()

    async def close(self) -> None:
        """Clean end: OMP leaves by itself when its input ends."""
        if not self.ready.done():
            self.ready.cancel()
            await asyncio.wait([self.ready])
        if self._process is not None and self._process.returncode is None and self.alive:
            self.alive = False
            self._process.stdin.close()
            try:
                async with asyncio.timeout(5):
                    await self._process.wait()
            except TimeoutError:
                pass
        await self.kill()


def household_setup(settings: Settings) -> tuple:
    """What a process knows about the household from its start."""
    return bool(settings.home.frigate_url), settings.home.time_zone


class Group:
    def __init__(self, settings: Settings, catalog: Catalog, tools: Callable[[], dict[str, dict]]):
        self._settings = settings
        self._catalog = catalog
        self._tools_now = tools
        self.proxy: Proxy | None = None  # set by who creates the server, before starting
        self.model: ModelConfig | None = None  # the main one
        self.fallback: ModelConfig | None = None
        self.last_reason = ""  # why the fallback answered the last time; empty when the main one works
        self._pause_until = 0.0
        self.processes: list[Process] = []
        self._slots = asyncio.Semaphore(settings.max_processes)
        self._closing: set[asyncio.Task] = set()
        self._guard: asyncio.Task | None = None

    def start(self) -> None:
        for f in ("agent", "chat"):
            (self._settings.sessions / f).mkdir(mode=0o700, parents=True, exist_ok=True)
        self._write_config()
        self._guard = asyncio.create_task(self._watch())

    def _write_config(self) -> None:
        # With a fallback ready there is little insistence on the main provider.
        (self._settings.sessions / "agent" / "config.yml").write_text(OMP_CONFIG % (1 if self.fallback else 3))

    def trusted(self) -> set[tuple[str, int]]:
        """Where the configured models live, those of processes that are ending a turn included."""
        urls = [urlsplit(m.base_url) for m in (self.model, self.fallback, *(p.model for p in self.processes)) if m]
        return {(u.hostname, u.port or (443 if u.scheme == "https" else 80)) for u in urls}

    @property
    def paused(self) -> bool:
        return self.fallback is not None and time.monotonic() < self._pause_until

    def main_failed(self, model: ModelConfig, reason: str) -> None:
        if model == self.model:
            self.last_reason = reason
            if reason in LASTING:
                self._pause_until = time.monotonic() + self._settings.main_pause_s

    def main_worked(self, model: ModelConfig) -> None:
        if model == self.model:
            self.last_reason = ""

    def configure(self, model: ModelConfig | None, fallback: ModelConfig | None = None) -> None:
        """New provider, key, model or household: free processes close at once, the others at the end of their turn."""
        if (model, fallback) != (self.model, self.fallback):
            if model != self.model:
                self._pause_until, self.last_reason = 0.0, ""
            self.model, self.fallback = model, fallback
            self._write_config()
            if model is not None:
                # Always all the providers: a turn still in progress with the earlier one keeps its prices.
                addresses = {m.provider: m.base_url for m in (fallback, model) if m}
                (self._settings.sessions / "agent" / "models.yml").write_text(json.dumps({"providers": {
                    k: {"baseUrl": addresses.get(k, p.url), "modelOverrides": {p.model: p.model_data}}
                    for k, p in PROVIDERS.items()}}))
        for p in [p for p in self.processes if not p.busy and not self._good(p)]:
            self._remove(p)
        self._warm_up()

    async def slot(self) -> None:
        """Waits for a free slot; it is given back with `release_slot`."""
        try:
            async with asyncio.timeout(self._settings.slot_wait_s):
                await self._slots.acquire()
        except TimeoutError:
            raise OmpError("all busy") from None

    def release_slot(self) -> None:
        self._slots.release()
        self._warm_up()

    async def release(self, process: Process, healthy: bool, keep: bool = True) -> None:
        """With keep=False it waits until it is closed: another process must open the same conversation."""
        process.busy = False
        process.last_use = time.monotonic()
        if not keep:
            await self._remove(process)
        elif not healthy or not self._good(process):
            self._remove(process)

    async def take(self, conversation: str, model: ModelConfig) -> Process:
        """To call with a slot in hand: there is always a free one, or room to create it."""
        for p in [p for p in self.processes if not p.busy and not self._good(p)]:
            self._remove(p)
        # Who opened this conversation with the other model would not see its new messages: it is closed first.
        old = [p for p in self.processes if not p.busy and p.conversation == conversation and p.model != model]
        if old:
            await asyncio.wait([self._remove(p) for p in old])
        free = [p for p in self.processes if not p.busy and p.model == model]
        chosen = (next((p for p in free if p.conversation == conversation), None)
                  or next((p for p in free if p.conversation is None), None))
        if chosen is None and len(self.processes) >= self._settings.max_processes:
            if free:
                chosen = min(free, key=lambda p: p.last_use)
            else:
                self._remove(min((p for p in self.processes if not p.busy), key=lambda p: p.last_use))
        if chosen is None:
            chosen = self._new(model)
        chosen.busy = True
        return chosen

    async def forget(self, conversation: str) -> None:
        """For a deleted conversation: no process keeps it open any more, then its session is removed from the disk."""
        until = time.monotonic() + LEAVE_S
        while True:
            for p in [p for p in self.processes if not p.busy and p.session == conversation]:
                self._remove(p)
            # One just taken for another conversation leaves this one when it opens that; one that is closing may still write.
            if not self._closing and all(p.session != conversation for p in self.processes):
                break
            if time.monotonic() > until:
                log.warning("A process still keeps a deleted conversation open")
                break
            await asyncio.sleep(0.05)
        self._warm_up()
        try:
            await asyncio.to_thread(_remove_session, self._settings.sessions, conversation)
        except OSError as err:
            log.warning("Session of a deleted conversation not removed (%s)", type(err).__name__)

    def _new(self, model: ModelConfig) -> Process:
        names = ["system", "internet", *(["cameras"] if self._settings.home.frigate_url else [])]
        instructions = "".join((PROMPTS / f"{n}.md").read_text() for n in names) + self._catalog.instructions()
        p = Process(self._settings, model, self._catalog.for_omp(self._tools_now()), instructions, self.proxy, internet=True)
        self.processes.append(p)
        return p

    async def special(self, model: ModelConfig, tools: list[dict], instructions: str) -> Process:
        """A process with its own tools and instructions, to throw away after use. It needs a slot in hand."""
        if len(self.processes) >= self._settings.max_processes:
            await self._remove(min((p for p in self.processes if not p.busy), key=lambda p: p.last_use))
        p = Process(self._settings, model, tools, instructions, self.proxy)
        p.busy = True
        self.processes.append(p)
        return p

    def _good(self, p: Process) -> bool:
        failed = p.ready.done() and (p.ready.cancelled() or p.ready.exception() is not None)
        return p.alive and not failed and p.model in (self.model, self.fallback) and p.setup == household_setup(self._settings)

    def _remove(self, p: Process) -> asyncio.Task:
        self.processes.remove(p)
        t = asyncio.create_task(p.close())
        self._closing.add(t)
        t.add_done_callback(self._closing.discard)
        return t

    def _warm_up(self) -> None:
        """Keeps a process without a conversation ready, if there is room."""
        expected = self.fallback if self.paused else self.model
        if (expected is not None and len(self.processes) < self._settings.max_processes
                and all(p.busy or p.conversation is not None or p.model != expected for p in self.processes)):
            self._new(expected)

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(min(30, self._settings.idle_s))
            limit = time.monotonic() - self._settings.idle_s
            for p in [p for p in self.processes if not p.busy]:
                if not self._good(p) or (p.conversation is not None and p.last_use < limit):
                    self._remove(p)
            self._warm_up()

    async def close(self) -> None:
        self.model = self.fallback = None
        if self._guard:
            self._guard.cancel()
        for p in list(self.processes):
            self._remove(p)
        if self._closing:
            await asyncio.wait(list(self._closing))
