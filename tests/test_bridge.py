"""The bridge between the browser and the server."""

from __future__ import annotations

import asyncio
import json
from urllib.parse import quote

import aiohttp
from aiohttp import web
from conftest import GOOGLE_KEY, MISTRAL_KEY, start
import pytest

from custom_components.household_assistant.turn import Sorter
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.helpers import entity_registry as er

CONVERSATION = "11111111-2222-3333-4444-555555555555"
BASE = "/api/household_assistant"
MESSAGES = f"{BASE}/conversations/{CONVERSATION}/messages"
STREAM = f"{BASE}/conversations/{CONVERSATION}/stream"


@pytest.fixture
async def browser(hass, server, entry, hass_client):
    await start(hass, entry)
    return await hass_client()


async def test_a_login_is_needed(browser, hass_client_no_auth):
    anonymous = await hass_client_no_auth()
    for method, path in (
        ("GET", f"{BASE}/settings"),
        ("GET", f"{BASE}/conversations"),
        ("POST", MESSAGES),
        ("DELETE", f"{BASE}/conversations/{CONVERSATION}"),
        ("POST", f"{BASE}/attachments"),
        ("GET", f"{BASE}/attachments/1"),
        ("POST", f"{BASE}/transcription"),
        ("POST", f"{BASE}/commands/{'a' * 32}"),
        ("POST", f"{MESSAGES}/2/speech"),
        ("GET", f"{BASE}/recipes"),
        ("PUT", f"{BASE}/recipes/1"),
    ):
        assert (await anonymous.request(method, path)).status == 401


async def test_the_person_comes_from_home_assistant(server, browser, hass_admin_user):
    hass_admin_user.name = "Niccolò"
    response = await browser.get(
        f"{BASE}/conversations?user=other", headers={"X-User-Id": "impostor", "X-User-Name": "Impostor"}
    )
    assert response.status == 200
    ((headers, _),) = server.calls("GET", "/v1/conversations")
    assert headers["X-User-Id"] == hass_admin_user.id
    assert headers["X-User-Name"] == quote("Niccolò")
    assert "impostor" not in json.dumps(headers).lower()


@pytest.mark.parametrize(
    ("header", "language"),
    [
        ("it", "it"),
        ("pt-BR,pt;q=0.9", "pt-BR"),
        ("zh-Hant-TW", "zh-Hant-TW"),
        ("*", "en"),
        ("x\u00ff, it", "en"),
        ("", "en"),
    ],
)
async def test_language_of_the_person(server, browser, header, language):
    await browser.get(f"{BASE}/conversations", headers={"Accept-Language": header})
    assert server.calls("GET", "/v1/conversations")[-1][0]["X-User-Language"] == language


async def test_strange_identifiers_do_not_reach_the_server(server, browser):
    before = len(server.requests)
    for path in (
        f"{BASE}/attachments/..%2Fhealth",
        f"{BASE}/conversations/..%2F..%2Fhealth/messages",
        f"{BASE}/configuration",
    ):
        assert (await browser.get(path)).status in (400, 404)
    assert len(server.requests) == before


async def test_events_pass_at_once(server, browser):
    server.go_ahead = asyncio.Event()
    response = await browser.post(MESSAGES, json={"text": "hi"})
    assert response.content_type == "text/event-stream"
    # The first event arrives while the server is still working.
    async with asyncio.timeout(3):
        first = await response.content.readuntil(b"\n\n")
    assert first == b'event: text\ndata: {"delta": "Hello"}\n\n'
    server.go_ahead.set()
    assert await response.content.read() == b'event: done\ndata: {"message_id": 2}\n\n'
    await asyncio.sleep(0.05)
    assert server.stopped == []


async def test_the_cost_reaches_the_browser(server, browser):
    server.conversations[CONVERSATION] = {"id": CONVERSATION, "title": "", "messages": []}
    server.events = [
        ("text", {"delta": "Hello"}),
        ("cost", {"cost": 0.012, "currency": "EUR"}),
        ("done", {"message_id": 2}),
    ]
    body = await (await browser.post(MESSAGES, json={"text": "hi"})).text()
    assert 'event: cost\ndata: {"cost": 0.012, "currency": "EUR"}\n\n' in body
    assert (await (await browser.get(MESSAGES)).json())["cost"] == 0.012


