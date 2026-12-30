"""A message in the chat: from the text of the person to the answer, with tools and costs."""

import asyncio
import json
import logging
import re
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial

from . import languages
from . import speaker as speakers
from .archive import Archive, Author, to_json
from .attachments import PAGES, Attachments
from .cameras import Look
from .catalog import Catalog
from .db import Database
from .errors import ServiceError, invalid, not_found
from .exchange import Exchange
from .ha import COMMANDS, HaRequests
from .internet import Browsing
from .languages import Language, say
from .mcp import ExtraServers
from .omp import Group, ModelNotAllowed, OmpError, Process
from .settings import ModelConfig, Settings
from .tools import CAMERA_TOOLS, MEMORY, TOOLS, WRITES, Offered, Tools

log = logging.getLogger(__name__)
MAX_MESSAGE = 20_000
MAX_ATTACHMENTS = 5
MAX_EARLIER = 10
MAX_HISTORY = 40_000  # characters of a conversation told again to OMP
# How many images OMP leaves in a request to Mistral, the whole chat included: beyond, it removes the oldest ones.
# Not less than MAX_ATTACHMENTS: every scan has at least one page.
TOGETHER = 5
MAX_IMAGES = 30 * 1024 * 1024
ATTACHMENT_TEXT = 20_000
CLOSING_S = 10
WAITING_NOTICE_S = 8

# By HTTP status, when there is something more useful than cannot_answer.
HTTP_PHRASES = {402: "needs_admin", 429: "too_many_requests"}
PHRASES = {"invalid_key": "needs_admin", "model_not_allowed": "needs_admin", "model_error": "cannot_answer",
           "timeout": "took_too_long"}  # the others have a phrase with their own name
# For who manages the server, only in the log. {console} is where quota and payments are checked.
DIAGNOSES = {
    "invalid_key": "key refused, change it in Home Assistant (Reconfigure)",
    "credit": "credit finished or subscription missing, check in {console}",
    "quota": "limit of requests or quota reached, check in {console}",
    "model_not_allowed": "model not included in the subscription or unknown, change it in Home Assistant (Reconfigure) or check in "
                         "{console}",
    "overload": "service overloaded or broken",
    "network": "service unreachable",
    "timeout": "no answer in time",
    "refusal": "content refused",
    "empty_answer": "empty answer",
    "unreadable": "answer not readable",
    "model_error": "error not recognised",
}
# They end with "try again": after a command already sent they must not be said.
RETRYABLE = {"model_error", "timeout", "agent_interrupted"}
REFUSAL = re.compile(r"safety|prohibited|recitation|moderation|content[ _-]?(?:filter|policy)|blocked")


def phrase(code: str) -> str:
    """What the person reads. It never names who is behind it: the detail goes to the log (log_failure)."""
    return say(PHRASES.get(code, code))


@dataclass
class Outcome:
    """How an attempt ended. Without `code` it went well; with `reason` the fallback may take over."""

    code: str | None = None
    message: str | None = None
    reason: str | None = None
    healthy: bool = True  # the process can be used again
    diagnosis: str | None = None  # only for failures of the provider: it goes to the log
    http: int | None = None


def failure(code: str, reason: str | None = None, cause: str | None = None, http: int | None = None, message: str | None = None,
            healthy: bool = True) -> Outcome:
    """A failure of the provider: the generic sentence for the person, the cause for the log."""
    return Outcome(code, message or phrase(code), reason, healthy, DIAGNOSES[cause or reason], http)


def log_failure(what: str, m: ModelConfig, outcome: Outcome) -> None:
    """One line per failure, for who manages the server. Never the key, the chat or the text of the error of the provider."""
    log.warning("%s failed with %s, model %s, HTTP %s: %s", what, m.provider, m.model, outcome.http or "none",
                outcome.diagnosis.format(console=m.card.console))


def one_message(first: str, second: str) -> str:
    """Of two failures one is told: the one that may go away by itself, if there is, because trying again helps."""
    return first if second == say("needs_admin") else second


def provider_error(m: ModelConfig, http: int | None, text: str) -> Outcome:
    """`text` only serves to recognise the error: it is neither shown nor logged."""
    text = text.lower()
    if m.provider == "google":
        # Google answers 400, not 401, to a wrong or expired key: only the text tells.
        key = http in (401, 403) or (http == 400 and "api key" in text)
    else:
        # For Mistral 403 means "model outside the subscription": the key is good.
        key = http == 401
        if http == 403 or (http == 400 and "invalid model" in text):
            return failure("model_not_allowed", "model_not_allowed", http=http)
    if key:
        return failure("invalid_key", "invalid_key", http=http)
    if http not in (402, 429, 500, 503, 504) and REFUSAL.search(text):
        # A refused content is not tried with another model.
        return failure("model_error", cause="refusal", http=http, message=say("refused_message"))
    reason = {None: "network", 402: "credit", 429: "quota"}.get(http, "overload" if http and http >= 500 else "model_error")
    return failure("model_error", reason, http=http, message=say(HTTP_PHRASES[http]) if http in HTTP_PHRASES else None)


def neutralise(text: str) -> str:
    """OMP reads the files mentioned as @path in the message: without the at sign it cannot happen.

    Those of email addresses, which have a letter before, stay as they are.
    """
    return re.sub(r"(?<![A-Za-z0-9_.%+-])@", "＠", text)


def restore(value):
    if isinstance(value, str):
        return value.replace("＠", "@")
    if isinstance(value, list):
        return [restore(v) for v in value]
    if isinstance(value, dict):
        return {restore(k): restore(v) for k, v in value.items()}
    return value


def _frame(a: dict) -> str:
    """The start of the frame of an attachment: the name of the file cannot get out of it."""
    name = re.sub(r'[<>"]', "'", a["name"])
    entry = f' entry="{a["entry_id"]}"' if a["entry_id"] else ""
    return f'<attachment id="{a["id"]}" name="{name}" type="{a["mime"]}"{entry}'


