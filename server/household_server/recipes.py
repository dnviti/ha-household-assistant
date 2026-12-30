"""Recipes in the format of cooking sites (schema.org/Recipe), brought to a single structure.

JSON-LD, microdata and RDFa are read. No model in between: quantities and steps stay those of the page. What the page does not
say is missing here too.
"""

import json
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin

from .errors import ServiceError, invalid
from .languages import current, say

MAX_RECIPES = 5
MAX_LINES = 100
MAX_LINE = 300
MAX_STEP = 2_000
MAX_NODES = 20_000
# The structure of `data`, the same for recipes from sites, told, read from a photo or written in the page.
# Every text field has its size; for lists: how many lines and how long.
TEXTS = {"servings": 2_000, "category": 2_000, "cuisine": 2_000, "author": 2_000, "published": 100, "image": 2_000,
         "source": 2_000, "description": 2_000, "notes": 20_000}
MULTILINE = ("description", "notes")
LISTS = {"ingredients": (MAX_LINES, MAX_LINE), "steps": (MAX_LINES, MAX_STEP), "diet": (30, MAX_LINE), "tools": (30, MAX_LINE)}
TIMES = {"prep": "preptime", "cook": "cooktime", "total": "totaltime"}
FIELDS = ("servings", "times", "ingredients", "steps", "category", "cuisine", "diet", "nutrition", "tools", "author",
          "published", "image", "source", "description", "notes")
_SCRIPT = re.compile(r"<script\b[^>]*application/ld\+json[^>]*>(.*?)</script\s*>", re.I | re.S)
_IN_WORDS = re.compile(
    r"(?:(\d+)\s*(?:h|hrs?|hours?|or[ae])\.?)?\s*(?:(?:and|e)\s*)?(?:(\d+)\s*(?:m|mins?|minut[oi]|minutes?)\.?)?", re.I)
_DURATION = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:\d+(?:\.\d+)?S)?)?", re.I)


# --- one structure ------------------------------------------------------------


def _written(value, name: str, limit: int, multiline: bool = False) -> str:
    """A text written by someone, without extra spaces. When it is too long this says so, it does not cut."""
    if not isinstance(value, str):
        raise invalid(f"In a recipe `{name}` is a text.")
    value = "".join(c for c in value.replace("\r\n", "\n") if c >= " " or c in "\n\t")
    if multiline:
        value = re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in value.split("\n"))).strip()
    else:
        value = " ".join(value.split())
    if len(value) > limit:
        raise invalid(f"In a recipe `{name}` is too long: at most {limit} characters.")
    return value


def _fields(data: dict) -> dict:
    """The checked fields, always in the same order; empty ones are missing."""
    if not isinstance(data, dict) or set(data) - set(FIELDS):
        unknown = ", ".join(sorted(map(str, set(data) - set(FIELDS))))[:200] if isinstance(data, dict) else ""
        raise invalid(f"In a recipe `data` has only these fields: {', '.join(FIELDS)}. Remove or move into `notes`: {unknown}.")
    out = {}
    for name in FIELDS:
        value = data.get(name)
        if value is None or value in ("", [], {}):
            continue
        if name in LISTS:
            count, length = LISTS[name]
            if not isinstance(value, list):
                raise invalid(f"In a recipe `{name}` is a list of texts, one per line.")
            value = [t for v in value if (t := _written(v, name, length))]
            if len(value) > count:
                raise invalid(f"In a recipe `{name}` has at most {count} lines.")
        elif name in TEXTS:
            value = _written(value, name, TEXTS[name], name in MULTILINE)
        else:
            if not isinstance(value, dict) or len(value) > 30 or name == "times" and set(value) - set(TIMES):
                raise invalid('In a recipe `times` (prep, cook, total) and `nutrition` are objects, for example '
                              '{"cook": "20 minutes"}.')
            keys = TIMES if name == "times" else value
            value = {_written(k, name, 100): t for k in keys
                     if value.get(k) not in (None, "") and (t := _written(value[k], name, MAX_LINE))}
        if value:
            out[name] = value
    return out


def normalize(title: str, data: dict | None) -> tuple[str, dict]:
    """(title, data) of a recipe to save, wherever it comes from. Title, ingredients and steps are needed."""
    title = " ".join(title.split())
    data = _fields(data or {})
    missing = [say(key) for key, there in (("missing_title", title), ("missing_ingredients", "ingredients" in data),
                                           ("missing_steps", "steps" in data)) if not there]
    if missing:
        raise ServiceError(400, "recipe_incomplete", say("recipe_missing", what=", ".join(missing)))
    return title, data