async def test_closed_browser_the_answer_goes_on(server, browser):
    server.conversations[CONVERSATION] = {"id": CONVERSATION, "title": "", "messages": []}
    server.go_ahead = asyncio.Event()
    response = await browser.post(MESSAGES, json={"text": "hi"})
    await response.content.readuntil(b"\n\n")
    response.close()
    await asyncio.sleep(0.1)
    assert server.stopped == []
    assert (await (await browser.get(MESSAGES)).json())["in_progress"] is True
    busy = await browser.post(MESSAGES, json={"text": "more"})
    assert (busy.status, (await busy.json())["code"]) == (409, "conversation_busy")

    # Another window resumes from the first event and reaches the end.
    resumed = await browser.get(STREAM)
    server.go_ahead.set()
    assert await resumed.content.read() == (
        b'event: text\ndata: {"delta": "Hello"}\n\nevent: done\ndata: {"message_id": 2}\n\n'
    )
    assert (await browser.get(STREAM)).status == 404
    data = await (await browser.get(MESSAGES)).json()
    assert data["in_progress"] is False
    assert [m["text"] for m in data["messages"]] == ["hi", "Hello"]


async def test_stop_cuts_a_deaf_server_too(server, browser, monkeypatch):
    monkeypatch.setattr("custom_components.household_assistant.turn.STOP_TIMEOUT", 0.1)
    server.go_ahead = asyncio.Event()
    response = await browser.post(MESSAGES, json={"text": "hi"})
    await response.content.readuntil(b"\n\n")
    assert (await browser.post(f"{BASE}/conversations/{CONVERSATION}/stop")).status == 200
    assert server.stopped == [CONVERSATION]
    assert '"code": "interrupted"' in (await response.content.read()).decode()
    assert (await browser.get(STREAM)).status == 404


async def test_ha_request_run_and_hidden_from_the_browser(hass, server, browser):
    hass.states.async_set("sensor.hall", "21", {"unit_of_measurement": "°C"})
    good, unknown = "a" * 32, "b" * 32
    server.events = [
        ("ha_request", {"id": good, "operation": "read_entities", "arguments": {"entity_ids": ["sensor.hall"]}}),
        ("ha_request", {"id": unknown, "operation": "call_service", "arguments": {}}),
        ("ha_request", {"id": "../health", "operation": "read_entities", "arguments": {}}),
        ("text", {"delta": "21 degrees"}),
        ("done", {"message_id": 2}),
    ]
    server.pause = 0.1
    body = await (await browser.post(MESSAGES, json={"text": "hi"})).text()
    assert "ha_request" not in body and "21 degrees" in body
    assert server.ha_answers[good]["data"]["entities"][0]["state"] == "21"
    assert server.ha_answers[unknown]["result"] == "error"
    assert len(server.ha_answers) == 2


async def test_turn_stopped_during_a_reading(server, browser, monkeypatch):
    """The reading is cancelled and sends nothing more to the server."""
    monkeypatch.setattr("custom_components.household_assistant.turn.STOP_TIMEOUT", 0.1)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def slow(_self, _operation, _arguments):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr("custom_components.household_assistant.home_data.Readings.async_run", slow)
    server.events = [
        ("ha_request", {"id": "c" * 32, "operation": "energy", "arguments": {}}),
        ("done", {"message_id": 2}),
    ]
    server.go_ahead = asyncio.Event()
    response = await browser.post(MESSAGES, json={"text": "hi"})
    await asyncio.wait_for(started.wait(), 3)
    await browser.post(f"{BASE}/conversations/{CONVERSATION}/stop")
    await asyncio.wait_for(cancelled.wait(), 3)
    assert "interrupted" in await response.text()
    assert server.ha_answers == {}


