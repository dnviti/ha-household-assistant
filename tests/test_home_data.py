"""Readings of Home Assistant with a real recorder."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant_custom_component.common import MockUser
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_recorder_block_till_done,
    async_wait_recording_done,
    do_adhoc_statistics,
)

from custom_components.household_assistant.home_data import DataError, Readings
from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

ZONE = ZoneInfo("Europe/Berlin")
GRID, EXPORT, SUN, GAS = "sensor.grid", "sensor.export", "sensor.sun", "sensor.gas"


@pytest.fixture(autouse=True)
def _custom_integrations() -> None:
    """The recorder has to be prepared before Home Assistant: the common fixture is not needed here."""


@pytest.fixture
async def home(recorder_mock, hass, freezer):
    """24 December 2026, 12:30."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    hass.config.currency = "CHF"
    freezer.move_to(datetime(2026, 12, 24, 12, 30, tzinfo=ZONE))
    assert await async_setup_component(hass, "homeassistant", {})
    return hass


def _owner():
    return MockUser(is_owner=True)


async def _run(hass, operation, user=None, **arguments):
    return await Readings(hass, user or _owner()).async_run(operation, arguments)


async def _meter(hass, statistic, begins, hours, per_hour=1.0, unit="kWh", skip=(), before=0.0):
    """Imported hourly statistics; `skip` leaves holes, the total goes on growing."""
    rows, total = [], before
    for hour in range(hours):
        total += per_hour
        if hour not in skip:
            moment = begins.astimezone(ZoneInfo("UTC")) + timedelta(hours=hour)
            rows.append({"start": moment, "state": total, "sum": total})
    unit_class = "energy" if unit.endswith("Wh") else "volume" if unit == "m³" else None
    async_import_statistics(
        hass,
        {
            "source": "recorder", "statistic_id": statistic, "name": None, "has_sum": True,
            "mean_type": StatisticMeanType.NONE, "unit_of_measurement": unit, "unit_class": unit_class,
        },
        rows,
    )  # fmt: skip
    hass.states.async_set(statistic, str(total), {"unit_of_measurement": unit})
    await async_wait_recording_done(hass)


async def _changes(hass, freezer, entity_id, steps, attributes=None):
    """Record real states in the past."""
    now = datetime.now(ZONE)
    for when, state in steps:
        freezer.move_to(when)
        hass.states.async_set(entity_id, state, attributes or {})
        await hass.async_block_till_done()
    freezer.move_to(now)
    await async_wait_recording_done(hass)


async def test_running_month_and_converted_units(home):
    await _meter(home, GRID, datetime(2026, 12, 1, tzinfo=ZONE), 23 * 24 + 12, 500, "Wh")
    data = await _run(
        home, "statistics", entity_ids=[GRID, "sensor.none"], start="2026-12-01", end="2026-12-24", step="month"
    )
    (series,) = data["series"]
    # 564 hours of 0.5 kWh.
    assert (series["total"], series["unit"], series["type"]) == (282.0, "kWh", "meter")
    assert series["values"] == [{"start": "2026-12-01", "change": 282.0}]
    assert series["nature"] == "measured"
    assert data["missing"] == ["sensor.none"]
    assert data["partial"] is True
    assert "12:30" in data["note"]


async def test_total_of_the_period_without_the_one_before(home):
    await _meter(home, GRID, datetime(2026, 11, 30, tzinfo=ZONE), 72, before=1000.0)
    data = await _run(home, "statistics", entity_ids=[GRID], start="2026-12-01", end="2026-12-01", step="day")
    assert data["series"][0]["total"] == 24.0
    assert data["partial"] is False


@pytest.mark.parametrize(("day", "hours"), [("2026-10-25", 25), ("2026-03-29", 23)])
async def test_days_when_the_clock_changes(home, day, hours):
    begins = datetime.fromisoformat(day).replace(tzinfo=ZONE)
    await _meter(home, GRID, begins - timedelta(days=1), 80)
    common = {"entity_ids": [GRID], "start": day, "end": day}
    data = await _run(home, "statistics", step="day", **common)
    assert data["series"][0]["values"] == [{"start": day, "change": float(hours)}]
    assert data["partial"] is False
    by_hour = (await _run(home, "statistics", step="hour", **common))["series"][0]["values"]
    assert len({v["start"] for v in by_hour}) == hours


