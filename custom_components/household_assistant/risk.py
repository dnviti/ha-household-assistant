"""What can be controlled and what asks for a confirmation first: this file decides, never the model.

Everything starts from "asks". Only a few harmless things run at once, recognised by their type or their name. A name can
only make the assistant more careful, except for switches that are plainly lights.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
import re

from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.alarm_control_panel import AlarmControlPanelEntityFeature as Alarm
from homeassistant.components.camera import CameraEntityFeature as Camera
from homeassistant.components.climate import ClimateEntityFeature as Climate
from homeassistant.components.cover import CoverEntityFeature as Cover
from homeassistant.components.fan import FanEntityFeature as Fan
from homeassistant.components.lock import LockEntityFeature as Lock
from homeassistant.components.media_player import MediaPlayerEntityFeature as Media
from homeassistant.components.vacuum import VacuumEntityFeature as Vacuum
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    label_registry as lr,
)
from homeassistant.helpers.entity import entity_sources
from homeassistant.util.hass_dict import HassKey

from .const import CONF_ASK_ENTITIES, CONF_NEVER_ENTITIES, CONF_RUN_ENTITIES, DOMAIN
from .script_contents import entities_of_script
from .words import words


class Risk(StrEnum):
    """How an entity behaves."""

    RUNS = "runs"
    ASKS = "asks"
    NEVER = "never"


# From the most careful to the least.
_BY_CAUTION = (Risk.NEVER, Risk.ASKS, Risk.RUNS)
# The entities chosen in the options, entity_id -> behaviour.
CHOSEN: HassKey[dict[str, Risk]] = HassKey(f"{DOMAIN}_chosen")
CHOICES = {
    CONF_RUN_ENTITIES: Risk.RUNS,
    CONF_ASK_ENTITIES: Risk.ASKS,
    CONF_NEVER_ENTITIES: Risk.NEVER,
}


@dataclass(frozen=True, slots=True)
class Action:
    """One entry of the closed list: which action, with which value, and how it is seen to have worked."""

    service: str
    # Key of the sentence that announces it.
    phrase: str
    # Bit of supported_features it needs; 0 = always possible.
    feature: int = 0
    # Required value, and its name in the service.
    value: str | None = None
    field: str | None = None
    optional: tuple[str, ...] = ()
    # Attribute with the possible choices.
    choices: str | None = None
    # States that mean "done"; or those that mean "not yet".
    states: tuple[str, ...] = ()
    not_states: tuple[str, ...] = ()
    # Where the value is read back; when missing and it is a choice, it is the state itself.
    attribute: str | None = None
    fixed: tuple[tuple[str, bool], ...] = ()
    # Repeating it changes the result: once per message.
    once: bool = False


_TURN_ON = Action("turn_on", "do_turn_on", states=("on",))
_TURN_OFF = Action("turn_off", "do_turn_off", states=("off",))
# "toggle" is decided by looking at the state: it becomes turn_on or turn_off.
_TOGGLE = Action("toggle", "do_turn_on", once=True)
_SWITCH = {"turn_on": _TURN_ON, "turn_off": _TURN_OFF, "toggle": _TOGGLE}
_PRESS = {"press": Action("press", "do_press", once=True)}
_SELECT = {"select": Action("select_option", "do_set", value="option", field="option", choices="options")}
_SET = {"set": Action("set_value", "do_set", value="number", field="value")}
_OFF_STATES = ("off", "standby")

ACTIONS: dict[str, dict[str, Action]] = {
    "light": _SWITCH
    | {"turn_on": Action("turn_on", "do_turn_on", optional=("brightness", "color"), states=("on",))},
    "switch": _SWITCH,
    "input_boolean": _SWITCH,
    "cover": {
        "open": Action("open_cover", "do_open", Cover.OPEN, states=("open",)),
        "close": Action("close_cover", "do_close", Cover.CLOSE, states=("closed",)),
        "stop": Action("stop_cover", "do_stop", Cover.STOP),
        "position": Action(
            "set_cover_position", "do_position", Cover.SET_POSITION,
            value="percent", field="position", attribute="current_position",
        ),
    },
    "lock": {
        "lock": Action("lock", "do_lock", states=("locked",)),
        "unlock": Action("unlock", "do_unlock", states=("unlocked", "open")),
        "open": Action("open", "do_open", Lock.OPEN, once=True),
    },
    "climate": {
        "turn_on": Action("turn_on", "do_turn_on", Climate.TURN_ON, not_states=_OFF_STATES),
        "turn_off": Action("turn_off", "do_turn_off", Climate.TURN_OFF, states=("off",)),
        "temperature": Action(
            "set_temperature", "do_temperature", Climate.TARGET_TEMPERATURE,
            value="temperature", field="temperature", attribute="temperature",
        ),
        "mode": Action("set_hvac_mode", "do_set", value="option", field="hvac_mode", choices="hvac_modes"),
        "preset": Action(
            "set_preset_mode", "do_set", Climate.PRESET_MODE, value="option", field="preset_mode",
            choices="preset_modes", attribute="preset_mode",
        ),
        "fan_mode": Action(
            "set_fan_mode", "do_fan_mode", Climate.FAN_MODE, value="option", field="fan_mode",
            choices="fan_modes", attribute="fan_mode",
        ),
    },
    "media_player": {
        "turn_on": Action("turn_on", "do_turn_on", Media.TURN_ON, not_states=_OFF_STATES),
        "turn_off": Action("turn_off", "do_turn_off", Media.TURN_OFF, states=_OFF_STATES),
        "play": Action("media_play", "do_start", Media.PLAY, states=("playing",)),
        "pause": Action("media_pause", "do_pause", Media.PAUSE, states=("paused",)),
        "stop": Action("media_stop", "do_stop", Media.STOP),
        "next": Action("media_next_track", "do_next", Media.NEXT_TRACK, once=True),
        "previous": Action("media_previous_track", "do_previous", Media.PREVIOUS_TRACK, once=True),
        "volume": Action(
            "volume_set", "do_volume", Media.VOLUME_SET, value="percent", field="volume_level",
            attribute="volume_level",
        ),
        "mute": Action(
            "volume_mute", "do_mute", Media.VOLUME_MUTE, fixed=(("is_volume_muted", True),),
            attribute="is_volume_muted",
        ),
        "unmute": Action(
            "volume_mute", "do_unmute", Media.VOLUME_MUTE, fixed=(("is_volume_muted", False),),
            attribute="is_volume_muted",
        ),
        "source": Action(
            "select_source", "do_set", Media.SELECT_SOURCE, value="option", field="source",
            choices="source_list", attribute="source",
        ),
    },
    "vacuum": {
        "start": Action("start", "do_start", Vacuum.START, states=("cleaning",)),
        "pause": Action("pause", "do_pause", Vacuum.PAUSE, states=("paused",)),
        "stop": Action("stop", "do_stop", Vacuum.STOP, states=("idle", "paused", "docked")),
        "return_to_base": Action(
            "return_to_base", "do_return_to_base", Vacuum.RETURN_HOME, states=("returning", "docked")
        ),
        "fan_speed": Action(
            "set_fan_speed", "do_suction", Vacuum.FAN_SPEED, value="option", field="fan_speed",
            choices="fan_speed_list", attribute="fan_speed",
        ),
    },
    "fan": {
        "turn_on": Action("turn_on", "do_turn_on", Fan.TURN_ON, states=("on",)),
        "turn_off": Action("turn_off", "do_turn_off", Fan.TURN_OFF, states=("off",)),
        "toggle": _TOGGLE,
        "speed": Action(
            "set_percentage", "do_speed", Fan.SET_SPEED, value="percent", field="percentage",
            attribute="percentage",
        ),
        "preset": Action(
            "set_preset_mode", "do_set", Fan.PRESET_MODE, value="option", field="preset_mode",
            choices="preset_modes", attribute="preset_mode",
        ),
    },
    "button": _PRESS,
    "input_button": _PRESS,
    "alarm_control_panel": {
        "arm_away": Action("alarm_arm_away", "do_arm_away", Alarm.ARM_AWAY, states=("armed_away", "arming")),
        "arm_home": Action("alarm_arm_home", "do_arm_home", Alarm.ARM_HOME, states=("armed_home", "arming")),
        "arm_night": Action("alarm_arm_night", "do_arm_night", Alarm.ARM_NIGHT, states=("armed_night", "arming")),
        "disarm": Action("alarm_disarm", "do_disarm", states=("disarmed",)),
    },
    # The state does not tell whether a camera is off: the answer can only be "command sent".
    "camera": {
        "turn_on": Action("turn_on", "do_turn_on", Camera.ON_OFF),
        "turn_off": Action("turn_off", "do_turn_off", Camera.ON_OFF),
    },
    "scene": {"activate": Action("turn_on", "do_activate", once=True)},
    "script": {"start": Action("turn_on", "do_start", once=True)},
    "select": _SELECT,
    "input_select": _SELECT,
    "number": _SET,
    "input_number": _SET,
}  # fmt: skip
# Only a speaker controls these, if they are exposed to it; the chat does not.
VOICE_ONLY = frozenset({"alarm_control_panel", "camera"})
# A relay that gives the motor a pulse: turning it on twice opens and closes again, turning it off does nothing.
PULSE = {
    name: Action("turn_on", phrase, once=True)
    for name, phrase in (("open", "do_pulse_open"), ("close", "do_pulse_close"), ("press", "do_pulse"))
}
ACTION_NAMES = sorted({name for actions in ACTIONS.values() for name in actions})
# Never pressed or activated: their state is "unknown", but they work.
STATELESS = frozenset({"button", "input_button", "scene"})

# --- Words in names -------------------------------------------------------
# Lights can be recognised in English and Italian only: a wrong guess here would skip a confirmation. The words that call for
# caution come in more languages. Without accents, because names are compared without.

_LIGHTS = frozenset(
    "luce luci lampada lampade lampadario lampadari lampadina lampadine lampione lampioni faretto faretti "
    "plafoniera plafoniere applique abatjour illuminazione".split()
)
_ENGLISH_LIGHTS = frozenset(["light", "lights", "lamp", "lamps"])
# With one of these, in the name or in the identifier, it always asks: a "light meter" and a "heat lamp" are not lights.
_APPLIANCES = frozenset(
    # English
    "server servers nas router modem network rack ups pc computer wallbox charge charger charging homelink inverter battery"
    " energy electricity meter breaker mains plug socket outlet thermostat boiler heater heaters heating heat radiator"
    " furnace stove oven microwave kettle iron cooker hob washer dryer dishwasher aquarium terrarium incubator"
    " pump well pool sauna gas water valve sprinkler irrigation motor engine cam detect detections motion recordings"
    " snapshots alerts review alarm siren lock fridge refrigerator freezer printer timelapse shutter shutters blind blinds"
    " infrared pilot fireplace fireplaces burner grill bbq barbecue uv uvc germicidal brooder reptile curtain curtains"
    " awning awnings conditioner tank ir ultraviolet warming warmer basking tanning sun curing sterilizer sterilizing"
    " steriliser sterilising candle candles pumps valves radiators boilers motors locks"
    # Italian
    " rete colonnina ricarica batteria corrente energia elettrica elettricita contatore contatori contattore salvavita"
    " differenziale generale quadro presa prese termostato termostati caldaia caldaie stufa stufe stufetta stufette"
    " riscaldamento riscaldante riscaldanti riscaldatore radiatore termosifone termoventilatore termoarredi scaldabagno"
    " scaldasalviette scaldino scalda infrarossi infrarossa condizionatore climatizzatore pompa pompe pozzo cisterna"
    " piscina acqua valvola valvole elettrovalvola irrigazione motore motori forno microonde induzione bollitore ferro"
    " piastra lavatrice asciugatrice lavastoviglie incubatrice terrario acquario telecamera telecamere allarme antifurto"
    " sirena serratura frigo frigorifero frigoriferi congelatore stampante stampanti tapparella tapparelle crepuscolare"
    " configurato camino caminetto bruciatore griglia tenda tende ultravioletti ultravioletta termica abbronzante candela"
    " candele"
    # German
    " netzwerk rechner ladestation laden batterie strom energie zahler sicherung steckdose steckdosen thermostat heizung"
    " heizkorper heizlufter heizstab kessel ofen herd backofen mikrowelle wasserkocher bugeleisen waschmaschine trockner"
    " geschirrspuler pumpe brunnen wasser ventil bewasserung kamera bewegung alarmanlage sirene schloss kuhlschrank"
    " gefrierschrank gefriertruhe drucker rollladen rolladen jalousie"
    " kamin markise vorhang klimaanlage warmelampe rotlichtlampe"
    # French
    " serveur reseau ordinateur recharge batterie courant energie electricite compteur disjoncteur prise prises chaudiere"
    " chauffage chauffe radiateur poele bouilloire plaque pompe puits piscine eau vanne arrosage moteur camera cameras"
    " mouvement alarme sirene serrure refrigerateur congelateur imprimante volet volets"
    " infrarouge cheminee rideau rideaux climatiseur"
    # Spanish and Portuguese
    " servidor red ordenador computador cargador carregador bateria corriente contador medidor enchufe enchufes tomada"
    " tomadas termostato caldera caldeira calefaccion calefactor aquecedor aquecimento estufa horno lavadora secadora"
    " lavavajillas bomba pozo poco agua valvula riego rega camara movimiento movimento alarma cerradura fechadura nevera"
    " congelador impresora impressora persiana persianas"
    " infrarrojo infrarrojos infravermelho chimenea lareira toldo cortina cortinas"
    # Dutch
    " netwerk laadpaal lader stroom stopcontact verwarming ketel kachel fornuis magnetron waterkoker wasmachine droger"
    " vaatwasser pomp zwembad kraan beweging slot koelkast vriezer rolluik rolluiken"
    " infrarood haard gordijn gordijnen zonwering airco warmtelamp".split()
)
# Not for media players: "Fire TV" is only a television.
_FIRE = frozenset({"fire", "firepit"})
# German and Dutch join words together: what counts is how they end. Not every "tor" is a gate (projector, Ventilator) and not
# every "tur" is a door (Temperatur, Kultur).
_JOINED_GATE = re.compile(r"\w{3,}(?:(?<![aioucpk])tor|(?<![aioucpkt])tore)|\w+poort(?:en)?")
_JOINED_DOOR = re.compile(r"\w+(?:(?<![axk])(?<!kul)tur(?:en)?|tuer(?:en)?|deur(?:en)?|schloss|slot)")
_JOINED_APPLIANCE = re.compile(
    r"(?:heiz|infrar)\w+"
    r"|\w+(?:heizung|verwarming|pumpen?|pomp|ofen|kessel|ketel|kachel|haard|kamin|boiler|herd|motor|ventil|kraan|steckdosen?"
    r"|stopcontact|schloss|slot|alarm|alarmanlage|klimaanlage|kamera|camera|drucker|printer|rolll?aden|jalousien?|markise"
    r"|vorhang|gordijn(?:en)?|rolluik(?:en)?|maschine)"
)
_GATES = frozenset(
    "gate gates cancello cancelli cancelletto bascula basculante basculanti portone portoni serranda serrande tor "
    "hoftor garagentor kipptor parktor einfahrtstor portail portails portillon porton portones cancela portao portoes poort".split()
)
# A light can be next to these: what counts is which word rules the name.
_PLACES = _GATES | frozenset(
    "door doors garage box porta porte tur turen hausture haustur porte portes puerta puertas portas deur deuren".split()
)
_LOCKS = frozenset(
    "lock unlock unlatch nuki serratura serrature portone schloss turschloss serrure cerradura fechadura slot".split()
)
_DOORS = _LOCKS | frozenset(["door", "porta", "porte", "tur", "haustur", "puerta", "deur", "voordeur"])
_CHILDREN = frozenset({"child", "bambini"})
_CAMERAS = frozenset(
    "cam camera cameras telecamera telecamere kamera camara detect detections motion recordings snapshots alerts "
    "review".split()
)
_HEATING = frozenset(
    "thermostat boiler heater heating stove furnace termostato stufa caldaia termoarredi heizung kessel ofen "
    "chaudiere chauffage radiateur caldera calefaccion estufa caldeira aquecimento verwarming ketel kachel".split()
)
_PRINTERS = frozenset(["printer", "stampante", "stampanti", "drucker", "imprimante", "impresora", "impressora"])
_COMPUTERS = frozenset(["pc", "computer", "rechner", "ordinateur", "ordenador", "computador"])
_NETWORK = frozenset(["server", "servers", "nas", "router", "modem", "serveur", "servidor"])
_RESTARTS = frozenset(["reboot", "restart", "riavvia", "neustart", "redemarrer", "reiniciar", "herstarten"])
_CHARGERS = frozenset(
    "wallbox charge charger charging colonnina ricarica ladestation recharge cargador carregador laadpaal".split()
)
_CARS = frozenset(["car", "vehicle", "trunk", "frunk", "tailgate", "bagagliaio", "kofferraum", "coffre", "maletero"])
# Filler around the name of a relay.
_RELAY_WORDS = frozenset(["open", "apri", "relay", "rele", "relais", "switch", "shelly", "sonoff"])
# In these languages the last word rules: a "driveway gate" is a gate.
_GATES_AT_THE_END = frozenset({"gate", "gates", "tor", "poort"})
# Things that only have to do with a gate: "sunset gate" is a light sensor.
_NOT_THE_GATE = frozenset(
    "sunset sunrise dusk dawn twilight night sensor timer schedule automation mode notification dammerung schemer".split()
)
# Behind these there can be any action, which cannot be seen from here.
_OPAQUE_PLATFORMS = frozenset({"template", "universal"})
_LABELS = {
    ("assistant", "never"): Risk.NEVER,
    ("assistant", "ask"): Risk.ASKS,
    ("assistant", "no", "confirmation"): Risk.RUNS,
}
SPEAKER_DOMAIN = "h_buddy"


def _names(state: State) -> tuple[list[str], list[str]]:
    return words(state.object_id), words(state.name)


def _all_words(state: State) -> set[str]:
    return {word for name in _names(state) for word in name}


def _is_gate(word: str) -> bool:
    return word in _GATES or _JOINED_GATE.fullmatch(word) is not None


def _is_place(word: str) -> bool:
    return word in _PLACES or _is_gate(word) or _JOINED_DOOR.fullmatch(word) is not None


def _names_appliance(state: State) -> bool:
    names = _all_words(state)
    return (
        bool(_APPLIANCES & names)
        or (state.domain != "media_player" and bool(_FIRE & names))
        or any(_JOINED_APPLIANCE.fullmatch(word) for word in names)
    )


def _means_light(name: list[str]) -> bool | None:
    """In Italian "lampione cancello" is a light and "cancello luce" is not; in English the last word rules. None: no clue."""
    places = [i for i, w in enumerate(name) if _is_place(w)]
    italian = [i for i, w in enumerate(name) if w in _LIGHTS]
    english = [i for i, w in enumerate(name) if w in _ENGLISH_LIGHTS]
    if not italian and not english:
        return False if places else None
    if not places:
        return True
    return bool(italian and italian[0] < places[0]) or bool(english and english[-1] > places[-1])


def _light_switch(state: State) -> bool:
    """A switch that surely is a light: its shown name says so, and its identifier does not deny it."""
    if _names_appliance(state):
        return False
    identifier, name = _names(state)
    return _means_light(name) is True and _means_light(identifier) is not False


def _harmless(state: State) -> bool:
    """The few things that run at once. The type alone is not enough: a gate can appear as a light."""
    if state.domain == "switch":
        return _light_switch(state)
    if _names_appliance(state):
        return False
    if state.domain == "light":
        return False not in {_means_light(name) for name in _names(state)}
    return state.domain in ("media_player", "vacuum", "fan") and not any(map(_is_gate, _all_words(state)))


def is_pulse(state: State) -> bool:
    """A gate or a garage door behind a relay: the name starts with it, or ends with it where the last word rules."""
    if state.domain not in ("switch", "light") or (_LIGHTS | _ENGLISH_LIGHTS) & _all_words(state):
        return False
    name = [w for w in words(state.name) if not w.isdigit() and w not in _RELAY_WORDS]
    if not name:
        return False
    ends = name[-1] in _GATES_AT_THE_END or _JOINED_GATE.fullmatch(name[-1]) is not None
    return _is_gate(name[0]) or (ends and not _NOT_THE_GATE & set(name))


# --- Groups, scenes and scripts --------------------------------------------


def _members(hass: HomeAssistant, state: State) -> set[str]:
    """The entities this one moves: of a group, a scene, a script or a switch shown as something else."""
    registry = er.async_get(hass)
    if state.domain == "script":
        return entities_of_script(hass, state.entity_id)
    members = set()
    # The groups made in Home Assistant use the first, those of MQTT, Zigbee, Hue and WLED the second.
    for attribute in ("entity_id", "group_entities"):
        inside = state.attributes.get(attribute)
        if isinstance(inside, (list, tuple, set, frozenset)):
            members |= {e for e in inside if isinstance(e, str)}
    entry = registry.async_get(state.entity_id)
    if entry is not None and entry.platform == "switch_as_x":
        origin = hass.config_entries.async_get_entry(entry.config_entry_id or "")
        real = origin and er.async_resolve_entity_id(registry, origin.options.get("entity_id", ""))
        # When it cannot be found, an entity that does not exist is enough to ask.
        members.add(real or "switch.unknown")
    return members


def contents(hass: HomeAssistant, state: State) -> dict[str, State | None]:
    """All the members, those of groups inside groups too; None for a member that does not exist."""
    found: dict[str, State | None] = {}
    queue = [state]
    while queue:
        for entity_id in _members(hass, queue.pop()) - {state.entity_id, *found}:
            found[entity_id] = member = hass.states.get(entity_id)
            if member is not None:
                queue.append(member)
    return found


def _is_door(state: State) -> bool:
    """Locks and the front door: nothing takes their confirmation away, not even a label."""
    if state.domain == "lock":
        return True
    if state.domain not in ("button", "input_button", "switch", "scene", "script") or (
        state.domain == "switch" and _light_switch(state)
    ):
        return False
    names = _all_words(state)
    door = bool(_DOORS & names) or any(_JOINED_DOOR.fullmatch(word) for word in names)
    return door and not _CHILDREN & names


def _chosen(hass: HomeAssistant, entity_id: str) -> Risk | None:
    """The most careful of the household's choices for this entity: options and labels."""
    found = {hass.data.get(CHOSEN, {}).get(entity_id)}
    entry = er.async_get(hass).async_get(entity_id)
    if entry is not None and entry.labels:
        registry = lr.async_get(hass)
        found |= {
            _LABELS.get(tuple(words(label.name)))
            for label_id in entry.labels
            if (label := registry.async_get_label(label_id)) is not None
        }
    return next((r for r in _BY_CAUTION if r in found), None)


