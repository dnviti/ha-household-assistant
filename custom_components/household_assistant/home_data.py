"""What the assistant reads from Home Assistant: five fixed operations, no writing.

Every sum, duration and cost is computed here: the model repeats the numbers, it does not make them. The notes are for the
model, so they are in English.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import json
import re
from typing import Any

import voluptuous as vol

from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states, state_changes_during_period
from homeassistant.components.recorder.statistics import (
    get_display_unit,
    get_metadata,
    statistics_during_period,
)
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    UnitOfEnergy,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant, State, split_entity_id, valid_entity_id
from homeassistant.helpers import (
    area_registry as ar,
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM

from .privacy import clean, clean_attributes, private_entity, private_name
from .risk import allowed_actions, is_microphones, risk
from .voice_profile import Profile
from .words import plain, words

MAX_ANSWER = 60_000
MAX_ROWS = 400
MAX_HOURS_READ = 90_000
MAX_CHANGES_READ = 50_000
MAX_FOUND = 25
MAX_DAYS = {"hour": 366, "day": 5 * 366, "week": 5 * 366, "month": 5 * 366}
STEPS = list(MAX_DAYS)
NEEDS_RECORDER = frozenset({"entity_history", "statistics", "energy"})
BILLS_PLATFORM = "energy_bills"

MEASURED, ESTIMATED, BILLED = "measured", "estimated", "billed"
NO_DATA = frozenset({"unavailable", "unknown"})
# The last ones are words that template sensors use.
OFF = frozenset(
    "off closed not_home idle standby locked docked paused stopped none disarmed below_horizon spento spenta "
    "chiuso chiusa".split()
)
_ESTIMATED_NAME = re.compile(
    r"forecast|estimat|predict|expected|simulat|saving|avoided|stimat|previs|prospett|risparmi|evitat"
)

SYNONYMS = [
    set(group.split())
    for group in (
        "electricity electric power energy corrente luce elettricita elettrico elettrica energia",
        "light lights lamp luce luci lampada lampadario lampadina",
        "gas methane boiler metano caldaia",
        "consumption consumed used usage consumo consumi usato consumato",
        "cost costs spent price tariff bill spesa speso costo costi euro prezzo tariffa bolletta",
        "grid import imported mains rete prelievo prelevata",
        "export exported returned immissione immessa restituzione restituita esportata ceduta",
        "solar photovoltaic panels production produced inverter fotovoltaico solare pannelli produzione prodotto",
        "battery storage batteria accumulo",
        "temperature degrees warm cold temperatura gradi caldo freddo",
        "humidity umidita",
        "power watt potenza",
        "door entrance porta porte portone ingresso",
        "window windows finestra finestre",
        "stove pellet stufa",
        "heating thermostat climate riscaldamento termostato clima",
        "car vehicle charging wallbox auto macchina ricarica colonnina",
        "motion presence occupancy movimento presenza",
        "water acqua",
    )
]
EMPTY_WORDS = frozenset(
    "the of in on at to for a an and or is are was were my our how much many when what which this that house home "
    "di del della dei delle il lo la i gli le un una al alla da nel nella su con per e o quanto quanta quante "
    "quanti quando che come mi si ho ha sto sta sono casa questo questa".split()
)


class DataError(Exception):
    """A request that cannot be satisfied; the message reaches the model."""


def rounded(value: float | None) -> float | None:
    """Two decimals, three below one."""
    if value is None:
        return None
    return round(value, 3 if abs(value) < 1 else 2) + 0.0


@dataclass
class Period:
    """Whole days, both ends included, in the time zone of Home Assistant."""

    start: date
    end: date
    now: datetime = field(default_factory=dt_util.now)
    notes: list[str] = field(default_factory=list)
    data_from: date | None = None

    def __post_init__(self) -> None:
        """Turn the days into moments."""
        if self.end < self.start:
            raise DataError("The end date comes before the start date.")
        zone = dt_util.get_default_time_zone()
        self.begins = datetime.combine(self.start, time.min, zone)
        if self.begins > self.now:
            raise DataError("The period is in the future.")
        self.ends = datetime.combine(self.end + timedelta(days=1), time.min, zone)
        self.running = self.ends > self.now
        self.ends = min(self.ends, self.now)

    def describe(self) -> dict[str, Any]:
        """Always tell how much of the period is really covered."""
        notes = list(self.notes)
        if self.running:
            notes.append(f"Today is included up to {self.now:%H:%M}.")
        incomplete = self.data_from is not None and self.data_from > self.start
        if incomplete:
            notes.append(f"There is no data before {self.data_from.isoformat()}.")
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "data_from": self.data_from.isoformat() if self.data_from else None,
            "partial": self.running or incomplete or bool(self.notes),
            **({"note": " ".join(notes)} if notes else {}),
        }


def _date(value: Any) -> date:
    if not isinstance(value, str):
        raise vol.Invalid("invalid date")
    try:
        return date.fromisoformat(value)
    except ValueError as err:
        raise vol.Invalid("invalid date") from err


_ENTITY = vol.All(cv.string, vol.Length(max=255), vol.Lower)
_TEXT = vol.All(str, vol.Length(max=200))
_DAYS = {vol.Required("start"): _date, vol.Required("end"): _date}
SCHEMAS: dict[str, vol.Schema] = {
    "find_entities": vol.Schema(
        {
            vol.Required("texts"): vol.All([_TEXT], vol.Length(min=0, max=10)),
            vol.Optional("domain"): vol.Any(None, _TEXT),
            vol.Optional("area"): vol.Any(None, _TEXT),
            vol.Optional("device_class"): vol.Any(None, _TEXT),
        }
    ),
    "read_entities": vol.Schema({vol.Required("entity_ids"): vol.All([_ENTITY], vol.Length(min=1, max=20))}),
    "entity_history": vol.Schema({vol.Required("entity_id"): _ENTITY, **_DAYS}),
    "statistics": vol.Schema(
        {
            vol.Required("entity_ids"): vol.All([_ENTITY], vol.Length(min=1, max=10)),
            vol.Required("step"): vol.In(STEPS),
            **_DAYS,
        }
    ),
    "energy": vol.Schema(_DAYS),
}


@dataclass(slots=True)
class Series:
    """Hourly rows of a statistic, plus the minutes of the current hour."""

    meter: bool
    unit: str | None
    name: str | None
    rows: list[Mapping[str, Any]]

    @property
    def total(self) -> float:
        """Change of the meter: the recorder has already removed the resets."""
        return sum(r.get("change") or 0 for r in self.rows)


class Readings:
    """Reads as the connected person: what they cannot see does not exist here.

    With a `profile` it is a speaker: its limits count too.
    """

    def __init__(self, hass: HomeAssistant, user: User, profile: Profile | None = None) -> None:
        """Keep the registries at hand."""
        self._hass = hass
        self._user = user
        self._profile = profile
        self._registry = er.async_get(hass)
        self._devices = dr.async_get(hass)
        self._areas = ar.async_get(hass)

    async def async_run(self, operation: str, arguments: Any) -> dict[str, Any]:
        """Run one of the expected operations, and nothing else."""
        schema = SCHEMAS.get(operation)
        if schema is None:
            raise DataError("Unknown operation.")
        try:
            valid = schema(arguments)
        except vol.Invalid as err:
            raise DataError("Invalid arguments.") from err
        if operation in NEEDS_RECORDER and "recorder" not in self._hass.config.components:
            raise DataError("The history of Home Assistant (recorder) is off.")
        data = await getattr(self, f"_async_{operation}")(**valid)
        if len(json.dumps(data, ensure_ascii=False).encode()) > MAX_ANSWER:
            raise DataError("Too much data: ask for a shorter period or fewer entities.")
        return data

    # --- Entities ---------------------------------------------------------

    def _allowed(self, entity_id: str) -> bool:
        return self._user.permissions.check_entity(entity_id, POLICY_READ) and (
            self._profile is None or self._profile.visible(entity_id)
        )

    def _state(self, entity_id: str) -> State | None:
        """The state, if it exists, is not private and the person can read it."""
        state = self._hass.states.get(entity_id)
        if state is None or private_entity(state) or not self._allowed(entity_id):
            return None
        return state

    def _readable_statistic(self, statistic: str) -> bool:
        if not valid_entity_id(statistic):
            # External statistics have no entity to give permissions on.
            return self._profile is None and self._user.permissions.access_all_entities(POLICY_READ)
        if self._hass.states.get(statistic) is not None:
            return self._state(statistic) is not None
        return self._allowed(statistic) and not private_name(split_entity_id(statistic)[1])

    def _place(self, entity_id: str) -> tuple[str | None, str | None]:
        """Area and device."""
        entry = self._registry.async_get(entity_id)
        if entry is None:
            return None, None
        device = self._devices.async_get(entry.device_id) if entry.device_id else None
        area_id = entry.area_id or (device.area_id if device else None)
        area = self._areas.async_get_area(area_id) if area_id else None
        name = (device.name_by_user or device.name) if device else None
        return (area.name if area else None), name

    def _nature(self, entity_id: str, unit: str | None) -> str | None:
        """Measured, estimated or billed; None for settings and states in words."""
        entry = self._registry.async_get(entity_id)
        platform = entry.platform if entry else None
        estimated = _ESTIMATED_NAME.search(entity_id) is not None
        if platform == BILLS_PLATFORM:
            return ESTIMATED if estimated else BILLED
        if unit is None:
            return None
        domain = split_entity_id(entity_id)[0] if valid_entity_id(entity_id) else "sensor"
        # An amount of money always comes from a price somebody set, never from a meter.
        estimated = estimated or unit.startswith(("€", "$", "£", self._hass.config.currency))
        if domain in ("input_number", "number"):
            return ESTIMATED if estimated or unit in ("m³", "ft³", "kWh", "Wh", "kg", "Smc") else None
        if estimated or platform in ("forecast_solar", "energy"):
            return ESTIMATED
        return MEASURED

    async def _async_find_entities(
        self,
        texts: list[str],
        domain: str | None = None,
        area: str | None = None,
        device_class: str | None = None,
    ) -> dict[str, Any]:
        wanted = [w for text in texts for w in words(text) if w not in EMPTY_WORDS]
        groups = [(_stem(w), _synonyms(w)) for w in dict.fromkeys(wanted)]
        roles = {
            statistic: role for role, statistics in (await self._async_energy_roles()).items() for statistic in statistics
        }
        found: list[tuple[float, State, str | None, str | None]] = []
        for state in self._hass.states.async_all(domain or None):
            entity_id = state.entity_id
            if device_class and state.attributes.get(ATTR_DEVICE_CLASS) != device_class:
                continue
            if private_entity(state) or not self._allowed(entity_id):
                continue
            area_name, device = self._place(entity_id)
            if area and plain(area) not in plain(area_name or ""):
                continue
            points = self._points(state, area_name, device, groups)
            if groups and not points:
                continue
            if entity_id in roles:
                points += 3
            if state.state in NO_DATA:
                points -= 2
            found.append((points, state, area_name, device))
        found.sort(key=lambda f: (-f[0], f[1].entity_id))
        best = found[:MAX_FOUND]
        with_statistics = await self._async_metadata({f[1].entity_id for f in best})
        return {
            "found": len(found),
            "entities": [
                {
                    **self._summary(state, area_name),
                    "device": device,
                    "device_class": state.attributes.get(ATTR_DEVICE_CLASS),
                    "has_statistics": state.entity_id in with_statistics,
                    "energy_role": roles.get(state.entity_id),
                }
                for _, state, area_name, device in best
            ],
        }

    def _points(
        self,
        state: State,
        area: str | None,
        device: str | None,
        groups: list[tuple[str, set[str]]],
    ) -> float:
        entry = self._registry.async_get(state.entity_id)
        aliases = " ".join(a for a in entry.aliases if isinstance(a, str)) if entry else ""
        own = {_stem(w) for w in words(f"{state.object_id} {state.name} {aliases}")}
        around = {
            _stem(w)
            for w in words(f"{area or ''} {device or ''} {state.domain}")
            + words(str(state.attributes.get(ATTR_DEVICE_CLASS) or ""))
        }
        points, taken = 0.0, 0
        for stem, synonyms in groups:
            if stem in own:
                value = 3.0
            elif synonyms & own:
                value = 2.0
            elif len(stem) >= 4 and any(w.startswith(stem) for w in own):
                value = 1.5
            elif stem in around or synonyms & around:
                value = 1.0
            else:
                continue
            points += value
            taken += 1
        # Who answers to all the words beats who repeats only one.
        return points * taken / len(groups) if groups else 0.0

    def _summary(self, state: State, area: str | None) -> dict[str, Any]:
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        behaviour = self._profile.risk if self._profile is not None else lambda s: risk(self._hass, s)
        possible = allowed_actions(self._hass, self._user, state, behaviour)
        if self._profile is not None and is_microphones(self._hass, state.entity_id):
            possible = [a for a in possible if a == "turn_off"]
        return {
            "entity_id": state.entity_id,
            "name": clean(state.name),
            "area": area,
            "state": clean(state.state),
            "unit": unit,
            "nature": self._nature(state.entity_id, unit),
            **({"actions": possible} if possible else {}),
        }

    async def _async_read_entities(self, entity_ids: list[str]) -> dict[str, Any]:
        entities, missing = [], []
        for entity_id in dict.fromkeys(entity_ids):
            if (state := self._state(entity_id)) is None:
                missing.append(entity_id)
                continue
            entities.append(
                {
                    **self._summary(state, self._place(entity_id)[0]),
                    "changed_at": _moment(state.last_changed),
                    "attributes": clean_attributes(state),
                }
            )
        return {"entities": entities, "missing": missing}

    # --- History ----------------------------------------------------------

    async def _async_entity_history(self, entity_id: str, start: date, end: date) -> dict[str, Any]:
        state = self._state(entity_id)
        if state is None:
            raise DataError(f"{entity_id} does not exist or cannot be read.")
        period = Period(start, end)
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        answer: dict[str, Any] = {
            "entity_id": entity_id,
            "name": clean(state.name),
            "unit": unit,
            "nature": self._nature(entity_id, unit),
            **dict.fromkeys(("by_state", "turned_on", "hours_on", "min", "mean", "max")),
            "recent_changes": [],
        }
        if unit is not None:
            series = (await self._async_series([entity_id], period)).get(entity_id)
            if series is not None and series.rows and not series.meter:
                answer |= _extremes(series.rows)
                _coverage(period, [series])
                return answer | period.describe()

        climate = state.domain == "climate"
        changes = await get_instance(self._hass).async_add_executor_job(
            _read_changes, self._hass, entity_id, period, climate
        )
        if not changes:
            period.notes.append("Nothing was recorded in this period.")
            return answer | period.describe()
        if len(changes) >= MAX_CHANGES_READ:
            period.notes.append("Too many changes: only the first ones were read. Ask for a shorter period.")
            period.ends = changes[-1].last_updated
        first = max(changes[0].last_updated, period.begins)
        period.data_from = max(dt_util.as_local(first).date(), start)

        if unit is not None:
            answer |= _extremes_of_changes(changes, period)
        else:
            seconds, times = _durations(changes, period, lambda s: s.state)
            answer["by_state"] = _by_state(seconds, times)
            active = [name for name in seconds if name.lower() not in OFF | NO_DATA]
            if any(name.lower() in OFF for name in (*seconds, state.state)):
                answer["hours_on"] = rounded(sum(seconds[n] for n in active) / 3600)
                answer["turned_on"] = _times_turned_on(changes)
            if climate:
                answer["by_action"] = _by_state(*_durations(changes, period, lambda s: str(s.attributes.get("hvac_action"))))
            if without := sum(seconds.get(name, 0) for name in NO_DATA):
                period.notes.append(f"The state was not available for {rounded(without / 3600)} hours.")
        answer["recent_changes"] = [
            {"at": _moment(s.last_updated), "state": clean(s.state)}
            for before, s in zip([None, *changes], changes, strict=False)
            if s.last_updated >= period.begins and (before is None or before.state != s.state)
        ][:-11:-1]
        return answer | period.describe()

    # --- Statistics -------------------------------------------------------

    async def _async_metadata(self, ids: set[str]) -> dict[str, Any]:
        if not ids or "recorder" not in self._hass.config.components:
            return {}

        def _read() -> dict[str, Any]:
            return {k: m for k, (_, m) in get_metadata(self._hass, statistic_ids=ids).items()}

        return await get_instance(self._hass).async_add_executor_job(_read)

    async def _async_series(self, ids: Iterable[str], period: Period) -> dict[str, Series]:
        ids = set(ids)
        if len(ids) * (period.ends - period.begins) / timedelta(hours=1) > MAX_HOURS_READ:
            raise DataError("Too long a period for so many entities: ask for fewer at a time.")
        return await get_instance(self._hass).async_add_executor_job(_read_series, self._hass, ids, period)

    async def _async_statistics(self, entity_ids: list[str], start: date, end: date, step: str) -> dict[str, Any]:
        if (end - start).days >= MAX_DAYS[step]:
            raise DataError("At most one year by hour, five years otherwise.")
        period = Period(start, end)
        ids = list(dict.fromkeys(entity_ids))
        readable = [i for i in ids if self._readable_statistic(i)]
        series = await self._async_series(readable, period) if readable else {}
        with_data = [i for i in readable if i in series and series[i].rows]

        # Too many rows help nobody: the step gets wider, and the answer says so.
        for wider in STEPS[STEPS.index(step) :]:
            groups = {i: _grouped(series[i], wider, start) for i in with_data}
            if sum(map(len, groups.values())) <= MAX_ROWS:
                break
        if wider != step:
            period.notes.append(f"Too many values by {step}: they are grouped by {wider}.")

        out = []
        for i in with_data:
            own = Period(start, end, period.now)
            _coverage(own, [series[i]])
            state = self._hass.states.get(i)
            out.append(
                {
                    "entity_id": i,
                    "name": clean(state.name if state else series[i].name or i),
                    "unit": series[i].unit,
                    "type": "meter" if series[i].meter else "measurement",
                    "nature": self._nature(i, series[i].unit),
                    **({"total": rounded(series[i].total)} if series[i].meter else _extremes(series[i].rows)),
                    "values": groups[i],
                    **own.describe(),
                }
            )
        _coverage(period, [series[i] for i in with_data])
        return {
            "step": wider,
            "series": out,
            "missing": [i for i in ids if i not in with_data],
            **period.describe(),
        }

    # --- Energy -----------------------------------------------------------

    async def _async_energy_sources(self) -> list[Mapping[str, Any]]:
        """The sources of the Energy dashboard."""
        if "energy" not in self._hass.config.components:
            return []
        from homeassistant.components.energy.data import async_get_manager  # noqa: PLC0415

        return ((await async_get_manager(self._hass)).data or {}).get("energy_sources", [])

    async def _async_energy_roles(self) -> dict[str, list[str]]:
        roles: dict[str, list[str]] = defaultdict(list)
        for source in await self._async_energy_sources():
            for item, statistic, *_ in _flows(source, ""):
                if role := ENERGY_ROLES.get(item):
                    roles[role].append(statistic)
        return roles

    async def _async_energy(self, start: date, end: date) -> dict[str, Any]:
        if (end - start).days >= MAX_DAYS["month"]:
            raise DataError("At most five years.")
        period = Period(start, end)
        currency = self._hass.config.currency
        missing: list[str] = []
        sources = await self._async_energy_sources()
        if not sources:
            missing.append("The Energy dashboard of Home Assistant is not configured.")
        costs = self._hass.data["energy"]["cost_sensors"] if sources else {}
        flows: dict[str, list[tuple[str, str | None, str]]] = defaultdict(list)
        for source in sources:
            for item, statistic, cost, origin in _flows(source, currency):
                if self._readable_statistic(statistic):
                    cost = cost or costs.get(statistic)
                    if self._profile is not None and cost and not self._readable_statistic(cost):
                        cost = None
                    flows[item].append((statistic, cost, origin))
                else:
                    missing.append(f"Not all the sources of “{ITEM_NAMES[item]}” can be read by this person.")

        everything = {s for rows in flows.values() for row in rows for s in row[:2] if s}
        series = await self._async_series(everything, period) if everything else {}
        items, values = [], {}
        for item, rows in flows.items():
            row = _energy_item(item, rows, series, missing)
            if row is not None:
                items.append(row)
                values[item] = row["value"]
        _coverage(period, [s for s in series.values() if s.meter and s.rows])
        items += _derived_items(values)
        return {"items": items, "currency": currency, "missing": missing, **period.describe()}


# --- Stateless functions --------------------------------------------------

ITEM_NAMES = {
    "grid_import": "Energy from the grid",
    "grid_export": "Energy returned to the grid",
    "solar": "Solar production",
    "battery_charge": "Battery charge",
    "battery_discharge": "Battery discharge",
    "gas": "Gas",
    "water": "Water",
    "home_consumption": "Consumption of the home",
}
ENERGY_ROLES = {
    "grid_import": "grid",
    "grid_export": "export",
    "solar": "solar",
    "battery_charge": "battery",
    "battery_discharge": "battery",
    "gas": "gas",
    "water": "water",
}
_WITH_COST = frozenset({"grid_import", "grid_export", "gas", "water"})


def _price(source: Mapping[str, Any], cost: str | None, currency: str, suffix: str = "") -> str:
    if cost:
        return f"amount recorded by {cost}"
    if (fixed := source.get(f"number_energy_price{suffix}")) is not None:
        return f"measured quantity times the fixed price of {fixed} {currency} set in the Energy dashboard"
    if entity_id := source.get(f"entity_energy_price{suffix}"):
        return f"measured quantity times the price of {entity_id}"
    return "price not set"


def _flows(source: Mapping[str, Any], currency: str) -> list[tuple[str, str, str | None, str]]:
    """Statistics of a source: (item, quantity, amount, where the amount comes from)."""
    kind = source["type"]
    found: list[tuple[str, str | None, str | None, str]] = []
    if kind == "grid":
        cost, income = source.get("stat_cost"), source.get("stat_compensation")
        found = [
            ("grid_import", source.get("stat_energy_from"), cost, _price(source, cost, currency)),
            ("grid_export", source.get("stat_energy_to"), income, _price(source, income, currency, "_export")),
        ]
    elif kind == "solar":
        found = [("solar", source.get("stat_energy_from"), None, "")]
    elif kind in ("gas", "water"):
        cost = source.get("stat_cost")
        found = [(kind, source.get("stat_energy_from"), cost, _price(source, cost, currency))]
    elif kind == "home":
        found = [("home_consumption", source.get("stat_energy_to"), None, "")]
    elif kind == "battery":
        found = [
            ("battery_charge", source.get(key), None, "")
            for key in ("stat_energy_to", "stat_energy_from_grid", "stat_energy_from_solar")
        ] + [
            ("battery_discharge", source.get(key), None, "")
            for key in ("stat_energy_from", "stat_energy_to_home", "stat_energy_to_grid")
        ]
    return [(item, statistic, cost, origin) for item, statistic, cost, origin in found if statistic]


def _energy_item(
    item: str,
    rows: list[tuple[str, str | None, str]],
    series: dict[str, Series],
    missing: list[str],
) -> dict[str, Any] | None:
    name = ITEM_NAMES[item]
    present = [r for r in rows if r[0] in series and series[r[0]].rows]
    if len(present) < len(rows):
        missing.append(f"“{name}”: some sources have no data in the period.")
    if not present:
        return None
    with_amount = [r for r in present if r[1] in series and series[r[1]].rows]
    amount = rounded(sum(series[r[1]].total for r in with_amount)) if with_amount else None
    if item in _WITH_COST and len(with_amount) < len(present):
        missing.append(f"“{name}”: at least one source has no price, the amount is incomplete.")
    return {
        "item": item,
        "name": name,
        "value": rounded(sum(series[r[0]].total for r in present)),
        "unit": series[present[0][0]].unit,
        "nature": MEASURED,
        **(
            {
                "income" if item == "grid_export" else "cost": amount,
                "cost_origin": "; ".join(dict.fromkeys(r[2] for r in with_amount)),
                "includes": "quantity times price only, no fixed charges",
            }
            if amount is not None
            else {}
        ),
        "sources": [r[0] for r in present],
    }


def _derived_items(values: Mapping[str, float]) -> list[dict[str, Any]]:
    """Differences between meters: only made when all the terms are there."""
    common = {"unit": UnitOfEnergy.KILO_WATT_HOUR, "nature": MEASURED, "sources": []}
    items = []
    if "solar" in values and "grid_export" in values:
        items.append(
            {
                "item": "self_consumption",
                "name": "Solar energy used at home",
                "value": rounded(max(0.0, values["solar"] - values["grid_export"])),
                "includes": "solar production minus export, battery losses included",
                **common,
            }
        )
    if "grid_import" in values and "home_consumption" not in values:
        incoming = ("grid_import", "solar", "battery_discharge")
        outgoing = ("grid_export", "battery_charge")
        items.append(
            {
                "item": "home_consumption",
                "name": ITEM_NAMES["home_consumption"],
                "value": rounded(sum(values.get(i, 0) for i in incoming) - sum(values.get(i, 0) for i in outgoing)),
                "includes": "grid, solar and battery, minus export and charge",
                **common,
            }
        )
    return items


def _read_series(hass: HomeAssistant, ids: set[str], period: Period) -> dict[str, Series]:
    """In the recorder's executor. The complete hours, then the 5 minutes of the current one."""
    metadata = get_metadata(hass, statistic_ids=ids)
    if not metadata:
        return {}
    metric = hass.config.units is METRIC_SYSTEM
    units = {
        "energy": UnitOfEnergy.KILO_WATT_HOUR,
        "volume": UnitOfVolume.CUBIC_METERS if metric else UnitOfVolume.CUBIC_FEET,
    }
    types = {"change", "mean", "min", "max"}
    hours = statistics_during_period(hass, period.begins, period.ends, ids, "hour", units, types)
    tail: Mapping[str, list[Any]] = {}
    recent = period.now - timedelta(hours=3)
    if period.ends > recent:
        tail = statistics_during_period(hass, max(recent, period.begins), period.ends, ids, "5minute", units, types)
    series = {}
    for statistic, (_, meta) in metadata.items():
        rows = list(hours.get(statistic, []))
        last = rows[-1]["end"] if rows else period.begins.timestamp()
        rows += [r for r in tail.get(statistic, []) if r["start"] >= last]
        unit = units.get(meta.get("unit_class") or "") or get_display_unit(
            hass, statistic, meta.get("unit_class"), meta["unit_of_measurement"]
        )
        series[statistic] = Series(meta["has_sum"], unit, meta.get("name"), rows)
    return series


