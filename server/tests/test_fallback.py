import pytest
from conftest import only, until
from test_archive import ENTRY
from test_chat import ADMIN, CANNOT, warnings

M, G = "mistral-key", "gemini-key"


async def pair(house, main=M):
    await house.configure(main, provider="mistral", fallback={"provider": "google", "api_key": G})


def questions(house, provider):
    pid = {x["pid"] for x in house.diary() if any(a.startswith(provider + "/") for a in x.get("arguments", []))}
    return [x["command"]["message"] for x in house.diary()
            if x["pid"] in pid and x.get("command", {}).get("type") == "prompt"]


@pytest.mark.parametrize("http, text, reason, pause", [
    (402, "You need a subscription", "credit", True), (403, "not available in your tier", "model_not_allowed", True),
    (401, "Unauthorized", "invalid_key", True), (400, "Invalid model: x", "model_not_allowed", True),
    (429, "Rate limit", "quota", False), (503, "overloaded", "overload", False), (None, "ECONNREFUSED", "network", False),
])
async def test_failure_before_answering(house, http, text, reason, pause, mariadb):
    await pair(house)
    chat = await house.chat()
    ev = await house.write(chat, [{"mistral": [["cost", 0.01], ["error", http, text]], "google": [["text", "here I am"]]}])
    keys = ["mistral"] if reason == "invalid_key" else []
    who = {"provider": "google", "model": "gemini-helium", "reason": reason}
    assert only(ev, "fallback") == [who | {"restart": False, "rejected_keys": keys}]
    assert ev[-1][0] == "done" and only(ev, "text") == [{"delta": "here I am"}]
    assert (await house.messages(chat))[1]["data"]["fallback"] == who
    health = await house.call("GET", "/health")
    assert (health["provider"], health["fallback"], health["last_fallback_reason"]) == ("mistral", "google", reason)
    # Both usages count.
    assert float(mariadb.sql("SELECT cost_usd FROM daily_usage")[0]["cost_usd"]) == 0.0101
    # The fallback starts from before the question, without leaving it twice.
    assert [c["entryId"] for c in house.commands("navigate_tree")]
    # A lasting failure makes it skip the main provider; a passing one does not.
    ev = await house.write(chat, "and now?")
    assert bool(only(ev, "fallback")) is pause and ev[-1][0] == "done"
    assert len(questions(house, "mistral")) == (1 if pause else 2)
    if pause:
        assert only(ev, "fallback")[0]["rejected_keys"] == keys
        await pair(house)  # identical: the pause stays
        assert only(await house.write(chat, "again"), "fallback")
        await pair(house, "new-mistral-key")
        assert not only(await house.write(chat, "again"), "fallback")
    else:
        assert (await house.call("GET", "/health"))["last_fallback_reason"] == ""
    for a in (x for x in house.diary() if "environment" in x):
        mistral = "mistral/mistral-5-flash" in a["arguments"]
        assert ("MISTRAL_API_KEY" in a["environment"], "GEMINI_API_KEY" in a["environment"]) == (mistral, not mistral)
        assert (G if mistral else M) not in a["environment"].values()


async def test_failure_half_way_through_the_text(house):
    await pair(house)
    chat = await house.chat()
    ev = await house.write(chat, [{"mistral": [["text", "The filter is"], ["error", 503]], "google": [["text", "Whole answer"]]}])
    assert only(ev, "fallback")[0]["restart"] is True
    assert (await house.messages(chat))[1]["text"] == "Whole answer"


async def test_never_two_processes_on_the_same_conversation(house):
    """Who has the conversation open with the other model does not see its new messages: it must be closed first."""
    await pair(house)
    chat = await house.chat()

    def who():
        return [p.model.provider for p in house.api.group.processes if p.conversation == chat]

    for _ in range(2):
        await house.write(chat, [{"mistral": [["error", 503]], "google": [["text", "ok"]]}])
        assert who() == ["google"]
        await house.write(chat, "hello")
        assert who() == ["mistral"]
    assert len(house.api.group.processes) <= 3


@pytest.mark.parametrize("failure", [["error", 503], ["silent"]])
async def test_after_a_write_nothing_is_written_again(house, mariadb, failure):
    house.api._settings.silence_with_fallback_s = 0.5
    await pair(house)
    chat = await house.chat()
    ev = await house.write(chat, [{
        "mistral": [["tool", "save_entry", ENTRY], failure],
        "google": [["tool", "save_entry", ENTRY | {"title": "Filter of the kitchen"}], ["text", "Saved."]]}])
    assert len(only(ev, "fallback")) == 1 and len(only(ev, "operation")) == 1 and ev[-1][0] == "done"
    assert mariadb.sql("SELECT title FROM entries") == [{"title": "Kitchen filter"}]
    assert "this was already saved: New entry “Kitchen filter”" in questions(house, "google")[-1]
    assert len((await house.messages(chat))[1]["data"]["operations"]) == 1
    # From the next message on it writes again.
    ev = await house.write(chat, [["tool", "save_entry", ENTRY | {"title": "Other"}], ["text", "ok"]])
    assert len(only(ev, "operation")) == 1


async def test_both_broken(house, caplog):
    await pair(house)
    chat = await house.chat()
    for count in (2, 1):  # the second time the main one is paused: only the fallback is tried
        caplog.clear()
        error = (await house.write(chat, [{"mistral": [["error", 401]], "google": [["error", 400, "API key not valid"]]}]))[-1][1]
        assert error["message"] == ADMIN  # a single message, not one per failure
        assert error["code"] == "invalid_key" and error["rejected_keys"] == ["mistral", "google"]
        assert len(warnings(caplog)) == count
    await pair(house, "other-mistral-key")
    error = (await house.write(chat, [{"mistral": [["error", 503]], "google": [["error", 400, "API key not valid"]]}]))[-1][1]
    assert error["code"] == "model_error" and error["rejected_keys"] == ["google"]
    # If one of the two failures may go away by itself that one is told.
    assert error["message"] == CANNOT


async def test_when_the_fallback_does_not_take_over(house):
    await pair(house)
    chat = await house.chat()
    google = [["text", "I should not have answered"]]
    async with await house.open(chat, [{"mistral": [["pause", 9]], "google": google}]) as r:
        await until(lambda: questions(house, "mistral"))
        await house.call("POST", f"/conversations/{chat}/stop")
        assert "event: fallback" not in (await r.read()).decode()
    for step, code in ((["error", None, "finish reason SAFETY"], "model_error"),
                       (["error", 400, "blocked by content policy"], "model_error"),
                       (["die"], "agent_interrupted"), (["cost", 10.5], "spending_limit")):
        ev = await house.write(chat, [{"mistral": [step, ["pause", 1]], "google": google}])
        assert not only(ev, "fallback") and ev[-1][1]["code"] == code, step
    assert questions(house, "google") == []


async def test_configuration_of_the_fallback(house):
    for fallback in ({}, "google", {"provider": "mistral", "api_key": G}, {"provider": "google"}, {"api_key": G}):
        await house.call("PUT", "/configuration", status=400, json={"provider": "mistral", "api_key": M, "fallback": fallback})
    await house.configure(M, provider="mistral", fallback=None)
    assert (await house.call("GET", "/health"))["fallback"] == ""
    ev = await house.write(await house.chat(), [["error", 503]])
    assert ev[-1][1]["code"] == "model_error"
