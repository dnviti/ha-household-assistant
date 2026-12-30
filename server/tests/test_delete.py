"""Deleting a conversation: it disappears with its files, what it saved stays."""

import asyncio
import hashlib

from conftest import only
from test_archive import ENTRY
from test_attachments import upload
from test_chat import alive

NOWHERE = "11111111-2222-3333-4444-555555555555"


def delete(house, chat, user="anna", status=200):
    return house.call("DELETE", f"/conversations/{chat}", user, status)


def file_of(settings, content):
    sha = hashlib.sha256(content).hexdigest()
    return settings.attachments / sha[:2] / sha


def rows(mariadb, table, where="TRUE"):
    return mariadb.sql(f"SELECT COUNT(*) n FROM {table} WHERE {where}")[0]["n"]


async def test_only_the_owner(house, mariadb):
    await house.configure()
    chat = await house.chat()
    await house.write(chat, "hello")
    others = await delete(house, chat, "bruno", 404)
    assert others == await delete(house, NOWHERE, status=404) and others["code"] == "not_found"
    await house.call("DELETE", f"/conversations/{chat}", "", 400)
    await house.call("DELETE", "/conversations/..%2Fagent", status=404)
    assert rows(mariadb, "messages") == 2
    assert await delete(house, chat) == {"deleted": True}
    await delete(house, chat, status=404)
    assert (await house.call("GET", "/conversations"))["conversations"] == []


async def test_busy_then_deleted_and_not_created_again(house, mariadb):
    await house.configure()
    chat = await house.chat()
    async with await house.open(chat, [["pause", 0.6], ["text", "finished"]]) as r:
        busy = await delete(house, chat, status=409)
        assert busy["code"] == "conversation_busy" and "wait" in busy["message"]
        # Who is not the owner does not even discover it exists.
        await delete(house, chat, "bruno", 404)
        assert "event: done" in (await r.read()).decode()
    await delete(house, chat)
    # Another window had it open.
    async with await house.open(chat, "are you there?") as r:
        body = await r.json()
        assert r.status == 404 and body["code"] == "not_found" and "deleted" in body["message"]
    await house.call("GET", f"/conversations/{chat}/messages", status=404)
    assert rows(mariadb, "conversations") == rows(mariadb, "messages") == 0
    assert not house.api.chat._turns


async def test_deleted_while_a_message_starts(house, mariadb, monkeypatch):
    """The message already passed the first check: it must neither create anything again nor give an internal error."""
    await house.configure()
    chat = await house.chat()

    async def first(*_):
        mariadb.sql("DELETE FROM conversations WHERE id = %s", chat)
        return []

    monkeypatch.setattr(house.api.chat, "_already_sent", first)
    async with await house.open(chat, "are you there?") as r:
        assert r.status == 404 and "deleted" in (await r.json())["message"]
    assert rows(mariadb, "messages") == 0 and not house.api.chat._turns


async def test_archive_undo_name_and_spending_stay(house, mariadb):
    await house.configure()
    chat = await house.chat()
    receipt = await upload(house, b"receipt of the technician", "receipt.txt")
    ev = await house.write(chat, [["tool", "save_entry", ENTRY | {"attachments": [receipt["id"]]}], ["cost", 0.02], ["text", "ok"]],
                           attachments=[receipt["id"]])
    op = only(ev, "operation")[0]["id"]
    entry = mariadb.sql("SELECT id FROM entries")[0]["id"]
    _, error, op_event = await house.tool(
        "record_event", {"entry_id": entry, "description": "Filter changed", "happened_on": "2026-12-01"}, chat)
    assert not error
    tables = ("entries", "entry_versions", "events", "due_dates", "attachments", "operations", "daily_usage")
    before = {t: rows(mariadb, t) for t in tables}
    spent = (await house.call("GET", "/health"))["month_cost_usd"]
    assert spent > 0.02

    await delete(house, chat)
    assert {t: rows(mariadb, t) for t in tables} == before
    assert (await house.call("GET", "/health"))["month_cost_usd"] == spent
    assert rows(mariadb, "operations", "conversation_id IS NOT NULL") == 0
    assert mariadb.sql("SELECT entry_id FROM attachments") == [{"entry_id": entry}]
    async with house.http.get(f"/v1/attachments/{receipt['id']}", headers=house.headers("bruno")) as r:
        assert await r.read() == b"receipt of the technician"
    # The name was read from the messages, which are gone.
    read, _, _ = await house.tool("read_entry", {"id": entry}, user="bruno")
    assert read["created_by"] == "Anna"

    await house.call("POST", f"/operations/{op}/undo", "bruno", 404)
    for o in (op_event, op):
        assert (await house.call("POST", f"/operations/{o}/undo"))["undone"] is True
    assert mariadb.sql("SELECT status FROM entries") == [{"status": "archived"}]


