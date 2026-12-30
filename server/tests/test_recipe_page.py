"""The recipes page: list, writing without the chat, photos, pages of sites."""

import asyncio
import base64
import json

import pytest
from aiohttp import web
from conftest import only
from test_attachments import upload
from test_internet import in_chat, site
from test_recipes import BASE, ld

from household_server import internet
from household_server.archive import Author

PNG = b"\x89PNG\r\n\x1a\n" + b"test photo"
CAKE = {"title": "Apple cake", "description": "Soft.", "notes": "From aunt.", "keywords": ["dessert", " apples "],
        "data": {"ingredients": ["3 apples", ""], "steps": ["Bake."], "servings": "6", "times": {"cook": ""}}, "photo": None}


async def create(house, user="anna", status=201, **fields):
    return await house.call("POST", "/recipes", user, status, json=CAKE | fields)


async def undo(house, operation, user="anna", status=200):
    return await house.call("POST", f"/operations/{operation}/undo", user, status)


async def listed(house, user="anna"):
    return (await house.call("GET", "/recipes", user))["recipes"]


async def test_create_change_archive_undo(house, mariadb):
    made = await create(house)
    r, first = made["recipe"], made["operation_id"]
    assert r["data"] == {"servings": "6", "ingredients": ["3 apples"], "steps": ["Bake."]}
    assert (r["version"], r["description"], r["notes"], r["keywords"], r["photo"], r["attachments"]) == (
        1, "Soft.", "From aunt.", ["dessert", "apples"], None, [])
    entry = mariadb.sql("SELECT * FROM entries")[0]
    assert entry["text"].startswith("Soft.\n\nServings: 6.") and "Notes: From aunt." in entry["text"]
    assert mariadb.sql("SELECT conversation_id FROM operations") == [{"conversation_id": None}]
    assert (await house.api.archive.search(Author("anna"), ["apples"]))["entries"][0]["id"] == r["id"]
    (in_list,) = await listed(house, "bruno")
    assert in_list["ingredients"] == ["3 apples"] and in_list["cuisine"] == "" and in_list["diet"] == []
    assert set(in_list) == {"id", "title", "description", "category", "cuisine", "diet", "servings", "times",
                            "ingredients", "keywords", "photo", "created_at", "updated_at"}

    double = await create(house, status=409)
    assert double["code"] == "already_exists" and "even_if_similar" not in double["message"]

    body = CAKE | {"version": 1, "notes": "", "data": {"ingredients": ["4 apples"], "steps": ["Bake."]}}
    after = await house.call("PUT", f"/recipes/{r['id']}", "bruno", json=body)
    # The form is the whole recipe: what is not there was removed.
    assert after["recipe"]["data"] == {"ingredients": ["4 apples"], "steps": ["Bake."]}
    assert after["recipe"]["notes"] == "" and after["recipe"]["version"] == 2
    old = await house.call("PUT", f"/recipes/{r['id']}", status=409, json=body)
    assert old["code"] == "changed_meanwhile" and "open it again" in old["message"]

    removed = (await house.call("DELETE", f"/recipes/{r['id']}"))["operation_id"]
    assert await listed(house) == []
    for method, k in (("GET", {}), ("DELETE", {}), ("PUT", {"json": body})):
        assert (await house.call(method, f"/recipes/{r['id']}", status=404, **k))["code"] == "not_found"
    await undo(house, removed)
    assert [x["id"] for x in await listed(house)] == [r["id"]]
    await undo(house, after["operation_id"], "bruno")
    assert (await house.call("GET", f"/recipes/{r['id']}"))["notes"] == "From aunt."
    await undo(house, first)
    assert await listed(house) == []


async def test_wrong_requests(house, mariadb):
    for fields in ({"title": 1}, {"keywords": "x"}, {"data": {"image": "https://a.example/x.jpg"}}, {"data": {"doses": "4"}},
                   {"data": [1]}, {"photo": "1"}, {"photo": True}, {"notes": 3}):
        assert (await create(house, status=400, **fields))["code"] == "invalid_request", fields
    for fields in ({"title": " "}, {"data": {"ingredients": ["x"]}}, {"data": {"steps": ["x"]}}):
        assert (await create(house, status=400, **fields))["code"] == "recipe_incomplete"
    assert "password" in (await create(house, status=400, notes="password: house2024"))["message"]
    assert mariadb.sql("SELECT COUNT(*) n FROM entries") == [{"n": 0}]
    r = (await create(house))["recipe"]
    await house.call("PUT", f"/recipes/{r['id']}", status=400, json=CAKE)  # without version
    await house.call("GET", "/recipes", "", 400)
    async with house.http.get("/v1/recipes") as answer:
        assert answer.status == 401
    mariadb.sql("UPDATE entries SET type = 'note'")
    await house.call("GET", f"/recipes/{r['id']}", status=404)