def without_photo(data: dict | None) -> dict:
    """The fields of a saved recipe. The photo is apart: the model does not change it."""
    return {k: v for k, v in (data or {}).items() if k != "photo"}


def from_other_entry(text: str, data: dict | None) -> dict:
    """The fields of an entry that becomes a recipe. Nothing is lost: what does not fit goes into `notes`."""
    out, rest = {}, []
    for name, value in (data or {}).items():
        try:
            out |= _fields({name: value})
        except ServiceError:
            rest.append(f"{name}: {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}")
    rest += [line for line in (raw.strip() for raw in text.split("\n")) if line]
    if rest:
        out["notes"] = "\n".join([*([out["notes"], ""] if "notes" in out else []), say("earlier_text"), *rest])
    return out


# --- from the page to a common tree --------------------------------------------


def _json(raw: str):
    """Forgives common mistakes: line breaks inside texts, extra commas, quotes written as entities."""
    raw = re.sub(r"^\s*(?:<!--|//\s*<!\[CDATA\[|<!\[CDATA\[)|(?:-->|//\s*\]\]>|\]\]>)\s*$", "", raw).strip().rstrip(";")
    for attempt in (raw, re.sub(r",(\s*[}\]])", r"\1", raw), re.sub(r",(\s*[}\]])", r"\1", unescape(raw))):
        try:
            return json.loads(attempt, strict=False)
        except (ValueError, RecursionError):
            continue
    return None


class _Attributes(HTMLParser):
    """Microdata and RDFa in the shape of JSON-LD: {"@type": ..., property: value or [values]}."""

    VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
    BREAKS = frozenset("br p li div tr h1 h2 h3 h4 h5 h6 dt dd".split())

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.roots: list[dict] = []
        self._stack: list[tuple] = []  # (tag, open object, properties, pieces of text)

    @staticmethod
    def _add(target: dict, names: list[str], value) -> None:
        for n in names:
            target.setdefault(n, []).append(value)

    def _inside(self) -> dict | None:
        return next((o for _, o, _, _ in reversed(self._stack) if o is not None), None)

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        names = [n.rsplit(":", 1)[-1].rsplit("/", 1)[-1] for n in (a.get("itemprop") or a.get("property") or "").split()]
        parent, target, pieces = self._inside(), None, None
        if tag in self.BREAKS:
            self.handle_data("\n")
        if "itemscope" in a or "typeof" in a:
            target = {"@type": (a.get("itemtype") or a.get("typeof") or "").split()}
            if names and parent is not None:
                self._add(parent, names, target)
            else:
                self.roots.append(target)
        elif names and parent is not None:
            value = a.get("content") or (a.get("datetime") if tag == "time" else None) or a.get(
                "href" if tag in ("a", "link") else "src" if tag == "img" else "-")
            if value:
                self._add(parent, names, value)
            else:
                pieces = []
        if tag not in self.VOID and len(self._stack) < 500:
            self._stack.append((tag, target, names, pieces))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in self.BREAKS:
            self.handle_data("\n")
        if not any(t == tag for t, *_ in self._stack):
            return
        while self._stack:
            t, _, names, pieces = self._stack.pop()
            if pieces is not None and (o := self._inside()) is not None:
                self._add(o, names, "".join(pieces))
            if t == tag:
                return

    def handle_data(self, data):
        if self._stack and self._stack[-1][0] in ("script", "style"):
            return
        for _, _, _, pieces in self._stack:
            if pieces is not None:
                pieces.append(data)


def _keys(node: dict) -> dict:
    """Names without capitals or prefixes: "schema:Name" becomes "name"."""
    return {re.split(r"[:/#]", k)[-1].lower(): v for k, v in node.items() if isinstance(k, str)}


def _type(node: dict) -> set[str]:
    types = node.get("@type") or node.get("type") or []
    return {re.split(r"[:/#]", t.rstrip("/"))[-1].lower() for t in _list(types) if isinstance(t, str)}


def _list(v) -> list:
    return v if isinstance(v, list) else [] if v is None else [v]


def _find(roots) -> tuple[list[dict], dict[str, dict]]:
    """All the recipes, at any depth, and the objects with an @id that others refer to."""
    found, by_id, queue, seen = [], {}, [roots], 0
    while queue and seen < MAX_NODES:
        v = queue.pop(0)
        seen += 1
        if isinstance(v, list):
            queue = v + queue
        elif isinstance(v, dict):
            if isinstance(v.get("@id"), str) and len(v) > 1:
                by_id.setdefault(v["@id"], v)
            if "recipe" in _type(v):
                found.append(v)
            queue = [x for x in v.values() if isinstance(x, (dict, list))] + queue
    return found, by_id


