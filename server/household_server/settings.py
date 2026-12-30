"""Settings. Deployment matters come from the environment, everything else from Home Assistant (`Home`, `ModelConfig`)."""

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from . import languages
from .errors import ServiceError, invalid

log = logging.getLogger(__name__)

# Daily file of the European Central Bank: what one euro is worth in the other currencies.
EXCHANGE_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
# Dictation: Mistral has its own model for it, paid by duration (price list of 2026-12-29); Gemini uses the chosen one.
MISTRAL_TRANSCRIPTION = "voxtral-mini-transcribe-3-0"
TRANSCRIPTION_USD_PER_MINUTE = 0.0035
TRANSCRIPTION_LANGUAGES = frozenset(
    "ar bn bg my yue ca zh cs da nl en et tl fi fr de el gu hi hu is id it ja kn km ko lv lt lb mk ms ml mt mr no or fa pl pt "
    "pa ro ru sr sk sl es sv ta te th tr uk vi".split())
# Reading aloud: Mistral only, paid by character (price list of 2026-12-29).
MISTRAL_SPEECH = "voxtral-mini-tts-3-1"
SPEECH_USD_PER_MILLION_CHARACTERS = 13
# The preset voices of Voxtral 3. The first of each language is its default.
VOICES = [{"id": f"voice_{number}", "name": name, "language": language} for number, name, language in (
    (478, "Sheila", "en-US"), (447, "Margaret", "en-US"), (485, "Rob", "en-US"), (3150, "James", "en-US"),
    (1787, "Mary", "en-GB"), (1786, "Sky", "en-GB"), (590, "Harriet", "en-GB"), (1788, "David", "en-GB"),
    (591, "Fred", "en-GB"), (3149, "Hugo", "en-GB"), (3147, "Howard", "en-GB"),
    (482, "Lorenzo", "it"), (592, "Marie", "fr"), (3137, "Manon", "fr"), (589, "Lea", "fr"), (3141, "Camille", "fr"),
    (483, "Elena", "es"), (481, "Heidi", "de"), (480, "Gabriela", "pt"), (479, "Maryam", "ar"), (3143, "Jordi", "ca"),
    (3139, "Ananya", "hi"), (3153, "Himanshu", "hi"), (3146, "Olivia", "hu"), (3133, "Haruto", "ja"), (3136, "Sung", "ko"),
    (3135, "Jin", "ko"), (3145, "Lotte", "nl"), (3134, "Lars", "no"), (3154, "Leon", "pl"), (3155, "Irina", "ro"),
    (3132, "Tatiana", "ru"), (3138, "Oran", "tr"), (3140, "Taras", "uk"), (3144, "Huong", "vi"), (3142, "Mei", "zh"))]


@dataclass(frozen=True)
class Provider:
    name: str  # for the log
    variable: str  # where OMP looks for the key
    url: str
    model: str
    # Limits and prices of the default model, in USD per million tokens. Written here and not taken from the catalogue of
    # OMP: the spending limit depends on them.
    model_data: dict
    console: str  # where quota and payments are checked


PROVIDERS = {
    "mistral": Provider(
        "Mistral", "MISTRAL_API_KEY", "https://api.mistral.ai/v1", "mistral-5-flash",
        {"contextWindow": 1_000_000, "maxTokens": 256_000,
         "cost": {"input": 0.21, "output": 0.6, "cacheRead": 0.025, "cacheWrite": 0}},
        "console.mistral.ai"),
    "google": Provider(
        "Gemini", "GEMINI_API_KEY", "https://generativelanguage.googleapis.com/v1beta", "gemini-helium",
        {"contextWindow": 1_048_576, "maxTokens": 65_536,
         "cost": {"input": 1.5, "output": 7.5, "cacheRead": 0.075, "cacheWrite": 0}},
        "Google AI Studio"),
}


def _refused(detail: str) -> ServiceError:
    log.warning("Configuration refused: %s", detail)
    return invalid(f"Configuration refused: {detail}.")