def _platform(hass: HomeAssistant, entity_id: str) -> str | None:
    if entry := er.async_get(hass).async_get(entity_id):
        return entry.platform
    return entity_sources(hass).get(entity_id, {}).get("domain")


def _of_speaker(hass: HomeAssistant, entity_id: str, mqtt_key: str) -> bool:
    """An entity of an H-Buddy: of its integration, or the one with this key that the same board announces through MQTT."""
    if (entry := er.async_get(hass).async_get(entity_id)) is None:
        return False
    if entry.platform == SPEAKER_DOMAIN:
        return True  # it has a single entity to control for each domain
    devices = dr.async_get(hass)
    own = devices.async_get(entry.device_id) if entry.device_id else None
    if own is None or not entry.unique_id.endswith(f"_{mqtt_key}"):
        return False
    return any(
        d.connections & own.connections and any(i[0] == SPEAKER_DOMAIN for i in d.identifiers) for d in devices.devices
    )


def is_microphones(hass: HomeAssistant, entity_id: str) -> bool:
    """The "Microphones" switch of an H-Buddy: what can be done with it depends on the action, see `commands.py`."""
    return entity_id.startswith("switch.") and _of_speaker(hass, entity_id, "microphones")


def reopens_microphones(hass: HomeAssistant, state: State, action: str) -> bool:
    """Whether the action can make an H-Buddy listen again, by itself or through what it moves."""
    return action != "turn_off" and any(is_microphones(hass, e) for e in (state.entity_id, *contents(hass, state)))