async def test_delete_a_conversation(server, browser, hass_admin_user):
    path = f"{BASE}/conversations/{CONVERSATION}"
    server.conversations[CONVERSATION] = {"id": CONVERSATION, "title": "", "messages": []}
    server.stubborn[CONVERSATION] = (409, "conversation_busy", "Wait.")
    busy = await browser.delete(path)
    assert (busy.status, await busy.json()) == (409, {"message": "Wait.", "code": "conversation_busy"})
    server.stubborn.clear()
    assert await (await browser.delete(path, headers={"X-User-Id": "impostor"})).json() == {"deleted": True}
    for headers, _ in server.calls("DELETE", f"/v1/conversations/{CONVERSATION}"):
        assert headers["X-User-Id"] == hass_admin_user.id
    # Still open somewhere else: a clear error, and it is not born again.
    for response in (await browser.delete(path), await browser.post(MESSAGES, json={"text": "hi"})):
        data = await response.json()
        assert (response.status, data["code"]) == (404, "not_found") and "deleted" in data["message"]
    assert CONVERSATION not in server.conversations
    before = len(server.requests)
    for strange in ("..%2Fhealth", "x", f"{CONVERSATION}%2F.."):
        assert (await browser.delete(f"{BASE}/conversations/{strange}")).status in (400, 404, 405)
    assert (await browser.delete(f"{BASE}/conversations")).status == 405
    assert len(server.requests) == before


async def test_proposals(server, browser, hass_admin_user, hass_client_no_auth):
    server.proposals = [
        {"id": n, "type": "duplicate", "summary": f"Merge {n}", "reason": "x", "entries": [], "changes": [],
         "created_at": "2026-12-25T02:15:00.000Z"} for n in (1, 2, 3)]  # fmt: skip
    server.outdated = {3}
    base = f"{BASE}/proposals"
    assert (await (await hass_client_no_auth()).post(f"{base}/1/apply")).status == 401
    assert [p["id"] for p in (await (await browser.get(base)).json())["proposals"]] == [1, 2, 3]
    assert (await (await browser.post(f"{base}/1/apply")).json())["summary"] == "Merge 1"
    ((headers, _),) = server.calls("POST", "/v1/proposals/1/apply")
    assert headers["X-User-Id"] == hass_admin_user.id
    assert (await browser.post(f"{base}/2/ignore")).status == 200
    changed = await browser.post(f"{base}/3/apply")
    assert (changed.status, (await changed.json())["code"]) == (409, "proposal_outdated")
    for strange in ("3/delete", "..%2Fhealth/apply", "x/ignore"):
        assert (await browser.post(f"{base}/{strange}")).status in (400, 404)


async def test_cameras_according_to_the_permissions(hass, server, browser, hass_admin_user, monkeypatch):
    registry = er.async_get(hass)
    for name in ("door", "garden", "birdseye"):
        registry.async_get_or_create("camera", "frigate", f"entry:camera:{name}", suggested_object_id=name)
    registry.async_get_or_create("camera", "other", "entry:camera:stranger")

    async def seen():
        await browser.get(f"{BASE}/conversations", headers={"X-User-Cameras": "all"})
        return server.calls("GET", "/v1/conversations")[-1][0]["X-User-Cameras"]

    assert await seen() == "door,garden"
    monkeypatch.setattr(
        type(hass_admin_user.permissions),
        "check_entity",
        lambda _self, entity_id, key: key == POLICY_READ and "garden" in entity_id,
    )
    assert await seen() == "garden"


async def test_media_with_ranges_and_signed_address(hass, server, browser, hass_ws_client, hass_client_no_auth):
    clip = "d" * 32
    server.media = {clip: ("video/mp4", bytes(range(200))), "thumbnail": ("", b"jpeg")}
    path = f"{BASE}/media/{clip}"
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id({"type": "auth/sign_path", "path": path, "expires": 60})
    signed = (await ws.receive_json())["result"]["path"]
    # The <video> tag does not send the login: the signed address is enough, and only for that file.
    anonymous = await hass_client_no_auth()
    assert (await anonymous.get(path)).status == 401
    assert (await anonymous.get(signed.replace(clip, "e" * 32))).status == 401
    response = await anonymous.get(signed, headers={"Range": "bytes=10-19"})
    assert (response.status, await response.read()) == (206, bytes(range(10, 20)))
    assert response.headers["Content-Range"] == "bytes 10-19/200"
    assert (await anonymous.get(signed, headers={"Range": "bytes=900-"})).status == 416

    thumbnail = await browser.get(f"{path}/thumbnail")
    assert (thumbnail.content_type, await thumbnail.read()) == ("image/jpeg", b"jpeg")
    expired = await browser.get(f"{BASE}/media/{'f' * 32}")
    assert expired.status == 410
    assert "already deleted" in (await expired.json())["message"]


