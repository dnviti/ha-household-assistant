import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from conftest import only

JPEG = b"\xff\xd8\xff\xe0fake"
MP4 = b"\0\0\0\x18ftypmp42" + bytes(range(256)) * 40
RTSP_PASSWORD = "secret-rtsp"
NOW = time.time()
EVENT = {"id": "1798128133.546802-qtlo3g", "camera": "gate", "label": "car", "zones": ["road"], "sub_label": None,
         "start_time": NOW - 3600, "end_time": NOW - 3580, "has_clip": True, "has_snapshot": True,
         "data": {"top_score": 0.87, "recognized_license_plate": "AB 123 CD", "snapshot_frame_time": NOW - 3590}}
PERSON = EVENT | {"id": "1798128200.1-aaaaaa", "camera": "lounge", "label": "person", "data": {}}
EVER = {"start": "2020-01-01", "end": "2099-01-01"}


class Frigate:
    """Answers like Frigate 0.18 on the only paths used; the rest is a mistake of the test."""

    def __init__(self):
        self.asked, self.broken, self.deleted = [], False, False
        self.app = web.Application()
        self.app.router.add_route("*", "/{path:.*}", self.answer)

    async def answer(self, r):
        assert r.method == "GET"
        p = r.match_info["path"].removeprefix("api/")
        self.asked.append((p, dict(r.query)))
        if self.broken:
            return web.Response(status=500)
        if p == "config":
            camera = {"zones": {"road": {}}, "objects": {"track": ["person", "car"]}, "record": {"enabled": True},
                      "ffmpeg": {"inputs": [{"path": f"rtsp://admin:{RTSP_PASSWORD}@192.0.2.9/1"}]}}
            return web.json_response({"cameras": {"gate": camera, "lounge": camera}})
        if p == "stats":
            return web.json_response({"cameras": {"gate": {"camera_fps": 5.0}, "lounge": {"camera_fps": 0}}})
        if p.endswith("recordings/summary"):
            day = datetime.fromtimestamp(NOW - 5 * 86400, ZoneInfo("Europe/Rome")).strftime("%Y-%m-%d")
            return web.json_response([{"day": day, "events": 1, "hours": []}])
        if p == "events/search":
            return web.Response(status=500)
        if p == "events":
            # Not filtered on purpose: the permissions must not depend on Frigate.
            return web.json_response([EVENT, PERSON])
        for e in (EVENT, PERSON):
            if p == f"events/{e['id']}":
                return web.json_response(e)
        if self.deleted or p.startswith("events/1.1-"):
            return web.json_response({"success": False}, status=404)
        if p.endswith("clip.mp4"):
            return web.Response(body=MP4, content_type="video/mp4")
        if p.endswith(".jpg"):
            return web.Response(body=JPEG, content_type="image/jpeg")
        raise AssertionError(f"unexpected path: {p}")


@pytest_asyncio.fixture
async def frigate(house):
    f = Frigate()
    async with TestServer(f.app) as server:
        house.cameras = "gate"
        await house.configure(frigate_url=str(server.make_url("")))
        yield f


async def test_events_and_permissions(house, frigate):
    r, error, _ = await house.tool("camera_events", EVER | {"labels": ["Car"]})
    assert not error and r["total"] == 1 and r["by_label"] == {"car": 1}
    e = r["events"][0]
    assert (e["camera"], e["plate"], e["duration_s"], e["score"]) == ("gate", "AB 123 CD", 20, 0.87)
    assert e["start"] == datetime.fromtimestamp(NOW - 3600, ZoneInfo("Europe/Rome")).strftime("%Y-%m-%d %H:%M:%S")
    assert any("limited time" in n for n in r["notes"])
    filters = next(q for p, q in frigate.asked if p == "events")
    assert filters["cameras"] == "gate" and filters["labels"] == "car"
    for plate, count in (("ab123", 1), ("zz999", 0)):
        r, _, _ = await house.tool("camera_events", EVER | {"plate": plate})
        assert r["total"] == count
    # The search by description that does not answer does not lose the events.
    r, _, _ = await house.tool("camera_events", EVER | {"text": "van"})
    assert r["total"] == 1 and any("does not answer" in n for n in r["notes"])
    # A camera not allowed: neither events, nor images, nor its name in the list.
    for name, a in (("camera_events", EVER | {"cameras": ["lounge"]}), ("camera_look", {"camera": "lounge", "when": "now"}),
                    ("camera_look", {"event_id": PERSON["id"]})):
        assert (await house.tool(name, a))[1], name
    r, _, _ = await house.tool("camera_status", {})
    assert [t["name"] for t in r["cameras"]] == ["gate"] and r["cameras"][0]["working"] is True
    house.cameras = ""
    r, error, _ = await house.tool("camera_status", {})
    assert error and "not allowed" in r