def _coverage(period: Period, series: list[Series]) -> None:
    """Since when there is data, and whether some is missing in between."""
    if not series:
        return
    first = max(s.rows[0]["start"] for s in series)
    begins = dt_util.as_local(dt_util.utc_from_timestamp(first))
    # The first hour can be missing because of a restart: that is not a late start.
    late = begins > period.begins + timedelta(hours=2)
    period.data_from = begins.date() if late else period.start
    if late and period.data_from == period.start:
        period.notes.append(f"The data begins at {begins:%H:%M} of {begins.date().isoformat()}.")
    expected = (period.ends.timestamp() - first) / 3600
    hole = expected - min(sum(r["end"] - r["start"] for r in s.rows) / 3600 for s in series)
    if hole > 2:
        period.notes.append(
            f"About {round(hole)} hours of data are missing; for meters the consumption of those hours is in the first"
            " reading after them."
        )


def _grouped(series: Series, step: str, start: date) -> list[dict[str, Any]]:
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in series.rows:
        begins = dt_util.as_local(dt_util.utc_from_timestamp(row["start"]))
        if step == "hour":
            key = begins.replace(minute=0, second=0, microsecond=0).isoformat(timespec="minutes")
        else:
            day = begins.date()
            if step == "week":
                day -= timedelta(days=day.weekday())
            elif step == "month":
                day = day.replace(day=1)
            key = max(day, start).isoformat()
        groups[key].append(row)
    return [
        {
            "start": key,
            **({"change": rounded(sum(r.get("change") or 0 for r in rows))} if series.meter else _extremes(rows)),
        }
        for key, rows in groups.items()
    ]