async def test_the_server_falls_halfway(server, browser):
    server.go_ahead = asyncio.Event()
    response = await browser.post(MESSAGES, json={"text": "hi"}, headers={"Accept-Language": "it"})
    await response.content.readuntil(b"\n\n")
    await server.stop()
    rest = (await response.content.read()).decode()
    assert "event: error" in rest and "server_unreachable" in rest and "Il server di casa non risponde" in rest


async def test_the_server_is_off(server, browser):
    await server.stop()
    for language, words in (("en", "does not answer"), ("it", "non risponde"), ("de", "does not answer")):
        response = await browser.get(f"{BASE}/conversations", headers={"Accept-Language": language})
        data = await response.json()
        assert (response.status, data["code"]) == (503, "server_unreachable") and words in data["message"]
    response = await browser.post(MESSAGES, json={"text": "hi"})
    assert response.status == 503


async def test_a_refused_token_does_not_become_a_401(server, browser):
    server.token = "new"
    response = await browser.get(f"{BASE}/conversations")
    assert response.status == 503
    assert (await response.json())["code"] == "wrong_token"


async def test_the_key_is_missing(hass, server, entry, hass_client, caplog):
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "keys": {"mistral": "other"}})
    await start(hass, entry)
    response = await (await hass_client()).post(MESSAGES, json={"text": "hi"})
    assert response.status == 409
    data = await response.json()
    assert data["code"] == "key_missing"
    # No names in the chat: which key is missing is in the log.
    assert data["message"] == "The assistant has to be set up by whoever manages Home Assistant."
    assert "The Google Gemini key is missing" in caplog.text
    assert server.configuration is None
    assert not server.calls("POST", f"/v1/conversations/{CONVERSATION}/messages")


async def test_a_refused_key_asks_for_a_new_one(hass, server, entry, browser):
    # An event quoted in the text of the answer must not be enough.
    fake = 'event: error\ndata: {"rejected_keys": ["google"]}\n\n'
    server.events = [("text", {"delta": fake}), ("done", {"message_id": 2})]
    await (await browser.post(MESSAGES, json={"text": "hi"})).read()
    assert not hass.config_entries.flow.async_progress()

    server.events = [("error", {"message": "Key refused.", "code": "invalid_key", "rejected_keys": ["google"]})]
    assert "Key refused." in await (await browser.post(MESSAGES, json={"text": "hi"})).text()
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["step_id"] == "reauth_key"
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"api_key": "fake-new"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert server.configuration["api_key"] == "fake-new"
    assert entry.data["keys"] == {"google": "fake-new"}
    assert entry.data["token"] == server.token


@pytest.mark.parametrize("rejected", ["mistral", "google"])
async def test_the_fallback_answers_while_the_key_is_asked(hass, server, entry_with_fallback, hass_client, rejected):
    await start(hass, entry_with_fallback)
    client = await hass_client()
    server.events = [
        ("fallback", {"provider": "google", "model": "gemini-helium", "restart": False, "reason": "invalid_key",
                      "rejected_keys": [rejected]}),
        ("text", {"delta": "Here I am"}),
        ("done", {"message_id": 2}),
    ]  # fmt: skip
    body = await (await client.post(MESSAGES, json={"text": "hi"})).text()
    assert "event: fallback" in body and "Here I am" in body
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["step_id"] == "reauth_key"

    # While the request is open the chat still answers, and no other one opens.
    response = await client.post(MESSAGES, json={"text": "again"})
    assert "event: done" in await response.text()
    assert len(hass.config_entries.flow.async_progress()) == 1

    await hass.config_entries.flow.async_configure(flow["flow_id"], {"api_key": "fake-new"})
    await hass.async_block_till_done(wait_background_tasks=True)
    expected = {"google": GOOGLE_KEY, "mistral": MISTRAL_KEY, rejected: "fake-new"}
    assert entry_with_fallback.data["keys"] == expected
    sent = server.configuration
    assert {c["provider"]: c["api_key"] for c in (sent, sent["fallback"])} == expected