@dataclass(frozen=True)
class McpServer:
    name: str
    url: str = field(repr=False)
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    tools: frozenset[str]

    @classmethod
    def from_json(cls, data) -> "McpServer":
        name = data.get("name") if isinstance(data, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]{1,30}", name):
            raise _refused("the name of an MCP server has only lower-case letters and digits, at most 30")
        url, headers, tools = data.get("url"), data.get("headers") or {}, data.get("tools")
        if not isinstance(url, str) or not re.fullmatch(r"https?://[\x21-\x7e]{1,500}", url):
            raise _refused(f"MCP server {name}: the address must start with http:// or https://")
        if not isinstance(headers, dict) or len(headers) > 20 or not all(
                isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9-]{1,100}", k) and re.fullmatch(r"[\x20-\x7e]{0,4000}", v)
                for k, v in headers.items()):
            raise _refused(f"MCP server {name}: headers not valid")
        if not isinstance(tools, list) or not 0 < len(tools) <= 50 or not all(
                isinstance(t, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", t) for t in tools):
            raise _refused(f"MCP server {name}: list the tools that may be used")
        return cls(name, url, tuple(headers.items()), frozenset(tools))


@dataclass(frozen=True)
class Home:
    """How the household wants its assistant. It comes from Home Assistant and lives only in memory."""

    language: str = "en"
    time_zone: str = "UTC"
    currency: str = "USD"  # for the costs shown
    monthly_limit_usd: float = 10.0
    tidy_up: bool = True
    reading_voice: str = ""  # empty: the default of the language
    frigate_url: str = ""  # empty: no cameras
    mcp_servers: tuple[McpServer, ...] = ()

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.time_zone)

    @classmethod
    def from_json(cls, data: dict) -> "Home":
        def get(name: str, kind, valid=lambda _: True):
            value = data.get(name)
            if value is None:
                return getattr(cls, name)
            if not isinstance(value, kind) or isinstance(value, bool) and kind is not bool or not valid(value):
                raise _refused(f"{name} is not valid")
            return value

        def zone(name: str) -> bool:
            try:
                ZoneInfo(name)
            except (OSError, ValueError):  # ZoneInfoNotFoundError is a KeyError
                return False
            except KeyError:
                return False
            return True

        def frigate(url: str) -> bool:
            try:
                parts = urlsplit(url)
                parts.port  # noqa: B018 - raises when it is not a number
            except ValueError:
                return False
            return not url or (parts.scheme in ("http", "https") and bool(parts.hostname) and parts.username is None
                               and not parts.query and not parts.fragment and re.fullmatch(r"[\x21-\x7e]{1,300}", url) is not None)

        servers = get("mcp_servers", list, lambda v: len(v) <= 10)
        servers = tuple(map(McpServer.from_json, servers))
        if len({s.name for s in servers}) < len(servers):
            raise _refused("two MCP servers have the same name")
        return cls(
            language=get("language", str, languages.valid), time_zone=get("time_zone", str, zone),
            currency=get("currency", str, lambda v: re.fullmatch(r"[A-Z]{3}", v)),
            monthly_limit_usd=float(get("monthly_limit_usd", (int, float), lambda v: 0.1 <= v <= 10_000)),
            tidy_up=get("tidy_up", bool), mcp_servers=servers,
            reading_voice=get("reading_voice", str, lambda v: re.fullmatch(r"[A-Za-z0-9_-]{0,100}", v)),
            frigate_url=get("frigate_url", str, frigate).rstrip("/"))


@dataclass(frozen=True)
class ModelConfig:
    """Who runs the model. It comes from Home Assistant and lives only in memory."""

    provider: str
    api_key: str = field(repr=False)
    base_url: str
    model: str

    @property
    def card(self) -> Provider:
        return PROVIDERS[self.provider]

    @classmethod
    def pair_from_json(cls, data: dict, testing: bool = False) -> tuple["ModelConfig", "ModelConfig | None"]:
        """(main, fallback)"""
        main, fallback = cls.from_json(data, testing), data.get("fallback")
        if fallback is None:
            return main, None
        if not isinstance(fallback, dict):
            raise _refused("the fallback must have provider and key")
        fallback = cls.from_json(fallback, testing)
        if fallback.provider == main.provider:
            raise _refused("the fallback must be another provider")
        return main, fallback

    @classmethod
    def from_json(cls, data: dict, testing: bool = False) -> "ModelConfig":
        """`testing` allows another address: with the token alone someone could put something else in place of the model."""
        provider = data.get("provider")
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise _refused(f"unknown provider, the known ones are {', '.join(PROVIDERS)}")
        card = PROVIDERS[provider]
        key = data.get("api_key")
        if not isinstance(key, str) or not re.fullmatch(r"[\x21-\x7e]{8,500}", key.strip()):
            raise _refused(f"the {card.name} key is missing or malformed")
        url = (data.get("base_url") if testing else None) or card.url
        model = data.get("model") or card.model
        if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", model := model.removeprefix("models/")):
            raise _refused(f"the name of the {card.name} model is not valid")
        return cls(provider, key.strip(), url.rstrip("/"), model)


def _secret(path: Path) -> str:
    try:
        value = path.read_text().strip()
    except OSError as err:
        raise SystemExit(f"Secret not readable: {path} ({type(err).__name__})") from None
    if len(value) < 16:
        raise SystemExit(f"Secret missing or too short: {path}")
    return value


@dataclass
class Settings:
    token: str = field(repr=False)
    db_password: str = field(repr=False)
    db_host: str = "db"
    db_port: int = 3306
    db_socket: str | None = None
    db_name: str = "household"
    db_user: str = "household"
    port: int = 8765
    secrets: Path = Path("/secrets")
    data: Path = Path("/data")
    # Temporary folder: HOME and the empty working folder of OMP.
    temporary: Path = Path("/tmp/omp")
    omp_command: tuple[str, ...] = ("bun", "/opt/omp/node_modules/.bin/omp")
    # True: no Ratel, the model gets all the tools at once.
    direct_tools: bool = False
    home: Home = Home()
    tidy_up_limit_usd: float = 0.05  # per night
    exchange_url: str = EXCHANGE_URL  # empty: rates are not asked for
    max_processes: int = 3
    idle_s: float = 600
    start_s: float = 90
    # OMP stays silent when the network does not answer: after this long the turn ends.
    # Not less: Google sometimes queues the request, and good answers have arrived after 76 seconds.
    silence_s: float = 180
    # With a fallback there is no point in waiting that long: after this silence it takes over.
    silence_with_fallback_s: float = 60
    # After a refusal that does not go away by itself (credit, key, model) the fallback is used at once for this long.
    main_pause_s: float = 600
    turn_s: float = 420
    slot_wait_s: float = 15
    # Only for the tests, with a fake provider: normally keys and chats go only to the addresses in PROVIDERS.
    test_addresses: bool = False

    @property
    def attachments(self) -> Path:
        return self.data / "attachments"

    @property
    def sessions(self) -> Path:
        return self.data / "sessions"

    @classmethod
    def from_environment(cls) -> "Settings":
        e = os.environ
        secrets = Path(e.get("SECRETS_DIR", cls.secrets))
        return cls(
            token=_secret(secrets / "token"), db_password=_secret(secrets / "db_password"),
            db_host=e.get("DB_HOST", cls.db_host), db_port=int(e.get("DB_PORT", cls.db_port)),
            db_socket=e.get("DB_SOCKET") or None, db_name=e.get("DB_NAME", cls.db_name), db_user=e.get("DB_USER", cls.db_user),
            port=int(e.get("PORT", cls.port)), secrets=secrets, data=Path(e.get("DATA_DIR", cls.data)),
            temporary=Path(e.get("TEMP_DIR", cls.temporary)), direct_tools=e.get("DIRECT_TOOLS") == "1",
            omp_command=tuple(e["OMP_COMMAND"].split()) if e.get("OMP_COMMAND") else cls.omp_command,
            test_addresses=e.get("TEST_ADDRESSES") == "1")