def _extremes(rows: Iterable[Mapping[str, Any]]) -> dict[str, float | None]:
    """Minimum, maximum and the mean weighted on how long the rows last."""
    valid = [r for r in rows if r.get("mean") is not None]
    if not valid:
        return {"min": None, "mean": None, "max": None}
    seconds = sum(r["end"] - r["start"] for r in valid)
    return {
        "min": rounded(min(r["min"] for r in valid if r.get("min") is not None)),
        "mean": rounded(sum(r["mean"] * (r["end"] - r["start"]) for r in valid) / seconds),
        "max": rounded(max(r["max"] for r in valid if r.get("max") is not None)),
    }


def _read_changes(hass: HomeAssistant, entity_id: str, period: Period, with_attributes: bool) -> list[State]:
    """In the recorder's executor. It includes the state there was at the beginning."""
    # The recorder leaves out the exact starting moment, which counts here.
    begins = period.begins - timedelta(milliseconds=1)
    if with_attributes:
        # What a thermostat is doing changes without its state changing: only this function returns those rows too.
        return get_significant_states(hass, begins, period.ends, [entity_id]).get(entity_id, [])[:MAX_CHANGES_READ]
    return state_changes_during_period(
        hass,
        begins,
        period.ends,
        entity_id,
        no_attributes=True,
        limit=MAX_CHANGES_READ,
        include_start_time_state=True,
    ).get(entity_id, [])


