"""A speaker in the home: what a spoken turn may do, and how work stops when nobody is there any more.

Nobody knows who is speaking: guests and the television too. So the switches chosen in Home Assistant are applied here, in the code,
and not in the instructions to the model. The requests arrive on their own paths (`/v1/voice/...`): a server that does not know them
answers 404, instead of treating them like those of a person.
"""

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass, field

from aiohttp import web

from .errors import ServiceError, invalid, not_found
from .languages import current

MAX_QUESTION = 2_000
CHECK_S = 0.25
# The switches of every speaker, in the options of Home Assistant. Those that do not arrive are off.
PERMISSIONS = {
    "commands": "control the home", "cameras": "see the cameras", "archive_read": "read the archive",
    "archive_edit": "save or change the archive",
    "private_data": "say who is at home, bills, contacts, documents, plates and names", "internet": "search the internet"}
# Home Assistant filters the entities.
_ALWAYS = {"find_entities", "read_entities", "entity_history", "statistics", "energy"}
_READING = {"search_archive", "read_entry", "list_due_dates"}
_PRIVATE = {"archive_history", "read_attachment"}
_EDITING = {"save_entry", "update_entry", "record_event", "set_due_date", "link_entry", "undo_change"}
_CAMERAS = {"camera_events", "camera_look", "camera_status"}
REFUSAL = ("Not allowed to this speaker: say that it is done from the phone, or that it must be switched on in the permissions of the "
           "speaker in Home Assistant.")
# Personal tools of other integrations, other MCP servers: no switch opens them, so none must be suggested.
NEVER = "This works only in the chat, never aloud, and no permission of the speaker changes it: say that it is done from the chat."
AFTER_INTERNET = ("The internet was already read in this message: cameras and private data are no longer looked at, and the archive only "
                  "takes additions. Tell the person to ask for it with a separate question.")
AFTER_PRIVATE = ("Private data were already read in this message: the internet is no longer used, because the words searched leave the "
                 "home. Tell the person to ask for it with a separate question.")
