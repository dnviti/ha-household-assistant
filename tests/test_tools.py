"""Tools that other integrations offer to the assistant."""

from __future__ import annotations

import asyncio

from conftest import start
import pytest
from pytest_homeassistant_custom_component.common import MockModule, mock_integration, mock_platform
from test_bridge import BASE, CONVERSATION, MESSAGES

from custom_components.household_assistant import tools as module
from custom_components.household_assistant.tools import AssistantTool
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component

NOTHING = {"type": "object", "properties": {}, "additionalProperties": False}
MONTH = {"type": "object", "properties": {"month": {"type": "string"}}, "required": ["month"], "additionalProperties": False}


def tool(name="water_club_summary", handler=None, **more):
    async def nothing(_hass, _user, _arguments):
        return {"total": 12}

    values = {"description": "Water bills", "parameters": NOTHING, "handler": handler or nothing}
    return AssistantTool(name=name, **(values | more))


async def offer(hass, *tools, domain="water_club"):
    """An integration with a `household_assistant.py` module."""

    class Platform:
        @staticmethod
        async def async_get_tools(_hass):
            if isinstance(tools[0], Exception):
                raise tools[0]
            return list(tools)

    mock_integration(hass, MockModule(domain))
    mock_platform(hass, f"{domain}.household_assistant", Platform)
    assert await async_setup_component(hass, domain, {})
    await hass.async_block_till_done()


@pytest.fixture
async def browser(hass, server, entry, hass_client):
    await start(hass, entry)
    return await hass_client()


def request(server, name, arguments, number="a" * 32):
    server.waits_for_ha = True
    server.events = [
        ("ha_request", {"id": number, "operation": name, "arguments": arguments}), ("done", {"message_id": 2})]  # fmt: skip


async def ask(browser, server):
    await (await browser.post(MESSAGES, json={"text": "how much water?"})).read()
    return server.calls("POST", f"/v1/conversations/{CONVERSATION}/messages")[-1][1], server.ha_answers.get("a" * 32)


async def test_definitions_travel_and_the_call_comes_back(hass, server, browser, hass_admin_user):
    seen = []

    async def handler(_hass, user, arguments):
        seen.append((user.id, arguments))
        return {"total": 30}

    # Loaded after the assistant: it is found all the same.
    await offer(hass, tool(handler=handler, parameters=MONTH, keywords="water acqua", private=True))
    request(server, "water_club_summary", {"month": "2026-11"})
    body, answer = await ask(browser, server)
    assert body["tools"] == [
        {"name": "water_club_summary", "description": "Water bills", "keywords": "water acqua", "parameters": MONTH,
         "private": True, "speaker_permission": "private_data"}]  # fmt: skip
    assert answer == {"result": "ok", "data": {"total": 30}} and seen == [(hass_admin_user.id, {"month": "2026-11"})]


async def test_without_tools_nothing_is_sent(server, browser):
    body, _ = await ask(browser, server)
    assert "tools" not in body


@pytest.mark.parametrize(
    "wrong",
    [{"name": None}, {"description": object()}, {"keywords": ["water"]}, {"private": "no"}, {"handler": None},
     {"parameters": NOTHING | {"properties": []}}, {"parameters": NOTHING | {"required": "month"}}, {"speaker_permission": []}],
)  # fmt: skip
async def test_a_malformed_tool_does_not_break_the_message(hass, server, browser, wrong, caplog):
    values = {"name": "water_club_bad", "description": "x", "parameters": NOTHING, "handler": tool().handler} | wrong
    await offer(hass, AssistantTool(**values), tool())
    body, _ = await ask(browser, server)
    assert [t["name"] for t in body["tools"]] == ["water_club_summary"]
    assert "A tool of water_club was ignored" in caplog.text


@pytest.mark.parametrize("arguments", [{"month": "2026-11", "more": 1}, {}, [1], "x"])
async def test_only_the_arguments_of_the_schema(hass, server, browser, arguments):
    async def handler(*_):
        pytest.fail("it must not run")

    await offer(hass, tool(handler=handler, parameters=MONTH))
    request(server, "water_club_summary", arguments)
    assert (await ask(browser, server))[1] == {"result": "error", "message": "Invalid arguments."}


async def test_only_the_tools_that_were_offered(hass, server, browser):
    await offer(hass, tool())
    request(server, "water_club_other", {})
    assert (await ask(browser, server))[1]["result"] == "error"


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (HomeAssistantError("Only the owner can see this."), "Only the owner can see this."),
        (ValueError("internal detail"), "Home Assistant could not read it."),
        ("text", "water_club_summary answered too much, or not an object."),
        ({"x": "y" * 60_001}, "water_club_summary answered too much, or not an object."),
        ({"x": object()}, "water_club_summary answered something that is not JSON."),
    ],
)
async def test_errors(hass, server, browser, outcome, message):
    async def handler(*_):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    await offer(hass, tool(handler=handler))
    request(server, "water_club_summary", {})
    assert (await ask(browser, server))[1] == {"result": "error", "message": message}


async def test_wrong_definitions_are_ignored(hass, server, browser, caplog):
    good = tool("water_club_good")
    wrong = [
        tool("other_domain"), tool("water_club_UPPER"), tool("water_club_" + "x" * 40), "not a tool",
        tool("water_club_a", parameters={"type": "object"}), tool("water_club_b", parameters={"type": "string"}),
        tool("water_club_c", speaker_permission="everything"),
        tool("water_club_d", parameters=NOTHING | {"description": "x" * 10_001}),
    ]  # fmt: skip
    await offer(hass, *wrong, good)
    body, _ = await ask(browser, server)
    assert [t["name"] for t in body["tools"]] == ["water_club_good"]
    assert caplog.text.count("A tool of water_club was ignored") == len(wrong)


async def test_a_broken_or_slow_integration_does_not_stop_the_chat(hass, server, browser, monkeypatch):
    monkeypatch.setattr(module, "LIST_TIMEOUT", 0.05)
    await offer(hass, ValueError("broken"), domain="broken")

    class Slow:
        @staticmethod
        async def async_get_tools(_hass):
            await asyncio.sleep(10)

    mock_integration(hass, MockModule("slow"))
    mock_platform(hass, "slow.household_assistant", Slow)
    assert await async_setup_component(hass, "slow", {})
    await offer(hass, tool())
    body, _ = await ask(browser, server)
    assert [t["name"] for t in body["tools"]] == ["water_club_summary"]
    assert (await browser.get(f"{BASE}/settings")).status == 200


def test_who_may_use_them_aloud():
    everything = {"private_data", "commands"}
    assert tool().allowed_aloud(everything) and not tool().allowed_aloud({"commands"})
    assert tool(speaker_permission=None).allowed_aloud(set())
    # Personal things never, whatever is switched on.
    assert not tool(private=True, speaker_permission=None).allowed_aloud(everything)
