"""The tools given to OMP: they are ALL the model can do."""

import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date

from . import recipes
from . import speaker as speakers
from .archive import CHUNK, Archive, Author, Operation, to_json
from .attachments import PAGES, Attachments, recognise
from .cameras import MAX_IMAGES, Cameras, Look
from .errors import ServiceError, invalid, not_found
from .ha import COMMANDS, READINGS
from .internet import Pages

log = logging.getLogger(__name__)
TYPES = ["recipe", "maintenance", "problem", "procedure", "item", "contact", "place", "note"]
MAX_RESULT = 60_000
MAX_OFFERED = 40
AskHa = Callable[[str, dict], Awaitable[dict]]


def _s(description: str, longest: int, **more) -> dict:
    return {"type": "string", "description": description, "maxLength": longest, **more}


def _n(description: str, minimum: int = 1, maximum: int = 2**53, **more) -> dict:
    return {"type": "integer", "description": description, "minimum": minimum, "maximum": maximum, **more}


def _list(items: dict, most: int, description: str) -> dict:
    return {"type": "array", "items": items, "minItems": 1, "maxItems": most, "description": description}


def _tool(name: str, description: str, required: list[str], /, **fields) -> dict:
    return {"name": name, "label": name, "description": description, "loadMode": "essential",
            "parameters": {"type": "object", "properties": fields, "required": required, "additionalProperties": False}}


def _object(description: str, required: list[str], /, **fields) -> dict:
    return {"type": "object", "description": description, "properties": fields, "required": required,
            "additionalProperties": False}


_EVENT = {
    "description": _s("What happened", 5_000, minLength=2),
    "happened_on": _s("Date YYYY-MM-DD", 10, format="date"), "done_by": _s("Who did it", 120),
    "cost": {"type": "number", "description": "Cost, in the household currency", "minimum": 0, "maximum": 999_999_999},
}
_DUE_DATE = {
    "title": _s("What has to be done", 255, minLength=2), "next_date": _s("Date YYYY-MM-DD", 10, format="date"),
    "every_days": _n("Repetition in days", 1, 36_500), "every_months": _n("Repetition in months", 1, 1_200),
}
_ENTITY = _s("For example sensor.boiler", 255, pattern=r"^[a-z0-9_]+\.[a-z0-9_]+$")
_PERIOD = {"start": _s("First day, YYYY-MM-DD", 10, format="date"), "end": _s("Last day included, YYYY-MM-DD", 10, format="date")}
_INSTANT = _s("YYYY-MM-DD or YYYY-MM-DDTHH:MM, household time", 19, pattern=r"^\d{4}-\d\d-\d\d(T\d\d:\d\d(:\d\d)?)?$")
_ATTACHMENTS = _list(_n("id"), 10, "Ids of the attachments to link to the entry")
_KEYWORDS = _list(_s("Word", 60), 30, "Synonyms and other names someone may search it with")

# The same the integration knows, which checks everything again.
ACTIONS = ["turn_on", "turn_off", "toggle", "open", "close", "stop", "position", "lock", "unlock", "temperature", "mode", "preset",
           "fan_mode", "play", "pause", "next", "previous", "volume", "mute", "unmute", "source", "arm_away", "arm_home",
           "arm_night", "disarm", "start", "return_to_base", "fan_speed", "speed", "press", "activate", "select", "set"]
