"""Guided setup, pinned certificate, options."""

from __future__ import annotations

from conftest import GOOGLE_KEY, MISTRAL_KEY, start
import pytest
from test_commands import Home
from test_risk import DOOR, LIGHT, WALLBOX

from custom_components.household_assistant.const import DOMAIN
from custom_components.household_assistant.risk import Risk, risk
from homeassistant.config_entries import SOURCE_HASSIO, SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.service_info.hassio import HassioServiceInfo

MISTRAL = {"provider": "mistral", "api_key": MISTRAL_KEY, "model": "mistral-5-flash"}
GOOGLE = {"provider": "google", "api_key": GOOGLE_KEY, "model": "gemini-helium"}
PREFERENCES = {"language": "it", "reading_voice": "voice_it", "monthly_limit_usd": 7.5, "tidy_up": False}


def _fields(result):
    return {str(field): field for field in result["data_schema"].schema}


def _models(server):
    """What the server was told about the providers."""
    return {k: server.configuration[k] for k in ("provider", "api_key", "model", "fallback")}


async def _step(hass, result, data):
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


async def _to_certificate(hass, server, token="test-token"):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    return await _step(hass, result, {"url": server.url, "token": token})


async def test_shows_and_pins_the_fingerprint(hass, server, certificates):
    result = await _to_certificate(hass, server)
    assert result["step_id"] == "certificate"
    shown = result["description_placeholders"]["fingerprint"]
    assert shown.replace(":", "").lower() == certificates[0][1]
    # The token must not leave before the confirmation.
    assert server.requests == []

    result = await _step(hass, result, {"matches": False})
    assert result["errors"] == {"matches": "not_confirmed"}
    assert server.requests == []

    result = await _step(hass, result, {"matches": True})
    assert result["step_id"] == "provider"
    result = await _step(hass, result, {})
    assert result["description_placeholders"]["provider"] == "Mistral"
    result = await _step(hass, result, {"api_key": f" {MISTRAL_KEY} "})
    # Without a Gemini key the fallback is not proposed, but it can be added at once.
    assert result["step_id"] == "fallback"
    assert _fields(result)["fallback"].default() == "none"
    result = await _step(hass, result, {"fallback": "google"})
    assert result["errors"] == {"api_key": "fallback_key_empty"}
    result = await _step(hass, result, {"fallback": "google", "api_key": GOOGLE_KEY})
    assert result["step_id"] == "preferences"
    assert _fields(result)["language"].default() == hass.config.language
    voices = result["data_schema"].schema["reading_voice"].config["options"]
    assert voices == [{"value": "voice_it", "label": "Bruna (it)"}]
    server.refuses = "monthly_limit_usd is wrong"
    result = await _step(hass, result, PREFERENCES)
    assert result["errors"] == {"base": "configuration_refused"}
    server.refuses = ""
    result = await _step(hass, result, PREFERENCES)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["fingerprint"] == certificates[0][1]
    assert _models(server) == {**MISTRAL, "fallback": GOOGLE}
    assert {k: server.configuration[k] for k in PREFERENCES} == PREFERENCES
    assert server.configuration["currency"] == hass.config.currency

    again = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert again["reason"] == "already_configured"


async def test_without_a_key_for_now(hass, server):
    result = await _step(hass, await _to_certificate(hass, server), {"matches": True})
    for data in ({}, {}, {"fallback": "none"}):
        result = await _step(hass, result, data)
    result = await _step(hass, result, {"language": "en", "monthly_limit_usd": 10, "tidy_up": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY and server.configuration is None


# --- The app --------------------------------------------------------------


def _discovery(server, certificates, slug="a1b2_household_assistant", **more):
    config = {"host": "127.0.0.1", "port": server.port, "token": server.token, "fingerprint": certificates[0][1], **more}
    return HassioServiceInfo(config=config, name="Household Assistant", slug=slug, uuid="1234")


async def _discover(hass, discovery):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_HASSIO}, data=discovery)


