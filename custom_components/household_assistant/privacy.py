"""What must never leave Home Assistant, not even towards the household server."""

from __future__ import annotations

import ipaddress
import re
from typing import Any

from homeassistant.core import State

from .words import plain

HIDDEN = "[hidden]"
MAX_TEXT = 255

# Only the state of these is told (home, away, zone): their attributes hold coordinates.
STATE_ONLY_DOMAINS = frozenset(
    {"alarm_control_panel", "camera", "device_tracker", "geo_location", "image", "person", "zone"}
)
# Matched against names without accents. English, Italian, German, French, Spanish, Dutch and Portuguese.
PRIVATE_NAMES = re.compile(
    r"(?<![a-z])(pin|puk|otp|password|passwd|passcode|token|secret|api[ _]?key"
    r"|(?:alarm|access|door|gate|lock|entry|security)[ _-]?code"
    r"|segreto|codice[ _](?:di[ _]|dell?[ _']*)?(?:accesso|allarme|antifurto|porta|cancello|sblocco)"
    r"|passwort|kennwort|geheimnis|(?:zugangs|tur|alarm|sicherheits)[ _-]?code"
    r"|mot[ _]de[ _]passe|code[ _](?:d[ _']*|de[ _]la[ _]|du[ _]|de[ _])?(?:acces|alarme|porte|portail)"
    r"|contrasena|clave|codigo[ _](?:de[ _]|da[ _]|do[ _]|de[ _]la[ _])?(?:acceso|acesso|alarma|alarme|puerta|porta)"
    r"|senha|wachtwoord|(?:toegangs|deur)[ _-]?code"
    r"|geocoded|gps\w*|latitud\w*|longitud\w*|location|standort|ubicacion|bssid|ssid"
    r"|wi[ _-]?fi[ _]connection|connessione[ _]wi[ _-]?fi"
    r"|(?:public|external|wan)[ _]ip|ip[ _](?:pubblico|publique|publica|publico))(?![a-z])",
)
EXCLUDED_ATTRIBUTES = re.compile(
    r"^(entity_picture\w*|code\w*|changed_by|user_id|context\w*|ip\w*|mac\w*|url\w*|\w+_url|\w+_ip"
    r"|(?!entity_)\w+_id|id|supported_features|icon|restored|editable|attribution"
    r"|friendly_name|unit_of_measurement|device_class|state_class)$",
    re.IGNORECASE,
)
_ADDRESSES = re.compile(r"[a-z][a-z0-9+.\-]*://\S+", re.IGNORECASE)
_COORDINATES = re.compile(r"-?\d{1,3}\.\d{3,}\s*[,;]\s*-?\d{1,3}\.\d{3,}")
_TOKEN = re.compile(r"(?=\S*\d)(?=\S*[A-Za-z])[\w\-.+/=]{24,}")
_MAYBE_IP = re.compile(r"(?<![\w.:])(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9a-f:]*:[0-9a-f:]+)(?![\w.:])", re.I)


def _hide_ip(found: re.Match[str]) -> str:
    try:
        public = ipaddress.ip_address(found[0]).is_global
    except ValueError:
        return found[0]
    return HIDDEN if public else found[0]


def clean(text: str) -> str:
    """Remove addresses, coordinates, tokens and public IPs; shorten the rest."""
    for rule in (_ADDRESSES, _COORDINATES, _TOKEN):
        text = rule.sub(HIDDEN, text)
    return _MAYBE_IP.sub(_hide_ip, text)[:MAX_TEXT]


def private_name(text: str) -> bool:
    """Recognise codes, passwords and positions by their name."""
    return PRIVATE_NAMES.search(plain(text)) is not None


def private_entity(state: State) -> bool:
    """For the assistant these entities do not exist."""
    return state.attributes.get("mode") == "password" or private_name(f"{state.object_id} {state.name}")


def clean_attributes(state: State) -> dict[str, Any]:
    """Only simple, harmless values."""
    if state.domain in STATE_ONLY_DOMAINS:
        return {}
    cleaned: dict[str, Any] = {}
    for name, value in state.attributes.items():
        if EXCLUDED_ATTRIBUTES.match(name) or private_name(name):
            continue
        if isinstance(value, str):
            cleaned[name] = clean(value)
        elif value is None or isinstance(value, (bool, int, float)):
            cleaned[name] = value
        elif isinstance(value, (list, tuple)):
            simple = [v for v in value[:20] if isinstance(v, (str, int, float))]
            if simple:
                cleaned[name] = [clean(v) if isinstance(v, str) else v for v in simple]
        if len(cleaned) == 40:
            break
    return cleaned