COLORS = ["red", "orange", "yellow", "green", "light_blue", "blue", "purple", "pink", "white", "warm_white", "cool_white"]
TOOLS = [
    _tool(
        "search_archive", "Searches entries, events and attachments. Pass several different wordings together, with synonyms, in the "
        "language of the household. The first three entries come whole, with version, events and due dates: for those read_entry is "
        "not needed, unless there is continue_at or more_events.",
        ["texts"],
        texts=_list(_s("Wording", 300), 6, "From 2 to 6 different ways of saying the same thing"),
        type=_s("Only entries of this type", 20, enum=TYPES),
        include_archived={"type": "boolean", "description": "Include archived entries"},
        limit=_n("How many entries at most", 1, 20)),
    _tool(
        "read_entry", "Reads a whole entry with events, due dates, links and attachments.", ["id"],
        id=_n("Id of the entry"), offset=_n("For long texts: the value of continue_at", 0)),
    _tool(
        "save_entry", "Creates a new entry, if needed together with its first event and its due date. "
        "Search first: if the subject exists already, update that entry.",
        ["type", "title"],
        type=_s("Type", 20, enum=TYPES), title=_s("Short, clear title", 255, minLength=2),
        text=_s("Full content; required, except for recipes where it is not passed", 60_000),
        data={"type": "object", "description": "Structured data, for example brand, model, serial number, amount. "
              "Recipes: " + ", ".join(recipes.FIELDS) + "; ingredients and steps required"},
        place=_s("Room or place", 120), keywords=_KEYWORDS, attachments=_ATTACHMENTS,
        even_if_similar={"type": "boolean", "description": "True only if an entry with the same title is something else"},
        event=_object("Something that already happened, to record with the entry", ["description", "happened_on"], **_EVENT),
        due_date=_object("Something to do in the future, to record with the entry", ["title", "next_date"], **_DUE_DATE)),
    _tool(
        "save_recipe", "Creates the entry of a recipe read on the internet: the server copies title, data and photo, with quantities "
        "and steps identical to the page. Search first whether it is already there.", ["reference", "keywords"],
        reference=_s("The reference written in the frame of the recipe", 24, pattern=r"^\d{1,18}\.\d{1,2}$"),
        keywords=_list(_s("Word", 60), 30, "Name of the dish, main ingredients, occasions, synonyms"),
        notes=_s("Only what the person wants to add or change", 2_000),
        ingredients=_list(_s("Line", recipes.MAX_LINE), recipes.MAX_LINES, "Only if the page lacks them: those the person said"),
        steps=_list(_s("Step", recipes.MAX_STEP), recipes.MAX_LINES, "Only if the page lacks them: those the person said"),
        even_if_similar={"type": "boolean", "description": "True only if an entry with the same title is another recipe"}),
    _tool(
        "update_entry", "Changes an entry. Pass only the fields that change and the version you read.", ["id", "version"],
        id=_n("Id of the entry"), version=_n("Version read"),
        type=_s("Type", 20, enum=TYPES), title=_s("Title", 255, minLength=2),
        text=_s("New text: replaces all the earlier one", 60_000),
        append_text=_s("Text to add at the end, without touching the rest", 20_000, minLength=1),
        data={"type": "object", "description": "Replaces all the structured data. Recipes: only the fields passed change, empty "
              "removes"},
        status=_s("Status", 20, enum=["active", "resolved", "archived"]),
        place=_s("Room or place; empty to remove it", 120),
        keywords=_KEYWORDS | {"description": "They replace all the earlier ones"}, attachments=_ATTACHMENTS),
    _tool(
        "record_event", "Records something that happened: work done, fault, check, purchase.",
        ["entry_id", "description", "happened_on"],
        entry_id=_n("Entry it refers to"), **_EVENT,
        due_date_id=_n("Due date satisfied by this event: it is completed or moved to the next date")),
    _tool(
        "set_due_date", "Creates a due date (entry_id, title, next_date) or changes one (due_date_id).", [],
        entry_id=_n("Entry it refers to"), due_date_id=_n("Due date to change"), **_DUE_DATE,
        no_repeat={"type": "boolean", "description": "Removes the repetition"},
        status=_s("Status", 20, enum=["active", "completed", "cancelled"])),
    _tool(
        "list_due_dates", "Lists the active due dates, those already past included.", [],
        within_days=_n("Within how many days (default 60)", 0, 3_660), entry_id=_n("Only of this entry")),
    _tool(
        "link_entry", "Links an entry to another entry or to an entity of Home Assistant.", ["entry_id"],
        entry_id=_n("Starting entry"), other_entry_id=_n("Other entry"), entity_id=_ENTITY,
        relation=_s("What the link is", 120)),
    _tool(
        "archive_history", "Versions of an entry: who, when, what. With version it shows that content.", ["entry_id"],
        entry_id=_n("Id of the entry"), version=_n("Version to show")),
    _tool(
        "read_attachment", "Reads the text of an attachment, or looks at an image or at the pages of a scanned PDF.", ["id"],
        id=_n("Id of the attachment"), offset=_n("To go on: the value of continue_at", 0)),
    _tool(
        "find_entities", "Finds sensors and devices of Home Assistant, with their state now.", ["texts"],
        texts=_list(_s("Words", 100, minLength=1), 6, "Different ways of calling it, with synonyms, in the language of the household"),
        domain=_s("Only this kind of entity, for example sensor, light, climate", 40, pattern=r"^[a-z_]+$"),
        area=_s("Only this room", 80),
        device_class=_s("For example energy, power, temperature, door", 40, pattern=r"^[a-z0-9_]+$")),
    _tool(
        "read_entities", "State, last change and attributes of entities whose entity_id you know.", ["entity_ids"],
        entity_ids=_list(_ENTITY, 20, "Entities to read")),
    _tool(
        "entity_history", "What an entity did in a period: hours per state, times switched on, minimum, mean and maximum, last "
        "changes. For \"how many hours\", \"how many times\", \"when was the last time\".",
        ["entity_id", "start", "end"], entity_id=_ENTITY, **_PERIOD),
    _tool(
        "statistics", "Consumption and measurements over time, months or years ago too: total of meters, minimum, mean and maximum "
        "of measurements.", ["entity_ids", "start", "end", "step"],
        entity_ids=_list(_ENTITY, 10, "Entities with statistics"), **_PERIOD,
        step=_s("Width of each row; the totals are always there", 10, enum=["hour", "day", "week", "month"])),
    _tool(
        "energy", "Totals and costs of the home in a period, from the Energy dashboard: electricity bought and exported, solar, "
        "battery, gas, water. The first choice for consumption and spending on energy.", ["start", "end"], **_PERIOD),
    _tool(
        "control_home", "Turns on, turns off, opens, closes or sets devices of the home, only if the person asks for it in this message. "
        "Everything in one call. Find the entity first with find_entities, whose `actions` tells what is possible. If "
        "needs_confirmation comes back nothing was sent: write question and warning and stop.", ["commands"],
        commands=_list(_object(
            "A device", ["entity", "action"], entity=_ENTITY, action=_s("What to do", 20, enum=ACTIONS),
            values=_object(
                "Only if the action needs them", [],
                brightness=_n("turn_on a light: percent", 1, 100),
                color=_s("turn_on a light", 20, enum=COLORS),
                percent=_n("position, volume, speed", 0, 100),
                temperature={"type": "number", "description": "temperature: in the unit of the entity", "minimum": -1e9, "maximum": 1e9},
                number={"type": "number", "description": "set", "minimum": -1e9, "maximum": 1e9},
                option=_s("select, mode, preset, fan_mode, source, fan_speed: one of the choices of the entity; with temperature "
                          "the mode too", 255, minLength=1))),
            20, "Each device only once")),
    _tool(
        "run_confirmed", "Runs the waiting command, only after the person said yes in a new message.",
        ["id"], id=_s("Id received with needs_confirmation", 32, pattern=r"^[0-9a-f]{32}$")),
]
CAMERA_TOOLS = [
    _tool(
        "camera_events", "What the cameras detected in a period: people, cars, plates, with time, duration and counts.",
        ["start", "end"],
        start=_INSTANT, end=_INSTANT, cameras=_list(_s("Name", 64), 20, "Only these cameras"),
        labels=_list(_s("For example person, car, dog", 40, pattern=r"^[\w-]+$"), 10, "Only these objects"),
        zones=_list(_s("Zone", 64, pattern=r"^[\w-]+$"), 10, "Only these zones"),
        plate=_s("Number plate or part of it", 15, minLength=2),
        text=_s("Description of what is searched, for example white van. It is slow: use it only if needed", 200),
        limit=_n("How many events to list; the counts are always complete", 1, 50)),
    _tool(
        "camera_look", "Looks at the images of an event, of an instant, of a short period or of now.", [],
        event_id=_s("Id received from camera_events", 64, pattern=r"^\d+\.\d+-[a-z0-9]+$"),
        camera=_s("Name of the camera", 64),
        when=_s('"now" or YYYY-MM-DDTHH:MM:SS', 19, pattern=r"^(?:now|\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?)$"),
        start=_INSTANT, end=_INSTANT, count=_n("How many images (default 3)", 1, 6)),
    _tool("camera_status", "Which cameras there are, whether they work and since when there are recordings.", []),
]
WRITES = {"undo_change", "save_entry", "save_recipe", "update_entry", "record_event", "set_due_date", "link_entry"}
# They put texts or images of others in front of the model: from then on, in that conversation, every command is confirmed.
OUTSIDE = {"read_attachment", "camera_look"}
# These only sometimes: _by_others decides from the result. An ordinary question to the archive must not make a light ask.
SOMETIMES_OUTSIDE = {"search_archive", "read_entry", "archive_history", "list_due_dates", "camera_events"}
# With an attachment they are always proposed, even when the message is empty: they serve to remember it.
MEMORY = ("search_archive", "save_entry", "update_entry", "record_event", "set_due_date", "read_attachment", "link_entry")
_SCHEMAS = {t["name"]: t["parameters"] for t in [*TOOLS, *CAMERA_TOOLS, speakers.UNDO]}
_PYTHON = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict,
           "null": type(None)}