def _own(hass: HomeAssistant, state: State, aloud: bool = False) -> Risk:
    """How the entity behaves by itself, whatever it contains."""
    if state.domain not in ACTIONS or (state.domain in VOICE_ONLY and not aloud):
        return Risk.NEVER
    if state.domain == "button" and _of_speaker(hass, state.entity_id, "button"):
        return Risk.NEVER  # the assistant would call itself
    chosen = _chosen(hass, state.entity_id)
    if chosen is Risk.NEVER:
        return chosen
    # Not everything a script does can be known: there "no confirmation" has no effect.
    if _is_door(state) or state.domain == "script" or is_microphones(hass, state.entity_id):
        return Risk.ASKS
    return chosen or (Risk.RUNS if _harmless(state) else Risk.ASKS)


def _worst(risks: Iterable[Risk]) -> Risk:
    risks = set(risks)
    return next(r for r in _BY_CAUTION if r in risks)


def risk(hass: HomeAssistant, state: State) -> Risk:
    """Runs at once, asks, or cannot be controlled. A group is as careful as its most delicate member."""
    own = _own(hass, state)
    inside = contents(hass, state)
    if own is Risk.NEVER or not inside:
        return own
    if any(_chosen(hass, e) is Risk.NEVER for e in inside):
        return Risk.NEVER
    # The label on the container does not cover these.
    if any(
        e.startswith(("lock.", "script.")) or is_microphones(hass, e) or (s is not None and _is_door(s))
        for e, s in inside.items()
    ):
        own = Risk.ASKS
    if state.domain == "scene":
        return own
    if state.domain == "script":
        # A script can also name a sensor or an automation: that does not close it, it always asks anyway.
        members = {_own(hass, s) for s in inside.values() if s is not None and s.domain in ACTIONS}
        return _worst({own, *members})
    members = {_own(hass, s) if s is not None else Risk.ASKS for s in inside.values()}
    if Risk.NEVER in members:
        return Risk.NEVER
    if own is Risk.RUNS and _chosen(hass, state.entity_id) is Risk.RUNS:
        # Whoever chose for the group has decided for its members, except those marked "ask".
        members = {_chosen(hass, e) for e in inside}
    return Risk.ASKS if Risk.ASKS in members else own