def _ends_with(answer: str, question: str) -> bool:
    """Without minding spaces, line breaks and bold."""
    answer, question = (" ".join(x.replace("*", "").split()) for x in (answer, question))
    return answer.endswith(question)


def _confirmation_note(c: dict) -> str:
    """What happened to the waiting command: so the model does not have to understand it from the message."""
    question, text = (re.sub(r"[\[\]]", "", str(c.get(k) or ""))[:2_000] for k in ("question", "text"))
    start = f"[Note from the server: the waiting command ({question}) "
    match c.get("result"):
        case "confirmed":
            return (f"{start}was confirmed by the person with this message. Call now, only once, run_confirmed with id "
                    f"{re.sub('[^0-9a-f]', '', str(c.get('id')))[:32]}.]")
        case "cancelled" | "expired":
            return (f"{start}is no longer valid and was not carried out. {text} If the person clearly asks for it again, use control_home "
                    "again.]")
        case _:
            return f"{start}was already answered with the button. {text} Do not repeat it.]"


def _attachment_ids(rows) -> set[int]:
    return {a["id"] for r in rows for a in json.loads(r["data"])["attachments"]}


@dataclass
class Night:
    """A turn with nobody in front: its own tools, instructions and spending limit."""

    tools: list[dict]
    instructions: str
    run: Callable[[str, object], Awaitable[tuple[list[dict], bool]]]
    limit_usd: float


@dataclass
class Turn:
    author: Author
    text: str
    attachments: list[dict]
    cameras: frozenset[str] = frozenset()  # those the person may see
    earlier: list[dict] = field(default_factory=list)  # attachments already sent in this conversation
    offered: dict[str, Offered] = field(default_factory=dict)  # tools of other integrations for this message
    language: Language = field(default_factory=languages.current.get)
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    process: Process | None = None
    stopped: str | None = None  # why it stops before the end
    answer: str = ""
    operations: list[dict] = field(default_factory=list)
    cost: float = 0.0
    spent: float = 0.0  # already recorded by the earlier attempts
    before_usd: float = 0.0  # how much the conversation had already cost before this turn
    night: Night | None = None
    speaker: speakers.Limits | None = None  # from a speaker: tools and answer have its limits
    waits: list[float] = field(default_factory=list)  # seconds of every request to the model
    used: dict = field(default_factory=lambda: {"input": 0, "cacheRead": 0, "output": 0})
    started: str = field(default_factory=lambda: datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3])
    rejected_keys: list[str] = field(default_factory=list)
    fallback: dict | None = None  # {provider, model, reason} when the fallback answers
    read_only: bool = False
    # How the person answered a waiting command: Home Assistant says it, and has already decided.
    confirmation: dict | None = None
    # Commands sent to Home Assistant and how they went. Written before sending them.
    commands: dict[int, str] = field(default_factory=dict)
    question: str = ""  # the confirmation Home Assistant is waiting for, with its warning
    # The model has in front of it, from this message or from earlier ones, texts or images of others.
    outside_content: bool = False
    outside_written: bool = False
    message_id: int = 0  # that of the person
    private: bool = False  # private data were read: from here no internet, the words searched leave the home
    external: bool = False  # tools of other servers were called, which may have changed something
    summarised: bool = False  # OMP summarised the chat during this turn
    history: str = ""  # the earlier messages, when OMP no longer has them
    task: asyncio.Task | None = None
    look: Look | None = None
    browsing: Browsing = field(default_factory=Browsing)
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.look = Look(self.author.conversation_id, self.cameras, self.send)
        self.outside_content = self.outside_content or bool(self.attachments)

    @property
    def story(self) -> list[str]:
        """What the person must know about the commands of this message. The open question is always the last."""
        return [*self.commands.values(), *([self.question] if self.question else [])]

    def send(self, event: str, **data) -> None:
        self.queue.put_nowait((event, data))

    def stop(self, reason: str) -> None:
        if self.stopped is None:
            self.stopped = reason
            self.stop_event.set()
            if self.process is not None:
                self.process.events.put_nowait({"type": "_stop"})


