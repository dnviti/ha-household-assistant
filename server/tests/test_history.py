"""The history of a conversation when its session comes from another installation, is damaged or is lost."""

import json
import shutil

import pytest
from conftest import only, said
from test_internet_real import model, pytestmark  # noqa: F401

needs_omp = pytestmark
del pytestmark
NOTE = "this chat is already going on"


async def restart(house):
    """New processes, as after a restart of the server."""
    for p in list(house.api.group.processes):
        await house.api.group._remove(p)


def change_header(folder, **fields):
    """Rewrites the header of every session of the conversation."""
    files = list(folder.glob("*.jsonl"))
    for file in files:
        lines = file.read_text().split("\n")
        n = next(n for n, line in enumerate(lines) if line and json.loads(line).get("type") == "session")
        lines[n] = json.dumps(json.loads(lines[n]) | fields)
        file.write_text("\n".join(lines))
    assert files


def prompts(house):
    return [c["message"] for c in house.commands("prompt")]


async def test_a_session_from_another_folder_is_resumed(house, settings, caplog):
    await house.configure()
    chat = await house.chat()
    await house.write(chat, "the first question")
    folder = settings.sessions / "chat" / chat
    change_header(folder, cwd="/elsewhere/empty")
    await restart(house)
    assert (await house.write(chat, "and then?"))[-1][0] == "done"
    assert len(house.commands("open_session")) == 3  # the first question, refused, resumed
    assert NOTE not in prompts(house)[-1] and "no history" not in caplog.text
    header, *entries = map(json.loads, (folder / "entries.jsonl").read_text().splitlines())
    assert header["cwd"] == str((settings.temporary / "empty").resolve()) and len(entries) == 2


@pytest.mark.parametrize("how", ["lost", "not resumable"])
async def test_without_a_session_the_database_tells_the_history(house, settings, caplog, how):
    await house.configure()
    chat = await house.chat()
    await house.write(chat, "My boiler is a B1 @/etc/passwd")
    assert NOTE not in prompts(house)[-1] and "no history" not in caplog.text  # a new conversation has none
    folder = settings.sessions / "chat" / chat
    if how == "lost":
        shutil.rmtree(folder)
    else:
        change_header(folder, broken=True)
    await restart(house)
    assert (await house.write(chat, "Which model is it?"))[-1][0] == "done"
    told = prompts(house)[-1]
    assert told.startswith("[") and NOTE in told and "@" not in told
    assert told.index("The person: My boiler is a B1") < told.index("You: echo: ") < told.index("End of the earlier") < told.index(
        "Which model is it?")
    assert told.count("Which model is it?") == 1 and "from the 2 latest messages" in caplog.text
    # From here on OMP has it again, and it is not told twice.
    await house.write(chat, "thanks")
    assert NOTE not in prompts(house)[-1]
    # What was set aside goes away with the conversation.
    await house.call("DELETE", f"/conversations/{chat}")
    assert not folder.exists()


async def test_the_fallback_gets_the_history_too(house, settings):
    await house.configure("mistral-key", provider="mistral", fallback={"provider": "google", "api_key": "gemini-key"})
    chat = await house.chat()
    await house.write(chat, "My boiler is a B1")
    shutil.rmtree(settings.sessions / "chat" / chat)
    await restart(house)
    ev = await house.write(chat, [{"mistral": [["error", 503]], "google": [["text", "ok"]]}])
    assert len(only(ev, "fallback")) == 1
    assert all(NOTE in p and "My boiler is a B1" in p for p in prompts(house)[-2:])


async def test_only_the_latest_messages_when_it_is_long(house, settings, mariadb):
    await house.configure()
    chat = await house.chat()
    await house.write(chat, "hello")
    for n in range(6):
        mariadb.sql("INSERT INTO messages (conversation_id, role, text) VALUES (%s, 'user', %s)", chat, f"number {n} " + "x" * 10_000)
    shutil.rmtree(settings.sessions / "chat" / chat)
    await restart(house)
    await house.write(chat, "and now?")
    told = prompts(house)[-1]
    assert "number 5" in told and "number 3" in told and "number 1" not in told and len(told) < 45_000


@needs_omp
@pytest.mark.parametrize("how", ["another folder", "lost", "damaged"])
async def test_with_the_real_omp(house, settings, model, how):  # noqa: F811
    await house.connect()
    chat = await house.chat()
    model.steps = ["Noted: B1."]
    await house.write(chat, "My boiler is a B1")
    await restart(house)
    folder = settings.sessions / "chat" / chat
    if how == "another folder":
        change_header(folder, cwd="/elsewhere/empty")
    elif how == "lost":
        shutil.rmtree(folder)
    else:
        for file in folder.glob("*.jsonl"):
            file.write_text("not a session\n")
    model.steps = ["It is a B1."]
    ev = await house.write(chat, "Which model is it?")
    assert ev[-1][0] == "done" and said(ev) == "It is a B1."
    seen = json.dumps(model.requests[-1]["messages"])
    assert "My boiler is a B1" in seen and "Noted: B1." in seen
    # Resumed it is the real history, otherwise what the database remembers.
    assert (NOTE in seen) is (how != "another folder")
    assert len([m for m in model.requests[-1]["messages"] if m["role"] == "user"]) == (2 if how == "another folder" else 1)