_EVERYWHERE = 2**63


def _is(value, kind: str) -> bool:
    return isinstance(value, _PYTHON.get(kind, object)) and not (isinstance(value, bool) and kind in ("integer", "number"))


def _validate(name: str, value, schema: dict):
    """The value, checked against its schema. Texts with format date become dates."""
    kinds = schema.get("type")
    kinds = kinds if isinstance(kinds, list) else [kinds] if kinds else []
    if kinds and not any(_is(value, k) for k in kinds):
        raise invalid(f"{name}: wrong type, {' or '.join(map(str, kinds))} is needed.")
    if "enum" in schema and value not in schema["enum"]:
        raise invalid(f"{name}: allowed values {', '.join(map(str, schema['enum']))}.")
    if isinstance(value, str):
        if len(value) > schema.get("maxLength", _EVERYWHERE):
            raise invalid(f"{name}: too long, at most {schema['maxLength']} characters.")
        if len(value.strip()) < schema.get("minLength", 0):
            raise invalid(f"{name}: empty or too short.")
        # As in JSON Schema a pattern is searched; `$` alone would also accept a final line break.
        if "pattern" in schema and ("\n" in value or not re.search(schema["pattern"], value)):
            raise invalid(f"{name}: format not valid.")
        if schema.get("format") == "date":
            try:
                day = date.fromisoformat(value)
            except ValueError:
                raise invalid(f"{name}: a date YYYY-MM-DD is needed.") from None
            if not 1900 <= day.year <= 2200:
                raise invalid(f"{name}: year not valid.")
            return day
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not schema.get("minimum", -float("inf")) <= value <= schema.get("maximum", float("inf")):
            raise invalid(f"{name}: out of the limits.")
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", _EVERYWHERE):
            raise invalid(f"{name}: from {schema.get('minItems', 0)} to {schema.get('maxItems', 'many')} items.")
        if isinstance(schema.get("items"), dict):
            return [_validate(name, v, schema["items"]) for v in value]
    elif isinstance(value, dict) and "properties" in schema:
        known = schema["properties"]
        if (unknown := set(value) - set(known)) and schema.get("additionalProperties") is False:
            raise invalid(f"Unknown fields: {', '.join(sorted(map(str, unknown)))[:200]}.")
        out = {k: _validate(k, v, known[k]) if k in known else v for k, v in value.items() if v is not None}
        if missing := [k for k in schema.get("required", []) if k not in out]:
            raise invalid(f"Missing: {', '.join(missing)}.")
        return out
    return value


