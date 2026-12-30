"""Commands to the home: checks, confirmation and execution as the real Home Assistant user.

The model only proposes. A risky command stays here until the person presses the button or answers with a yes; it counts once
and nobody can change it in the meantime.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import json
import logging
import secrets
from typing import Any, Protocol

import voluptuous as vol

from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.core import Context, Event, HomeAssistant, State, callback
from homeassistant.exceptions import ServiceNotFound, ServiceValidationError, Unauthorized
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from .const import DOMAIN
from .home_data import DataError
from .phrases import confirms_itself, says_yes, says_yes_aloud
from .privacy import HIDDEN, clean, private_entity
from .risk import (
    ACTION_NAMES,
    ACTIONS,
    STATELESS,
    Action,
    Risk,
    actions,
    delicate,
    is_empty_scene,
    is_light_or_music,
    is_microphones,
    is_pulse,
    reopens_microphones,
    risk,
    warning,
)
from .texts import Texts
from .voice_profile import Profile
from .words import plain

_LOGGER = logging.getLogger(__name__)

CONTROL, RUN_CONFIRMED = "control_home", "run_confirmed"
OPERATIONS = frozenset({CONTROL, RUN_CONFIRMED})
EXPIRES_IN = 120
# The server waits for 20 seconds: the sum of these two has to fit.
CALL_TIMEOUT = 10
STATE_TIMEOUT = 3
# Two people opening the gate together would close it again.
PULSE_PAUSE = 5
MAX_COMMANDS = 20
FORGET_AFTER = 3600

COLORS: dict[str, tuple[int, int, int] | int] = {
    "red": (255, 0, 0),
    "orange": (255, 120, 0),
    "yellow": (255, 210, 0),
    "green": (0, 255, 0),
    "light_blue": (0, 190, 255),
    "blue": (0, 0, 255),
    "purple": (150, 0, 255),
    "pink": (255, 90, 170),
    # Temperature of the white, in kelvin.
    "white": 4000,
    "warm_white": 2700,
    "cool_white": 6000,
}
_WITH_COLOR = frozenset({"hs", "xy", "rgb", "rgbw", "rgbww"})


def _number(value: Any) -> float:
    if type(value) not in (int, float):
        raise vol.Invalid("a number is needed")
    return value


_SCHEMA = vol.Schema(
    {
        vol.Required("commands"): vol.All(
            [
                vol.Schema(
                    {
                        vol.Required("entity"): vol.All(str, vol.Length(max=255), vol.Lower),
                        vol.Required("action"): vol.In(ACTION_NAMES),
                        vol.Optional("values", default=dict): vol.Schema(
                            {
                                vol.Optional("brightness"): vol.All(_number, vol.Range(1, 100)),
                                vol.Optional("percent"): vol.All(_number, vol.Range(0, 100)),
                                vol.Optional("color"): vol.In(list(COLORS)),
                                # In the unit of Home Assistant: the entity tells which values it accepts.
                                vol.Optional("temperature"): _number,
                                vol.Optional("number"): _number,
                                vol.Optional("option"): vol.All(str, vol.Length(min=1, max=255)),
                            }
                        ),
                    }
                )
            ],
            vol.Length(min=1, max=MAX_COMMANDS),
        ),
        # Whoever does not say it is treated as if they had read text written by others.
        vol.Optional("outside_content", default=True): bool,
    }
)
_CONFIRMED_SCHEMA = vol.Schema({vol.Required("id"): vol.All(str, vol.Match(r"^[0-9a-f]{32}\Z"))})


def _name(state: State) -> str:
    """The shown name; "Gate Gate" becomes "Gate"."""
    parts = clean(state.name).split()
    half = len(parts) // 2
    if half and parts[:half] == parts[half:]:
        parts = parts[:half]
    return " ".join(parts)[:80]


def _unique_name(hass: HomeAssistant, state: State) -> str:
    """Whoever confirms must understand which device it is: when the name is not enough, more is added."""
    name = _name(state)
    same = any(other.entity_id != state.entity_id and _name(other) == name for other in hass.states.async_all(list(ACTIONS)))
    if HIDDEN not in name and name and not same:
        return name
    entry = er.async_get(hass).async_get(state.entity_id)
    device = dr.async_get(hass).async_get(entry.device_id) if entry and entry.device_id else None
    area_id = (entry and entry.area_id) or (device and device.area_id)
    area = ar.async_get(hass).async_get_area(area_id) if area_id else None
    more = ", ".join([*([clean(area.name)] if area else []), state.object_id.replace("_", " ")])
    return more if HIDDEN in name or not name else f"{name} ({more})"


def _in_words(texts: Texts, value: Any) -> str:
    if isinstance(value, (int, float)):
        return texts.number(value)
    return texts.state(value) or clean(str(value))


@dataclass(frozen=True, slots=True)
class Command:
    """An action already checked: exactly what will be sent."""

    entity_id: str
    action: str
    values: dict[str, Any]
    name: str
    rule: Action
    data: dict[str, Any]
    expected: Any
    phrase: str
    warning: str | None
    asks: bool
    # The same command twice in the same message is a mistake of the model.
    key: str


class Turn(Protocol):
    """What is needed of a turn of the conversation."""

    user: User
    conversation: str
    texts: Texts
    # The message brings photos or documents: the server does not have to be trusted to know it.
    has_attachments: bool
    # Commands already sent for this message.
    sent: set[str]
    # Only for a speaker: its limits, different for every conversation.
    profile: Profile | None

    def inject(self, event: str, data: dict[str, Any] | Callable[[], dict[str, Any] | None]) -> None:
        """Add an event to what the browser receives."""


@dataclass(eq=False, slots=True)
class Pending:
    """A command that waits for a yes. Its state only goes forward: open, running, then how it ended."""

    commands: list[Command]
    question: str
    warning: str | None
    expires: float
    # Who can confirm: only the same conversation of the speaker, or the chat (None).
    profile: Profile | None = None
    id: str = field(default_factory=lambda: secrets.token_hex(16))
    state: str = "open"
    text: str = ""
    # The turn whose message was a yes, and until when it counts.
    authorized: Turn | None = None
    authorized_until: float = 0


class Commands:
    """Runs the commands and keeps those that wait: one for each person and conversation."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Nothing waits after a restart."""
        self._hass = hass
        self._pending: dict[tuple[str, str], Pending] = {}
        self._pulses: dict[str, float] = {}

    # --- From the model ---------------------------------------------------

    async def async_run(self, turn: Turn, operation: str, arguments: Any) -> dict[str, Any]:
        """One of the two operations. DataError means that nothing was sent."""
        try:
            valid = (_SCHEMA if operation == CONTROL else _CONFIRMED_SCHEMA)(arguments)
        except vol.Invalid as err:
            raise DataError("Invalid command: nothing was done.") from err
        if operation == CONTROL:
            return await self._async_control(turn, **valid)
        return await self._async_run_confirmed(turn, valid["id"])

    async def _async_control(self, turn: Turn, commands: list[dict[str, Any]], outside_content: bool) -> dict[str, Any]:
        outside_content = outside_content or turn.has_attachments
        if len({c["entity"] for c in commands}) < len(commands):
            raise DataError("Each device only once per call: nothing was done.")
        ready: list[Command] = []
        rejected: list[dict[str, str]] = []
        for asked in commands:
            try:
                command = self._resolve(turn.texts, turn.user, **asked, profile=turn.profile)
                if command.key in turn.sent:
                    raise DataError(turn.texts("cmd_already_sent", name=command.name))
                ready.append(command)
            except DataError as err:
                rejected.append(_result(asked["entity"], "rejected", str(err)))
        if not ready:
            raise DataError(" ".join(r["text"] for r in rejected))
        if outside_content and turn.profile is not None:
            # Aloud, after text written by others, only lights and music still run at once.
            outside_content = not all(is_light_or_music(self._hass, self._hass.states.get(c.entity_id)) for c in ready)
        if outside_content or any(c.asks for c in ready):
            return self._suspend(turn, ready, rejected, outside_content)
        return await self._async_send(turn.texts, turn.user, ready, turn.sent, rejected)

    async def _async_run_confirmed(self, turn: Turn, identifier: str) -> dict[str, Any]:
        pending = self._pending.get(self._key(turn))
        if pending is None or pending.id != identifier:
            raise DataError(
                "This command is not waiting any more and it was not run now. If the person still wants it, call"
                " control_home again."
            )
        if pending.state != "open":
            raise DataError(f"The person has already answered: {pending.text or 'it is running.'} Do not repeat it.")
        if pending.authorized is not turn:
            raise DataError(
                "The yes of the person is missing, and it has to come with a new message: write the question and stop."
            )
        if self._hass.loop.time() > pending.authorized_until:
            raise DataError("The confirmation has expired: nothing was done.")
        result = await self._async_consume(turn.texts, pending, turn.user, turn.sent)
        turn.inject("confirmation_closed", _closed(pending))
        self._remove(turn, pending)
        return result

    # --- From the person --------------------------------------------------

    @callback
    def message(self, turn: Turn, text: str) -> dict[str, Any] | None:
        """A new message decides about the command that waits. Returns the note for the server."""
        pending = self._pending.get(self._key(turn))
        if pending is None:
            return None
        note = {"id": pending.id, "question": pending.question}
        if pending.state == "open":
            aloud = turn.profile is not None
            yes = says_yes_aloud(text, turn.texts.language) if aloud else says_yes(text)
            if self._hass.loop.time() > pending.expires:
                pending.state, pending.text = "expired", turn.texts("confirm_expired")
            elif yes and not turn.has_attachments and pending.profile is turn.profile:
                pending.authorized = turn
                pending.authorized_until = self._hass.loop.time() + EXPIRES_IN
                return {**note, "result": "confirmed"}
            else:
                pending.state, pending.text = "cancelled", turn.texts("confirm_cancelled")
                if aloud and says_yes(text):
                    pending.text += f" {turn.texts('confirm_needs_phrase')}"
            turn.inject("confirmation_closed", _closed(pending))
        return {**note, "result": pending.state, "text": pending.text}

    @callback
    def delivered(self, turn: Turn) -> None:
        """The server has accepted the message: it now knows everything about a command already closed."""
        pending = self._pending.get(self._key(turn))
        if pending is not None and pending.state not in ("open", "running"):
            self._remove(turn, pending)

    @callback
    def finished(self, turn: Turn, delivered: bool) -> None:
        """A yes that the turn did not use does not stay valid for later."""
        pending = self._pending.get(self._key(turn))
        if pending is None or pending.state != "open" or pending.authorized is not turn:
            return
        pending.authorized = None
        if delivered:
            pending.state, pending.text = "cancelled", turn.texts("confirm_unused")
            turn.inject("confirmation_closed", _closed(pending))
            self._remove(turn, pending)

    async def async_decide(self, texts: Texts, user: User, identifier: str, confirm: bool) -> dict[str, str] | None:
        """The button. None if the command is not there, expired, already used or somebody else's."""
        pending = next(
            (p for (owner, _), p in self._pending.items() if p.id == identifier and owner == user.id and p.profile is None),
            None,
        )
        if pending is None or pending.state != "open" or self._hass.loop.time() > pending.expires:
            return None
        if confirm:
            await self._async_consume(texts, pending, user, set())
        else:
            pending.state, pending.text = "cancelled", texts("confirm_cancelled")
        return {"result": pending.state, "text": pending.text}

    @callback
    def waiting(self, user_id: str, conversation: str) -> dict[str, Any] | None:
        """The question that is still open, with the seconds that are left."""
        pending = self._pending.get((user_id, conversation))
        return self._question(pending) if pending and pending.profile is None else None

    @callback
    def question_aloud(self, user_id: str, conversation: str, profile: Profile) -> str | None:
        """The question a speaker has to ask, if a command waits."""
        pending = self._pending.get((user_id, conversation))
        if pending is None or pending.profile is not profile or self._question(pending) is None:
            return None
        return pending.question

    @callback
    def forget(self, user_id: str, conversation: str) -> None:
        """The conversation was deleted, or the speaker can no longer confirm."""
        self._pending.pop((user_id, conversation), None)

    # --- Waiting ----------------------------------------------------------

    @staticmethod
    def _key(turn: Turn) -> tuple[str, str]:
        return turn.user.id, turn.conversation

    def _remove(self, turn: Turn, pending: Pending) -> None:
        if self._pending.get(self._key(turn)) is pending:
            del self._pending[self._key(turn)]

    def _question(self, pending: Pending) -> dict[str, Any] | None:
        left = int(pending.expires - self._hass.loop.time())
        if pending.state != "open" or left <= 0:
            return None
        return {"id": pending.id, "question": pending.question, "warning": pending.warning, "expires_in": left}

    def _suspend(
        self, turn: Turn, commands: list[Command], rejected: list[dict[str, str]], outside_content: bool
    ) -> dict[str, Any]:
        texts, now = turn.texts, self._hass.loop.time()
        for key in [k for k, p in self._pending.items() if now > p.expires + FORGET_AFTER]:
            del self._pending[key]
        warnings = list(dict.fromkeys(c.warning for c in commands if c.warning))
        if not warnings and outside_content and not any(c.asks for c in commands):
            warnings = [texts("warn_outside_content")]
        question = texts("confirm_question", what="; ".join(c.phrase for c in commands))
        told = " ".join(warnings) or None
        if turn.profile is not None:
            # Aloud the question is the last thing to be heard, and it must not contain its own answer.
            question, told = f"{told} {question}" if told else question, None
            if confirms_itself(question):
                raise DataError(texts("cmd_name_confirms", names=", ".join(c.name for c in commands)))
        before = self._pending.get(self._key(turn))
        replaced = {}
        if before is not None and before.state == "open":
            replaced = {"replaced": f"Cancelled and not run, because only one question counts: {before.question}"}
            before.state, before.text = "cancelled", texts("confirm_replaced")
            turn.inject("confirmation_closed", _closed(before))
        # The half second makes the countdown start from 120 and not from 119.
        pending = Pending(commands, question, told, now + EXPIRES_IN + 0.5, turn.profile)
        self._pending[self._key(turn)] = pending
        turn.inject("confirmation", lambda: self._question(pending))
        for command in commands:
            _LOGGER.info("Command waiting for a confirmation: %s, %s %s", turn.user.name, command.entity_id, command.action)
        return {
            "result": "needs_confirmation",
            "id": pending.id,
            "question": pending.question,
            "warning": pending.warning,
            "expires_in": EXPIRES_IN,
            **({"rejected": rejected} if rejected else {}),
            **replaced,
            "instructions": "Nothing was sent. Write the question and the warning exactly as they are and stop.",
        }

    async def _async_consume(self, texts: Texts, pending: Pending, user: User, sent: set[str]) -> dict[str, Any]:
        """From here on it cannot be used any more, whatever happens."""
        pending.state = "running"
        ready, rejected = [], []
        for command in pending.commands:
            try:
                # Permissions, limits and state of now; the actions stay those that were confirmed.
                now = self._resolve(texts, user, command.entity_id, command.action, command.values, pending.profile)
                if (now.rule, now.data) != (command.rule, command.data):
                    raise DataError(texts("cmd_changed", name=command.name))
                ready.append(now)
            except DataError as err:
                rejected.append(_result(command.entity_id, "rejected", str(err)))
        try:
            result = await self._async_send(texts, user, ready, sent, rejected)
        except BaseException:
            pending.state, pending.text = "failed", texts("cmd_outcome_unknown")
            raise
        pending.state, pending.text = result["result"], result["text"]
        return result

    # --- Checks -----------------------------------------------------------

    def _resolve(
        self,
        texts: Texts,
        user: User,
        entity: str,
        action: str,
        values: dict[str, Any],
        profile: Profile | None,
    ) -> Command:
        state = self._hass.states.get(entity)
        permissions = user.permissions
        if (
            state is None
            or private_entity(state)
            or not permissions.check_entity(entity, POLICY_READ)
            or (profile is not None and not profile.visible(entity))
        ):
            raise DataError(texts("cmd_missing", entity=entity))
        name = _unique_name(self._hass, state)
        if not permissions.check_entity(entity, POLICY_CONTROL):
            raise DataError(texts("cmd_no_permission", name=name))
        behaviour = risk(self._hass, state) if profile is None else profile.risk(state)
        if behaviour is Risk.NEVER:
            raise DataError(texts("cmd_never" if profile is None else "cmd_never_aloud", name=name))
        if state.state == "unavailable" or (state.state == "unknown" and state.domain not in STATELESS):
            raise DataError(texts("cmd_silent", name=name))
        if is_empty_scene(self._hass, state):
            raise DataError(texts("cmd_empty_scene", name=name))
        possible = actions(state)
        if action not in possible:
            raise DataError(texts("cmd_impossible", name=name, actions=", ".join(possible) or "-"))
        # Of what changes at every pulse one per message is enough, however it is written.
        key = entity if possible[action].once else f"{entity} {action} {json.dumps(values, sort_keys=True)}"
        if action == "toggle":
            action = "turn_off" if state.state == "on" else "turn_on"
        if is_microphones(self._hass, entity):
            if action == "turn_off":
                behaviour = Risk.RUNS
            elif profile is not None:
                # With the microphones off nobody can have asked for it aloud.
                raise DataError(texts("cmd_microphones_aloud", name=name))
        pulse = is_pulse(state)
        if pulse and state.state == "on":
            raise DataError(texts("cmd_pulse_active", name=name))
        rule = possible[action]
        data, expected, written = self._values(texts, state, name, rule, values)
        phrase = texts(rule.phrase, name=name, **{k: v for k, v in written.items() if k == "value"})
        if "brightness" in written:
            phrase += f", {written['brightness']}%"
        for extra in ("color", "mode"):
            if extra in written:
                phrase += f", {written[extra]}"
        if not pulse and state.domain not in STATELESS:
            now = state.attributes.get(rule.attribute) if rule.attribute else state.state
            if rule.attribute == "volume_level" and isinstance(now, float):
                now = f"{round(now * 100)}%"
            if now is not None and not isinstance(now, bool):
                phrase += f" ({texts('now', value=_in_words(texts, now))})"
        return Command(
            entity, action, values, name, rule, data, expected, phrase, self._warning(texts, state, action),
            behaviour is Risk.ASKS, key,
        )  # fmt: skip

    def _warning(self, texts: Texts, state: State, action: str) -> str | None:
        """The consequence, and the doors and the gates that a scene or a group brings along."""
        told = []
        if key := warning(state, action):
            told.append(texts(key))
        if reopens_microphones(self._hass, state, action):
            told.append(texts("warn_microphones"))
        if names := sorted(_unique_name(self._hass, s) for s in delicate(self._hass, state)):
            told.append(texts("warn_includes", names=", ".join(texts("quoted", name=n) for n in names)))
        return " ".join(told) or None

    def _values(
        self, texts: Texts, state: State, name: str, rule: Action, values: dict[str, Any]
    ) -> tuple[dict[str, Any], Any, dict[str, str]]:
        """Data for the action, value to find afterwards and words for the question. Only within the entity's limits."""
        allowed = {*rule.optional, *([rule.value] if rule.value else [])}
        if rule.value == "temperature" and state.attributes.get("hvac_modes"):
            allowed.add("option")
        if too_many := set(values) - allowed:
            raise DataError(texts("cmd_extra_values", name=name, values=", ".join(sorted(too_many))))
        if rule.value and rule.value not in values:
            message = texts("cmd_missing_value", name=name, value=rule.value)
            raise DataError(message + _choices(texts, state, rule.choices))
        data: dict[str, Any] = dict(rule.fixed)
        written: dict[str, str] = {}
        expected: Any = rule.states or rule.not_states or None
        if rule.fixed:
            expected = rule.fixed[0][1]
        match rule.value:
            case "option":
                expected = data[rule.field] = _option(texts, state, name, rule.choices, values["option"])
                written["value"] = _in_words(texts, expected)
            case "percent":
                amount = values["percent"]
                data[rule.field] = amount / 100 if rule.field == "volume_level" else round(amount)
                expected = float(data[rule.field])
                written["value"] = texts.number(amount if rule.field == "volume_level" else data[rule.field])
            case "temperature" | "number":
                keys = ("min_temp", "max_temp") if rule.value == "temperature" else ("min", "max")
                low, high = (state.attributes.get(k) for k in keys)
                amount = values[rule.value]
                if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
                    raise DataError(texts("cmd_no_limits", name=name))
                if not low <= amount <= high:
                    raise DataError(texts("cmd_out_of_range", name=name, low=texts.number(low), high=texts.number(high)))
                data[rule.field] = amount
                expected = float(amount)
                written["value"] = texts.number(amount)
                if rule.value == "temperature":
                    written["value"] += f" {self._hass.config.units.temperature_unit}"
                if "option" in values:
                    data["hvac_mode"] = _option(texts, state, name, "hvac_modes", values["option"])
                    written["mode"] = _in_words(texts, data["hvac_mode"])
        modes = set(state.attributes.get("supported_color_modes") or ())
        if "brightness" in values:
            if not modes - {"onoff"}:
                raise DataError(texts("cmd_no_brightness", name=name))
            data["brightness_pct"] = round(values["brightness"])
            written["brightness"] = str(data["brightness_pct"])
        if "color" in values:
            color = COLORS[values["color"]]
            if isinstance(color, int) and "color_temp" in modes:
                low = state.attributes.get("min_color_temp_kelvin") or color
                high = state.attributes.get("max_color_temp_kelvin") or color
                data["color_temp_kelvin"] = max(low, min(high, color))
            elif modes & _WITH_COLOR:
                data["rgb_color"] = list(color) if isinstance(color, tuple) else [255, 255, 255]
            else:
                raise DataError(texts("cmd_no_color", name=name))
            written["color"] = texts(f"color_{values['color']}")
        return data, expected, written

    # --- Execution --------------------------------------------------------

    async def _async_send(
        self, texts: Texts, user: User, commands: list[Command], sent: set[str], rejected: list[dict[str, str]]
    ) -> dict[str, Any]:
        """Send everything together. If whoever waits goes away, what was sent still finishes."""
        sent.update(c.key for c in commands)

        async def _all() -> list[dict[str, str]]:
            return await asyncio.gather(*(self._async_one(texts, user, c) for c in commands))

        made = await asyncio.shield(self._hass.async_create_task(_all(), f"{DOMAIN} commands"))
        results = [*made, *rejected]
        outcomes = {r["result"] for r in results}
        outcome = "done" if outcomes == {"done"} else "sent" if outcomes <= {"done", "sent"} else "failed"
        answer: dict[str, Any] = {
            "result": outcome,
            "results": results,
            "text": " ".join(r["text"] for r in results),
        }
        if outcome == "sent":
            answer["instructions"] = (
                'Not everything is verified: say "command sent" and the state that was read, not "done".'
            )
        if outcome == "failed":
            answer["instructions"] = "Tell how it went item by item. Do not repeat the commands by yourself."
        return answer

    async def _async_one(self, texts: Texts, user: User, command: Command) -> dict[str, str]:
        entity_id, name = command.entity_id, command.name
        now = self._hass.loop.time()
        if command.rule.once:
            if now - self._pulses.get(entity_id, -PULSE_PAUSE) < PULSE_PAUSE:
                return _result(entity_id, "rejected", texts("cmd_just_received", name=name))
            self._pulses[entity_id] = now
        call = self._hass.async_create_task(
            self._hass.services.async_call(
                entity_id.partition(".")[0],
                command.rule.service,
                {**command.data, "entity_id": entity_id},
                blocking=True,
                context=Context(user_id=user.id),
            ),
            f"{DOMAIN} command",
        )
        # It is never cancelled halfway: when it is late, the answer is that nobody knows.
        done, _ = await asyncio.wait({call}, timeout=CALL_TIMEOUT)
        err = None
        if not done:
            call.add_done_callback(lambda c: c.cancelled() or c.exception())
            result = _result(entity_id, "unknown", texts("cmd_unknown", name=name))
        elif isinstance(err := call.exception(), (ServiceNotFound, ServiceValidationError, Unauthorized, vol.Invalid)):
            result = _result(entity_id, "error", texts("cmd_refused", name=name))
        elif err is not None:
            result = _result(entity_id, "error", texts("cmd_error", name=name))
        else:
            result = await self._async_verify(texts, command)
        _LOGGER.info(
            "Command: %s, %s %s, result %s%s",
            user.name, entity_id, command.action, result["result"], f" ({type(err).__name__})" if err else "",
        )  # fmt: skip
        return result

    async def _async_verify(self, texts: Texts, command: Command) -> dict[str, str]:
        """Tell the state that was really read, not the one that was hoped for."""
        entity_id, name = command.entity_id, command.name
        if command.expected is None:
            return _result(entity_id, "sent", texts("cmd_sent", name=name))
        reached = asyncio.Event()

        @callback
        def _changed(event: Event) -> None:
            if _is_reached(command, event.data["new_state"]):
                reached.set()

        remove = async_track_state_change_event(self._hass, entity_id, _changed)
        try:
            if not _is_reached(command, self._hass.states.get(entity_id)):
                async with asyncio.timeout(STATE_TIMEOUT):
                    await reached.wait()
        except TimeoutError:
            pass
        finally:
            remove()
        state = self._hass.states.get(entity_id)
        read = self._read(texts, command, state)
        if _is_reached(command, state):
            return _result(entity_id, "done", texts("cmd_done", name=name, state=read))
        return _result(entity_id, "sent", texts("cmd_not_reached", name=name, state=read))

    def _read(self, texts: Texts, command: Command, state: State | None) -> str:
        if state is None:
            return texts("state_unavailable")
        if command.rule.attribute is None or state.state in ("unavailable", "unknown"):
            return _in_words(texts, state.state)
        read = state.attributes.get(command.rule.attribute)
        if isinstance(read, bool):
            return texts("state_muted" if read else "state_unmuted")
        if read is None:
            return texts("state_unknown")
        if command.rule.value == "percent" and isinstance(read, (int, float)):
            return f"{round(read * 100 if command.rule.field == 'volume_level' else read)}%"
        if command.rule.value == "temperature" and isinstance(read, (int, float)):
            return f"{texts.number(read)} {self._hass.config.units.temperature_unit}"
        return _in_words(texts, read)


