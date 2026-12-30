"""Which tools a request needs: Ratel puts them in order (library `ratel-ai`, search by words).

The model sees only two, `search_capabilities` and `invoke_tool`; the ones that suit the message arrive already described. Ratel
chooses and nothing else: running, checking and limiting stay with the server, in the same process.
"""

import json
import logging

from .languages import KNOWN, Language, current
from .text import stems

log = logging.getLogger(__name__)
HOW_MANY = 6
# Almost always needed: they are in the initial instructions and are not repeated.
BASIC = ("search_archive", "save_entry")
DOOR = [
    {"name": "search_capabilities", "label": "search_capabilities", "loadMode": "essential",
     "description": "Finds other tools when those already described are not enough. Returns the most suitable ones with their "
     "parameters.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["query"], "properties": {
         "query": {"type": "string", "description": "What has to be done, in simple English words"}}}},
    {"name": "invoke_tool", "label": "invoke_tool", "loadMode": "essential",
     "description": "Runs a tool described in the instructions, in the message or by search_capabilities.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["name", "arguments"], "properties": {
         "name": {"type": "string", "description": "Name of the tool"},
         "arguments": {"type": "object", "description": "Its parameters, as in the description"}}}},
]
INSTRUCTIONS = """

# How tools are called
Except `read` and `web_search`, the names mentioned above are not called directly: use `invoke_tool` with `name` and `arguments`. For several independent things make several calls in the same step.
At the end of every message you find the tools chosen for that request: use those that serve, not necessarily all. If one is missing look for it with `search_capabilities`; if it is not there either, that thing cannot be done.
Tools always available:
"""  # noqa: E501


def _words(tool: dict, extra: str) -> str:
    """Name, description, parameters and everyday words, reduced to their stem in every language we know.

    Ratel reduces words with English rules: alone it does not connect an Italian singular to its plural.
    """
    pieces = [tool["name"].replace("_", " "), tool["description"], extra]

    def walk(schema) -> None:
        if not isinstance(schema, dict):
            return
        properties = schema.get("properties")
        for name, s in (properties if isinstance(properties, dict) else {}).items():
            s = s if isinstance(s, dict) else {}
            enum = s.get("enum")
            pieces.extend((name.replace("_", " "), str(s.get("description", "")), *map(str, enum if isinstance(enum, list) else [])))
            walk(s)
        walk(schema.get("items"))
    walk(tool["parameters"])
    found: dict[str, None] = {}
    for code, language in KNOWN.items():
        own = language.keywords.get(tool["name"], "")
        # English descriptions follow English rules; words of unknown language follow both.
        texts = [*pieces, own] if code == "en" else [own, extra]
        found |= dict.fromkeys(stems(texts, limit=1000, language=language))
    return " ".join(found)


class Catalog:
    def __init__(self, tools: list[dict], direct: bool = False, voice_only: tuple[dict, ...] = ()):
        self.cards = {t["name"]: t for t in tools}
        # Only for speakers: the search does not find them, speaker.py proposes them.
        self._voice_only = {t["name"]: t for t in voice_only}
        self._registered: dict[str, str] = {}
        self._registry = None
        if direct:
            return
        try:
            from ratel_ai import ToolRegistry
            self._registry = ToolRegistry()
        except Exception:
            log.exception("Ratel is not available: the model gets all the tools at once")

    @property
    def active(self) -> bool:
        return self._registry is not None

    async def start(self) -> None:
        for t in self.cards.values():
            await self.register(t)

    async def register(self, tool: dict, keywords: str = "") -> None:
        """Makes a tool findable. The same definition twice costs nothing."""
        if self._registry is None or self._registered.get(tool["name"]) == (words := _words(tool, keywords)):
            return
        try:
            await self._registry.register(tool["name"], tool["name"], words, {}, {})
            self._registered[tool["name"]] = words
        except Exception:
            log.exception("Ratel does not accept a tool: all of them are given at once")
            self._registry = None

    def search(self, *texts: str, allowed, always: tuple[str, ...] = (), language: Language | None = None) -> list[str]:
        """The most suitable for the first text; if there is room, those for the next ones. If Ratel breaks, all of them.

        `allowed`: the names that exist in this turn. With `always` those are there anyway, plus a few others.
        """
        found: dict[str, None] = dict.fromkeys(always)
        try:
            for text in texts:
                words = " ".join(stems([text], limit=60, language=language or current.get()))
                hits = [h.tool_id for h in self._registry.search(words, len(self._registered)) if h.tool_id in allowed]
                found |= dict.fromkeys(hits[:HOW_MANY])
        except Exception:
            log.exception("Ratel could not search: all the tools are proposed")
            return list(allowed)
        return list(found)[:max(HOW_MANY, len(always) + 2)]

    def for_omp(self, tools: dict[str, dict]) -> list[dict]:
        return DOOR if self.active else [*tools.values(), *self._voice_only.values()]

    def describe(self, names, tools: dict[str, dict]) -> list[dict]:
        every = tools | self._voice_only
        return [{"name": n, "description": every[n]["description"], "parameters": every[n]["parameters"]}
                for n in names if n in every]

    def instructions(self) -> str:
        if not self.active:
            return ""
        return INSTRUCTIONS + "\n".join(json.dumps(d, ensure_ascii=False) for d in self.describe(BASIC, self.cards))

    def proposal(self, names: list[str], already_seen: set[str], tools: dict[str, dict]) -> str:
        new = [n for n in names if n not in already_seen and n not in BASIC]
        known = [n for n in names if n in already_seen]
        already_seen.update(new)
        lines = [json.dumps(d, ensure_ascii=False) for d in self.describe(new, tools)]
        if known:
            lines.append("Already described before and suitable now too: " + ", ".join(known))
        return "[Tools that may serve for this message, to call with invoke_tool:\n" + "\n".join(lines) + "]" if lines else ""