async def test_own_photo_visible_to_all_and_undoable(house, mariadb):
    await house.configure()
    others = (await upload(house, PNG + b"bruno", "b.png", "bruno"))["id"]
    mine = (await upload(house, PNG, "a.png"))["id"]
    text = (await upload(house, b"not a photo", "a.txt"))["id"]
    assert (await create(house, status=404, photo=others))["code"] == "not_found"
    await create(house, status=404, photo=999)
    await create(house, status=400, photo=text)
    assert mariadb.sql("SELECT COUNT(*) n FROM entries") == [{"n": 0}]

    async def download(attachment, user):
        async with house.http.get(f"/v1/attachments/{attachment}", headers=house.headers(user)) as r:
            return r.status

    assert await download(mine, "bruno") == 404
    r = (await create(house, photo=mine))["recipe"]
    assert r["photo"] == mine and r["attachments"] == [] and await download(mine, "bruno") == 200
    # Bruno changes the rest and keeps Anna's photo.
    body = CAKE | {"version": 1, "photo": mine, "notes": "Tried."}
    await house.call("PUT", f"/recipes/{r['id']}", "bruno", json=body)
    new = (await upload(house, PNG + b"new", "c.png", "bruno"))["id"]
    changed = await house.call("PUT", f"/recipes/{r['id']}", "bruno", json=body | {"version": 2, "photo": new})
    # The earlier one stays linked: undoing brings it back.
    assert changed["recipe"]["photo"] == new and [a["id"] for a in changed["recipe"]["attachments"]] == [mine]
    await undo(house, changed["operation_id"], "bruno")
    d = await house.call("GET", f"/recipes/{r['id']}")
    assert d["photo"] == mine and d["attachments"] == [] and await download(new, "anna") == 404
    without = await house.call("PUT", f"/recipes/{r['id']}", json=body | {"version": d["version"], "photo": None})
    assert without["recipe"]["photo"] is None
    await undo(house, without["operation_id"])
    assert (await house.call("GET", f"/recipes/{r['id']}"))["photo"] == mine


async def test_undo_does_not_remove_a_photo_used_by_another_recipe(house, mariadb):
    mine = (await upload(house, PNG, "a.png"))["id"]
    first = await create(house, photo=mine)
    second = (await create(house, title="Tart", photo=mine))["recipe"]
    await undo(house, first["operation_id"])
    assert mariadb.sql("SELECT entry_id FROM attachments") == [{"entry_id": second["id"]}]


async def test_deleting_the_chat_leaves_recipe_and_photo(house, settings):
    await house.configure()
    chat = await house.chat()
    page = (await upload(house, PNG + b"notebook", "notebook.png"))["id"]
    entry = {"type": "recipe", "title": "Cake", "attachments": [page], "data": {"ingredients": ["3 eggs"], "steps": ["Bake."]}}
    await house.write(chat, [["tool", "save_entry", entry], ["text", "ok"]], attachments=[page])
    (r,) = await listed(house)
    # The photo of the notebook stays among the originals, it does not become the photo of the dish.
    d = await house.call("GET", f"/recipes/{r['id']}")
    assert d["photo"] is None and [a["id"] for a in d["attachments"]] == [page]
    await house.call("PUT", f"/recipes/{r['id']}", "bruno", json=CAKE | {"title": "Cake", "version": 1, "photo": page})
    await house.call("DELETE", f"/conversations/{chat}")
    assert (await house.call("GET", f"/recipes/{r['id']}"))["photo"] == page
    assert len([f for f in settings.attachments.rglob("*") if f.is_file()]) == 1


async def save_from_site(house, image, **page):
    """A page read in the chat with that photo, then save_recipe."""
    html = ld(BASE | ({"image": image} if image else {}) | page).encode()
    async with in_chat(house, "save https://a.example/cake") as g:
        t = (await g.open("https://a.example/cake", "Text", html=base64.b64encode(html).decode()))["text"]
    return g.chat, {"reference": t.split('reference="')[1].split('"')[0], "keywords": ["dessert"]}


def _file(data, **headers):
    async def page(_request):
        return web.Response(body=data, headers=headers)

    return page