async def test_found_by_the_supervisor(hass, server, certificates):
    result = await _discover(hass, _discovery(server, certificates))
    assert (result["step_id"], result["description_placeholders"]) == ("hassio_confirm", {"app": "Household Assistant"})
    assert server.requests == []
    result = await _step(hass, result, {})
    for data in (
        {},
        {"api_key": MISTRAL_KEY},
        {"fallback": "none"},
        {"language": "en", "monthly_limit_usd": 10, "tidy_up": True},
    ):
        result = await _step(hass, result, data)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert (entry.data["url"], entry.data["app"]) == (server.url, "a1b2_household_assistant")

    # Reinstalled: new token. Only the same app can update the entry.
    server.token = "new-token"
    for slug, token in (("other_app", "test-token"), ("a1b2_household_assistant", "new-token")):
        result = await _discover(hass, _discovery(server, certificates, slug))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert result["reason"] == "already_configured" and entry.data["token"] == token


async def test_a_connection_changed_by_hand_is_not_undone_by_the_app(hass, server, certificates, entry):
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "app": "a1b2_household_assistant"})
    await start(hass, entry)
    result = await _step(hass, await _reconfigure(hass, entry, "connection"), {"url": server.url})
    assert (await _step(hass, result, {"matches": True}))["reason"] == "reconfigure_successful"
    assert "app" not in entry.data and entry.data["keys"] == {"google": GOOGLE_KEY}
    before = dict(entry.data)
    await _discover(hass, _discovery(server, certificates, port=1, token="old-app"))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data == before


async def test_an_entry_made_by_hand_is_not_touched(hass, server, certificates, entry):
    await start(hass, entry)
    before = dict(entry.data)
    result = await _discover(hass, _discovery(server, certificates, port=1))
    assert result["reason"] == "already_configured" and entry.data == before


@pytest.mark.parametrize("wrong", [{"fingerprint": "abc"}, {"port": "x"}, {"token": None, "host": None}])
async def test_incomplete_discovery(hass, server, certificates, wrong):
    result = await _discover(hass, _discovery(server, certificates, **wrong))
    assert result["reason"] == "invalid_discovery_info"


# --- Changes --------------------------------------------------------------


async def _reconfigure(hass, entry, step):
    return await _step(hass, await entry.start_reconfigure_flow(hass), {"next_step_id": step})


async def _choose(hass, entry, provider):
    return await _step(hass, await _reconfigure(hass, entry, "provider"), {"provider": provider})


async def test_mistral_first_and_gemini_as_fallback(hass, server, entry):
    await start(hass, entry)
    assert _models(server) == {**GOOGLE, "fallback": None}

    result = await _choose(hass, entry, "mistral")
    assert _fields(result)["model"].default() == "mistral-5-flash"
    # Without a Mistral key there is no change to Mistral: the chat on Google stays on.
    result = await _step(hass, result, {"model": "mistral-5-flash"})
    assert result["errors"] == {"api_key": "key_empty"}

    # The Google key is already there: the fallback is proposed on and it only takes a confirmation.
    result = await _step(hass, result, {"api_key": MISTRAL_KEY})
    assert result["step_id"] == "fallback"
    assert _fields(result)["fallback"].default() == "google"
    assert entry.data["provider"] == "google"
    result = await _step(hass, result, {})
    assert result["reason"] == "reconfigure_successful"
    assert _models(server) == {**MISTRAL, "fallback": GOOGLE}
    # The page does not know who is behind: it cannot name it.
    config = repr(hass.data["frontend_panels"]["household-assistant"].config).lower()
    assert "mistral" not in config and "gemini" not in config

    # Fallback removed: its key stays saved but does not leave, and the choice is remembered.
    result = await _step(hass, await _choose(hass, entry, "mistral"), {})
    await _step(hass, result, {"fallback": "none"})
    assert _models(server) == {**MISTRAL, "fallback": None}
    assert entry.data["keys"] == {"google": GOOGLE_KEY, "mistral": MISTRAL_KEY}
    result = await _step(hass, await _choose(hass, entry, "mistral"), {})
    assert _fields(result)["fallback"].default() == "none"


