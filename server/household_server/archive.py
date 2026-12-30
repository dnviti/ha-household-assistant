"""The household archive: search, writes that can be undone, history of the entries.

Every write is ONE operation in ONE transaction. `operations.previous_state` keeps what is needed to go back:
  entries      {id, before: content|null, version}  (the version the operation wrote)
  events       [id]
  links        [id]
  due_dates    {id, before: fields|null, after: fields}
  attachments  [id]  (linked to the entry by this operation)

Recipes have a single structure in `data` (recipes.py), plus `photo`: the id of an attachment. The server composes their `text`.
"""

import asyncio
import json
import re
import uuid
from calendar import monthrange
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from . import recipes
from .db import Database
from .errors import ServiceError, invalid, not_found
from .languages import current, say
from .text import contains_secret, excerpt, fulltext_query, score, stems

FIELDS = ("type", "title", "text", "data", "status", "place", "keywords")
DUE_FIELDS = ("title", "next_date", "every_days", "every_months", "status")
CHUNK = 16_000
WHOLE_IN_SEARCH = 3
CHUNK_IN_SEARCH = 2_000
MAX_TEXT = 60_000
# Authors that are not people.
NAMES = {"import": "Import"}
# Inside `together` all the writes end in this one operation.
_RUNNING: ContextVar["Operation | None"] = ContextVar("operation", default=None)
# In `update_entry`: the photo of the recipe stays as it is.
_SAME = object()
# The fields of a recipe in the list of the page, with their value when missing.
IN_LIST = {"description": "", "category": "", "cuisine": "", "diet": [], "servings": "", "times": {}, "ingredients": []}


@dataclass(frozen=True)
class Author:
    user_id: str
    name: str = ""
    conversation_id: str | None = None


@dataclass
class Operation:
    id: str
    cur: object
    author: Author
    summary: str = ""
    # The recipe created or changed, to open it from the chat; not when it was archived.
    recipe_id: int | None = None
    before: dict = field(default_factory=lambda: {k: [] for k in ("entries", "events", "links", "due_dates", "attachments")})