class Chat:
    def __init__(self, settings: Settings, db: Database, archive: Archive, attachments: Attachments, tools: Tools, group: Group,
                 ha: HaRequests, catalog: Catalog, extra: ExtraServers, exchange: Exchange):
        self._settings = settings
        self._db = db
        self._archive = archive
        self._attachments = attachments
        self._tools = tools
        self.group = group
        self._ha = ha
        self._catalog = catalog
        self._extra = extra
        self._exchange = exchange
        self._turns: dict[str, Turn | None] = {}
        # Usage not written yet because the database was down: it counts in the limit anyway.
        self._to_write: list[tuple] = []

    # --- conversations -----------------------------------------------------

    async def new(self, user_id: str) -> dict:
        key = str(uuid.uuid4())
        async with self._db.transaction() as cur:
            await cur.execute("INSERT INTO conversations (id, user_id) VALUES (%s, %s)", (key, user_id))
            await cur.execute("SELECT id, title, created_at, updated_at FROM conversations WHERE id = %s", (key,))
            return to_json(await cur.fetchone())

    async def conversations(self, user_id: str) -> dict:
        async with self._db.transaction() as cur:
            await cur.execute("SELECT id, title, created_at, updated_at, cost_usd FROM conversations "
                              "WHERE user_id = %s ORDER BY updated_at DESC LIMIT 200", (user_id,))
            rows = await cur.fetchall()
        for r in rows:
            r["cost"] = self._cost(r["id"], float(r.pop("cost_usd")))["cost"]
        return {"conversations": to_json(rows), "currency": self._exchange.show(0)["currency"]}

    def _pending(self, conversation: str) -> float:
        """The cost of the conversation the database has not received yet."""
        return sum(u[3] for u in self._to_write if u[4] == conversation)

    def _turn_total(self, turn: Turn) -> dict:
        return self._exchange.show(turn.before_usd + turn.spent + turn.cost)

    def _cost(self, conversation: str, saved_usd: float) -> dict:
        """What the conversation has cost so far, the answer that is arriving included: {cost, currency}."""
        if turn := self._turns.get(conversation):
            return self._turn_total(turn)
        return self._exchange.show(saved_usd + self._pending(conversation))

    async def messages(self, user_id: str, conversation: str, cameras: frozenset[str] = frozenset()) -> dict:
        async with self._db.transaction() as cur:
            saved = await self._own(cur, user_id, conversation)
            await cur.execute("SELECT id, role, text, data, created_at FROM messages WHERE conversation_id = %s "
                              "ORDER BY id DESC LIMIT 500", (conversation,))
            rows = list(await cur.fetchall())[::-1]
            await cur.execute("SELECT id, undone_at FROM operations WHERE conversation_id = %s", (conversation,))
            undone = {r["id"]: r["undone_at"] is not None for r in await cur.fetchall()}
        for r in rows:
            r["data"] = json.loads(r["data"] or "{}")
            r["data"].pop("outside_content", None)  # it only serves here
            for op in r["data"].get("operations", []):
                op["undone"] = undone.get(op["id"], False)
            if "media" in r["data"]:
                r["data"]["media"] = [m for m in r["data"]["media"] if m["camera"] in cameras]
        return {"messages": to_json(rows)} | self._cost(conversation, saved)

    async def answer(self, user_id: str, conversation: str, message_id: int) -> str:
        """The text of an answer of the assistant in a conversation of this person."""
        async with self._db.transaction() as cur:
            await self._own(cur, user_id, conversation)
            await cur.execute("SELECT text FROM messages WHERE id = %s AND conversation_id = %s AND role = 'assistant'",
                              (message_id, conversation))
            if (row := await cur.fetchone()) is None:
                raise not_found("message")
        return row["text"]

    async def cost(self, user_id: str, conversation: str) -> dict:
        async with self._db.transaction() as cur:
            saved = await self._own(cur, user_id, conversation)
        return self._cost(conversation, saved)

    @staticmethod
    async def _own(cur, user_id: str, conversation: str, lock: bool = False) -> float:
        """Checks that the conversation belongs to this person; returns what it cost, in dollars."""
        await cur.execute("SELECT cost_usd FROM conversations WHERE id = %s AND user_id = %s" + " FOR UPDATE" * lock,
                          (conversation, user_id))
        if (row := await cur.fetchone()) is None:
            raise ServiceError(404, "not_found", say("conversation_gone"))
        return float(row["cost_usd"])

    async def delete(self, user_id: str, name: str, conversation: str) -> None:
        """Removes the conversation and its files. What it saved stays in the archive, with its undo."""
        async with self._db.transaction() as cur:
            await self._own(cur, user_id, conversation)
        if conversation in self._turns:
            raise ServiceError(409, "conversation_busy", say("delete_busy"))
        self._turns[conversation] = None  # meanwhile no other message can start here
        try:
            async with self._db.transaction() as cur:
                await self._own(cur, user_id, conversation, lock=True)
                if name:
                    # The entries say who wrote them: the name was read from the messages.
                    await cur.execute("INSERT INTO people (user_id, name) VALUES (%s, %s) "
                                      "ON DUPLICATE KEY UPDATE name = VALUES(name)", (user_id, name))
                await cur.execute("SELECT data FROM messages WHERE conversation_id = %s AND role = 'user' "
                                  "AND JSON_EXISTS(data, '$.attachments')", (conversation,))
                sent = _attachment_ids(await cur.fetchall())
                await cur.execute("SELECT id FROM media WHERE conversation_id = %s", (conversation,))
                clips = [r["id"] for r in await cur.fetchall()]
                await cur.execute("UPDATE operations SET conversation_id = NULL WHERE conversation_id = %s", (conversation,))
                for table in ("media", "messages"):
                    await cur.execute(f"DELETE FROM {table} WHERE conversation_id = %s", (conversation,))
                await cur.execute("DELETE FROM conversations WHERE id = %s", (conversation,))
                paths = await self._delete_attachments(cur, user_id, sent)
            await self.group.forget(conversation)
            await self._attachments.remove_files(paths)
            for m in clips:
                try:
                    (self._settings.sessions / "media" / f"{m}.mp4").unlink(missing_ok=True)
                except OSError as err:
                    log.warning("Clip of a deleted conversation not removed (%s)", type(err).__name__)
        finally:
            del self._turns[conversation]

    @staticmethod
    async def _delete_attachments(cur, user_id: str, sent: set[int]) -> set[str]:
        """Only those nobody needs any more: neither an entry nor another conversation. Returns the paths."""
        if sent:
            await cur.execute("SELECT m.data FROM messages m JOIN conversations c ON c.id = m.conversation_id "
                              "WHERE c.user_id = %s AND m.role = 'user' AND JSON_EXISTS(m.data, '$.attachments')", (user_id,))
            sent = sent - _attachment_ids(await cur.fetchall())
        if not sent:
            return set()
        marks = ", ".join(["%s"] * len(sent))
        await cur.execute("SELECT id, path FROM attachments WHERE created_by = %s AND entry_id IS NULL "
                          f"AND id IN ({marks}) FOR UPDATE", (user_id, *sent))
        rows = await cur.fetchall()
        for r in rows:
            await cur.execute("DELETE FROM attachments WHERE id = %s", (r["id"],))
        return {r["path"] for r in rows}

    async def stop(self, user_id: str, conversation: str) -> bool:
        async with self._db.transaction() as cur:
            await self._own(cur, user_id, conversation)
        turn = self._turns.get(conversation)
        if turn is None:
            return False
        turn.stop("interrupted")
        return True

    # --- a turn --------------------------------------------------------------

    @property
    def limit_usd(self) -> float:
        return self._settings.home.monthly_limit_usd

    async def month_cost(self) -> float:
        in_progress = sum(t.cost for t in self._turns.values() if t)
        while self._to_write:
            usage = self._to_write.pop()
            try:
                await self._db.record_usage(*usage)
            except BaseException:
                self._to_write.append(usage)
                raise
        return await self._db.month_cost() + in_progress

    async def count(self, input_tokens: int, cached: int, output_tokens: int, cost: float, conversation: str | None = None) -> None:
        """Records a usage. With the database down it stays in memory and is written at the next round."""
        self._to_write.append((input_tokens, cached, output_tokens, cost, conversation))
        try:
            await self.month_cost()
        except ServiceError:
            pass

    async def count_speech(self, conversation: str, cost: float) -> None:
        """The voice is paid outside the turns: if one is running meanwhile, its total of the conversation must include it."""
        if turn := self._turns.get(conversation):
            turn.before_usd += cost
        await self.count(0, 0, 0, cost, conversation)

    async def begin(self, user_id: str, name: str, conversation: str, text, ids, cameras: frozenset[str] = frozenset(),
                    confirmation=None, offered: dict[str, Offered] | None = None, speaker: speakers.Limits | None = None) -> Turn:
        """All the checks before saving the message: if one fails, trying again does not create duplicates."""
        if not isinstance(text, str) or len(text) > MAX_MESSAGE:
            raise invalid(say("message_too_long", limit=MAX_MESSAGE))
        if (not isinstance(ids, list) or len(ids) > MAX_ATTACHMENTS
                or not all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids)):
            raise invalid(say("too_many_attachments", limit=MAX_ATTACHMENTS))
        text = text.strip()
        if not text and not ids:
            raise invalid(say("message_empty"))
        async with self._db.transaction() as cur:
            await self._own(cur, user_id, conversation)
        if conversation in self._turns:
            raise ServiceError(409, "conversation_busy", say("conversation_busy"))
        self._turns[conversation] = None
        slot = False
        try:
            attachments = [await self._attachments.row(user_id, i) for i in dict.fromkeys(ids)]
            if sum(a["size"] for a in attachments if a["mime"].startswith("image/")) > MAX_IMAGES:
                raise ServiceError(413, "attachment_too_large", say("images_too_heavy"))
            earlier = await self._already_sent(user_id, conversation, ids)
            outside = await self._read_outside_content(conversation)
            if self.group.model is None:
                raise ServiceError(409, "configuration_missing", say("configuration_missing"))
            if await self.month_cost() >= self.limit_usd:
                raise ServiceError(402, "spending_limit", say("spending_limit"))
            try:
                await self.group.slot()
                slot = True
            except OmpError:
                raise ServiceError(503, "busy", say("busy")) from None
            data = {"name": name}
            if attachments:
                data["attachments"] = [{k: a[k] for k in ("id", "name", "mime")} for a in attachments]
            author = Author(user_id, name, conversation)
            message_id, saved = await self._save_message(author, "user", text, data)
            # month_cost, above, has already written what was pending; if something were left, it counts all the same.
            turn = Turn(author, text, attachments, cameras, earlier, offered or {}, before_usd=saved + self._pending(conversation),
                        confirmation=confirmation if isinstance(confirmation, dict) else None, outside_content=outside,
                        message_id=message_id, speaker=speaker)
        except BaseException:
            del self._turns[conversation]
            if slot:
                self.group.release_slot()
            raise
        self._turns[conversation] = turn
        turn.task = asyncio.create_task(self._run(turn))
        return turn

    async def _already_sent(self, user_id: str, conversation: str, now: list[int]) -> list[dict]:
        """The attachments of earlier messages, from the most recent. The database is right: OMP may have lost them in a summary, or never
        received them."""
        async with self._db.transaction() as cur:
            await cur.execute("SELECT data FROM messages WHERE conversation_id = %s AND role = 'user' "
                              "AND JSON_EXISTS(data, '$.attachments') ORDER BY id DESC LIMIT %s", (conversation, MAX_EARLIER))
            ids = dict.fromkeys(a["id"] for r in await cur.fetchall() for a in json.loads(r["data"])["attachments"])
            ids = [i for i in ids if i not in now][:MAX_EARLIER]
            if not ids:
                return []
            await cur.execute("SELECT id, name, mime, entry_id FROM attachments WHERE (created_by = %s OR entry_id IS NOT NULL) "
                              f"AND id IN ({', '.join(['%s'] * len(ids))})", (user_id, *ids))
            return sorted(await cur.fetchall(), key=lambda a: ids.index(a["id"]))

    async def _read_outside_content(self, conversation: str) -> bool:
        """Whether in this conversation the model already had pages, attachments or other texts of strangers: it still remembers them."""
        async with self._db.transaction() as cur:
            await cur.execute(
                "SELECT EXISTS (SELECT 1 FROM web_pages WHERE conversation_id = %s) OR EXISTS (SELECT 1 FROM messages "
                "WHERE conversation_id = %s AND (JSON_EXISTS(data, '$.attachments') OR JSON_EXISTS(data, '$.outside_content'))) AS found",
                (conversation, conversation))
            return bool((await cur.fetchone())["found"])

    async def _mark_outside_content(self, turn: Turn) -> None:
        """Before the model reads: it holds for the whole conversation, even if the server restarts."""
        if not turn.outside_content or turn.outside_written or turn.night:
            return
        try:
            async with self._db.transaction() as cur:
                await cur.execute("UPDATE messages SET data = JSON_SET(COALESCE(data, '{}'), '$.outside_content', TRUE) WHERE id = %s",
                                  (turn.message_id,))
            turn.outside_written = True
        except ServiceError:
            log.warning("Could not record that the conversation has texts of others: trying again later")

    async def _save_message(self, author: Author, role: str, text: str, data: dict) -> tuple[int, float]:
        """Returns the id of the message and the cost of the conversation saved so far, in dollars."""
        conversation = author.conversation_id
        async with self._db.transaction() as cur:
            cost = await self._own(cur, author.user_id, conversation, lock=True)  # deleted right now?
            await cur.execute("INSERT INTO messages (conversation_id, role, text, data) VALUES (%s, %s, %s, %s)",
                              (conversation, role, text, json.dumps(data, ensure_ascii=False)))
            new = cur.lastrowid
            title = " ".join(text.split())[:60] if role == "user" else ""
            await cur.execute("UPDATE conversations SET updated_at = UTC_TIMESTAMP(3), title = IF(title = '', %s, title) WHERE id = %s",
                              (title, conversation))
        return new, cost

    async def _run(self, turn: Turn) -> None:
        outcome = Outcome("agent_interrupted", phrase("agent_interrupted"))
        try:
            outcome = await self._main_or_fallback(turn)
        except ServiceError as err:
            outcome = Outcome(err.code, err.message)
        except Exception:
            log.exception("Unexpected error in the turn")
        conversation, code, message = turn.author.conversation_id, outcome.code, outcome.message
        await self._mark_outside_content(turn)
        if turn.speaker and turn.question:
            # Who listens must hear only how it went and the question decided by Home Assistant.
            turn.answer = "\n\n".join(turn.story)
            if code in RETRYABLE and not turn.rejected_keys:
                code = None
        elif turn.story and (code or not turn.answer.strip()):
            # The model did not tell it: it is written here, and no "try again", which would make them repeat it.
            self._append(turn, "\n".join(turn.story))
            if code in RETRYABLE and not turn.rejected_keys:
                code = None
        elif turn.question and not _ends_with(turn.answer, turn.question):
            # A "yes" answers the last thing read or heard: it must be exactly this question.
            self._append(turn, turn.question)
        message_id = None
        try:
            if turn.answer.strip() or turn.operations:
                data = {"operations": turn.operations} if turn.operations else {}
                if turn.fallback:
                    data["fallback"] = turn.fallback
                if turn.look.media:
                    data["media"] = turn.look.media
                if code:
                    data["interrupted"] = True
                message_id, _ = await self._save_message(turn.author, "assistant", turn.answer.strip(), data)
        except ServiceError as err:
            code, message = err.code, err.message
        finally:
            # First the conversation is freed, then the news is given: who answers at once does not find it busy.
            self._turns.pop(conversation, None)
            self.group.release_slot()
            # The final figure: the same that was written, even if the database does not answer.
            turn.send("cost", **self._turn_total(turn))
            if code:
                turn.send("error", code=code, message=message or phrase(code), rejected_keys=turn.rejected_keys)
            else:
                # Aloud the final text counts, not the pieces that arrived before.
                turn.send("done", message_id=message_id, **({"text": turn.answer.strip()} if turn.speaker else {}))

    @staticmethod
    def _append(turn: Turn, text: str) -> None:
        """A sentence of the server at the end of the answer, in the stream and in the saved text."""
        piece = "\n\n" * bool(turn.answer.strip()) + text
        turn.answer += piece
        turn.send("text", delta=piece)

    async def at_night(self, author: Author, text: str, night: Night) -> tuple[str | None, float]:
        """Makes a turn outside the conversations. Returns (error code or None, cost)."""
        conversation = str(uuid.uuid4())
        try:
            await self.group.slot()
        except OmpError:
            raise ServiceError(503, "busy", say("busy")) from None
        turn = Turn(Author(author.user_id, author.name, conversation), text, [], night=night)
        self._turns[conversation] = turn
        turn.task = asyncio.create_task(self._main_or_fallback(turn))
        try:
            outcome = await turn.task
            return outcome.code, turn.spent
        finally:
            turn.stop("interrupted")
            if not turn.task.done():
                await asyncio.wait([turn.task], timeout=CLOSING_S)
            del self._turns[conversation]
            self.group.release_slot()
            shutil.rmtree(self._settings.sessions / "chat" / conversation, ignore_errors=True)

    async def _main_or_fallback(self, turn: Turn) -> Outcome:
        """A single round: the main provider, then the fallback, then a single error."""
        g = self.group
        main, fallback = g.model, g.fallback
        if main is None:
            # The key was refused while waiting.
            return Outcome("configuration_missing", phrase("configuration_missing"))
        if g.paused:
            # The pause is only for failures that do not go away by themselves.
            first = Outcome("model_error", say("needs_admin"), g.last_reason)
        else:
            first = await self._attempt(turn, main, fallback)
            if first.reason is None:
                if first.code is None:
                    g.main_worked(main)
                return first
            if fallback is None:
                if first.code == "invalid_key" and g.model == main:
                    g.configure(None)
                return first
            g.main_failed(main, first.reason)
            if turn.stopped or await self._over_limit():
                stopped = turn.stopped or "spending_limit"
                return Outcome(stopped, phrase(stopped))
        turn.fallback = {"provider": fallback.provider, "model": fallback.model, "reason": first.reason}
        if first.reason == "invalid_key" and main.provider not in turn.rejected_keys:
            turn.rejected_keys.append(main.provider)
        restart = bool(turn.answer)
        # The text the main provider left half way no longer counts; writes already made stay and are not made again.
        turn.answer = ""
        turn.read_only = bool(turn.operations or turn.story) or turn.external
        turn.send("fallback", **turn.fallback, restart=restart, rejected_keys=list(turn.rejected_keys))
        second = await self._attempt(turn, fallback, None)
        if second.reason:
            # The code stays that of the main provider: its key or its model needs attention.
            return Outcome("invalid_key" if first.reason == "invalid_key" else first.code, one_message(first.message, second.message))
        return second

    async def _attempt(self, turn: Turn, model: ModelConfig, fallback: ModelConfig | None) -> Outcome:
        outcome = Outcome("agent_interrupted", phrase("agent_interrupted"), healthy=False)
        silence = self._settings.silence_with_fallback_s if fallback else self._settings.silence_s
        try:
            outcome = await self._dialogue(turn, model, min(silence, self._settings.silence_s))
        except OmpError as err:
            if isinstance(err, ModelNotAllowed):
                outcome = Outcome("model_not_allowed", say("needs_admin"), "model_not_allowed", healthy=False,
                                  diagnosis=f"{err}, change it in Home Assistant (Reconfigure)")
            else:
                log.warning("OMP: %s", err)
        finally:
            if turn.stopped:
                outcome = Outcome(turn.stopped, phrase(turn.stopped), healthy=outcome.healthy)
            if outcome.diagnosis:
                log_failure("Answer", model, outcome)
            log.info("Turn with %s: outcome %s, requests to the model %s s, estimated cost %.4f USD", model.model,
                     outcome.reason or outcome.code or "ok", turn.waits, turn.cost)
            if outcome.reason == "invalid_key":
                turn.rejected_keys.append(model.provider)
            await self._record_cost(turn, outcome.healthy)
            p, turn.process = turn.process, None
            if p is not None:
                p.turn = None
                p.permits.clear()
                await self.group.release(p, outcome.healthy, keep=not (turn.night or fallback and outcome.reason))
        return outcome

    def tools_now(self) -> dict[str, dict]:
        """The built-in tools and those of the other MCP servers, by name."""
        cards = [*TOOLS, *(CAMERA_TOOLS if self._settings.home.frigate_url else [])]
        return {t["name"]: t for t in cards} | self._extra.cards

    async def _dialogue(self, turn: Turn, model: ModelConfig, silence_s: float) -> Outcome:
        conversation, night = turn.author.conversation_id, turn.night
        stop = asyncio.create_task(turn.stop_event.wait())
        try:
            if night:
                sentence, images = neutralise(turn.text), []
                p = turn.process = await self.group.special(model, night.tools, night.instructions)
            else:
                # The pages of a scan may take tens of seconds: one can stop here too.
                message = asyncio.create_task(self._message(turn))
                await asyncio.wait({message, stop}, return_when=asyncio.FIRST_COMPLETED)
                if turn.stopped:
                    message.cancel()
                    await asyncio.wait({message})
                    return Outcome(turn.stopped)
                sentence, images = await message
                p = turn.process = await self.group.take(conversation, model)
            await asyncio.wait({p.ready, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
        if turn.stopped:
            return Outcome(turn.stopped)
        await p.ready
        if not await p.open(conversation, turn.started if turn.fallback else None) and not night:
            turn.history = turn.history or await self._history(turn)
        if turn.stopped:
            return Outcome(turn.stopped)
        # The fallback too: it starts from before the question, and the history was told with it.
        sentence = "\n\n".join(filter(None, (turn.history, sentence)))
        p.turn = turn
        jobs: set[asyncio.Task] = set()
        request = f"turn-{uuid.uuid4()}"
        end = time.monotonic() + self._settings.turn_s
        try:
            if not night:
                tools = self.tools_now() | {n: t.card for n, t in turn.offered.items()}
                if self._catalog.active:
                    sentence += "\n\n" + neutralise(await self._propose(turn, p, tools))
                if not self._catalog.active:
                    await p.use_tools(self._catalog.for_omp(tools))
            await p.write({"id": request, "type": "prompt", "message": sentence, "images": images})
            warned = False
            last = time.monotonic()  # last sign of life of OMP
            while True:
                if turn.stopped and not warned:
                    warned = True
                    end = min(end, time.monotonic() + CLOSING_S)
                    await p.write({"id": "stop", "type": "abort"})
                limit = min(last + silence_s, end) - time.monotonic()
                try:
                    async with asyncio.timeout(max(0, min(WAITING_NOTICE_S, limit))):
                        f = await p.events.get()
                except TimeoutError:
                    if limit <= WAITING_NOTICE_S:
                        return failure("timeout", "timeout", healthy=False)
                    if p.online:
                        continue  # not queued: it is opening a page
                    # Google sometimes queues the request: who waits must see that we are waiting.
                    turn.send("waiting", seconds=round(time.monotonic() - last))
                    continue
                last = time.monotonic()
                match f["type"]:
                    case "_dead":
                        return Outcome("agent_interrupted", phrase("agent_interrupted"), healthy=False)
                    case "message_update":
                        self._text(turn, f["assistantMessageEvent"])
                    case "message_end":
                        if self._usage(turn, f["message"]) and not night:
                            turn.send("cost", **self._turn_total(turn))
                        latest = (f["message"].get("usage") or {}).get("cost") or {}
                        # It stops before: the next request must fit in the limit of the night too.
                        night_over = night and turn.spent + turn.cost + 1.5 * (latest.get("total") or 0) > night.limit_usd
                        if turn.cost and (night_over or await self._over_limit()):
                            turn.stop("spending_limit")
                    case "auto_compaction_start":
                        turn.summarised = True
                        p.already_seen.clear()
                    case "host_tool_call":
                        t = asyncio.create_task(self._tool(turn, p, f))
                        jobs.add(t)
                        t.add_done_callback(jobs.discard)
                    case "prompt_result" if f.get("id") == request:
                        return self._outcome(turn, model, f)
        finally:
            # A write that has started finishes (or undoes itself) before the turn closes: so the operation always appears in the
            # message, with its undo button.
            if jobs:
                await asyncio.wait(list(jobs))

    async def _propose(self, turn: Turn, p: Process, tools: dict[str, dict]) -> str:
        """The tools that suit this message, described."""
        for card in self._extra.cards.values():
            await self._catalog.register(card)
        for t in turn.offered.values():
            await self._catalog.register(t.card, t.keywords)
        mentions = turn.language.mentions_attachment
        memory = turn.attachments or (turn.earlier and (mentions is None or mentions.search(turn.text)))
        confirmed = (turn.confirmation or {}).get("result") == "confirmed"
        names = self._catalog.search(turn.text, await self._earlier_question(turn), allowed=tools,
                                     always=MEMORY if memory else ("run_confirmed",) if confirmed else ())
        if turn.speaker:
            names = turn.speaker.choose(names, turn.text)
        return self._catalog.proposal(names, p.already_seen, tools)

    async def _earlier_question(self, turn: Turn) -> str:
        """The last question of this conversation: "and yesterday?" alone does not say what it is about."""
        async with self._db.transaction() as cur:
            await cur.execute("SELECT text FROM messages WHERE conversation_id = %s AND role = 'user' ORDER BY id DESC LIMIT 1, 1",
                              (turn.author.conversation_id,))
            row = await cur.fetchone()
        return row["text"][:1000] if row else ""

    async def _history(self, turn: Turn) -> str:
        """The conversation as the database has it, from the most recent message back to the limit. Empty when it is new."""
        async with self._db.transaction() as cur:
            await cur.execute("SELECT role, text FROM messages WHERE conversation_id = %s AND id < %s AND text <> '' "
                              "ORDER BY id DESC LIMIT 200", (turn.author.conversation_id, turn.message_id))
            rows = await cur.fetchall()
        told, room = [], MAX_HISTORY
        for r in rows:
            room -= len(r["text"])
            if told and room < 0:
                break
            told.append(f"{'You' if r['role'] == 'assistant' else 'The person'}: {r['text'][:MAX_HISTORY]}")
        if not told:
            return ""
        log.warning("OMP has no history of a conversation: it goes on from the %d latest messages in the database", len(told))
        return neutralise("[Note from the server: this chat is already going on. These are its earlier messages, from the oldest. They were "
                          "already answered: use them only to understand the message that follows.]\n\n" + "\n\n".join(told[::-1])
                          + "\n\n[End of the earlier messages]")

    async def _over_limit(self) -> bool:
        try:
            return await self.month_cost() >= self.limit_usd
        except ServiceError:
            return False  # Database down: the turn ends by itself anyway, and the next one does not start.

    async def _message(self, turn: Turn) -> tuple[str, list[dict]]:
        now = datetime.now(self._settings.home.zone)
        # The first line is always ours: a message that starts with "/" does not become a command of OMP.
        parts = [f"[{now:%A %Y-%m-%d %H:%M}, from {turn.author.name or 'someone in the household'}, answer in {turn.language.name}]",
                 turn.text]
        images = []
        scans: dict[int, int | ServiceError] = {}
        for a in turn.attachments:
            try:
                if pages := await self._attachments.scan(a):
                    scans[a["id"]] = pages
            except ServiceError as err:
                scans[a["id"]] = err
        photos = [a["size"] for a in turn.attachments if a["mime"].startswith("image/")]
        each = min(PAGES, (TOGETHER - len(photos)) // max(1, len(scans)))
        room = MAX_IMAGES - sum(photos)
        # The fallback starts from a clean chat.
        turn.look.images, turn.browsing = 0, Browsing()
        if scans:
            turn.send("tool", name="read_attachment")
        for a in turn.attachments:
            if a["mime"].startswith("image/"):
                images.append(await self._attachments.image(a))
                body = f"(image {len(images)} of this message)"
            else:
                text = a["extracted_text"]
                body = re.sub(r"<(?=\s*/?\s*attachment)", "‹", text[:ATTACHMENT_TEXT], flags=re.I)
                if len(text) > ATTACHMENT_TEXT:
                    body += f"\n(it goes on: read_attachment with offset={ATTACHMENT_TEXT})"
                if a["id"] in scans:
                    note, seen = await self._scan(a, scans[a["id"]], each, room, len(images) + 1)
                    body = f"{body}\n{note}".strip()
                    images += seen
                    turn.look.images += len(seen)
                    room -= sum(len(v["data"]) * 3 // 4 for v in seen)
            parts.append(f"{_frame(a)}>\n{body or '(no text)'}\n</attachment>")
        if turn.earlier:
            parts.append("[Attachments already sent in this chat, from the most recent. They are looked at again with read_attachment and "
                         "linked to an entry with their id:]\n" + "\n".join(f"{_frame(a)} />" for a in turn.earlier))
        if turn.story:
            parts.append("[Note from the server: for this message Home Assistant has already received the command. Do not repeat it. "
                         "Report this text, and if it is a question ask it and stop: " + " ".join(turn.story) + "]")
        elif turn.confirmation:
            parts.append(_confirmation_note(turn.confirmation))
        if turn.read_only and (turn.operations or turn.external):
            done = "; ".join(o["summary"] for o in turn.operations)
            parts.append(f"[Note from the server: for this message this was already saved: {done}. Do not save it again. Answer saying what "
                         "was saved; if something is missing, ask to repeat it.]")
        if turn.speaker:
            parts.append(turn.speaker.note())
        return neutralise("\n\n".join(p for p in parts if p)), images

    async def _scan(self, a: dict, pages: int | ServiceError, count: int, room: int, first: int) -> tuple[str, list[dict]]:
        """The first pages of a PDF without text; if it does not open, the reason to tell the person."""
        try:
            if isinstance(pages, ServiceError):
                raise pages
            data, seen = await self._attachments.pages(a, pages, 1, count, room)
        except ServiceError as err:
            return f"(not readable: {err.message})", []
        where = f"images of this message from number {first} on: " if seen else ""
        return f"({where}{json.dumps(data, ensure_ascii=False)})", seen

    @staticmethod
    def _text(turn: Turn, e: dict) -> None:
        if e.get("type") == "text_start" and turn.answer and not turn.answer.endswith("\n\n"):
            piece = "\n\n"
        elif e.get("type") == "text_delta" and e.get("delta"):
            piece = restore(e["delta"])
        else:
            return
        turn.answer += piece
        turn.send("text", delta=piece)

    @staticmethod
    def _usage(turn: Turn, m: dict) -> bool:
        """True when the message carries the account of a request to the model."""
        usage = m.get("usage") if m.get("role") == "assistant" else None
        if usage:
            turn.waits.append(round((m.get("duration") or 0) / 1000, 1))
            for k in turn.used:
                turn.used[k] += usage.get(k) or 0
            turn.cost += (usage.get("cost") or {}).get("total") or 0
        return bool(usage)

    async def _tool(self, turn: Turn, p: Process, f: dict) -> None:
        name, arguments = str(f.get("toolName")), restore(f.get("arguments"))
        if name == "invoke_tool" and self._catalog.active and not turn.night and isinstance(arguments, dict):
            name, arguments = str(arguments.get("name")), arguments.get("arguments") or {}
        tools = self.tools_now() | {n: t.card for n, t in turn.offered.items()}
        if name in tools:
            turn.send("tool", name=name)
        if turn.stopped:
            content, error = [{"type": "text", "text": "Stopped by the person: not carried out."}], True
        elif turn.night:
            content, error = await turn.night.run(name, arguments)
        elif name == "search_capabilities" and self._catalog.active:
            wanted = str((arguments or {}).get("query", ""))[:500]
            names = self._catalog.search(wanted, allowed=tools, language=languages.KNOWN["en"])
            found = self._catalog.describe(turn.speaker.choose(names, wanted) if turn.speaker else names, tools)
            p.already_seen.update(t["name"] for t in found)
            content, error = [{"type": "text", "text": json.dumps({"tools": found}, ensure_ascii=False)}], False
        elif turn.speaker and name not in turn.speaker.tools:
            content, error = [{"type": "text", "text": turn.speaker.refusal(name)}], True
        elif turn.read_only and (name in WRITES or name in COMMANDS or name in self._extra.cards):
            content, error = [{"type": "text", "text": "Not carried out: in this turn something was already saved or commanded. Say what was "
                               "done and what has to be asked again."}], True
        elif name in self._extra.cards:
            turn.external = turn.outside_content = True
            try:
                content, error = await self._extra.call(name, arguments)
            except ServiceError as err:
                content, error = [{"type": "text", "text": err.message}], True
        else:
            today = datetime.now(self._settings.home.zone).date()
            turn.private |= name in turn.offered and turn.offered[name].private
            content, error, op = await self._tools.run(
                name, arguments, turn.author, today, partial(self._ask_ha, turn), turn.look, turn.speaker, turn.offered)
            turn.outside_content |= turn.look.outside_content
            if op is not None:
                done = {"id": op.id, "summary": op.summary}
                if op.recipe_id is not None:
                    done["recipe_id"] = op.recipe_id
                turn.operations.append(done)
                turn.send("operation", **done)
        await self._mark_outside_content(turn)
        try:
            await p.write({"type": "host_tool_result", "id": f["id"], "result": {"content": content}, "isError": error})
        except OmpError:
            pass  # The main loop notices by itself.

    async def _ask_ha(self, turn: Turn, operation: str, arguments: dict) -> dict:
        if operation not in COMMANDS:
            # Aloud Home Assistant must know whether private data may be read now: if we do not say so, no.
            more = {"private_allowed": "private_data" in turn.speaker.active} if turn.speaker else {}
            return await self._ha.ask(turn.send, turn.stop_event, operation, arguments, **more)
        running, unknown = say("command_running"), say("command_unknown")
        if unknown in turn.commands.values():
            raise invalid(f"Not carried out. The outcome of an earlier command is not known: say so and stop. {unknown}")
        if running in turn.commands.values():
            raise invalid("Not carried out: another command of this message is still in progress. Wait for its answer, then call this one again "
                          "if it is still needed.")
        if operation == "control_home":
            arguments = arguments | {"outside_content": turn.outside_content}
        number = max(turn.commands, default=0) + 1
        turn.commands[number] = running
        try:
            # A command that left is not abandoned, not even if the person stops the answer: how it ended matters.
            r = await self._ha.ask(turn.send, asyncio.Event(), operation, arguments)
        except ServiceError as err:
            if err.code != "ha_error":
                turn.commands[number] = unknown
                raise ServiceError(503, "outcome_unknown", unknown + " Do not try again by yourself.") from None
            del turn.commands[number]  # Home Assistant refused it: nothing was sent
            raise
        if question := " ".join(str(r[k]) for k in ("question", "warning") if r.get(k)):
            del turn.commands[number]
            turn.question = question  # there is only one: the new one cancelled the earlier one
        else:
            turn.commands[number] = str(r.get("text") or unknown)
        return r

    @staticmethod
    def _outcome(turn: Turn, model: ModelConfig, f: dict) -> Outcome:
        if turn.stopped:
            return Outcome(turn.stopped)
        if f.get("status") == "completed":
            if turn.answer.strip() or turn.story or (turn.operations and not turn.read_only):
                return Outcome()
            return failure("model_error", "model_error", "empty_answer", message=say("no_answer"))
        error = f.get("error") or {}
        return provider_error(model, error.get("httpStatus"), str(error.get("message")))

    async def _record_cost(self, turn: Turn, healthy: bool) -> None:
        """The session account of OMP is right; if the process died, the sum of the messages seen."""
        p = turn.process
        used, cost = turn.used, turn.cost
        if p is not None and healthy and p.conversation is not None:
            try:
                new = await p.command("get_session_stats", wait_s=10)
                before, p.stats = p.stats, new
                used = {k: max(used[k], new["tokens"][k] - before["tokens"][k]) for k in used}
                cost = max(cost, new["cost"] - before["cost"])
                if turn.summarised:
                    for usage in await p.summaries(turn.started):
                        used = {k: used[k] + usage[k] for k in used}
                        cost += usage["cost"]["total"]
            except (OmpError, KeyError, TypeError):
                log.warning("Session account not available: using the sum of the messages")
        cost = round(cost, 6)  # as in the database: the figure shown and the one saved are the same
        turn.spent += cost
        turn.cost, turn.summarised = 0.0, False
        turn.used = dict.fromkeys(turn.used, 0)
        if any(used.values()) or cost:
            # The nightly tidy-up belongs to no conversation.
            conversation = None if turn.night else turn.author.conversation_id
            await self.count(int(used["input"]), int(used["cacheRead"]), int(used["output"]), cost, conversation)

    async def close(self) -> None:
        turns = [t for t in self._turns.values() if t]
        for t in turns:
            t.stop("interrupted")
        if turns:
            await asyncio.wait([t.task for t in turns], timeout=CLOSING_S + 5)
        await self.group.close()