async def test_swapping_roles_without_mixing_the_keys(hass, server, entry_with_fallback):
    await start(hass, entry_with_fallback)
    first = await _choose(hass, entry_with_fallback, "google")
    second = await _step(hass, first, {"model": "gemini-other"})
    # No form shows a saved key.
    for form in (first, second):
        shown = repr(form) + repr(form["data_schema"].schema)
        assert GOOGLE_KEY not in shown and MISTRAL_KEY not in shown
    await _step(hass, second, {"fallback": "mistral"})
    assert _models(server) == {**GOOGLE, "model": "gemini-other", "fallback": MISTRAL}
    pairs = set()
    for _, body in server.calls("PUT", "/v1/configuration"):
        pairs |= {(c["provider"], c["api_key"]) for c in (body, body["fallback"])}
    assert pairs == {("google", GOOGLE_KEY), ("mistral", MISTRAL_KEY)}


async def test_changing_the_preferences(hass, server, entry):
    await start(hass, entry)
    result = await _reconfigure(hass, entry, "preferences")
    result = await _step(hass, result, PREFERENCES)
    assert result["reason"] == "reconfigure_successful"
    assert {k: entry.data[k] for k in PREFERENCES} == PREFERENCES and entry.data["keys"] == {"google": GOOGLE_KEY}
    assert {k: server.configuration[k] for k in PREFERENCES} == PREFERENCES
    # Without the server the voices are unknown, but the form opens and says what is wrong.
    await server.stop()
    result = await _reconfigure(hass, entry, "preferences")
    assert result["data_schema"].schema["reading_voice"].config["options"] == []
    assert (await _step(hass, result, PREFERENCES))["errors"] == {"base": "server_unreachable"}


async def test_certificate_swapped_during_the_confirmation(hass, server, certificates):
    result = await _to_certificate(hass, server)
    await server.stop()
    server.ssl_context = certificates[1][0]
    await server.start()
    result = await _step(hass, result, {"matches": True})
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "different_certificate"}
    assert server.requests == []


async def test_wrong_token(hass, server):
    result = await _step(hass, await _to_certificate(hass, server, token="wrong"), {"matches": True})
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "wrong_token"}


async def test_server_off_and_bad_addresses(hass, server):
    await server.stop()
    result = await _to_certificate(hass, server)
    assert result["errors"] == {"base": "server_unreachable"}
    for url in ("http://127.0.0.1:1", "https://user:pass@127.0.0.1", "https://127.0.0.1/path", "example.org"):
        result = await _step(hass, result, {"url": url, "token": "x"})
        assert result["errors"] == {"url": "invalid_url"}, url


async def test_stranger_certificate_after_the_start(hass, server, certificates, entry):
    await server.stop()
    server.ssl_context = certificates[1][0]
    await server.start()
    await start(hass, entry)
    # Neither token nor key may reach a server with another certificate.
    assert server.requests == []
    assert ir.async_get(hass).async_get_issue(DOMAIN, "different_certificate")

    result = await _reconfigure(hass, entry, "connection")
    result = await _step(hass, result, {"url": server.url})
    result = await _step(hass, result, {"matches": True})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["token"] == server.token
    assert entry.data["fingerprint"] == certificates[1][1]
    assert entry.data["keys"] == {"google": GOOGLE_KEY}
    assert server.configuration is not None
    assert not ir.async_get(hass).async_get_issue(DOMAIN, "different_certificate")


async def test_a_changed_token_asks_for_the_new_one(hass, server, entry):
    server.token = "new"
    await start(hass, entry)
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["step_id"] == "reauth_confirm"
    assert (await _step(hass, flow, {"token": "wrong"}))["errors"] == {"base": "wrong_token"}
    result = await _step(hass, flow, {"token": "new"})
    assert result["reason"] == "reauth_successful"
    assert server.configuration is not None


# --- Options --------------------------------------------------------------


async def _options(hass, entry, step, data=None):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == ["control", "reminders", "cameras", "pages"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})
    if data is not None:
        result = await hass.config_entries.options.async_configure(result["flow_id"], data)
        await hass.async_block_till_done(wait_background_tasks=True)
    return result