async def test_files_removed_only_when_nobody_needs_them(house, settings, mariadb):
    await house.configure()
    contents = {n: f"file {n}".encode() for n in ("alone", "other_chat", "other_person")}
    ids = {n: (await upload(house, c, f"{n}.txt"))["id"] for n, c in contents.items()}
    brunos = (await upload(house, contents["other_person"], "mine.txt", "bruno"))["id"]
    chat, other = await house.chat(), await house.chat()
    await house.write(chat, "look", attachments=list(ids.values()))
    await house.write(other, "here too", attachments=[ids["other_chat"]])
    # A damaged path in the database must not touch anything else.
    outside = settings.data / "outside.txt"
    outside.write_text("do not touch")
    strange = (await upload(house, b"strange file", "strange.txt"))["id"]
    mariadb.sql("UPDATE attachments SET path = '../outside.txt' WHERE id = %s", strange)
    await house.write(chat, "and this one", attachments=[strange])

    await delete(house, chat)
    assert {r["id"] for r in mariadb.sql("SELECT id FROM attachments")} == {ids["other_chat"], brunos}
    assert not file_of(settings, contents["alone"]).exists()
    assert file_of(settings, contents["other_chat"]).exists() and file_of(settings, contents["other_person"]).exists()
    assert outside.read_text() == "do not touch"
    # Now nobody needs it any more.
    await delete(house, other)
    assert not file_of(settings, contents["other_chat"]).exists()
    # Uploaded again from scratch it works.
    again = await upload(house, contents["alone"], "alone.txt")
    assert again["id"] not in ids.values() and file_of(settings, contents["alone"]).exists()


async def test_session_process_images_and_clips(house, settings, mariadb):
    await house.configure()
    chat, other = await house.chat(), await house.chat()
    await house.write(chat, "hello")
    pid = [x["pid"] for x in house.diary() if x.get("command", {}).get("type") == "prompt"][-1]
    await house.write(other, "hello here too")
    sessions, copies = settings.sessions / "chat", settings.sessions / "agent" / "blobs"
    copies.mkdir()
    own, shared = "a" * 64, "b" * 64
    for name in (own, f"{own}.png", shared):
        (copies / name).write_bytes(b"x")
    for c, seen in ((chat, (own, shared)), (other, (shared,))):
        with (sessions / c / "entries.jsonl").open("a") as f:
            f.writelines(f'{{"type":"x","data":"blob:sha256:{v}"}}\n' for v in seen)
    mariadb.sql("INSERT INTO media (id, conversation_id, type, camera, start_at) VALUES (%s, %s, 'clip', 'c', 1)", "c" * 32, chat)
    clip = settings.sessions / "media" / f"{'c' * 32}.mp4"
    clip.write_bytes(b"x")

    await delete(house, chat)
    assert not (sessions / chat).exists() and (sessions / other).is_dir()
    assert [f.name for f in copies.iterdir()] == [shared]
    assert not clip.exists() and rows(mariadb, "media") == 0
    assert not alive(pid) and all(p.session != chat for p in house.api.group.processes)
    assert (await house.write(other, "are you there?"))[-1][0] == "done"
    assert not (sessions / chat).exists()


async def test_a_process_just_taken_by_another_conversation(house, settings):
    """It still has the deleted one open: we wait until it leaves it, without killing it."""
    await house.configure()
    chat, other = await house.chat(), await house.chat()
    await house.write(chat, "hello")
    group = house.api.group
    p = next(p for p in group.processes if p.session == chat)
    p.busy, p.conversation = True, None
    job = asyncio.create_task(delete(house, chat))
    await asyncio.sleep(0.4)
    assert not job.done() and (settings.sessions / "chat" / chat).exists()
    await p.open(other)
    await job
    assert p.alive and p in group.processes and not (settings.sessions / "chat" / chat).exists()
    await group.release(p, True)


async def test_files_that_cannot_be_removed(house, mariadb, monkeypatch, caplog):
    await house.configure()
    chat = await house.chat()
    a = await upload(house, b"reserved", "topsecret.txt")
    await house.write(chat, "private question", attachments=[a["id"]])

    def broken(*_a, **_k):
        raise PermissionError(13, "denied", "topsecret.txt")

    monkeypatch.setattr("household_server.omp.shutil.rmtree", broken)
    monkeypatch.setattr("household_server.attachments.Path.unlink", broken)
    await delete(house, chat)
    monkeypatch.undo()
    assert rows(mariadb, "conversations") == rows(mariadb, "attachments") == 0
    assert "PermissionError" in caplog.text
    for reserved in ("topsecret", "private question", "reserved", chat):
        assert reserved not in caplog.text


async def test_all_or_nothing(house, settings, mariadb):
    await house.configure()
    chat = await house.chat()
    a = await upload(house, b"stays", "stays.txt")
    await house.write(chat, "hello", attachments=[a["id"]])
    mariadb.sql("CREATE TRIGGER break_it BEFORE DELETE ON attachments FOR EACH ROW SIGNAL SQLSTATE '45000'")
    try:
        await delete(house, chat, status=500)
    finally:
        mariadb.sql("DROP TRIGGER break_it")
    assert rows(mariadb, "messages") == 2 and file_of(settings, b"stays").exists()
    assert (settings.sessions / "chat" / chat).is_dir()
    assert (await house.write(chat, "are you there?"))[-1][0] == "done"
    await delete(house, chat)