def _member_aloud(hass: HomeAssistant, entity_id: str, state: State | None) -> Risk:
    chosen = _chosen(hass, entity_id)
    if chosen is Risk.NEVER:
        return chosen
    # A script can also name a sensor or an automation: what it does with it is not known.
    if state is None or state.domain not in ACTIONS:
        return Risk.ASKS
    own = _own(hass, state, aloud=True)
    if own is Risk.RUNS and chosen is None and _platform(hass, entity_id) in _OPAQUE_PLATFORMS:
        return Risk.ASKS
    return own


def risk_aloud(hass: HomeAssistant, state: State) -> Risk:
    """For a speaker: the rules of the chat, but what contains other things counts as its riskiest action.

    The label on a group or a scene does not cover the members, and when the contents are not known it asks.
    """
    own = _member_aloud(hass, state.entity_id, state) if state.domain in ACTIONS else Risk.NEVER
    if own is Risk.NEVER:
        return own
    inside = contents(hass, state)
    if any(is_microphones(hass, e) for e in inside):
        return Risk.NEVER  # it could turn them on again, and from here that cannot be seen
    members = {_member_aloud(hass, e, s) for e, s in inside.items()}
    if state.domain == "scene":
        if members and _chosen(hass, state.entity_id) is None and not _is_door(state):
            own = Risk.RUNS
        members = members or {Risk.ASKS}
    return _worst({own, *members})