async def test_every_page_keeps_the_others(hass, server, entry):
    hass.services.async_register("notify", "mobile_app_phone", lambda call: None)
    hass.services.async_register("notify", "send_message", lambda call: None)
    hass.states.async_set("notify.tablet", "unknown", {"friendly_name": "Tablet"})
    await start(hass, entry)
    page = await _options(hass, entry, "reminders")
    offered = {o["value"]: o["label"] for o in page["data_schema"].schema["notify"].config["options"]}
    assert offered == {"mobile_app_phone": "mobile_app_phone", "notify.tablet": "Tablet"}
    await _options(hass, entry, "reminders", {
        "notify": ["mobile_app_phone", "notify.tablet"], "time": "08:30:00", "days_before": 5})  # fmt: skip
    await _options(hass, entry, "control", {"run_entities": ["switch.a"], "never_entities": ["switch.b"]})
    await _options(hass, entry, "cameras", {"frigate_url": " http://frigate.example.org:5000/ "})
    await _options(hass, entry, "pages", {"show_panel": True, "title": "Jeeves", "show_recipes": False, "admin_only": True})
    assert entry.options == {
        "notify": ["mobile_app_phone", "notify.tablet"], "time": "08:30:00", "days_before": 5,
        "run_entities": ["switch.a"], "ask_entities": [], "never_entities": ["switch.b"],
        "frigate_url": "http://frigate.example.org:5000",
        "show_panel": True, "title": "Jeeves", "show_recipes": False, "admin_only": True,
    }  # fmt: skip
    assert server.configuration["frigate_url"] == "http://frigate.example.org:5000"
    # A phone that is off stays among the choices.
    hass.services.async_remove("notify", "mobile_app_phone")
    page = await _options(hass, entry, "reminders")
    assert "mobile_app_phone" in {o["value"] for o in page["data_schema"].schema["notify"].config["options"]}


async def test_wrong_options(hass, server, entry):
    await start(hass, entry)
    for url in ("frigate.example.org", "http://u:p@frigate.example.org", "http://frigate.example.org/api"):
        assert (await _options(hass, entry, "cameras", {"frigate_url": url}))["errors"] == {
            "frigate_url": "invalid_frigate_url"}, url  # fmt: skip
    result = await _options(hass, entry, "control", {"run_entities": ["switch.a"], "never_entities": ["switch.a"]})
    assert result["errors"] == {"base": "entity_twice"}
    with pytest.raises(InvalidData):  # only what can be controlled
        await _options(hass, entry, "control", {"run_entities": ["sensor.a"]})
    assert (await _options(hass, entry, "cameras", {}))["type"] is FlowResultType.CREATE_ENTRY


async def test_chosen_entities(hass, server, entry, hass_client):
    """The three lists count as much as the labels, and follow an entity that is renamed."""
    await start(hass, entry)
    await _options(hass, entry, "control", {
        "run_entities": [WALLBOX, DOOR], "ask_entities": [LIGHT], "never_entities": ["switch.pump"]})  # fmt: skip
    home = Home(hass, server, await hass_client())
    home.services()
    er.async_get(hass).async_get_or_create("switch", "test", "1", suggested_object_id="pump")
    for entity_id in (WALLBOX, DOOR, LIGHT, "switch.pump"):
        hass.states.async_set(entity_id, "on", {"friendly_name": entity_id.split(".")[1].replace("_", " ")})
    hass.states.async_set("light.group", "on", {"friendly_name": "Lights", "entity_id": [LIGHT, "switch.pump"]})
    assert (await home.control((WALLBOX, "turn_off")))[0]["result"] == "done"
    assert (await home.control((LIGHT, "turn_off")))[0]["result"] == "needs_confirmation"
    # No choice takes the confirmation away from a lock.
    assert (await home.control((DOOR, "unlock")))[0]["result"] == "needs_confirmation"
    for entity_id in ("switch.pump", "light.group"):
        assert "cannot be controlled" in (await home.control((entity_id, "turn_off")))[0]
    er.async_get(hass).async_update_entity("switch.pump", new_entity_id="switch.well")
    await hass.async_block_till_done()
    hass.states.async_set("switch.well", "on", {"friendly_name": "Well"})
    assert entry.options["never_entities"] == ["switch.well"]
    assert "cannot be controlled" in (await home.control(("switch.well", "turn_off")))[0]