# --- values ----------------------------------------------------------------------


def _clean(v, limit: int, multiline: bool = False) -> str:
    """Plain text: without HTML and extra spaces."""
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return ""
    t = re.sub(r"(?i)<br\s*/?>|</?(?:p|li|div|h\d|tr)\b[^>]*>", "\n", unescape(str(v)))
    t = unescape(re.sub(r"<[^>]{0,2000}>", "", t)).replace("\xa0", " ")
    t = "".join(c for c in t if c >= " " or c in "\n\t")
    if multiline:
        t = "\n".join(line for line in (" ".join(raw.split()) for raw in t.split("\n")) if line)
    else:
        t = " ".join(t.split())
    return t if len(t) <= limit else t[:limit - 1] + "…"


def _first(v):
    return next(iter(_list(v)), "")


def _name(v, by_id: dict) -> str:
    """A text, or the name of a person, a site or a thing."""
    if isinstance(v, dict):
        v = _keys(v if len(v) > 1 else by_id.get(v.get("@id"), v))
        return _clean(_first(v.get("name") or v.get("text")), MAX_LINE)
    return _clean(v, MAX_LINE)


def _names(v, by_id: dict, commas: bool = False) -> list[str]:
    out: dict[str, None] = {}
    for x in _list(v):
        n = _name(x, by_id)
        for piece in n.split(",") if commas else [n]:
            if piece.strip():
                out.setdefault(piece.strip())
    return list(out)[:30]


def _duration(v) -> str:
    v = _clean(_first(v), 60)
    if found := _DURATION.fullmatch(v):
        days, hours, minutes = (float(x or 0) for x in found.groups())
    elif found := _IN_WORDS.fullmatch(v):
        days, (hours, minutes) = 0, (float(x or 0) for x in found.groups())
    else:
        # A bare number does not say of what.
        return v if re.search(r"\d", v) and re.search(r"[^\W\d_]{3}", v) else ""
    hours, minutes = divmod(round(days * 1440 + hours * 60 + minutes), 60)
    words = current.get().duration
    return f" {say('and')} ".join(f"{n} {words[unit][n != 1]}" for n, unit in ((hours, "hour"), (minutes, "minute")) if n)


def _servings(v) -> str:
    values = []
    for x in _list(v):
        if isinstance(x, dict):
            x = _keys(x)
            x = " ".join(filter(None, (_clean(x.get("value"), 40), _clean(x.get("unittext"), 40))))
        values.append(_clean(x, 100))
    # Often there are both "4" and "4 people": the second says more.
    return max(values, key=lambda t: (bool(re.search(r"[^\W\d_]", t)), len(t)), default="")


def _ingredients(v, by_id: dict) -> list[str]:
    out = []
    for x in _list(v):
        x = _name(x, by_id) if isinstance(x, dict) else _clean(x, 20_000, multiline=True)
        out += [_clean(line, MAX_LINE) for line in x.split("\n")]
    return [line for line in out if line][:MAX_LINES]


def _lines(text) -> list[str]:
    lines = _clean(text, 60_000, multiline=True).split("\n")
    # "1. Boil", "2. Drain": the list already adds the numbers.
    if len(lines) > 1 and all(re.match(r"\d{1,2}[.)]\s*\S", line) for line in lines):
        lines = [re.sub(r"^\d{1,2}[.)]\s*", "", line) for line in lines]
    return [_clean(line, MAX_STEP) for line in lines if line]


def _steps(v, by_id: dict, level: int = 0) -> list[str]:
    out = []
    for x in _list(v):
        if not isinstance(x, dict):
            out += _lines(x)
            continue
        if level > 6:
            continue
        x = by_id.get(x.get("@id"), x) if len(x) == 1 else x
        types, k = _type(x), _keys(x)
        name = _clean(_first(k.get("name")), MAX_LINE)
        inside = _steps(k.get("itemlistelement") or k.get("steps") or k.get("item"), by_id, level + 1)
        texts = [line for t in _list(k.get("text") or k.get("description")) for line in _lines(t)]
        # The name of a step is sometimes a title, sometimes the start of the text or only "Step 3".
        title = "" if re.fullmatch(r"(?:step|passo|passaggio|fase)?\s*\d*\.?", name, re.I) else name
        steps = texts or inside
        if not steps:
            steps = [name] if title and "howtosection" not in types else []
        elif title and not re.match(re.escape(title.rstrip("….")), steps[0], re.I):
            steps = [_clean(f"{title}: {steps[0]}", MAX_STEP), *steps[1:]]
        out += steps
    return out[:MAX_LINES]