async def test_missing_data_and_late_start(home):
    await _meter(home, GRID, datetime(2026, 12, 10, tzinfo=ZONE), 72, skip=range(20, 30))
    data = await _run(home, "statistics", entity_ids=[GRID], start="2026-12-01", end="2026-12-12", step="day")
    # The hole does not lose consumption: it ends up in the first reading after it.
    assert data["series"][0]["total"] == 72.0
    assert data["data_from"] == "2026-12-10"
    assert data["partial"] is True
    assert "10 hours of data" in data["note"]


async def test_real_reset_of_the_meter(home, freezer):
    """The recorder compiles the statistics by itself; the meter starts again from zero."""
    assert await async_setup_component(home, "sensor", {})
    attributes = {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    hour = datetime(2026, 12, 24, 11, 35, tzinfo=UTC)
    for minutes, value in ((0, "100"), (5, "103"), (10, "1"), (15, "3")):
        freezer.move_to(hour + timedelta(minutes=minutes, seconds=10))
        home.states.async_set(GRID, value, attributes)
        await async_wait_recording_done(home)
        do_adhoc_statistics(home, start=hour + timedelta(minutes=minutes))
        await async_recorder_block_till_done(home)
    freezer.move_to(hour + timedelta(minutes=30))
    data = await _run(home, "statistics", entity_ids=[GRID], start="2026-12-24", end="2026-12-24", step="day")
    # 3 before the reset, then 1 and 2 more; and the hour that is not over yet is included.
    assert data["series"][0]["total"] == 6.0


async def test_too_many_values_are_grouped(home):
    await _meter(home, GRID, datetime(2026, 11, 1, tzinfo=ZONE), 50 * 24)
    data = await _run(home, "statistics", entity_ids=[GRID], start="2026-11-01", end="2026-12-20", step="hour")
    assert data["step"] == "day"
    assert len(data["series"][0]["values"]) == 50
    assert "grouped by day" in data["note"]
    with pytest.raises(DataError, match="At most"):
        await _run(home, "statistics", entity_ids=[GRID], start="2025-11-01", end="2026-12-20", step="hour")


async def _energy_dashboard(hass, *more, price=0.32):
    assert await async_setup_component(hass, "energy", {})
    await (await async_get_manager(hass)).async_update(
        {
            "energy_sources": [
                {
                    "type": "grid", "stat_energy_from": GRID, "stat_energy_to": EXPORT,
                    "stat_cost": None, "entity_energy_price": None, "number_energy_price": price,
                    "stat_compensation": "sensor.income", "entity_energy_price_export": None,
                    "number_energy_price_export": None, "cost_adjustment_day": 0,
                },
                {"type": "solar", "stat_energy_from": SUN, "config_entry_solar_forecast": None},
                *more,
            ]
        }
    )  # fmt: skip


async def test_energy_with_costs(home):
    begins = datetime(2026, 12, 1, tzinfo=ZONE)
    hours = 23 * 24 + 12
    await _meter(home, GRID, begins, hours, 1.0)
    # Home Assistant creates the sensor of the cost by itself, with its real name.
    gas = {"type": "gas", "stat_energy_from": GAS, "stat_cost": "sensor.gas_cost",
           "entity_energy_price": None, "number_energy_price": None}  # fmt: skip
    await _energy_dashboard(home, gas)
    await home.async_block_till_done()
    assert home.data["energy"]["cost_sensors"][GRID] == "sensor.grid_cost"
    await _meter(home, "sensor.grid_cost", begins, hours, 0.32, "CHF")
    await _meter(home, EXPORT, begins, hours, 0.1)
    await _meter(home, "sensor.income", begins, hours, 0.006, "CHF")
    await _meter(home, SUN, begins, hours, 0.5)
    await _meter(home, GAS, begins, hours, 0.25, "m³")
    data = await _run(home, "energy", start="2026-12-01", end="2026-12-24")
    items = {i["item"]: i for i in data["items"]}
    grid = items["grid_import"]
    assert data["currency"] == "CHF"
    assert (grid["value"], grid["cost"], grid["nature"]) == (564.0, 180.48, "measured")
    assert "0.32 CHF" in grid["cost_origin"]
    assert "no fixed charges" in grid["includes"]
    assert grid["sources"] == [GRID]
    assert "cost" not in items["grid_export"] and items["grid_export"]["income"] == 3.38
    assert items["self_consumption"]["value"] == 225.6
    assert items["home_consumption"]["value"] == 789.6
    assert (items["gas"]["value"], items["gas"]["unit"]) == (141.0, "m³")
    assert any("“Gas”: at least one source has no price" in m for m in data["missing"])
    assert data["start"] == "2026-12-01" and data["partial"] is True


async def test_a_meter_of_the_whole_home_beats_the_calculation(home):
    await _meter(home, GRID, datetime(2026, 12, 23, tzinfo=ZONE), 24)
    await _meter(home, "sensor.home", datetime(2026, 12, 23, tzinfo=ZONE), 24, 2.0)
    await _energy_dashboard(home, {"type": "home", "stat_energy_to": "sensor.home"})
    data = await _run(home, "energy", start="2026-12-23", end="2026-12-23")
    (whole,) = [i for i in data["items"] if i["item"] == "home_consumption"]
    assert (whole["value"], whole["sources"]) == (48.0, ["sensor.home"])


async def test_units_of_the_country(home):
    home.config.units = US_CUSTOMARY_SYSTEM
    await _meter(home, GAS, datetime(2026, 12, 23, tzinfo=ZONE), 24, 1.0, "m³")
    data = await _run(home, "statistics", entity_ids=[GAS], start="2026-12-23", end="2026-12-23", step="day")
    assert (data["series"][0]["unit"], round(data["series"][0]["total"])) == ("ft³", 848)


async def test_without_the_energy_dashboard(home):
    data = await _run(home, "energy", start="2026-12-23", end="2026-12-23")
    assert data["items"] == [] and "not configured" in data["missing"][0]


async def test_history_with_unavailable_states(home, freezer):
    day = datetime(2026, 12, 23, tzinfo=ZONE)
    await _changes(
        home, freezer, "switch.heater",
        [(day - timedelta(hours=2), "off"), (day + timedelta(hours=6), "on"),
         (day + timedelta(hours=8), "unavailable"), (day + timedelta(hours=9), "on"),
         (day + timedelta(hours=10), "off"), (day + timedelta(hours=20), "on"),
         (day + timedelta(hours=21, minutes=30), "off")],
    )  # fmt: skip
    data = await _run(home, "entity_history", entity_id="switch.heater", start="2026-12-23", end="2026-12-23")
    assert data["hours_on"] == 4.5
    assert data["turned_on"] == 2
    assert {s["state"]: s["hours"] for s in data["by_state"]} == {"off": 18.5, "on": 4.5, "unavailable": 1.0}
    assert "1.0 hours" in data["note"]
    assert data["recent_changes"][0] == {"at": "2026-12-23T21:30:00+01:00", "state": "off"}
    # For one hour nobody knows how it was: the data is not complete.
    assert data["partial"] is True


async def test_history_of_a_thermostat(home, freezer):
    day = datetime(2026, 12, 23, tzinfo=ZONE)
    now = datetime.now(ZONE)
    for hours, action in ((0, "idle"), (6, "heating"), (9, "idle")):
        freezer.move_to(day + timedelta(hours=hours))
        home.states.async_set("climate.hall", "heat", {"hvac_action": action})
        await home.async_block_till_done()
    freezer.move_to(now)
    await async_wait_recording_done(home)
    data = await _run(home, "entity_history", entity_id="climate.hall", start="2026-12-23", end="2026-12-23")
    assert {a["state"]: a["hours"] for a in data["by_action"]} == {"idle": 21.0, "heating": 3.0}


async def test_measurement_without_statistics_weighted_mean(home, freezer):
    day = datetime(2026, 12, 23, tzinfo=ZONE)
    await _changes(
        home, freezer, "sensor.hall", [(day, "10"), (day + timedelta(hours=18), "20")], {"unit_of_measurement": "°C"}
    )
    data = await _run(home, "entity_history", entity_id="sensor.hall", start="2026-12-23", end="2026-12-23")
    assert (data["min"], data["mean"], data["max"]) == (10.0, 12.5, 20.0)
    assert data["by_state"] is None


async def test_search_with_synonyms_and_the_energy_dashboard_first(home):
    await _energy_dashboard(home)
    kwh = {"unit_of_measurement": "kWh", "device_class": "energy"}
    home.states.async_set("sensor.plug_energy", "1", {**kwh, "friendly_name": "Plug energy"})
    home.states.async_set(GRID, "1", {**kwh, "friendly_name": "Consumption from the grid"})
    home.states.async_set("light.hall", "on", {"friendly_name": "Hall lamp"})
    entry = er.async_get(home).async_get_or_create(
        "binary_sensor", "test", "1", suggested_object_id="contact_1", original_name="Doors"
    )
    kitchen = ar.async_get(home).async_create("Kitchen")
    er.async_get(home).async_update_entity(entry.entity_id, area_id=kitchen.id)
    home.states.async_set(entry.entity_id, "off", {"friendly_name": "Doors"})

    for question in ("how much electricity from the grid", "quanta corrente dalla rete"):
        data = await _run(home, "find_entities", texts=[question])
        assert data["entities"][0]["entity_id"] == GRID, question
        assert data["entities"][0]["energy_role"] == "grid"
    for word in ("door", "porta"):
        data = await _run(home, "find_entities", texts=[word], area="kitchen")
        assert [e["entity_id"] for e in data["entities"]] == [entry.entity_id]
        assert data["entities"][0]["area"] == "Kitchen"
    assert (await _run(home, "find_entities", texts=["spaceship"]))["entities"] == []


async def test_search_in_another_alphabet(home):
    home.states.async_set("light.a", "on", {"friendly_name": "Φως κουζίνας"})
    data = await _run(home, "find_entities", texts=["φως"])
    assert [e["entity_id"] for e in data["entities"]] == ["light.a"]


async def test_no_private_data(home):
    states = home.states
    states.async_set("person.a", "home", {"latitude": 45.1, "longitude": 7.1, "entity_picture": "/x?token=1"})
    states.async_set("camera.b", "idle", {"access_token": "abc", "entity_picture": "/api/x", "brand": "Brand"})
    states.async_set("alarm_control_panel.c", "disarmed", {"code_format": "number"})
    states.async_set("input_text.alarm_code", "4711")
    states.async_set("input_text.haustuer", "4712", {"friendly_name": "Türcode"})
    states.async_set("input_text.porte", "4713", {"friendly_name": "Code d'accès"})
    states.async_set("input_text.x", "hush", {"mode": "password"})
    states.async_set("sensor.phone_ssid", "HomeNetwork")
    states.async_set("sensor.phone_geocoded_location", "1 Example Street")
    states.async_set(
        "sensor.d", "rtsp://u:p@192.0.2.1/s",
        {"note": "see http://8.8.8.8/x or 8.8.4.4", "local": "10.1.2.3 at 12:30:45",
         "gps_accuracy": 5, "key": "eyJhbGciOiJIUzI1NiJ9.abcdef0123456789", "place": "45.12345, 7.12345"},
    )  # fmt: skip
    ids = [s.entity_id for s in states.async_all()]
    data = await _run(home, "read_entities", entity_ids=ids)
    assert sorted(data["missing"]) == [
        "input_text.alarm_code", "input_text.haustuer", "input_text.porte", "input_text.x",
        "sensor.phone_geocoded_location", "sensor.phone_ssid",
    ]  # fmt: skip
    seen = {e["entity_id"]: e for e in data["entities"]}
    for entity_id, state in (("person.a", "home"), ("camera.b", "idle"), ("alarm_control_panel.c", "disarmed")):
        assert (seen[entity_id]["state"], seen[entity_id]["attributes"]) == (state, {})
    assert seen["sensor.d"]["state"] == "[hidden]"
    assert seen["sensor.d"]["attributes"] == {
        "note": "see [hidden] or [hidden]",
        "local": "10.1.2.3 at 12:30:45",
        "key": "[hidden]",
        "place": "[hidden]",
    }
    everything = json.dumps(data) + json.dumps(await _run(home, "find_entities", texts=[]))
    for forbidden in ("471", "hush", "HomeNetwork", "Example Street", "45.1", "token", "8.8."):
        assert forbidden not in everything


async def test_person_without_permission(home):
    user = MockUser()
    user.mock_policy({"entities": {"entity_ids": {"sensor.hall": True}}})
    await _meter(home, GRID, datetime(2026, 12, 23, tzinfo=ZONE), 24)
    await _energy_dashboard(home)
    home.states.async_set("sensor.hall", "20", {"unit_of_measurement": "°C"})
    day = {"start": "2026-12-23", "end": "2026-12-23"}

    data = await _run(home, "read_entities", user, entity_ids=["sensor.hall", GRID])
    assert [e["entity_id"] for e in data["entities"]] == ["sensor.hall"]
    assert data["missing"] == [GRID]
    found = await _run(home, "find_entities", user, texts=[])
    assert [e["entity_id"] for e in found["entities"]] == ["sensor.hall"]
    with pytest.raises(DataError):
        await _run(home, "entity_history", user, entity_id=GRID, **day)
    data = await _run(home, "statistics", user, entity_ids=[GRID, "external:gas"], step="hour", **day)
    assert data["series"] == [] and data["missing"] == [GRID, "external:gas"]
    data = await _run(home, "energy", user, **day)
    assert data["items"] == []
    assert any("can be read by this person" in m for m in data["missing"])


async def test_nature_of_the_numbers(home):
    registry = er.async_get(home)
    registry.async_get_or_create("sensor", "energy_bills", "1", suggested_object_id="last_bill")
    registry.async_get_or_create("sensor", "energy_bills", "2", suggested_object_id="next_bill_forecast")
    for entity_id, unit in {
        "sensor.last_bill": "CHF", "sensor.next_bill_forecast": "CHF", "sensor.cost_today": "CHF",
        "sensor.power": "W", "input_number.target": "°C", "input_number.gas_used": "m³", "sensor.words": None,
    }.items():  # fmt: skip
        home.states.async_set(entity_id, "1", {"unit_of_measurement": unit} if unit else {})
    ids = [s.entity_id for s in home.states.async_all()]
    natures = {e["entity_id"]: e["nature"] for e in (await _run(home, "read_entities", entity_ids=ids))["entities"]}
    assert natures == {
        "sensor.last_bill": "billed", "sensor.next_bill_forecast": "estimated", "sensor.cost_today": "estimated",
        "sensor.power": "measured", "input_number.target": None, "input_number.gas_used": "estimated", "sensor.words": None,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("operation", "arguments"),
    [
        ("call_service", {"service": "lock.unlock"}),
        ("async_run", {}),
        ("read_entities", {"entity_ids": []}),
        ("read_entities", {"entity_ids": ["sensor.a"], "template": "{{ 1 }}"}),
        ("energy", {"start": "yesterday", "end": "2026-12-24"}),
        ("energy", {"start": "2026-12-24", "end": "2026-12-01"}),
        ("energy", {"start": "2027-12-24", "end": "2027-12-25"}),
        ("statistics", None),
    ],
)
async def test_only_expected_operations_and_arguments(home, operation, arguments):
    with pytest.raises(DataError):
        await Readings(home, _owner()).async_run(operation, arguments)