async def test_a_deleted_entity_leaves_no_permission_behind(hass, server, entry):
    """A new device that gets the freed identifier has not been chosen by anybody."""
    await start(hass, entry)
    registry = er.async_get(hass)
    for name in ("plug", "lamp", "pump"):
        registry.async_get_or_create("switch", "test", name, suggested_object_id=name)
    await _options(hass, entry, "control", {
        "run_entities": ["switch.plug"], "ask_entities": ["switch.lamp"], "never_entities": ["switch.pump"]})  # fmt: skip
    for name in ("plug", "lamp", "pump"):
        registry.async_remove(f"switch.{name}")
    await hass.async_block_till_done()
    lists = [entry.options[f"{which}_entities"] for which in ("run", "ask", "never")]
    assert lists == [[], ["switch.lamp"], ["switch.pump"]]
    for entity_id, name in (("switch.plug", "Space heater"), ("switch.lamp", "Lamp"), ("switch.pump", "Lamp")):
        hass.states.async_set(entity_id, "off", {"friendly_name": name})
    risks = [risk(hass, hass.states.get(f"switch.{name}")) for name in ("plug", "lamp", "pump")]
    assert risks == [Risk.ASKS, Risk.ASKS, Risk.NEVER]


async def test_reserved_to_administrators(hass, server, entry, hass_client, hass_read_only_access_token):
    await start(hass, entry)
    other = await hass_client(hass_read_only_access_token)
    assert (await other.get("/api/household_assistant/conversations")).status == 200
    await _options(hass, entry, "pages", {"show_panel": True, "show_recipes": True, "admin_only": True})
    response = await other.get("/api/household_assistant/conversations")
    assert (response.status, (await response.json())["code"]) == (403, "admin_only")
    assert (await (await hass_client()).get("/api/household_assistant/conversations")).status == 200
    assert hass.data["frontend_panels"]["household-assistant"].require_admin is True


# --- Other MCP servers ----------------------------------------------------


async def test_mcp_servers(hass, server, entry):
    await start(hass, entry)
    flows = hass.config_entries.subentries
    result = await flows.async_init((entry.entry_id, "mcp_server"), context={"source": SOURCE_USER})
    good = {"name": "weather", "url": "http://mcp.example.org:9000/mcp", "token": "secret", "tools": ["forecast", " "]}
    for wrong, field in (({"name": "Weather!"}, "name"), ({"url": "ftp://x"}, "url"), ({"tools": [" "]}, "tools"),
                         ({"tools": ["bad tool name!"]}, "tools"), ({"tools": [f"t{n}" for n in range(51)]}, "tools"),
                         ({"tools": ["x" * 65]}, "tools"), ({"url": "http://server:port/mcp"}, "url"),
                         ({"url": "http://mcp.example.org/a b"}, "url"), ({"url": "http://"}, "url"),
                         ({"token": "sécret"}, "token")):  # fmt: skip
        result = await flows.async_configure(result["flow_id"], good | wrong)
        assert set(result["errors"]) == {field}
        assert "secret" not in repr(result["data_schema"].schema)
    result = await flows.async_configure(result["flow_id"], good)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await entry.runtime_data.async_sync()
    assert server.configuration["mcp_servers"] == [
        {"name": "weather", "url": "http://mcp.example.org:9000/mcp", "headers": {"Authorization": "Bearer secret"},
         "tools": ["forecast"]}]  # fmt: skip
    again = await flows.async_init((entry.entry_id, "mcp_server"), context={"source": SOURCE_USER})
    assert (await flows.async_configure(again["flow_id"], good))["errors"] == {"name": "name_taken"}

    (subentry,) = entry.subentries.values()
    result = await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)
    del good["token"]
    result = await flows.async_configure(result["flow_id"], good | {"tools": ["forecast", "alerts"]})
    assert result["reason"] == "reconfigure_successful"
    await entry.runtime_data.async_sync()
    assert server.configuration["mcp_servers"][0] | {"url": ""} == {
        "name": "weather", "url": "", "headers": {}, "tools": ["forecast", "alerts"]}  # fmt: skip