def _address(v, page: str) -> str:
    for x in _list(v):
        if isinstance(x, dict):
            x = _keys(x)
            x = _first(x.get("url") or x.get("contenturl"))
        if isinstance(x, str) and x.strip():
            try:
                x = urljoin(page, x.strip())
            except ValueError:
                continue
            if re.match(r"https?://[^\s<>\"]{3,1000}$", x):
                return x
    return ""


def _convert(node: dict, by_id: dict, page: str) -> dict:
    k, language = _keys(node), current.get()
    nutrition = {}
    for n in _list(k.get("nutrition")):
        n = _keys(n) if isinstance(n, dict) else {}
        nutrition |= {name: t for key, name in language.nutrients.items() if (t := _clean(_first(n.get(key)), 60))}
    diets = [re.sub(r"diet$", "", re.split(r"[/#:]", d)[-1], flags=re.I) for d in _names(k.get("suitablefordiet"), by_id)]
    published = _clean(_first(k.get("datepublished")), 40)
    data = {
        "servings": _servings(k.get("recipeyield") or k.get("yield")),
        "times": {name: t for name, key in TIMES.items() if (t := _duration(k.get(key)))},
        "ingredients": _ingredients(k.get("recipeingredient") or k.get("ingredients"), by_id),
        "steps": _steps(k.get("recipeinstructions") or k.get("instructions"), by_id),
        "category": ", ".join(_names(k.get("recipecategory"), by_id)[:5]),
        "cuisine": ", ".join(_names(k.get("recipecuisine"), by_id)[:5]),
        "diet": [language.diets.get(d.lower().replace(" ", ""), d) for d in diets if d],
        "nutrition": nutrition,
        "tools": _names(k.get("tool"), by_id),
        "author": ", ".join(_names(k.get("author"), by_id)[:5]),
        "published": published[:10] if re.match(r"\d{4}-\d\d-\d\d", published) else "",
        "image": _address(k.get("image"), page),
        "source": page,
    }
    return {
        "title": _clean(_first(k.get("name") or k.get("headline")), 250),
        "description": _clean(_first(k.get("description")), 1_000),
        "keywords": [w[:60] for w in _names(k.get("keywords"), by_id, commas=True)[:15]],
        "data": {f: v for f, v in data.items() if v},
    }


def from_page(html: str, page: str) -> list[dict]:
    """[{title, description, keywords, data}], at most MAX_RECIPES. Empty when the page declares none."""
    if "recipe" not in html.lower():
        return []
    nodes, by_id = _find([_json(b) for b in _SCRIPT.findall(html)])
    if not nodes and re.search(r"(?:itemtype|typeof)\s*=\s*[\"']?[^\"'>]*recipe", html, re.I):
        reader = _Attributes()
        reader.feed(html)
        reader.close()
        nodes, by_id = _find(reader.roots)
    out, seen = [], set()
    for node in nodes:
        r = _convert(node, by_id, page)
        fingerprint = json.dumps([r["title"].lower(), r["data"].get("ingredients")])
        # Without ingredients and steps it is only the reference to another page.
        if fingerprint in seen or not (r["data"].keys() & {"ingredients", "steps"}) or not r["title"]:
            continue
        seen.add(fingerprint)
        out.append(r)
    return out[:MAX_RECIPES]


def as_text(d: dict) -> str:
    """The recipe to read and to search, made only from the structure."""
    facts = [f"{say('servings')}: {d['servings']}"] if "servings" in d else []
    facts += [f"{say(k)}: {v}" for k, v in d.get("times", {}).items()]
    kinds = [f"{say(k)}: {d[k]}" for k in ("category", "cuisine") if k in d]
    kinds += [f"{say('diet')}: " + ", ".join(d["diet"])] if "diet" in d else []
    parts = [d.get("description", ""), *(". ".join(f) + "." for f in (facts, kinds) if f)]
    if "ingredients" in d:
        parts.append(f"{say('ingredients')}:\n" + "\n".join(f"- {i}" for i in d["ingredients"]))
    if "steps" in d:
        parts.append(f"{say('steps')}:\n" + "\n".join(f"{n}. {s}" for n, s in enumerate(d["steps"], 1)))
    if "tools" in d:
        parts.append(f"{say('tools')}: " + ", ".join(d["tools"]))
    if "nutrition" in d:
        parts.append(f"{say('nutrition')}: " + ", ".join(f"{k} {v}" for k, v in d["nutrition"].items()))
    if "notes" in d:
        parts.append(f"{say('notes')}: {d['notes']}")
    if source := ", ".join(filter(None, (d.get("author"), d.get("source")))):
        parts.append(f"{say('source')}: {source}")
    return "\n\n".join(p for p in parts if p)
