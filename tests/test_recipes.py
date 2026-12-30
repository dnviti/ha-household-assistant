"""The bridge for the recipes page: checks on what comes in, and errors of the server."""

from __future__ import annotations

import json

from conftest import start
import pytest

BASE = "/api/household_assistant/recipes"
RECIPE = {
    "title": "Cake", "description": "", "notes": "", "keywords": [],
    "data": {"ingredients": ["3 eggs"], "steps": ["Bake."]}, "photo": None,
}  # fmt: skip


@pytest.fixture
async def browser(hass, server, entry, hass_client):
    await start(hass, entry)
    return await hass_client()


async def test_there_and_back(server, browser, hass_admin_user):
    made = await browser.post(BASE, json=RECIPE | {"stranger": 1})
    assert made.status == 201
    number = (await made.json())["recipe"]["id"]
    ((headers, body),) = server.calls("POST", "/v1/recipes")
    assert body == RECIPE and headers["X-User-Id"] == hass_admin_user.id
    assert [r["title"] for r in (await (await browser.get(BASE)).json())["recipes"]] == ["Cake"]
    changed = await browser.put(f"{BASE}/{number}", json=RECIPE | {"version": 1, "notes": "Good."})
    assert (await changed.json())["recipe"]["version"] == 2
    old = await browser.put(f"{BASE}/{number}", json=RECIPE | {"version": 1})
    assert (old.status, (await old.json())["code"]) == (409, "changed_meanwhile")
    assert "operation_id" in await (await browser.delete(f"{BASE}/{number}")).json()
    gone = await browser.get(f"{BASE}/{number}")
    assert (gone.status, (await gone.json())["code"]) == (404, "not_found")


async def test_checked_before_the_server(server, browser):
    before = len(server.requests)
    for body in ([1], {}, RECIPE | {"title": 1}, RECIPE | {"data": []}, RECIPE | {"photo": "1"}, RECIPE | {"photo": True}):
        assert (await browser.post(BASE, json=body)).status == 400, body
    assert (await browser.put(f"{BASE}/1", json=RECIPE)).status == 400  # without the version
    assert (await browser.post(BASE, data="not json")).status == 400
    huge = await browser.post(BASE, data=json.dumps(RECIPE | {"notes": "x" * 200_000}))
    assert (huge.status, (await huge.json())["code"]) == (413, "request_too_large")
    for strange in ("x", "..%2Fhealth", "1%2F.."):
        assert (await browser.get(f"{BASE}/{strange}")).status in (400, 404)
    assert len(server.requests) == before


async def test_server_off_or_token_refused(server, browser):
    server.token = "new"
    response = await browser.get(BASE)
    assert (response.status, (await response.json())["code"]) == (503, "wrong_token")
    await server.stop()
    response = await browser.post(BASE, json=RECIPE)
    assert (response.status, (await response.json())["code"]) == (503, "server_unreachable")