def _stretches(changes: list[State], period: Period) -> Iterable[tuple[State, float]]:
    """Every state with the seconds it lasted within the period."""
    for index, state in enumerate(changes):
        ends = changes[index + 1].last_updated if index + 1 < len(changes) else period.ends
        begins = max(state.last_updated, period.begins)
        yield state, max(0.0, (ends - begins).total_seconds())


def _durations(
    changes: list[State], period: Period, read: Callable[[State], str]
) -> tuple[dict[str, float], dict[str, int]]:
    lasted: dict[str, float] = defaultdict(float)
    times: dict[str, int] = defaultdict(int)
    before = None
    for state, seconds in _stretches(changes, period):
        name = clean(read(state))
        lasted[name] += seconds
        times[name] += name != before
        before = name
    return lasted, times


def _by_state(seconds: Mapping[str, float], times: Mapping[str, int]) -> list[dict[str, Any]]:
    longest = sorted(seconds, key=lambda n: -seconds[n])[:20]
    return [{"state": n, "times": times[n], "hours": rounded(seconds[n] / 3600)} for n in longest]


def _times_turned_on(changes: list[State]) -> int:
    """Changes from off to on; a gap in the data does not count."""
    total, on = 0, None
    for state in changes:
        name = state.state.lower()
        if name in NO_DATA:
            continue
        now = name not in OFF
        total += on is False and now
        on = now
    return total


def _extremes_of_changes(changes: list[State], period: Period) -> dict[str, float | None]:
    readings = [
        (value, seconds) for state, seconds in _stretches(changes, period) if (value := _number(state.state)) is not None
    ]
    if not readings:
        return {}
    total = sum(seconds for _, seconds in readings)
    return {
        "min": rounded(min(v for v, _ in readings)),
        "mean": rounded(sum(v * s for v, s in readings) / total) if total else None,
        "max": rounded(max(v for v, _ in readings)),
    }


def _number(text: str) -> float | None:
    try:
        value = float(text)
    except ValueError:
        return None
    return value if abs(value) < 1e15 else None


def _moment(moment: datetime) -> str:
    return dt_util.as_local(moment).isoformat(timespec="seconds")


def _stem(word: str) -> str:
    """Doors and door, porta and porte: a final vowel or plural s does not count."""
    if len(word) >= 5 and word.isascii():
        word = word.removesuffix("s")
    return word[:-1] if len(word) >= 5 and word[-1] in "aeiou" else word


def _synonyms(word: str) -> set[str]:
    stem = _stem(word)
    same: set[str] = set()
    for group in SYNONYMS:
        stems = {_stem(w) for w in group}
        if stem in stems:
            same |= stems
    return same