# --- tools of other integrations ---------------------------------------------------


@dataclass(frozen=True)
class Offered:
    """A tool another integration offers to this person for this message. Home Assistant runs it: here it only reads."""

    card: dict
    keywords: str
    private: bool
    speaker_permission: str | None


def _well_formed(schema, depth: int = 0) -> bool:
    """Enough of a JSON schema for `_validate` not to stumble."""
    if not isinstance(schema, dict) or depth > 10:
        return False
    kinds = schema.get("type")
    if not all(isinstance(k, str) and k in _PYTHON for k in (kinds if isinstance(kinds, list) else [kinds] if kinds else [])):
        return False
    limits = ("maxLength", "minLength", "minimum", "maximum", "minItems", "maxItems")
    if not all(_is(schema[k], "number") for k in limits if k in schema) or not isinstance(schema.get("enum", []), list):
        return False
    if not isinstance(schema.get("required", []), list) or not all(isinstance(r, str) for r in schema.get("required", [])):
        return False
    try:
        re.compile(schema.get("pattern", ""))
    except (re.error, TypeError):
        return False
    properties = schema.get("properties", {})
    return isinstance(properties, dict) and all(
        _well_formed(s, depth + 1) for s in (*properties.values(), *([schema["items"]] if "items" in schema else [])))