def _result(entity_id: str, result: str, text: str) -> dict[str, str]:
    return {"entity": entity_id, "result": result, "text": text}


def _closed(pending: Pending) -> dict[str, str]:
    return {"id": pending.id, "result": pending.state, "text": pending.text}


def _is_reached(command: Command, state: State | None) -> bool:
    if state is None:
        return False
    if command.rule.not_states:
        return state.state not in (*command.rule.not_states, "unavailable", "unknown")
    if command.rule.attribute is None and command.rule.states:
        return state.state in command.rule.states
    read = state.attributes.get(command.rule.attribute) if command.rule.attribute else state.state
    if isinstance(command.expected, float):
        try:
            return abs(float(read) - command.expected) < 0.011  # type: ignore[arg-type]
        except TypeError, ValueError:
            return False
    return read == command.expected


def _option(texts: Texts, state: State, name: str, attribute: str | None, asked: str) -> str:
    possible = [str(o) for o in state.attributes.get(attribute or "") or ()]
    for equal in (str.__eq__, lambda a, b: plain(a).split() == plain(b).split()):
        for option in possible:
            if equal(option, asked):
                return option
    message = texts("cmd_no_option", name=name, option=clean(asked)[:60])
    raise DataError(message + _choices(texts, state, attribute))


def _choices(texts: Texts, state: State, attribute: str | None) -> str:
    possible = state.attributes.get(attribute) if attribute else None
    if not possible:
        return ""
    return f" {texts('cmd_choices', choices=', '.join(clean(str(o)) for o in list(possible)[:30]))}"