async def test_looking_at_an_event(house, frigate):
    chat = await house.chat()
    ev = await house.write(chat, [["tool", "camera_look", {"event_id": EVENT["id"], "count": 3}], ["text", "A car."]])
    media = only(ev, "media")
    results = json.dumps(house.results())
    assert "1 videos, which can be played" in results and "not the one printed" in results
    assert [m["type"] for m in media].count("clip") == 1 and [m["type"] for m in media].count("image") == 3
    content = house.results()[-1]["result"]["content"]
    assert [c["type"] for c in content] == ["text", "image", "image", "image"]
    assert [i["image"] for i in json.loads(content[0]["text"])["images"]] == [1, 2, 3]
    assert (await house.messages(chat))[1]["data"]["media"] == media

    clip = next(m for m in media if m["type"] == "clip")
    photo = next(m for m in media if m["type"] == "image")

    async def take(m, user="anna", **k):
        headers = house.headers(user) | k.pop("more", {})
        async with house.http.get(f"/v1/media/{m['id']}", headers=headers, **k) as r:
            return r.status, r.headers.get("Content-Type"), await r.read()

    assert await take(photo) == (200, "image/jpeg", JPEG)
    assert await take(clip, params={"thumbnail": "1"}) == (200, "image/jpeg", JPEG)
    assert await take(clip) == (200, "video/mp4", MP4)
    status, _, piece = await take(clip, more={"Range": "bytes=100-199"})
    assert status == 206 and piece == MP4[100:200]
    assert sum(p.endswith("clip.mp4") for p, _ in frigate.asked) == 1
    # Another person, or a permission removed later: it no longer exists, not even in the history.
    assert (await take(photo, "bruno"))[0] == 404
    house.cameras = "lounge"
    assert (await take(photo))[0] == (await take(clip))[0] == 404
    assert (await house.messages(chat))[1]["data"]["media"] == []
    house.cameras = "gate"
    frigate.deleted = True
    status, _, body = await take(photo)
    assert status == 410 and json.loads(body)["code"] == "media_expired"


async def test_now_period_and_limit(house, frigate):
    chat = await house.chat()
    ev = await house.write(chat, [["tool", "camera_look", {"camera": "gate", "when": "now"}], ["text", "ok"]])
    m = only(ev, "media")[0]
    frigate.deleted = True  # it is in no recording, but the picture just seen opens all the same
    async with house.http.get(f"/v1/media/{m['id']}", headers=house.headers("anna")) as r:
        assert r.status == 200
    period = {"camera": "gate", "start": "2026-01-01T10:00", "end": "2026-01-01T10:10"}
    r, error, _ = await house.tool("camera_look", period)
    assert not error and all(i["image"] is None for i in r["images"])
    frigate.deleted = False
    ev = await house.write(chat, [*[["tool", "camera_look", period | {"count": 5}]] * 4, ["text", "ok"]])
    assert len(only(ev, "media")) == 12
    assert house.results()[-1]["isError"]


async def test_wrong_arguments_and_passwords(house, frigate, caplog):
    for a in ({}, {"event_id": "../config"}, {"camera": "gate"}, {"camera": "../../config", "when": "now"},
              {"camera": "gate", "when": "yesterday"}, {"event_id": "1.1-abcdef"},
              {"event_id": EVENT["id"], "camera": "gate", "when": "now"}):
        assert (await house.tool("camera_look", a))[1], a
    assert (await house.tool("camera_events", {"start": "2099-01-01", "end": "2099-01-02"}))[1]
    frigate.broken = True
    r, error, _ = await house.tool("camera_look", {"camera": "gate", "when": "now"})
    assert error and "does not answer" in r
    assert RTSP_PASSWORD not in caplog.text + json.dumps(house.diary())


async def test_without_frigate_the_tools_are_not_there(house):
    await house.configure()
    assert (await house.tool("camera_status", {}))[1]
    await house.write(await house.chat(), "who passed the gate yesterday, look at the cameras")
    assert '"camera_' not in house.commands("prompt")[-1]["message"]