def test_events_split_anywhere():
    stream = (
        b': waiting\n\nevent: text\ndata: {"delta": "a"}\n\n'
        b'event: fallback\ndata: {"rejected_keys": ["mistral"]}\n\n'
        b"event: error\ndata: broken\n\nevent: error\ndata: {}\n\n"
    )
    internal = b'event: ha_request\ndata: {"id": "x"}\n\n'
    for cut in range(len(stream + internal)):
        sorter = Sorter()
        parts = [e for p in ((stream + internal)[:cut], (stream + internal)[cut:]) for e in sorter.sort(p)]
        assert b"".join(browser for _, _, browser in parts) == stream
        assert [name for name, data, _ in parts if data is not None] == ["fallback", "error", "ha_request"]


@pytest.mark.parametrize("code", ["model_not_allowed", "model_error"])
async def test_a_missing_subscription_does_not_ask_for_a_key(hass, server, browser, code):
    """The key is right, the message arrives as it is."""
    server.events = [("error", {"message": "To be set up.", "code": code, "rejected_keys": []})]
    response = await browser.post(MESSAGES, json={"text": "hi"})
    assert "To be set up." in await response.text()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not hass.config_entries.flow.async_progress()


async def test_a_server_without_the_key_gets_it_and_answers(server, browser):
    server.configuration = None
    response = await browser.post(MESSAGES, json={"text": "hi"})
    body = await response.text()
    assert response.status == 200
    assert "event: done" in body
    assert GOOGLE_KEY not in body
    assert server.configuration["api_key"] == GOOGLE_KEY


async def test_invalid_messages(browser):
    too_many = {"text": "a", "attachments": [1, 2, 3, 4, 5, 6]}  # the server takes 5
    for body in ({"text": " "}, {"text": 1}, {"text": "a", "attachments": ["../1"]}, too_many, {"text": "a" * 20_001}, [1]):
        response = await browser.post(MESSAGES, json=body)
        assert (response.status, (await response.json())["code"]) == (400, "invalid_request")


async def test_stop_and_undo(browser):
    response = await browser.post(f"{BASE}/conversations/{CONVERSATION}/stop")
    assert await response.json() == {"stopped": True}
    response = await browser.post(f"{BASE}/operations/{CONVERSATION}/undo")
    assert (await response.json())["undone"] is True


def _form(content, name, mime):
    form = aiohttp.FormData(quote_fields=False)
    form.add_field("file", content, filename=name, content_type=mime)
    return form


async def test_attachment_there_and_back(browser):
    content = b"%PDF-1.7 " + bytes(300_000)
    response = await browser.post(f"{BASE}/attachments", data=_form(content, "café più.pdf", "application/pdf"))
    assert response.status == 201
    data = await response.json()
    assert (data["name"], data["size"]) == ("café più.pdf", len(content))
    response = await browser.get(f"{BASE}/attachments/{data['id']}")
    assert await response.read() == content
    assert response.content_type == "application/pdf"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


async def test_uploaded_html_does_not_open_in_the_panel(server, browser):
    server.attachments[7] = ("x.html", "text/html", b"<script>1</script>")
    response = await browser.get(f"{BASE}/attachments/7")
    assert response.content_type == "application/octet-stream"
    assert response.headers["Content-Disposition"].startswith("attachment")


async def test_limit_of_25_mb(server, browser):
    limit = 25 * 1024 * 1024
    response = await browser.post(f"{BASE}/attachments", data=_form(bytes(limit), "right.pdf", "application/pdf"))
    assert response.status == 201

    async def without_length():
        for _ in range(26):
            yield bytes(1024 * 1024)

    for too_much in (bytes(limit + 100_000), bytes(limit + 1), without_length()):
        response = await browser.post(f"{BASE}/attachments", data=_form(too_much, "large.pdf", "application/pdf"))
        assert response.status == 413
        assert (await response.json())["code"] == "attachment_too_large"
    assert len(server.attachments) == 1