def is_light_or_music(hass: HomeAssistant, state: State | None) -> bool:
    """A light or a player recognised as such, with everything it moves: a label is not enough here."""
    return state is not None and all(
        s is not None
        and s.domain in ("light", "media_player", "switch")
        and _harmless(s)
        and _platform(hass, s.entity_id) not in _OPAQUE_PLATFORMS
        for s in (state, *contents(hass, state).values())
    )


def is_empty_scene(hass: HomeAssistant, state: State) -> bool:
    """A scene left without devices: activating it would do nothing."""
    inside = _members(hass, state) if state.domain == "scene" else ()
    return bool(inside) and all(hass.states.get(entity_id) is None for entity_id in inside)


def delicate(hass: HomeAssistant, state: State) -> list[State]:
    """Locks, doors, gates, covers, alarms and cameras that move together with this entity."""
    return [
        s
        for s in contents(hass, state).values()
        if s is not None and (_is_door(s) or is_pulse(s) or s.domain == "cover" or s.domain in VOICE_ONLY)
    ]


def actions(state: State) -> dict[str, Action]:
    """What this entity can do right now."""
    if is_pulse(state):
        return PULSE
    features = state.attributes.get("supported_features") or 0
    return {
        name: action
        for name, action in ACTIONS.get(state.domain, {}).items()
        if features & action.feature == action.feature and (action.choices is None or state.attributes.get(action.choices))
    }