def offered(raw) -> dict[str, Offered]:
    """The usable definitions; the others are ignored and logged."""
    out: dict[str, Offered] = {}
    for t in raw[:MAX_OFFERED] if isinstance(raw, list) else []:
        t = t if isinstance(t, dict) else {}
        name, description, parameters = t.get("name"), t.get("description"), t.get("parameters")
        # Missing is not open: only an explicit null is.
        permission = t.get("speaker_permission", "private_data")
        if (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{2,39}", name) or name in _SCHEMAS or name in out
                or name in ("read", "web_search", "search_capabilities", "invoke_tool", "leave_proposal")
                or not isinstance(description, str) or not description.strip()
                or not isinstance(parameters, dict) or parameters.get("type") != "object"
                or len(json.dumps(parameters)) > 10_000 or not _well_formed(parameters)
                or not (permission is None or isinstance(permission, str))):
            log.warning("Tool of another integration ignored, its definition is not valid: %.40r", name)
            continue
        private = t.get("private") is not False
        note = (" Personal data of who is writing: the archive is shared by everybody, so do not save them there unless the person "
                "asks for it after you said that everybody will see them.") if private else ""
        out[name] = Offered(
            {"name": name, "label": name, "loadMode": "essential", "description": description.strip()[:2_000] + note,
             "parameters": parameters | {"additionalProperties": False}},
            str(t.get("keywords") or "")[:2_000], private, permission)
    return out


def _by_others(r: dict) -> bool:
    """True when the result has words not written by the household: the text of an attachment, an entry taken from the internet, a
    plate or the description of what a camera sees."""
    rows = [r, r.get("content") or {}, *(r.get("entries") or []), *(r.get("due_dates") or []), *(r.get("events") or [])]
    return (any(x.get(k) for x in rows for k in ("from_internet", "plate") if isinstance(x, dict))
            or any(a.get("excerpt") for a in r.get("attachments") or [])
            or "total_is_minimum" in r and any(e["description"] for e in r["events"]))


class WrongArguments(ServiceError):
    pass


def check(tool: str | dict, arguments) -> dict:
    """Checked arguments, from the name of a tool or from its schema."""
    return _validate("arguments", arguments, _SCHEMAS[tool] if isinstance(tool, str) else tool)


def propose_tool() -> dict:
    """Only for the nightly tidy-up: in the chat it does not exist. (`propose` is a name OMP keeps for itself.)"""
    shapes = "; ".join(f"{n}: {json.dumps(_SCHEMAS[n], ensure_ascii=False)}" for n in ("update_entry", "link_entry", "set_due_date"))
    return _tool(
        "leave_proposal", "Leaves a proposal for the household. It changes nothing.", ["type", "reason", "entries", "changes"],
        type=_s("Type", 20, enum=["duplicate", "contradiction", "link", "due_date"]),
        reason=_s("Why, in one or two sentences", 600, minLength=10),
        entries=_list(_n("Id"), 6, "All the entries it is about"),
        changes=_list(_object("A change", ["tool", "arguments"],
                              tool=_s("Which", 20, enum=["update_entry", "link_entry", "set_due_date"]),
                              arguments={"type": "object", "description": "The parameters of the tool"}),
                      3, "What would be done, a single change per entry. " + shapes))