def _redirect(where):
    async def page(_request):
        return web.Response(status=302, headers={"Location": where})

    return page


async def test_photo_of_the_site_copied_once(house, mariadb):
    await house.configure()
    async with site(house, "photo.example", start=_redirect("/real.png"), **{"real.png": _file(PNG)}) as server:
        chat, save = await save_from_site(house, "http://photo.example/")
        _, error, _ = await house.tool("save_recipe", save, chat=chat)
        assert not error and [v[0] for v in server.seen] == ["/", "/real.png"]
        message, error, _ = await house.tool("save_recipe", save, chat=chat)
        assert error and "already has this title" in message and len(server.seen) == 2
    (r,) = await listed(house, "bruno")
    d = await house.call("GET", f"/recipes/{r['id']}", "bruno")
    assert d["photo"] and "image" not in d["data"] and d["data"]["source"] == "https://a.example/cake"
    assert mariadb.sql("SELECT mime, entry_id FROM attachments") == [{"mime": "image/png", "entry_id": r["id"]}]


@pytest.mark.parametrize("image, served", [
    ("http://127.0.0.1/photo.png", None), ("http://[::1]/photo.png", None), ("http://10.0.0.1/x.png", None),
    ("http://inside.example/x.png", None), ("http://127.1/x.png", None), ("http://photo.example:8123/x.png", None),
    ("http://nas.local/x.png", None),
    ("http://photo.example/x", _redirect("http://10.0.0.1/x.png")), ("http://photo.example/x", _redirect("http://inside.example/x.png")),
    ("http://photo.example/x", _redirect("file:///etc/passwd")), ("http://photo.example/x", _redirect("/x")),
    ("http://photo.example/x", _file(b"<html>not a photo</html>", **{"Content-Type": "image/png"})),
    ("http://photo.example/x", _file(PNG + bytes(2000))),
])
async def test_photo_of_the_site_refused_the_recipe_is_saved(house, mariadb, monkeypatch, image, served):
    monkeypatch.setattr(internet, "MAX_PHOTO", 1000)
    real = asyncio.get_running_loop().getaddrinfo

    async def resolve(name, port, **k):
        """Only the test name leads to an address of the home; the rest is really resolved."""
        return [(2, 1, 6, "", ("10.0.0.9", port))] if name == "inside.example" else await real(name, port, **k)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    await house.configure()
    async with site(house, "photo.example", x=served or _file(PNG)):
        chat, save = await save_from_site(house, image)
        r, error, _ = await house.tool("save_recipe", save, chat=chat)
    assert not error, r
    assert mariadb.sql("SELECT COUNT(*) n FROM attachments") == [{"n": 0}]
    assert (await listed(house))[0]["photo"] is None


async def test_a_page_without_steps(house, mariadb):
    await house.configure()
    chat, save = await save_from_site(house, None, recipeInstructions=None)
    message, error, _ = await house.tool("save_recipe", save, chat=chat)
    assert error and "steps" in message and "call save_recipe again" in message
    told = save | {"steps": ["As grandma says."], "ingredients": ["not used: the page has them"]}
    r, error, _ = await house.tool("save_recipe", told, chat=chat)
    assert not error, r
    data = json.loads(mariadb.sql("SELECT data FROM entries")[0]["data"])
    assert data["steps"] == ["As grandma says."] and data["ingredients"] == ["200 g of flour", "3 eggs"]


async def test_the_operation_says_which_recipe(house):
    await house.configure()
    chat, save = await save_from_site(house, None)

    async def written(name, arguments):
        """The operation as it arrives live, the same that stays in the message."""
        ev = await house.write(chat, [["tool", name, arguments], ["text", "ok"]])
        (live,) = only(ev, "operation")
        saved = (await house.messages(chat))[-1]["data"]["operations"]
        assert [{k: v for k, v in o.items() if k != "undone"} for o in saved] == [live]
        return live.get("recipe_id", "missing")

    from_site = await written("save_recipe", save)
    told = await written("save_entry", {"type": "recipe", "title": "Omelette", "data": {"ingredients": ["3 eggs"], "steps": ["Fry."]}})
    assert {r["id"] for r in await listed(house)} == {told, from_site}
    assert await written("update_entry", {"id": told, "version": 1, "data": {"notes": "Good."}}) == told
    assert await written("save_entry", {"type": "note", "title": "Eggs", "text": "From the farmer."}) == "missing"
    assert await written("update_entry", {"id": told, "version": 2, "status": "archived"}) == "missing"