def allowed_actions(hass: HomeAssistant, user: User, state: State, behaviour: Callable[[State], Risk]) -> list[str]:
    """What the model may propose to this person for this entity."""
    if (
        state.state == "unavailable"
        or not user.permissions.check_entity(state.entity_id, POLICY_CONTROL)
        or behaviour(state) is Risk.NEVER
        or is_empty_scene(hass, state)
    ):
        return []
    return list(actions(state))


def warning(state: State, action: str) -> str | None:
    """Key of the consequence to tell first, for the serious things.

    None of those sentences contains the word that confirms: read aloud, the microphone could take it for the answer.
    """
    names = _all_words(state)
    if state.domain == "alarm_control_panel":
        return "warn_alarm_off" if action == "disarm" else None
    restarts = state.domain == "button" and (state.attributes.get("device_class") == "restart" or bool(_RESTARTS & names))
    turns_off = action == "turn_off" or restarts
    if turns_off and _NETWORK & names:
        return "warn_network_off"
    if turns_off and _COMPUTERS & names:
        return "warn_computer_off"
    if restarts:
        return "warn_restart"
    if is_pulse(state) or "homelink" in names or (state.domain == "scene" and any(map(_is_gate, names))):
        return "warn_gate"
    if "keyless" in names:
        return "warn_keyless"
    if state.domain in ("cover", "lock") and _CARS & names and action in ("open", "unlock"):
        closes = state.domain != "cover" or "close" in actions(state)
        return "warn_car_open" if closes else "warn_car_open_for_good"
    if (action == "open" and state.domain == "lock") or "unlatch" in names:
        return "warn_door_opens"
    if action == "unlock" or "unlock" in names or {"lock", "go"} <= names:
        return "warn_door_unlocked"
    if turns_off and (_CAMERAS & names or state.domain == "camera"):
        return "warn_camera_off"
    if state.domain in ("switch", "climate", "number") and _HEATING & names:
        return "warn_heating"
    if turns_off and state.domain == "switch" and _CHARGERS & names:
        return "warn_charging_stops"
    if _PRINTERS & names and action != "turn_on":
        return "warn_printing"
    return None