def _period(a: dict, today: date) -> dict:
    """Sensible dates before troubling Home Assistant. "This month" may end in the future: it stops today."""
    if "end" in a:
        a["end"] = min(a["end"], today)
    if "start" in a and a["start"] > a.get("end", today):
        raise invalid("The period has not started yet, or the dates are swapped.")
    days = (a.get("end", today) - a["start"]).days if "start" in a else 0
    if days > (366 if a.get("step") == "hour" else 5 * 366):
        raise invalid("Period too long: at most one year by hour, five years otherwise.")
    return a


class Tools:
    def __init__(self, archive: Archive, attachments: Attachments, cameras: Cameras, pages: Pages,
                 download_image: Callable[[str], Awaitable[bytes | None]]):
        self._archive = archive
        self._attachments = attachments
        self._cameras = cameras
        self._pages = pages
        self._download_image = download_image

    async def run(self, name: str, arguments, author: Author, today: date, ask_ha: AskHa, look: Look,
                  speaker: speakers.Limits | None = None, extra: dict[str, Offered] | None = None
                  ) -> tuple[list[dict], bool, Operation | None]:
        """Returns (content for the model, error?, operation written). With `speaker` its limits apply."""
        op, extra = None, extra or {}
        schema = extra[name].card["parameters"] if name in extra else _SCHEMAS.get(name)
        try:
            if schema is None:
                raise invalid("There is no such tool.")
            try:
                a = _validate("arguments", arguments, schema)
            except ServiceError as err:
                raise WrongArguments(err.status, err.code, err.message) from None
            result = await ask_ha(name, arguments) if name in extra else await self._call(
                name, a, author, today, ask_ha, look, speaker)
            if isinstance(result, tuple):
                result, op = result
            if speaker:
                result = speaker.filter(name, result)
                speaker.mark(name, result)
            if look is not None and (name in OUTSIDE or name in SOMETIMES_OUTSIDE and _by_others(result)):
                look.outside_content = True
            if isinstance(result, list):
                return result, False, op
            text = json.dumps(result, ensure_ascii=False)
            if len(text) > MAX_RESULT:
                text = text[:MAX_RESULT] + "\n[result cut: narrow the request]"
            return [{"type": "text", "text": text}], False, op
        except WrongArguments as err:
            # With the description in front of it the model corrects itself at the next step.
            return [{"type": "text", "text": f"{err.message} Parameters of {name}: {json.dumps(schema, ensure_ascii=False)}"}
                    ], True, None
        except ServiceError as err:
            message = err.message
            if err.code == "recipe_incomplete":
                message += " Ask the person for what is missing, without inventing it" + (
                    ", then call save_recipe again adding `ingredients` or `steps`." if name == "save_recipe" else ".")
            return [{"type": "text", "text": message}], True, None
        except Exception:
            log.exception("Unexpected error in the tool %s", name if schema else "unknown")
            return [{"type": "text", "text": "Internal error: the operation was not carried out."}], True, None

    async def _call(self, name: str, a: dict, author: Author, today: date, ask_ha: AskHa, look: Look,
                    speaker: speakers.Limits | None):
        archive = self._archive
        event = a if name == "record_event" else a.get("event")
        if event and event["happened_on"] > today:
            raise invalid("An event already happened: for the future a due date is needed.")
        # Aloud, without private data, a contact does not exist: neither to read nor to change.
        contacts = speaker is None or "private_data" in speaker.active
        if not contacts and name in WRITES:
            entries = [a[k] for k in ("id", "entry_id", "other_entry_id") if a.get(k)]
            if await archive.any_contact(entries, a.get("due_date_id")):
                raise not_found("entry")
        match name:
            case "undo_change" if speaker:
                if speaker.undone:
                    raise invalid("For this message a change was already undone: say so and stop.")
                speaker.undone = True
                return await archive.undo_last(author)
            case "undo_change":
                raise invalid("To undo there is the button below the change.")
            case "camera_events" if speaker and "private_data" not in speaker.active and (a.get("plate") or a.get("text")):
                raise invalid("Plates and descriptions are not searched from this speaker.")
            case "search_archive":
                return await archive.search(author, **a)
            case "read_entry":
                return await archive.read(a["id"], a.get("offset", 0))
            case "save_recipe":
                return await self._save_recipe(a, author)
            case "save_entry":
                return await archive.save_entry(author, **a)
            case "update_entry":
                return await archive.update_entry(author, **a)
            case "record_event":
                return await archive.record_event(author, **a)
            case "set_due_date":
                return await archive.set_due_date(author, **a)
            case "list_due_dates":
                return {"today": today.isoformat(),
                        "due_dates": await archive.due_dates(a.get("within_days", 60), today, a.get("entry_id"), contacts)}
            case "link_entry":
                entity = a.get("entity_id")
                if entity and entity in (await ask_ha("read_entities", {"entity_ids": [entity]})).get("missing", []):
                    raise invalid(f"The entity {entity} does not exist in Home Assistant: look for it with find_entities.")
                return await archive.link_entry(author, **a)
            case "archive_history":
                return await archive.history(**a)
            case "read_attachment":
                return await self._read_attachment(a["id"], a.get("offset", 0), author, look)
            case "camera_events" | "camera_look" | "camera_status":
                if not self._cameras.active:
                    raise invalid("There are no cameras connected.")
                result = await getattr(self._cameras, name.removeprefix("camera_"))(look, **a)
                if isinstance(result, list):
                    return [{"type": "text", "text": json.dumps(result[0], ensure_ascii=False)}, *result[1:]]
                return result
            case _ if name in COMMANDS:
                return await ask_ha(name, a)
            case _ if name in READINGS:
                return await ask_ha(name, to_json(_period(a, today)))

    async def _save_recipe(self, a: dict, author: Author):
        r = await self._pages.recipe(author.conversation_id, a["reference"])
        # Only what the page lacks is taken from the person.
        said = {f: a[f] for f in ("ingredients", "steps") if f in a and f not in r["data"]}
        title, data = recipes.normalize(r["title"], r["data"] | said | {"description": r["description"], "notes": a.get("notes", "")})
        even_if_similar = a.get("even_if_similar", False)
        if not even_if_similar:
            await self._archive.refuse_duplicate(title, "recipe")  # before downloading the photo for nothing
        keywords = dict.fromkeys([*a["keywords"], *r["keywords"]])
        return await self._archive.save_entry(
            author, "recipe", title, data=data, keywords=list(keywords)[:40], even_if_similar=even_if_similar,
            photo=await self._photo_from_site(author, data.get("image")))

    async def _photo_from_site(self, author: Author, address: str | None) -> int | None:
        """The photo of the page, copied among the attachments. If it does not work the recipe is saved without."""
        if not address:
            return None
        try:
            if not (content := await self._download_image(address)):
                return None

            async def pieces():
                yield content

            extension = recognise(content[:4096]).removeprefix("image/").replace("jpeg", "jpg")
            return (await self._attachments.save(author.user_id, f"recipe-photo.{extension}", pieces()))["id"]
        except Exception as err:  # the photo is an extra: no failure stops the saving
            log.warning("Photo of a recipe not saved (%s)", type(err).__name__)
            return None

    async def _read_attachment(self, attachment_id: int, offset: int, author: Author, look: Look):
        row = await self._attachments.row(author.user_id, attachment_id)
        base = {"id": row["id"], "entry_id": row["entry_id"], "name": row["name"], "mime": row["mime"]}
        if row["mime"].startswith("image/"):
            image = await self._attachments.image(row)
            return [{"type": "text", "text": json.dumps(base, ensure_ascii=False)}, image]
        text = row["extracted_text"]
        if total := await self._attachments.scan(row):
            first, left = max(offset, 1), MAX_IMAGES - look.images
            if left <= 0:
                raise invalid(f"{MAX_IMAGES} images were already looked at for this message: save the facts found and tell the person to "
                              f"write to you to go on from page {first}.")
            data, images = await self._attachments.pages(row, total, first, min(PAGES, left))
            look.images += len(images)
            return [{"type": "text", "text": json.dumps(base | {"text": text} | data, ensure_ascii=False)}, *images]
        out = base | {"text": text[offset : offset + CHUNK], "length": len(text)}
        if offset + CHUNK < len(text):
            out["continue_at"] = offset + CHUNK
        return out