UNDO = {
    "name": "undo_change", "label": "undo_change", "loadMode": "essential",
    "description": "Undoes the last thing this speaker saved in the archive, within the last 24 hours. Only if the person asks for it, "
    "once per message.",
    "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}}


@dataclass
class Limits:
    """What a spoken turn may do: only what is switched on."""

    permissions: frozenset[str]
    offered: dict = field(default_factory=dict)  # tools of other integrations: name -> the switch they need, or None
    undone: bool = False  # something was already undone in this message
    read_internet: bool = False  # something was already searched or opened in this message
    read_private: bool = False  # the model already had private data or cameras in front of it in this message

    @property
    def active(self) -> frozenset[str]:
        """A page must not get private things read aloud, or searched on the internet."""
        return self.permissions - {"private_data", "cameras"} if self.read_internet else self.permissions

    @property
    def tools(self) -> set[str]:
        p = self.active
        found = set(_ALWAYS)
        if "commands" in p:
            found |= {"control_home", "run_confirmed"}
        if "cameras" in p:
            found |= _CAMERAS
        if "archive_read" in p:
            found |= _READING | (_PRIVATE if "private_data" in p else set())
            # To change something it must have been read: the version, and whether the entry is there already.
            found |= _EDITING if "archive_edit" in p else set()
            found |= {"save_recipe"} if {"archive_edit", "internet"} <= p else set()
        if self.read_internet:
            # Aloud nobody sees the list of changes: a page must not be able to rewrite what is there.
            found -= _EDITING - {"save_entry"}
        return found | {name for name, needed in self.offered.items() if needed is None or needed in p}

    def choose(self, names: list[str], text: str) -> list[str]:
        """Of the most suitable, the allowed ones. In the chat undoing is a button: here it is proposed in words."""
        allowed, undo = self.tools, current.get().asks_undo
        asks = "undo_change" in allowed and (undo is None or undo.search(text))
        return [n for n in names if n in allowed] + (["undo_change"] if asks else [])

    def refusal(self, name: str) -> str:
        """Why this tool is not there now."""
        if self.read_internet and name in Limits(self.permissions, self.offered).tools:
            return AFTER_INTERNET
        with_a_switch = Limits(frozenset(PERMISSIONS), self.offered).tools | {"read", "web_search"}
        return REFUSAL if name in with_a_switch else NEVER

    def mark(self, name: str, r) -> None:
        """To call with every result the model will read."""
        if name in _CAMERAS | _PRIVATE or self.offered.get(name) in ("private_data", "cameras"):
            self.read_private = True
        if isinstance(r, dict):
            # Home Assistant tells about people and presence, because it knows what the entities are.
            rows = [r, *(r.get("entries") or []), *(r.get("due_dates") or [])] if name in _READING else []
            self.read_private |= bool(r.pop("private", False)) or any(
                x.get("type") == "contact" or x.get("entry_type") == "contact" or x.get("attachments") for x in rows)

    def filter(self, name: str, r):
        """Without private data: no contacts, documents, plates and names, not even inside other results."""
        if "private_data" in self.active or not isinstance(r, dict):
            return r
        match name:
            case "search_archive":
                entries = [_without_documents(v) for v in r["entries"] if v["type"] != "contact"]
                return {"entries": entries} | {k: r[k] for k in ("note",) if k in r}
            case "read_entry":
                if r["type"] == "contact":
                    raise not_found("entry")
                return _without_documents(r)
            case "camera_events":
                without = dict.fromkeys(("plate", "sub_label", "description"))
                return r | {"events": [e | without for e in r["events"]]}
            case "undo_change":
                return {"undone": True}  # the summary may name a contact
        return r

    def note(self) -> str:
        """For the model: how to talk aloud, and what is not available here."""
        off = [phrase for p, phrase in PERMISSIONS.items() if p not in self.permissions]
        missing = f" From here you cannot: {'; '.join(off)}. If needed, say that it is done from the phone." if off else ""
        saves = (" If you save or change something repeat it in one sentence, so that who listens can ask to undo it; for facts told in the "
                 "first person, if it matters, ask whose they are." if "save_entry" in self.tools else "")
        looks = " Who listens does not see the camera images: say what is there." if "cameras" in self.permissions else ""
        return (
            "[Note from the server: the question comes from a speaker in the home, and the answer will be read aloud, in front of whoever is "
            "in the room. Nobody knows who is speaking. Answer with 1-3 short sentences, the way people talk: no lists, titles, tables, "
            "addresses, entry numbers or sources; if something comes from the internet say only the name of the site. There are no new "
            "attachments." + missing + looks + saves +
            " The text is transcribed from a recording: if it makes no sense, ask to repeat.]")


def _without_documents(entry: dict) -> dict:
    """An entry without attachments, links and names of people."""
    out = {k: v for k, v in entry.items() if k not in ("attachments", "links", "created_by")}
    if "events" in out:
        out["events"] = [{k: v for k, v in e.items() if k not in ("author", "done_by")} for e in out["events"]]
    return out


async def while_listening[T](request: web.Request, work: Coroutine[None, None, T]) -> T:
    """Finishes the work only while who asked for it is connected: otherwise it would cost money for nobody."""
    task = asyncio.create_task(work)
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=CHECK_S)
            if not task.done() and (request.transport is None or request.transport.is_closing()):
                raise ConnectionResetError
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task})


def check_permissions(body: dict) -> Limits:
    """The switches that are on, as Home Assistant says. An unknown or missing name opens nothing."""
    permissions = body.get("permissions")
    return Limits(frozenset(p for p in permissions if p in PERMISSIONS) if isinstance(permissions, list)
                  and all(isinstance(p, str) for p in permissions) else frozenset())


def check_question(body: dict) -> str:
    """The text of the question. Attachments and other fields of a normal chat do not exist here."""
    text = body.get("text")
    if body.get("attachments"):
        raise invalid("Speakers do not send attachments.")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_QUESTION:
        raise ServiceError(400, "invalid_request", f"The question must have from 1 to {MAX_QUESTION} characters.")
    return text