def to_json(value):
    """Dates and numbers as the API wants them: UTC with the Z."""
    if isinstance(value, dict):
        return {k: to_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_json(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat(timespec="milliseconds") + "Z"
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _data(value) -> dict | None:
    return json.loads(value) if isinstance(value, str) else value


def _content(row: dict) -> dict:
    out = {f: row[f] for f in FIELDS}
    out["data"] = _data(row["data"])
    return out


def _due(row: dict) -> dict:
    return to_json({f: row[f] for f in DUE_FIELDS})


def _keywords(row: dict) -> list[str]:
    return [w for w in (w.strip() for w in row["keywords"].split(",")) if w]


def _recipe_text() -> ServiceError:
    return invalid("In a recipe the server composes the text: do not pass it. What does not fit in the other fields goes into "
                   "`data.notes`.")


def _from_internet(entry: dict) -> dict:
    """`{"from_internet": True}` when the entry carries the address of a page: a stranger wrote its text.

    The address is always in what is saved from a page: save_recipe and, for the rest, the instructions put it there.
    """
    data = entry.get("data") or ""
    data = data if isinstance(data, str) else json.dumps(data)
    return {"from_internet": True} if re.search(r"https?://", f"{entry.get('text') or ''} {data}", re.I) else {}


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _refuse_secrets(*values) -> None:
    for v in values:
        if v and contains_secret(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False).replace('"', " ")):
            raise invalid(say("secret_refused"))


def add_months(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


class Archive:
    def __init__(self, db: Database):
        self._db = db
        # Two people saving the same title at once pass one at a time (there is only one server).
        self._new_entry = asyncio.Lock()

    # --- reading -----------------------------------------------------------

    async def search(self, author: Author, texts: list[str], type: str | None = None, include_archived: bool = False,
                     limit: int = 8) -> dict:
        words = stems(texts)
        if not words:
            return {"entries": [], "events": [], "attachments": [], "note": "More precise words are needed."}
        q = fulltext_query(words)
        async with self._db.transaction() as cur:
            await cur.execute(
                "SELECT id, type, title, text, data, keywords, status, place, version, updated_at, "
                "MATCH(title, text, keywords) AGAINST(%s IN BOOLEAN MODE) AS ft FROM entries "
                "WHERE MATCH(title, text, keywords) AGAINST(%s IN BOOLEAN MODE) "
                "AND (%s IS NULL OR type = %s) AND (%s OR status <> 'archived') ORDER BY ft DESC, id DESC LIMIT 60",
                (q, q, type, type, include_archived))
            entries = await cur.fetchall()
            await cur.execute(
                "SELECT e.id, e.entry_id, v.title AS entry_title, v.text, v.data, e.description, e.happened_on, e.done_by, e.cost, "
                "MATCH(e.description) AGAINST(%s IN BOOLEAN MODE) AS ft FROM events e JOIN entries v ON v.id = e.entry_id "
                "WHERE MATCH(e.description) AGAINST(%s IN BOOLEAN MODE) AND NOT e.undone "
                "AND (%s IS NULL OR v.type = %s) AND (%s OR v.status <> 'archived') ORDER BY ft DESC, e.id DESC LIMIT 40",
                (q, q, type, type, include_archived))
            events = await cur.fetchall()
            # An attachment not linked to an entry belongs to the chat of who uploaded it.
            await cur.execute(
                "SELECT id, entry_id, name, mime, LEFT(extracted_text, 200000) AS extracted_text, created_at, "
                "MATCH(name, extracted_text) AGAINST(%s IN BOOLEAN MODE) AS ft FROM attachments "
                "WHERE MATCH(name, extracted_text) AGAINST(%s IN BOOLEAN MODE) "
                "AND (entry_id IS NOT NULL OR created_by = %s) ORDER BY ft DESC, id DESC LIMIT 20",
                (q, q, author.user_id))
            attachments = await cur.fetchall()

        def best(rows, weights, n):
            points = [(score(words, weights(r)), r["ft"], r) for r in rows]
            return [r for _, _, r in sorted(points, key=lambda p: p[:2], reverse=True)[:n]]

        entries = best(entries, lambda r: [(r["title"], 3), (r["keywords"], 2), (r["text"], 1)], limit)
        # The first ones come whole: usually one request to the model is then enough, without `read_entry`.
        async with self._db.transaction() as cur:
            whole = [await self._whole(cur, r["id"], 0, CHUNK_IN_SEARCH, 5) for r in entries[:WHOLE_IN_SEARCH]]
        events = best(events, lambda r: [(r["description"], 1), (r["entry_title"], 1)], limit)
        attachments = best(attachments, lambda r: [(r["name"], 2), (r["extracted_text"], 1)], 5)
        return to_json({
            "entries": whole + [{k: r[k] for k in ("id", "type", "title", "status", "place", "version", "updated_at")}
                                | {"excerpt": excerpt(r["text"], words)} | _from_internet(r)
                                for r in entries[WHOLE_IN_SEARCH:]],
            "events": [{k: r[k] for k in ("id", "entry_id", "entry_title", "happened_on", "done_by", "cost")}
                       | {"description": excerpt(r["description"], words)} | _from_internet(r) for r in events],
            "attachments": [{k: r[k] for k in ("id", "entry_id", "name", "mime", "created_at")}
                            | {"excerpt": excerpt(r["extracted_text"], words, 200)} for r in attachments],
        })

    async def read(self, entry_id: int, offset: int = 0) -> dict:
        async with self._db.transaction() as cur:
            return await self._whole(cur, entry_id, offset, CHUNK, 20)

    async def _whole(self, cur, entry_id: int, offset: int, chunk: int, max_events: int) -> dict:
        entry = await self._entry(cur, entry_id)
        await cur.execute(
            "SELECT id, description, happened_on, done_by, cost, author FROM events "
            "WHERE entry_id = %s AND NOT undone ORDER BY happened_on DESC, id DESC LIMIT %s", (entry_id, max_events + 1))
        events = list(await cur.fetchall())
        await cur.execute("SELECT id, title, next_date, every_days, every_months FROM due_dates "
                          "WHERE entry_id = %s AND status = 'active' ORDER BY next_date LIMIT 20", (entry_id,))
        due_dates = await cur.fetchall()
        await cur.execute(
            "SELECT c.entry_id, c.other_entry_id, c.entity_id, c.relation, a.title AS title, b.title AS other_title "
            "FROM links c JOIN entries a ON a.id = c.entry_id LEFT JOIN entries b ON b.id = c.other_entry_id "
            "WHERE (c.entry_id = %s OR c.other_entry_id = %s) AND NOT c.undone LIMIT 40", (entry_id, entry_id))
        links = await cur.fetchall()
        await cur.execute("SELECT id, name, mime, size FROM attachments WHERE entry_id = %s LIMIT 20", (entry_id,))
        attachments = await cur.fetchall()
        if len(events) > max_events:
            events.pop()
            entry["more_events"] = True
        for e in events:
            e["description"] = _cut(e["description"], 600)
            e["author"] = await self._name(cur, e["author"])
        entry["created_by"] = await self._name(cur, entry["created_by"])
        text = entry["text"]
        origin = _from_internet(entry)
        entry["data"] = _data(entry["data"])
        if entry["type"] == "recipe":
            # In the same shape it is written back; the photo is apart, the model does not change it.
            entry["photo"] = (entry["data"] or {}).get("photo")
            entry["data"] = recipes.without_photo(entry["data"])
        entry["text"] = text[offset : offset + chunk]
        if offset + chunk < len(text):
            entry["continue_at"] = offset + chunk
        return to_json(entry | origin | {"events": events, "due_dates": due_dates, "links": links, "attachments": attachments})

    async def history(self, entry_id: int, version: int | None = None) -> dict:
        async with self._db.transaction() as cur:
            await self._entry(cur, entry_id)
            if version is not None:
                await cur.execute("SELECT * FROM entry_versions WHERE entry_id = %s AND version = %s", (entry_id, version))
                row = await cur.fetchone()
                if row is None:
                    raise not_found("version", version)
                content = _data(row["content"])
                content |= _from_internet(content)
                content["text"] = _cut(content["text"], CHUNK)
                return to_json({"entry_id": entry_id, "version": version, "action": row["action"],
                                "author": await self._name(cur, row["author"]), "when": row["created_at"], "content": content})
            # One more version than needed, to say what changed in the oldest one shown.
            await cur.execute("SELECT version, content, action, author, created_at FROM entry_versions "
                              "WHERE entry_id = %s ORDER BY version DESC LIMIT 31", (entry_id,))
            rows = await cur.fetchall()
            out = []
            for i, r in enumerate(rows[:30]):
                now = _data(r["content"])
                before = _data(rows[i + 1]["content"]) if i + 1 < len(rows) else {}
                out.append({"version": r["version"], "action": r["action"], "when": r["created_at"],
                            "author": await self._name(cur, r["author"]),
                            "changed_fields": [f for f in FIELDS if before and now.get(f) != before.get(f)]})
        return to_json({"entry_id": entry_id, "versions": out})

    async def due_dates(self, within_days: int, today: date, entry_id: int | None = None, contacts: bool = True) -> list[dict]:
        async with self._db.transaction() as cur:
            await cur.execute(
                "SELECT s.id, s.entry_id, v.title AS entry_title, v.type AS entry_type, v.text, v.data, s.title, s.next_date, "
                "s.every_days, s.every_months FROM due_dates s JOIN entries v ON v.id = s.entry_id "
                "WHERE s.status = 'active' AND s.next_date <= %s AND (%s IS NULL OR s.entry_id = %s) "
                "AND (%s OR v.type <> 'contact') ORDER BY s.next_date, s.id LIMIT 200",
                (today + timedelta(days=within_days), entry_id, entry_id, contacts))
            return to_json([{k: v for k, v in r.items() if k not in ("text", "data")} | {"overdue": r["next_date"] < today}
                            | _from_internet(r) for r in await cur.fetchall()])

    async def any_contact(self, entries: list[int], due_date_id: int | None = None) -> bool:
        """True when one of these entries, or that of the due date, is a contact."""
        async with self._db.transaction() as cur:
            await cur.execute(
                "SELECT EXISTS (SELECT 1 FROM entries WHERE type = 'contact' AND "
                f"(id IN ({', '.join(['%s'] * len(entries)) or 'NULL'}) "
                "OR id = (SELECT entry_id FROM due_dates WHERE id = %s))) AS found", (*entries, due_date_id))
            return bool((await cur.fetchone())["found"])

    # --- recipes, for the page ---------------------------------------------

    async def recipes(self) -> list[dict]:
        async with self._db.transaction() as cur:
            await cur.execute("SELECT id, title, data, keywords, created_at, updated_at FROM entries "
                              "WHERE type = 'recipe' AND status <> 'archived' ORDER BY title, id")
            rows = await cur.fetchall()
        out = []
        for r in rows:
            data = _data(r["data"]) or {}
            out.append({"id": r["id"], "title": r["title"]} | {f: data.get(f, v) for f, v in IN_LIST.items()}
                       | {"keywords": _keywords(r), "photo": data.get("photo"), "created_at": r["created_at"],
                          "updated_at": r["updated_at"]})
        return to_json(out)

    async def recipe(self, entry_id: int) -> dict:
        """A recipe not archived, with description and notes outside `data`."""
        async with self._db.transaction() as cur:
            await cur.execute("SELECT * FROM entries WHERE id = %s AND type = 'recipe' AND status <> 'archived'", (entry_id,))
            r = await cur.fetchone()
            if r is None:
                raise not_found("recipe")
            photo = (_data(r["data"]) or {}).get("photo")
            await cur.execute("SELECT id, name, mime FROM attachments WHERE entry_id = %s AND NOT id <=> %s ORDER BY id "
                              "LIMIT 20", (entry_id, photo))
            attachments = await cur.fetchall()
        d = recipes.without_photo(_data(r["data"]))
        d.pop("image", None)  # the page never loads images from other sites
        return to_json({
            "id": entry_id, "version": r["version"], "title": r["title"], "description": d.pop("description", ""),
            "notes": d.pop("notes", ""), "keywords": _keywords(r), "data": d, "photo": photo, "attachments": list(attachments),
            "created_at": r["created_at"], "updated_at": r["updated_at"]})

    async def refuse_duplicate(self, title: str, type: str) -> None:
        """An error when there is already an entry with this title."""
        async with self._db.transaction() as cur:
            await self._no_duplicate(cur, " ".join(title.split()), type)

    @staticmethod
    async def _no_duplicate(cur, title: str, type: str) -> None:
        await cur.execute("SELECT id FROM entries WHERE title = %s AND type = %s AND status <> 'archived' LIMIT 1", (title, type))
        if same := await cur.fetchone():
            raise ServiceError(409, "already_exists", f"Entry {same['id']} already has this title: read it and update it, or use "
                               "even_if_similar if it really is something else.")

    # --- writing -----------------------------------------------------------

    async def save_entry(self, author: Author, type: str, title: str, text: str | None = None, data: dict | None = None,
                         place: str | None = None, keywords: list[str] | None = None, attachments: list[int] | None = None,
                         even_if_similar: bool = False, event: dict | None = None, due_date: dict | None = None,
                         photo: int | None = None):
        if type == "recipe":
            title, data = recipes.normalize(title, data)
            composed = recipes.as_text(data)
            if text and text != composed:
                raise _recipe_text()
            text = composed
            if photo:
                data["photo"] = photo
        elif text is None:
            raise invalid("The text is missing.")
        content = {"type": type, "title": title.strip(), "text": text, "data": data or None, "status": "active",
                   "place": place or None, "keywords": ", ".join(keywords or [])}
        self._check(content)
        async with self._new_entry, self._operation(author) as op:
            if not even_if_similar:
                await self._no_duplicate(op.cur, content["title"], type)
            await op.cur.execute(
                "INSERT INTO entries (type, title, text, data, status, place, keywords, created_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", (*self._for_sql(content), author.user_id))
            entry_id = op.cur.lastrowid
            await self._version(op, entry_id, 1, content, "create")
            op.before["entries"].append({"id": entry_id, "before": None, "version": 1})
            await self._link_attachments(op, entry_id, attachments)
            if type == "recipe" and photo:
                await self._link_photo(op, entry_id, photo, None)
            op.summary = say("new_entry", title=content["title"])
            if type == "recipe":
                op.recipe_id = entry_id
            result = {"id": entry_id, "version": 1}
            day = current.get().day
            if event:
                result["event_id"] = await self._add_event(op, entry_id, **event)
                op.summary += say("with_event", date=day(event["happened_on"]))
            if due_date:
                result["due_date"] = await self._add_due_date(op, entry_id, **due_date)
                op.summary += say("with_due_date", date=day(due_date["next_date"]))
        return result, op

    @staticmethod
    async def _add_event(op: Operation, entry_id: int, description: str, happened_on: date, done_by: str | None = None,
                         cost: float | None = None) -> int:
        _refuse_secrets(description, done_by)
        await op.cur.execute(
            "INSERT INTO events (entry_id, description, happened_on, author, done_by, cost, operation_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (entry_id, description, happened_on, op.author.user_id, done_by, cost, op.id))
        op.before["events"].append(op.cur.lastrowid)
        return op.cur.lastrowid

    @staticmethod
    async def _add_due_date(op: Operation, entry_id: int, title: str, next_date: date, every_days: int | None = None,
                            every_months: int | None = None) -> dict:
        if every_days and every_months:
            raise invalid("Choose one repetition: days or months.")
        _refuse_secrets(title)
        new = _due({"title": title, "next_date": next_date, "every_days": every_days, "every_months": every_months,
                    "status": "active"})
        await op.cur.execute(
            "INSERT INTO due_dates (entry_id, title, next_date, every_days, every_months, operation_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)", (entry_id, title, next_date, every_days, every_months, op.id))
        op.before["due_dates"].append({"id": op.cur.lastrowid, "before": None, "after": new})
        return {"id": op.cur.lastrowid} | new

    async def update_entry(self, author: Author, id: int, version: int, append_text: str | None = None,
                           attachments: list[int] | None = None, photo=_SAME, **fields):
        async with self._operation(author) as op:
            row = await self._entry(op.cur, id, lock=True)
            if row["version"] != version:
                raise ServiceError(409, "changed_meanwhile", f"Entry {id} changed: now it is at version {row['version']}. Read "
                                   "it again and try from the new text.")
            before = _content(row)
            after = dict(before)
            if "keywords" in fields:
                fields["keywords"] = ", ".join(fields["keywords"])
            after.update(fields)
            after["place"], after["data"] = after["place"] or None, after["data"] or None
            if after["type"] == "recipe" and (
                    photo is not _SAME or append_text or fields.keys() & {"type", "title", "text", "data"}):
                # Archiving or changing the keywords does not touch the content.
                if append_text or "text" in fields:
                    raise _recipe_text()
                old_photo = (before["data"] or {}).get("photo") if before["type"] == "recipe" else None
                new_photo = old_photo if photo is _SAME else photo
                known = (recipes.without_photo(before["data"]) if before["type"] == "recipe"
                         else recipes.from_other_entry(before["text"], before["data"]))
                # The fields passed replace the earlier ones, one by one; empty removes.
                after["title"], after["data"] = recipes.normalize(after["title"], known | (fields.get("data") or {}))
                after["text"] = recipes.as_text(after["data"])
                if new_photo:
                    after["data"]["photo"] = new_photo
                    await self._link_photo(op, id, new_photo, old_photo)
            elif append_text:
                after["text"] = (after["text"].rstrip() + "\n\n" + append_text).lstrip()
            self._check(after)
            linked = await self._link_attachments(op, id, attachments)
            if after == before and not linked:
                raise invalid(say("nothing_changed"))
            await self._write_entry(op, id, version + 1, after, "update")
            op.before["entries"].append({"id": id, "before": before, "version": version + 1})
            if after["type"] == "recipe" and after["status"] != "archived":
                op.recipe_id = id
            op.summary = (say("archived_entry", title=before["title"]) if after == before | {"status": "archived"}
                          else say("changed_entry", title=after["title"]))
        return {"id": id, "version": version + 1}, op

    async def record_event(self, author: Author, entry_id: int, description: str, happened_on: date,
                           done_by: str | None = None, cost: float | None = None, due_date_id: int | None = None):
        async with self._operation(author) as op:
            entry = await self._entry(op.cur, entry_id, lock=True)
            result = {"id": await self._add_event(op, entry_id, description, happened_on, done_by, cost)}
            if due_date_id is not None:
                row = await self._due_row(op.cur, due_date_id)
                if row["entry_id"] != entry_id or row["status"] != "active":
                    raise invalid("That due date is not active or belongs to another entry.")
                after = dict(row)
                if row["every_days"]:
                    after["next_date"] = happened_on + timedelta(days=row["every_days"])
                elif row["every_months"]:
                    after["next_date"] = add_months(happened_on, row["every_months"])
                else:
                    after["status"] = "completed"
                await self._write_due_date(op, row, after)
                result["due_date"] = _due(after)
            op.summary = say("event_recorded", date=current.get().day(happened_on), title=entry["title"],
                             text=_cut(description, 200))
        return result, op

    async def set_due_date(self, author: Author, entry_id: int | None = None, due_date_id: int | None = None,
                           title: str | None = None, next_date: date | None = None, every_days: int | None = None,
                           every_months: int | None = None, no_repeat: bool = False, status: str | None = None):
        if (every_days and every_months) or (no_repeat and (every_days or every_months)):
            raise invalid("Choose one repetition: days or months.")
        _refuse_secrets(title)
        day = current.get().day
        async with self._operation(author) as op:
            if due_date_id is None:
                if entry_id is None or not title or next_date is None:
                    raise invalid("A new due date needs entry_id, title and next_date.")
                await self._entry(op.cur, entry_id, lock=True)
                result = await self._add_due_date(op, entry_id, title, next_date, every_days, every_months)
                op.summary = say("due_date_set", title=_cut(title, 200), date=day(next_date))
            else:
                row = await self._due_row(op.cur, due_date_id)
                if entry_id is not None and entry_id != row["entry_id"]:
                    raise invalid("That due date belongs to another entry.")
                after = dict(row)
                after.update({k: v for k, v in (("title", title), ("next_date", next_date), ("status", status)) if v})
                if every_days or every_months or no_repeat:
                    after.update(every_days=every_days, every_months=every_months)
                if _due(after) == _due(row):
                    raise invalid(say("nothing_changed"))
                await self._write_due_date(op, row, after)
                op.summary = say("due_date_set" if after["status"] == "active" else f"due_date_{after['status']}",
                                 title=_cut(after["title"], 200), date=day(after["next_date"]))
                result = {"id": due_date_id} | _due(after)
        return result, op

    async def link_entry(self, author: Author, entry_id: int, other_entry_id: int | None = None, entity_id: str | None = None,
                   relation: str = ""):
        if (other_entry_id is None) == (entity_id is None):
            raise invalid("Give another entry or an entity of Home Assistant, not both.")
        if other_entry_id == entry_id:
            raise invalid("An entry is not linked to itself.")
        _refuse_secrets(relation)
        async with self._operation(author) as op:
            # Always in the same order: two crossed links do not block each other.
            entries = {i: await self._entry(op.cur, i, lock=True) for i in sorted(filter(None, {entry_id, other_entry_id}))}
            await op.cur.execute("SELECT id FROM links WHERE entry_id = %s AND other_entry_id <=> %s AND entity_id <=> %s "
                                 "AND relation = %s AND NOT undone", (entry_id, other_entry_id, entity_id, relation))
            if await op.cur.fetchone():
                raise invalid("This link already exists.")
            await op.cur.execute("INSERT INTO links (entry_id, other_entry_id, entity_id, relation, operation_id) "
                                 "VALUES (%s, %s, %s, %s, %s)", (entry_id, other_entry_id, entity_id, relation, op.id))
            op.before["links"].append(op.cur.lastrowid)
            other = say("the_entry", title=entries[other_entry_id]["title"]) if other_entry_id else entity_id
            op.summary = _cut(say("linked", title=entries[entry_id]["title"], other=other), 500)
            result = {"id": op.cur.lastrowid}
        return result, op

    @asynccontextmanager
    async def _single(self, author: Author, dry_run: bool = False):
        """All the writes made in here are one operation. In a dry run everything goes back at the end."""
        class Enough(Exception):
            pass
        try:
            async with self._operation(author) as op:
                mark = _RUNNING.set(op)
                try:
                    yield op
                finally:
                    _RUNNING.reset(mark)
                if dry_run:
                    raise Enough
        except Enough:
            pass

    async def together(self, author: Author, calls: list[tuple[str, dict]], first=None, dry_run: bool = False) -> Operation:
        """Several writes, all or none, with a single undo. `first(op)` checks in the same transaction."""
        async with self._single(author, dry_run) as op:
            if first:
                await first(op)
            done = []
            for name, arguments in calls:
                await getattr(self, name)(author, **arguments)
                done.append(op.summary)
            op.summary = "; ".join(done)
        return op

    async def new_with_entities(self, author: Author, entry: dict, entities: list[dict], dry_run: bool = False) -> str:
        async with self._single(author, dry_run) as op:
            new, _ = await self.save_entry(author, **entry)
            summary = op.summary
            for e in entities:
                await self.link_entry(author, new["id"], **e)
            op.summary = summary
        return summary

    async def due_date_state(self, cur, due_date_id: int) -> dict:
        row = await self._due_row(cur, due_date_id)
        return _due(row) | {"entry_id": row["entry_id"]}

    # --- undo --------------------------------------------------------------

    async def undo(self, author: Author, operation_id: str) -> dict:
        async with self._db.transaction() as cur:
            await cur.execute("SELECT * FROM operations WHERE id = %s AND author = %s FOR UPDATE", (operation_id, author.user_id))
            row = await cur.fetchone()
            if row is None:
                raise not_found("operation")
            if row["undone_at"] is not None:
                raise ServiceError(409, "already_undone", say("already_undone"))
            before = _data(row["previous_state"])
            op = Operation(operation_id, cur, author)
            # The entry first, like in every write: so two operations do not block each other.
            for v in before["entries"]:
                await self._entry(cur, v["id"], lock=True)
            for s in before["due_dates"]:
                now = await self._due_row(cur, s["id"])
                if _due(now) != s["after"]:
                    raise self._changed(say("the_due_date", title=now["title"]))
                await self._update_due_date(cur, s["id"], s["before"] or s["after"] | {"status": "cancelled"})
            for table in ("events", "links"):
                for i in before[table]:
                    await cur.execute(f"UPDATE {table} SET undone = TRUE WHERE id = %s", (i,))
            # The entry last: events and due dates born with it no longer count at this point.
            for v in before["entries"]:
                await self._undo_entry(op, v, before["attachments"])
            for i in before["attachments"]:
                # If meanwhile it became the photo of another recipe it stays with that one, visible to everybody.
                await cur.execute(
                    "UPDATE attachments SET entry_id = (SELECT id FROM entries WHERE type = 'recipe' AND status <> 'archived' "
                    "AND JSON_VALUE(data, '$.photo') = %s LIMIT 1) WHERE id = %s", (i, i))
            await cur.execute("UPDATE operations SET undone_at = UTC_TIMESTAMP(3) WHERE id = %s", (operation_id,))
        return {"id": operation_id, "summary": row["summary"], "undone": True}

    async def undo_last(self, author: Author) -> dict:
        """The last change of this author still in force, when it is at most a day old."""
        async with self._db.transaction() as cur:
            await cur.execute(
                "SELECT id FROM operations WHERE author = %s AND undone_at IS NULL AND previous_state IS NOT NULL "
                "AND created_at > UTC_TIMESTAMP(3) - INTERVAL 1 DAY ORDER BY created_at DESC, id DESC LIMIT 1",
                (author.user_id,))
            row = await cur.fetchone()
        if row is None:
            raise not_found("recent_change")
        return await self.undo(author, row["id"])

    async def _undo_entry(self, op: Operation, v: dict, own_attachments: list[int]) -> None:
        row = await self._entry(op.cur, v["id"], lock=True)
        await op.cur.execute("SELECT content FROM entry_versions WHERE entry_id = %s AND version = %s", (v["id"], v["version"]))
        written = _data((await op.cur.fetchone())["content"])
        # The content is compared: when the later changes were undone too, going back is possible.
        if _content(row) != written:
            raise self._changed(say("the_entry", title=row["title"]))
        if v["before"] is None:
            for table, alive in (("events", "NOT undone"), ("links", "NOT undone"), ("due_dates", "status <> 'cancelled'"),
                                 ("attachments", "TRUE")):
                where = "entry_id = %s" if table != "links" else "%s IN (entry_id, other_entry_id)"
                await op.cur.execute(f"SELECT id FROM {table} WHERE {where} AND {alive}", (v["id"],))
                found = {r["id"] for r in await op.cur.fetchall()}
                if found - set(own_attachments if table == "attachments" else ()):
                    raise ServiceError(409, "changed_since", say("added_since", title=row["title"], what=say(table)))
            back = written | {"status": "archived"}
        else:
            back = v["before"]
        await self._write_entry(op, v["id"], row["version"] + 1, back, "undo")

    @staticmethod
    def _changed(what: str) -> ServiceError:
        return ServiceError(409, "changed_since", say("changed_since", what=what))

    # --- shared pieces -----------------------------------------------------

    @asynccontextmanager
    async def _operation(self, author: Author):
        if (op := _RUNNING.get()) is not None:
            yield op
            return
        async with self._db.transaction() as cur:
            op = Operation(str(uuid.uuid4()), cur, author)
            await cur.execute("INSERT INTO operations (id, conversation_id, author, summary) VALUES (%s, %s, %s, '')",
                              (op.id, author.conversation_id, author.user_id))
            yield op
            op.summary = _cut(op.summary, 500)
            await cur.execute("UPDATE operations SET summary = %s, previous_state = %s WHERE id = %s",
                              (op.summary, json.dumps(op.before, ensure_ascii=False), op.id))

    @staticmethod
    async def _entry(cur, entry_id: int, lock: bool = False) -> dict:
        await cur.execute("SELECT * FROM entries WHERE id = %s" + (" FOR UPDATE" if lock else ""), (entry_id,))
        row = await cur.fetchone()
        if row is None:
            raise not_found("entry", entry_id)
        return row

    @staticmethod
    def _for_sql(c: dict) -> tuple:
        data = json.dumps(c["data"], ensure_ascii=False) if c["data"] is not None else None
        return (c["type"], c["title"], c["text"], data, c["status"], c["place"], c["keywords"])

    @staticmethod
    def _check(c: dict) -> None:
        if not c["title"].strip():
            raise invalid(say("title_empty"))
        if len(c["text"]) > MAX_TEXT or len(json.dumps(c["data"])) > MAX_TEXT:
            raise invalid(say("entry_too_long"))
        _refuse_secrets(c["title"], c["text"], c["data"], c["keywords"], c["place"])

    async def _write_entry(self, op: Operation, entry_id: int, version: int, c: dict, action: str) -> None:
        await op.cur.execute(
            "UPDATE entries SET type = %s, title = %s, text = %s, data = %s, status = %s, place = %s, keywords = %s, "
            "version = %s, updated_at = UTC_TIMESTAMP(3) WHERE id = %s", (*self._for_sql(c), version, entry_id))
        await self._version(op, entry_id, version, c, action)

    @staticmethod
    async def _version(op: Operation, entry_id: int, version: int, c: dict, action: str) -> None:
        await op.cur.execute(
            "INSERT INTO entry_versions (entry_id, version, content, action, author, operation_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (entry_id, version, json.dumps(c, ensure_ascii=False), action, op.author.user_id, op.id))

    @staticmethod
    async def _due_row(cur, due_date_id: int) -> dict:
        await cur.execute("SELECT * FROM due_dates WHERE id = %s FOR UPDATE", (due_date_id,))
        row = await cur.fetchone()
        if row is None:
            raise not_found("due_date", due_date_id)
        return row

    async def _write_due_date(self, op: Operation, before: dict, after: dict) -> None:
        await self._update_due_date(op.cur, before["id"], after)
        op.before["due_dates"].append({"id": before["id"], "before": _due(before), "after": _due(after)})

    @staticmethod
    async def _update_due_date(cur, due_date_id: int, c: dict) -> None:
        await cur.execute("UPDATE due_dates SET title = %s, next_date = %s, every_days = %s, every_months = %s, status = %s "
                          "WHERE id = %s", (*(c[f] for f in DUE_FIELDS), due_date_id))

    @staticmethod
    async def _link_attachments(op: Operation, entry_id: int, attachments: list[int] | None) -> bool:
        new = False
        for i in sorted(set(attachments or [])):
            await op.cur.execute("SELECT entry_id, created_by FROM attachments WHERE id = %s FOR UPDATE", (i,))
            row = await op.cur.fetchone()
            if row is None or (row["entry_id"] is None and row["created_by"] != op.author.user_id):
                raise not_found("attachment", i)
            if row["entry_id"] == entry_id:
                continue
            if row["entry_id"] is not None:
                raise invalid(f"Attachment {i} already belongs to entry {row['entry_id']}: link the two entries.")
            await op.cur.execute("UPDATE attachments SET entry_id = %s WHERE id = %s", (entry_id, i))
            op.before["attachments"].append(i)
            new = True
        return new

    @staticmethod
    async def _link_photo(op: Operation, entry_id: int, photo: int, current_photo: int | None) -> None:
        """The photo of a recipe: an own image or one already of this recipe, linked so that everybody sees it."""
        if photo == current_photo:
            return
        await op.cur.execute("SELECT entry_id, created_by, mime FROM attachments WHERE id = %s FOR UPDATE", (photo,))
        row = await op.cur.fetchone()
        if row is None or (row["entry_id"] != entry_id and row["created_by"] != op.author.user_id):
            raise not_found("photo", photo)
        if not row["mime"].startswith("image/"):
            raise invalid(say("photo_not_image"))
        # An own file already of another entry stays there: everybody sees it already.
        if row["entry_id"] is None:
            await op.cur.execute("UPDATE attachments SET entry_id = %s WHERE id = %s", (entry_id, photo))
            op.before["attachments"].append(photo)

    @staticmethod
    async def _name(cur, user_id: str) -> str:
        """The name the user last wrote with; the identifier says nothing to the model."""
        if user_id in NAMES:
            return NAMES[user_id]
        await cur.execute(
            "SELECT JSON_VALUE(m.data, '$.name') AS name FROM conversations c JOIN messages m ON m.conversation_id = c.id "
            "WHERE c.user_id = %s AND m.role = 'user' ORDER BY c.updated_at DESC, m.id DESC LIMIT 1", (user_id,))
        row = await cur.fetchone()
        if not (row and row["name"]):
            # They deleted their conversations.
            await cur.execute("SELECT name FROM people WHERE user_id = %s", (user_id,))
            row = await cur.fetchone()
        return (row and row["name"]) or "someone in the household"