def _recording(content=b"RIFF....WAVE voice"):
    return _form(content, "dictation.wav", "audio/wav")


async def test_dictation(server, browser, hass_admin_user):
    # The server has just restarted: it gets the key and the recording again.
    server.configuration = None
    content = b"RIFF....WAVE" + bytes(300_000)
    response = await browser.post(f"{BASE}/transcription", data=_recording(content), headers={"X-User-Id": "impostor"})
    assert (response.status, await response.json()) == (200, {"text": "Some dictated text."})
    assert server.configuration["api_key"] == GOOGLE_KEY
    assert server.dictations == [("dictation.wav", "audio/wav", content)]
    headers = server.calls("POST", "/v1/transcription")[-1][0]
    assert headers["X-User-Id"] == hass_admin_user.id

    server.dictated = ""
    assert await (await browser.post(f"{BASE}/transcription", data=_recording())).json() == {"text": ""}
    for form in (b"{}", aiohttp.FormData({"other": "x"}, default_to_multipart=True)):
        assert (await browser.post(f"{BASE}/transcription", data=form)).status == 400


async def test_dictation_over_8_mb(server, browser):
    limit = 8 * 1024 * 1024
    assert (await browser.post(f"{BASE}/transcription", data=_recording(bytes(limit)))).status == 200

    async def without_length():
        for _ in range(9):
            yield bytes(1024 * 1024)

    for too_much in (bytes(limit + 100_000), bytes(limit + 1), without_length()):
        response = await browser.post(f"{BASE}/transcription", data=_recording(too_much))
        assert response.status == 413
        assert (await response.json())["code"] == "recording_too_large"
    assert len(server.dictations) == 1


async def test_dictation_without_the_server(server, browser):
    await server.stop()
    response = await browser.post(f"{BASE}/transcription", data=_recording())
    assert (response.status, (await response.json())["code"]) == (503, "server_unreachable")


async def test_reading_aloud(server, browser, hass_admin_user):
    conversation = (await (await browser.post(f"{BASE}/conversations", json={})).json())["id"]
    await (await browser.post(f"{BASE}/conversations/{conversation}/messages", json={"text": "hi"})).read()
    address = f"{BASE}/conversations/{conversation.upper()}/messages/2/speech"
    # The server has just restarted: it gets the key again.
    server.configuration = None
    response = await browser.post(address, json={"part": 1, "text": "other"}, headers={"X-User-Id": "impostor"})
    assert (response.status, await response.read()) == (200, b"ID3 second part")
    assert server.configuration["api_key"] == GOOGLE_KEY
    assert {n: response.headers[n] for n in ("Content-Type", "Cache-Control", "X-Parts", "X-Cost", "X-Currency",
                                             "X-Content-Type-Options")} == {
        "Content-Type": "audio/mpeg", "Cache-Control": "no-store", "X-Parts": "2", "X-Cost": "0.001", "X-Currency": "EUR",
        "X-Content-Type-Options": "nosniff"}  # fmt: skip
    headers, body = server.calls("POST", f"/v1/conversations/{conversation}/messages/2/speech")[-1]
    assert (headers["X-User-Id"], body) == (hass_admin_user.id, {"part": 1})

    response = await browser.post(f"{BASE}/conversations/{conversation}/messages/1/speech", json={"part": 0})
    assert (response.status, (await response.json())["code"]) == (404, "not_found")
    before = len(server.requests)
    for data in (b"x", b"[0]", b"{}", b'{"part": -1}', b'{"part": true}', b'{"part": "0"}'):
        response = await browser.post(address, data=data, headers={"Content-Type": "application/json"})
        assert (response.status, (await response.json())["code"]) == (400, "invalid_request")
    assert len(server.requests) == before


async def test_reading_aloud_is_only_audio(server, browser, monkeypatch):
    async def page(_request):
        return web.Response(text="<script></script>", content_type="text/html")

    await server.stop()
    monkeypatch.setattr(server, "_speech", page)
    await server.start()
    response = await browser.post(f"{MESSAGES}/2/speech", json={"part": 0})
    assert (await response.json())["code"] == "invalid_answer"
