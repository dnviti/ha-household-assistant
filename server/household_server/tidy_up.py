"""The nightly tidy-up: the model reads the archive again and leaves proposals. A person always decides."""

import asyncio
import hashlib
import json
import logging
from datetime import datetime, time
from pathlib import Path

from . import languages
from .archive import Archive, Author, Operation, to_json
from .chat import Chat, Night
from .db import Database
from .errors import ServiceError, invalid, not_found
from .languages import say
from .settings import Settings
from .tools import TOOLS, Tools, check, propose_tool

log = logging.getLogger(__name__)
PROMPT = Path(__file__).with_name("prompts") / "tidy_up.md"
AUTHOR = Author("tidy-up")
# If the key is missing at 03:15 (the computer has just restarted) it tries until 05:00.
FROM, UNTIL = time(3, 15), time(5, 0)
EVERY_S = 60
READING = ("search_archive", "read_entry", "archive_history", "list_due_dates")
MAX_PROPOSALS = 8
MAX_WAITING = 20
MAX_ENTRIES = 80
MAX_TITLES = 500


def _marks(ids) -> str:
    return ", ".join(["%s"] * len(ids))


class TidyUp:
    def __init__(self, settings: Settings, db: Database, archive: Archive, tools: Tools, chat: Chat):
        self._settings = settings
        self._db = db
        self._archive = archive
        self._tools = tools
        self._chat = chat
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._every_night())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.wait([self._task])

    async def _every_night(self) -> None:
        while True:
            now = datetime.now(self._settings.home.zone)
            if self._settings.home.tidy_up and FROM <= now.time() < UNTIL:
                try:
                    await self.round(now)
                except ServiceError as err:
                    log.warning("Tidy-up postponed: %s", err.code)
                except Exception:
                    log.exception("Tidy-up failed")
            await asyncio.sleep(EVERY_S)

    # --- the round -----------------------------------------------------------

    async def round(self, now: datetime) -> str | None:
        """At most one per night. Returns the result, or None when tonight it is already done or the key is missing."""
        languages.current.set(languages.get(self._settings.home.language))
        async with self._db.transaction() as cur:
            await cur.execute("SELECT 1 FROM tidy_ups WHERE day = %s", (now.date(),))
            if await cur.fetchone() or self._chat.group.model is None:
                return None
            await cur.execute("SELECT UTC_TIMESTAMP(3) AS now, (SELECT MAX(started_at) FROM tidy_ups "
                              "WHERE result IN ('done', 'nothing new')) AS latest")
            r = await cur.fetchone()
            start, latest = r["now"], r["latest"] or datetime(2000, 1, 1)
            await cur.execute("SELECT EXISTS (SELECT 1 FROM operations WHERE created_at > %s OR undone_at > %s) AS found", (latest, latest))
            changed = (await cur.fetchone())["found"]
            await cur.execute("SELECT COUNT(*) AS n FROM proposals WHERE status = 'new'")
            waiting = (await cur.fetchone())["n"]
        made, cost = [], 0.0
        if not changed:
            result = "nothing new"
        elif waiting >= MAX_WAITING:
            result = "too many proposals waiting"
        elif await self._chat.month_cost() >= self._chat.limit_usd:
            result = "spending_limit"
        else:
            async def run(name, arguments):
                return await self._run(name, arguments, made, now.date())
            night = Night([t for t in TOOLS if t["name"] in READING] + [propose_tool()],
                          PROMPT.read_text().replace("{language}", languages.current.get().name), run, self._settings.tidy_up_limit_usd)
            code, cost = await self._chat.at_night(AUTHOR, await self._text(latest, now), night)
            result = code or "done"
        async with self._db.transaction() as cur:
            await cur.execute("INSERT INTO tidy_ups (day, started_at, result, proposals, cost_usd) VALUES (%s, %s, %s, %s, %s)",
                              (now.date(), start, result, len(made), f"{cost:.6f}"))
        log.info("Tidy-up: %s, %d proposals, %.4f USD", result, len(made), cost)
        return result

    async def _text(self, latest: datetime, now: datetime) -> str:
        async with self._db.transaction() as cur:
            await cur.execute(
                "SELECT v.id, v.version, v.type, v.title, v.place, v.text FROM entries v WHERE v.status <> 'archived' "
                "AND (v.updated_at > %s OR EXISTS (SELECT 1 FROM events e WHERE e.entry_id = v.id AND e.created_at > %s)) "
                "ORDER BY v.updated_at DESC LIMIT %s", (latest, latest, MAX_ENTRIES))
            new = await cur.fetchall()
            await cur.execute("SELECT id, type, title, place FROM entries WHERE status <> 'archived' ORDER BY id DESC LIMIT %s",
                              (MAX_TITLES,))
            every = await cur.fetchall()
            await cur.execute("SELECT entry_id, other_entry_id FROM links WHERE other_entry_id IS NOT NULL AND NOT undone "
                              "ORDER BY id DESC LIMIT 500")
            links = [f"{r['entry_id']}-{r['other_entry_id']}" for r in await cur.fetchall()]
            await cur.execute("SELECT entries, type FROM proposals WHERE status <> 'applied' ORDER BY id DESC LIMIT 100")
            seen = [f"{r['type']} {'+'.join(json.loads(r['entries']))}" for r in await cur.fetchall()]
        overdue = [d for d in await self._archive.due_dates(0, now.date()) if d["overdue"]]
        for v in new:
            v["text"] = v["text"][:700] + (" [it goes on]" if len(v["text"]) > 700 else "")

        def lines(items):
            return "\n".join(json.dumps(x, ensure_ascii=False) for x in items) or "(none)"
        return (f"[Tidy-up of {now:%Y-%m-%d}]\n\n# New or changed entries\n{lines(new)}\n\n# All the entries\n{lines(every)}\n\n"
                f"# Past due dates\n{lines(overdue)}\n\n# Entries already linked\n{', '.join(links) or '(none)'}\n\n"
                f"# Already proposed, not to repeat\n{', '.join(seen) or '(none)'}")

    async def _run(self, name: str, arguments, made: list, today) -> tuple[list[dict], bool]:
        if name in READING:
            content, error, _ = await self._tools.run(name, arguments, AUTHOR, today, None, None)
            return content, error
        try:
            if name != "leave_proposal":
                raise invalid("There is no such tool.")
            if len(made) >= MAX_PROPOSALS:
                raise invalid("For tonight they are enough: stop here.")
            made.append(await self.propose(arguments))
            return [{"type": "text", "text": "Proposal saved."}], False
        except ServiceError as err:
            return [{"type": "text", "text": err.message}], True
        except Exception:
            log.exception("Unexpected error in a proposal")
            return [{"type": "text", "text": "Internal error: proposal not saved."}], True

    # --- the proposals -------------------------------------------------------

    async def propose(self, arguments) -> int:
        a = check(propose_tool()["parameters"], arguments)
        calls = self._calls(a["changes"])
        touched = [c["id"] for n, c in calls if n == "update_entry"]
        if len(touched) != len(set(touched)):
            raise invalid("A single change per entry.")
        async with self._db.transaction() as cur:
            due_dates = {}
            for i in {c["due_date_id"] for _, c in calls if c.get("due_date_id")}:
                due_dates[str(i)] = await self._archive.due_date_state(cur, i)
            ids = sorted({c[k] for _, c in calls for k in ("id", "entry_id", "other_entry_id") if c.get(k)}
                         | {d["entry_id"] for d in due_dates.values()} | set(a["entries"]))
            entries = await self._versions(cur, ids)
            if len(entries) != len(ids):
                raise invalid("One of the entries does not exist or is archived.")
            fingerprint = hashlib.sha256(json.dumps(
                [a["type"], sorted({n for n, _ in calls}), ids, sorted(due_dates)]).encode()).hexdigest()
            await cur.execute(
                "SELECT 1 FROM proposals p LEFT JOIN operations o ON o.id = p.operation_id WHERE p.fingerprint = %s "
                "AND (p.status <> 'applied' OR o.undone_at IS NOT NULL)", (fingerprint,))
            if await cur.fetchone():
                raise invalid("This proposal is already there, or was already refused.")
        # It is really tried, then everything goes back: in the morning an accepted proposal must work.
        trial = await self._archive.together(AUTHOR, calls, dry_run=True)
        async with self._db.transaction() as cur:
            await cur.execute(
                "INSERT INTO proposals (type, summary, reason, entries, due_dates, changes, fingerprint) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (a["type"], trial.summary[:500], a["reason"], json.dumps(entries), json.dumps(due_dates),
                 json.dumps(a["changes"], ensure_ascii=False), fingerprint))
            return cur.lastrowid

    @staticmethod
    def _calls(changes: list[dict]) -> list[tuple[str, dict]]:
        calls = [(c["tool"], check(c["tool"], c["arguments"])) for c in changes]
        for _, a in calls:
            if a.get("attachments") or a.get("entity_id"):
                raise invalid("Here only entries and due dates are handled: no attachments nor entities.")
        return calls

    @staticmethod
    async def _versions(cur, ids, lock: bool = False) -> dict[str, int]:
        await cur.execute(f"SELECT id, version FROM entries WHERE status <> 'archived' AND id IN ({_marks(ids)}) ORDER BY id"
                          + (" FOR UPDATE" if lock else ""), [int(i) for i in ids])
        return {str(r["id"]): r["version"] for r in await cur.fetchall()}

    async def _still_valid(self, cur, p: dict, lock: bool = False) -> bool:
        entries = json.loads(p["entries"])
        if await self._versions(cur, entries, lock) != entries:
            return False
        for i, before in json.loads(p["due_dates"]).items():
            if await self._archive.due_date_state(cur, int(i)) != before:
                return False
        return True

    async def waiting(self) -> list[dict]:
        """Those overtaken by a change are not shown: they could not be applied."""
        out = []
        async with self._db.transaction() as cur:
            await cur.execute("SELECT * FROM proposals WHERE status = 'new' ORDER BY id LIMIT 50")
            for p in await cur.fetchall():
                if not await self._still_valid(cur, p):
                    continue
                ids = [int(i) for i in json.loads(p["entries"])]
                await cur.execute(f"SELECT * FROM entries WHERE id IN ({_marks(ids)}) ORDER BY id", ids)
                entries = {v["id"]: v for v in await cur.fetchall()}
                out.append({k: p[k] for k in ("id", "type", "summary", "reason", "created_at")} | {
                    "entries": [{"id": v["id"], "title": v["title"]} for v in entries.values()],
                    "changes": self._readable(json.loads(p["changes"]), entries)})
        return to_json(out)

    @staticmethod
    def _readable(changes, entries: dict):
        """What would really change in the entries, without going through the words of the model."""
        out = []
        for c in changes:
            if c["tool"] == "update_entry":
                a = c["arguments"]
                v = entries[a["id"]]
                for name in sorted(a.keys() - {"id", "version"}):
                    before = json.loads(v["data"] or "null") if name == "data" else v.get(name)
                    out.append({"entry_id": v["id"], "field": name, "before": before, "after": a[name]})
        return out

    async def apply(self, author: Author, proposal_id: int) -> dict:
        async def checks(op: Operation) -> None:
            p = await self._new(op.cur, proposal_id)
            if not await self._still_valid(op.cur, p, lock=True):
                raise self._outdated()
            await op.cur.execute("UPDATE proposals SET status = 'applied', operation_id = %s WHERE id = %s", (op.id, proposal_id))

        async with self._db.transaction() as cur:
            calls = self._calls(json.loads((await self._new(cur, proposal_id))["changes"]))
        try:
            op = await self._archive.together(author, calls, checks)
        except ServiceError as err:
            if err.status == 400:
                raise self._outdated() from err
            raise
        return {"id": op.id, "summary": op.summary}

    async def ignore(self, proposal_id: int) -> None:
        async with self._db.transaction() as cur:
            await self._new(cur, proposal_id)
            await cur.execute("UPDATE proposals SET status = 'ignored' WHERE id = %s", (proposal_id,))

    @staticmethod
    async def _new(cur, proposal_id: int) -> dict:
        await cur.execute("SELECT * FROM proposals WHERE id = %s FOR UPDATE", (proposal_id,))
        p = await cur.fetchone()
        if p is None:
            raise not_found("proposal")
        if p["status"] != "new":
            raise ServiceError(404, "not_found", say(f"proposal_{p['status']}"))
        return p

    @staticmethod
    def _outdated() -> ServiceError:
        return ServiceError(409, "proposal_outdated", say("proposal_outdated"))
