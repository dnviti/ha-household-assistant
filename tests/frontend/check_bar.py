"""The bar and its dialog inside a real, local, throwaway Home Assistant.

    python tests/frontend/check_bar.py SCREENSHOT_FOLDER

Needs Google Chrome, the `playwright` package and Home Assistant with its frontend; uses port 18123. The household
server is the fake one of the Python tests.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid

sys.path.insert(0, str(Path(__file__).parents[1]))

from aiohttp import ClientSession
from browser import SILENT, SPY_AUDIO, Speech, done, fits, in_pieces, launch, photo, png, text
from check_panel import ANSWER, OPERATION, WELCOME
from fake_backend import API
from fake_server import TOKEN, FakeServer, make_certificate
from playwright.async_api import Browser, Locator, Page, async_playwright, expect

ROOT = Path(__file__).parents[2]
PORT = 18123
HA = f"http://127.0.0.1:{PORT}"
KEY = "fake-provider-key"
CARD = {"type": "custom:household-assistant-bar"}
# 1713 = 1457 of content plus the docked sidebar, which takes one column away from the view.
SIZES = ((1713, 900), (1457, 900), (1000, 800), (768, 1024), (430, 932), (390, 844))
VIEW = {
    "title": "Overview", "path": "overview", "type": "masonry",
    "badges": [{"type": "entity", "entity": f"person.p{n}"} for n in range(5)],
    "cards": [
        {"type": "vertical-stack", "cards": [{"type": "markdown", "content": "# 12:30\n\nThursday"}]},
        *({"type": "entities", "title": f"Card {n}", "entities": [f"person.p{m}" for m in range(5)]}
          for n in range(6)),
    ],
}
SECTIONS = {
    "title": "Sections", "path": "sections", "type": "sections", "max_columns": 3,
    "sections": [{"type": "grid", "cards": [
        *([CARD] if n == 0 else []), {"type": "entities", "entities": [f"person.p{m}" for m in range(3)]}]}
        for n in range(3)],
}
# Crosses the shadow DOMs of Home Assistant.
FIND = """(sel) => { const q = (r) => { for (const e of r.querySelectorAll('*')) {
  if (e.matches(sel)) return e; if (e.shadowRoot) { const x = q(e.shadowRoot); if (x) return x; } } };
  return q(document); }"""
MEASURES = f"""() => {{ const q = {FIND}, r = (e) => {{ const b = e.getBoundingClientRect();
  return {{ x: b.left, y: b.top, r: b.right, b: b.bottom }}; }};
  const bar = q('household-assistant-bar'), view = q('hui-masonry-view').shadowRoot;
  const badges = [...view.querySelector('hui-view-badges').shadowRoot.querySelectorAll('hui-badge')].map(r);
  const columns = [...view.querySelectorAll('.column')];
  const cards = columns.map((c) => [...c.children].filter((s) => !s.querySelector('household-assistant-bar')).map(r));
  return {{ bar: bar && r(bar.shadowRoot.querySelector('button')), badges, cards, columns: columns.map(r),
    fits: document.documentElement.scrollWidth <= innerWidth }}; }}"""
# Nodes of Home Assistant with a style set by us, among the present ones and those already thrown away.
STYLES = f"""() => {{ const view = ({FIND})('hui-masonry-view').shadowRoot;
  window.nodes = new Set([...(window.nodes ?? []), ...view.querySelectorAll('.column, .column > *')]);
  const styled = [...window.nodes].filter((n) => n.style.cssText);
  return {{ alive: styled.filter((n) => n.isConnected).length, gone: styled.filter((n) => !n.isConnected).length }}; }}"""
# The rectangle the animation of the dialog starts from (or ends in), and the one of the bar.
ANIMATION = f"""(closes) => {{ const bar = ({FIND})('household-assistant-bar');
  if (closes) document.querySelector('household-assistant-popup').close();
  else bar.shadowRoot.querySelector('button').click();
  const f = document.querySelector('household-assistant-popup').shadowRoot.querySelector('.window');
  const [animation] = f.getAnimations().slice(-1), a = f.getBoundingClientRect();
  const b = bar.shadowRoot.querySelector('button').getBoundingClientRect();
  const [clip] = animation.effect.getKeyframes()[0].clipPath.split('round');
  const [top, right = top, bottom = top, left = right] = clip.match(/[\\d.]+(?=px)/g).map(Number);
  return {{ from: [a.left + left, a.top + top, a.right - right, a.bottom - bottom],
    bar: [b.left, b.top, b.right, b.bottom], window: [a.left, a.top, a.right, a.bottom],
    direction: animation.effect.getTiming().direction }}; }}"""
LONG = ("When did we change the ventilation filters the last time, how much did they cost and who came to fit "
        "them? I would also like to know how often they should be cleaned. ")
BAR = "Ask your home…"
# Presses the bar and says, within the same gesture, whether the cursor is already in the box.
PRESS_AND_LOOK = f"""() => {{ ({FIND})('household-assistant-bar').shadowRoot.querySelector('button').click();
  let a = document.activeElement; while (a.shadowRoot?.activeElement) a = a.shadowRoot.activeElement;
  return a.localName; }}"""
# Counts the listeners on the visible part that are still attached.
COUNT_LISTENERS = """() => { const v = visualViewport; window.listeners = 0;
  const [add, remove] = [v.addEventListener.bind(v), v.removeEventListener.bind(v)];
  v.addEventListener = (...a) => { window.listeners += 1; add(...a); };
  v.removeEventListener = (...a) => { window.listeners -= 1; remove(...a); }; }"""
# The keyboard of iOS covers the page without shortening it: only the visible part changes.
KEYBOARD = """([tall, top]) => { const v = visualViewport;
  if (!tall) { delete v.height; delete v.offsetTop; }
  else {
    Object.defineProperty(v, 'height', { configurable: true, get: () => innerHeight - tall - top });
    Object.defineProperty(v, 'offsetTop', { configurable: true, get: () => top });
  }
  v.dispatchEvent(new Event('resize')); }"""


class Home:
    """Home Assistant running, with an administrator and the integration ready."""

    def __init__(self, folder: Path, session: ClientSession) -> None:
        self.folder, self.session = folder, session
        self.token: dict = {}

    async def ws(self, *commands: dict) -> list:
        answers = []
        async with self.session.ws_connect(f"{HA}/api/websocket", max_msg_size=0) as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": self.token["access_token"]})
            await ws.receive_json()
            for number, command in enumerate(commands, 1):
                await ws.send_json({"id": number, **command})
                answer = await ws.receive_json()
                assert answer["success"], answer
                answers.append(answer["result"])
        return answers

    async def log_in(self, process: asyncio.subprocess.Process) -> None:
        for _ in range(240):
            if process.returncode is not None:
                raise RuntimeError(f"Home Assistant stopped with code {process.returncode}")
            try:
                async with self.session.get(f"{HA}/api/onboarding") as r:
                    if r.status == 200:
                        break
            except OSError:
                pass
            await asyncio.sleep(0.5)
        else:
            raise TimeoutError(f"Home Assistant does not answer on {HA}")
        client = {"client_id": f"{HA}/"}

        async def post(path: str, **options: object) -> dict:
            async with self.session.post(HA + path, **options) as r:
                return await r.json()

        code = (await post("/api/onboarding/users", json={
            **client, "name": "Test", "username": "test", "password": "test-test", "language": "en"}))["auth_code"]
        self.token = await post("/auth/token", data={**client, "grant_type": "authorization_code", "code": code})
        self.access = {"Authorization": f"Bearer {self.token['access_token']}"}
        for step in ("core_config", "analytics"):
            await post(f"/api/onboarding/{step}", json={}, headers=self.access)
        await post("/api/onboarding/integration", headers=self.access, json={**client, "redirect_uri": f"{HA}/?x=1"})
        for _ in range(600):  # the first time it installs packages for minutes
            async with self.session.get(f"{HA}/api/config", headers=self.access) as r:
                if (await r.json())["state"] == "RUNNING":
                    return
            await asyncio.sleep(0.5)
        raise TimeoutError("Home Assistant did not finish starting")

    async def dashboard(self, *cards: dict) -> None:
        """The first view with these cards on top, then one with sections."""
        await self.ws({"type": "lovelace/config/save", "url_path": "lovelace", "config": {
            "title": "Test", "views": [{**VIEW, "cards": [*cards, *VIEW["cards"]]}, SECTIONS]}})

    async def open(self, browser: Browser, width: int, height: int, dark: bool, path: str = "/lovelace/0",
                   **options: object) -> Page:
        phone = width < 700
        context = await browser.new_context(
            viewport={"width": width, "height": height}, locale="en-GB", has_touch=phone,
            is_mobile=phone, color_scheme="dark" if dark else "light", **options)
        tokens = {**self.token, "hassUrl": HA, "clientId": f"{HA}/", "expires": 9999999999999}
        await context.add_init_script(
            f"localStorage.setItem('hassTokens', {json.dumps(json.dumps(tokens))});"
            f"localStorage.setItem('dockedSidebar', '\"{'docked' if width > 1600 else 'always_hidden'}\"');")
        page = await context.new_page()
        await page.goto(HA + path)
        await page.locator("home-assistant-main").wait_for(state="attached", timeout=60_000)
        await page.wait_for_timeout(3500)
        return page


def check_place(m: dict, before: dict, name: object) -> None:
    """The bar in the middle below the badges; only the right cards move down, by the height of the bar."""
    bar, n = m["bar"], len(m["cards"])
    assert m["fits"], name
    assert [len(c) for c in m["cards"]] == [len(c) for c in before["cards"]], name
    assert bar["y"] >= max(b["b"] for b in m["badges"]), (name, bar, m["badges"])
    assert abs(bar["y"] - before["cards"][0][0]["y"]) < 1.5, (name, bar)
    centre = (m["columns"][0]["x"] + m["columns"][-1]["r"]) / 2
    assert abs((bar["x"] + bar["r"]) / 2 - centre) < 1.5, (name, bar, centre)
    card = m["cards"][n // 2][0]
    assert abs((bar["r"] - bar["x"]) - (card["r"] - card["x"])) < 1.5, (name, bar, card)
    if n % 2:
        assert abs(bar["x"] - card["x"]) < 1.5, (name, bar, card)
    for i, (now, without) in enumerate(zip(m["cards"], before["cards"], strict=True)):
        expected = bar["b"] - bar["y"] + 8 if n % 2 == 0 or i == n // 2 else 0
        for after, was in zip(now, without, strict=True):
            assert abs(after["y"] - was["y"] - expected) < 1.5, (name, i, after["y"] - was["y"], expected)


async def check_places(home: Home, browser: Browser, folder: Path) -> dict[int, dict]:
    """At every width, dark and light. Returns the measures without the bar."""
    without = {}
    await home.dashboard()
    for width, height in SIZES:
        page = await home.open(browser, width, height, True)
        without[width] = await page.evaluate(MEASURES)
        await page.context.close()
    assert {len(m["cards"]) for m in without.values()} >= {1, 2, 3, 4}
    await home.dashboard(CARD)
    for dark in (True, False):
        for width, height in SIZES:
            page = await home.open(browser, width, height, dark)
            m, theme = await page.evaluate(MEASURES), "dark" if dark else "light"
            await page.screenshot(path=folder / f"bar-{width}-{theme}.png")
            check_place(m, without[width], (width, theme))
            assert abs(m["bar"]["b"] - m["bar"]["y"] - 46) < 1
            await page.context.close()
    print("  place at every width: fine", flush=True)
    return without


async def check_columns(home: Home, browser: Browser, without: dict[int, dict]) -> None:
    """The columns change while the page is open; no style is left behind."""
    page = await home.open(browser, 1713, 900, True)

    async def check(before: dict, name: object) -> None:
        m, styles = await page.evaluate(MEASURES), await page.evaluate(STYLES)
        check_place(m, before, name)
        n = len(m["cards"])
        # The card of the bar, plus the columns that move down.
        assert styles == {"alive": 0 if n == 1 else 2 if n % 2 else n, "gone": 0}, (name, n, styles)

    await check(without[1713], "docked sidebar")
    # Closing the sidebar adds a column, opening it takes it away.
    menu = page.locator("ha-sidebar ha-icon-button").first
    opened = len((await page.evaluate(MEASURES))["cards"])
    await menu.click()
    await page.wait_for_timeout(800)
    closed = await page.evaluate(MEASURES)
    assert len(closed["cards"]) == opened + 1
    styles = await page.evaluate(STYLES)
    assert styles == {"alive": opened + 1, "gone": 0}, styles
    bar = closed["bar"]
    assert abs(bar["x"] + bar["r"] - closed["columns"][0]["x"] - closed["columns"][-1]["r"]) < 3
    assert len({round(c[0]["y"] - bar["b"]) for c in closed["cards"]}) == 1
    await menu.click()
    await page.wait_for_timeout(800)
    await check(without[1713], "sidebar opened again")
    await page.context.close()

    page = await home.open(browser, 1457, 900, True)
    for width, height in (*SIZES[1:4], *SIZES[3:0:-1]):
        await page.set_viewport_size({"width": width, "height": height})
        await page.wait_for_timeout(700)
        await check(without[width], f"resized to {width}")
    # A single column: nothing to move, all clean.
    await page.set_viewport_size({"width": 560, "height": 900})
    await page.wait_for_timeout(700)
    assert len((await page.evaluate(MEASURES))["cards"]) == 1
    assert await page.evaluate(STYLES) == {"alive": 0, "gone": 0}
    # Without the bar the columns are as they were.
    await page.set_viewport_size({"width": 1000, "height": 800})
    await page.wait_for_timeout(700)
    await page.evaluate(f"({FIND})('household-assistant-bar').remove()")
    assert await page.evaluate(STYLES) == {"alive": 0, "gone": 0}
    await page.context.close()
    print("  change of columns: fine", flush=True)


async def check_options(home: Home, browser: Browser, folder: Path) -> None:
    """Off-centre, other views, the card picker and the visual editor."""
    # Not centred: a normal card, in the first column.
    await home.dashboard({**CARD, "center": False, "placeholder": "What is on your mind?"})
    page = await home.open(browser, 1457, 900, True)
    m = await page.evaluate(MEASURES)
    assert abs(m["bar"]["x"] - m["columns"][0]["x"]) < 10, m["bar"]
    assert await page.evaluate(STYLES) == {"alive": 0, "gone": 0}
    await expect(page.get_by_role("button", name="What is on your mind?")).to_be_visible()

    # In a sections view it stays in its section, as wide as the card below it, and nothing gets a style.
    await page.goto(f"{HA}/lovelace/sections")
    await page.wait_for_timeout(2500)
    place = await page.evaluate(f"""() => {{ const bar = ({FIND})('household-assistant-bar');
      const card = bar.getRootNode().querySelector ? bar.closest('.card') ?? bar.parentElement : bar.parentElement;
      const other = ({FIND})('hui-entities-card').getBoundingClientRect(), b = bar.getBoundingClientRect();
      return {{ x: b.left - other.left, w: b.width - other.width, above: b.bottom <= other.top,
        style: card.style.insetInlineStart + card.style.position }}; }}""")
    assert abs(place["x"]) < 1.5 and abs(place["w"]) < 1.5 and place["above"] and not place["style"], place
    await page.screenshot(path=folder / "bar-sections.png")
    await page.context.close()

    # The card picker offers it, and its editor writes only what differs from the standard.
    await home.dashboard(CARD)
    page = await home.open(browser, 1457, 900, True, "/lovelace/0?edit=1")
    picker = await page.evaluate("""() => { const c = window.customCards.find((c) => c.type === 'household-assistant-bar');
      return [c.name, c.description]; }""")
    assert picker == ["Assistant bar", "One line to ask your home a question."], picker
    await page.evaluate(f"""() => {{ const card = ({FIND})('household-assistant-bar');
      let n = card; while (n && n.localName !== 'hui-card-edit-mode' && n.localName !== 'hui-card-options')
        n = n.assignedSlot ?? n.parentNode ?? n.host;
      n.dispatchEvent(new CustomEvent('ll-edit-card', {{ detail: {{ path: n.path ?? [0, 0] }}, bubbles: true, composed: true }})); }}""")
    editor = page.locator("household-assistant-bar-editor")
    await expect(editor).to_be_visible(timeout=15000)
    box = editor.get_by_role("textbox", name="Text in the bar")
    await expect(box).to_be_visible()
    await expect(editor.get_by_text("Center below the badges")).to_be_visible()
    await expect(editor.get_by_text("Only in masonry views")).to_be_visible()
    await page.wait_for_timeout(400)
    await page.screenshot(path=folder / "bar-editor.png")
    await box.fill("Ask me")
    preview = page.locator("hui-dialog-edit-card household-assistant-bar")
    await expect(preview.get_by_text("Ask me")).to_be_visible()
    await editor.locator("ha-switch").click()
    await page.wait_for_timeout(300)
    await page.get_by_role("button", name="Save", exact=True).click()
    await expect(editor).to_have_count(0)
    await page.wait_for_timeout(500)

    async def saved() -> dict:
        return (await home.ws({"type": "lovelace/config", "url_path": "lovelace"}))[0]["views"][0]["cards"][0]

    assert await saved() == {**CARD, "placeholder": "Ask me", "center": False}, await saved()
    await page.context.close()
    await home.dashboard(CARD)
    print("  options, sections view and editor: fine", flush=True)


async def ask_from_bar(page: Page, question: str) -> None:
    await page.get_by_role("button", name=BAR).click()
    popup = page.get_by_role("dialog", name="Assistant")
    await popup.get_by_role("textbox", name="Message").fill(question)
    await popup.get_by_role("button", name="Send", exact=True).click()


def ours(errors: list[str]) -> list[str]:
    return [e for e in errors if e != "Object"]


async def check_at_once(home: Home, server: FakeServer, browser: Browser, folder: Path) -> None:
    """The bar opens the dialog at once, ready to write, attach and take a photo."""
    server.go_ahead, server.events = None, [text("All right."), done(2)]
    for width, height in (SIZES[0], SIZES[5]):
        phone = width < 700
        page = await home.open(browser, width, height, True)
        errors: list[str] = []
        page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
        bar = page.get_by_role("button", name=BAR)
        popup = page.get_by_role("dialog", name="Assistant")
        element = page.locator("household-assistant-popup")
        area = popup.get_by_role("textbox", name="Message")
        send = popup.get_by_role("button", name="Send", exact=True)
        attach = popup.get_by_role("button", name="Add a photo or PDF")
        shoot = popup.get_by_role("button", name="Take a photo")
        address, count = page.url, len(server.conversations)
        await expect(bar).to_have_attribute("aria-haspopup", "dialog")
        await page.evaluate(COUNT_LISTENERS)

        async def close() -> None:
            await popup.get_by_role("button", name="Close", exact=True).click()
            await expect(element).to_have_count(0)
            assert await page.evaluate("[window.listeners, history.state?.assistantPopup ?? false]") == [0, False]
            assert page.url == address

        async def ready() -> None:
            await expect(popup).to_be_visible()
            await expect(area).to_be_focused()
            await expect(popup.get_by_role("heading", name=WELCOME)).to_be_visible()
            await expect(attach).to_be_in_viewport(ratio=1)
            if phone:
                await expect(shoot).to_be_in_viewport(ratio=1)
            else:
                await expect(shoot).to_be_hidden()
            await page.wait_for_timeout(600)

        # Click or tap: the cursor is in the box already within the gesture.
        assert await page.evaluate(PRESS_AND_LOOK) == "textarea"
        await ready()
        await page.screenshot(path=folder / f"popup-{width}-empty.png")
        await expect(area).to_have_value("")
        await expect(send).to_be_hidden()
        assert await area.evaluate("(a) => parseFloat(getComputedStyle(a).fontSize)") >= 17
        await close()
        await (bar.tap() if phone else bar.click())
        await ready()
        await close()

        # Enter and Space from the keyboard; the key does not end up in the box.
        for key in ("Enter", " "):
            await bar.focus()
            await page.keyboard.press(key)
            await ready()
            await expect(area).to_have_value("")
            await page.keyboard.press("Escape")
            await expect(element).to_have_count(0)
            if not phone:
                await expect(bar).to_be_focused()

        # Double tap: a single dialog, which stays open and with the cursor in the box.
        box = await bar.bounding_box()
        for x in (box["x"] + box["width"] / 2, box["x"] + box["width"] - 12):
            y = box["y"] + box["height"] / 2
            if phone:
                await page.touchscreen.tap(x, y)
                await page.touchscreen.tap(x, y)
            else:
                await page.mouse.dblclick(x, y)
            await page.wait_for_timeout(500)
            await expect(element).to_have_count(1)
            await expect(area).to_be_focused()
            assert page.url == address
            await close()

        # The box grows with the text.
        await bar.click()
        await ready()
        assert (await area.bounding_box())["height"] == 48
        await area.fill(LONG * 6)
        assert (await area.bounding_box())["height"] == 8 * 24 + 24
        await area.fill("")
        assert (await area.bounding_box())["height"] == 48

        # Choosing a file or taking a photo does not close the dialog, not even when the page loses the focus.
        for button in (attach, shoot) if phone else (attach,):
            async with page.expect_file_chooser() as chooser:
                await button.click()
            await page.evaluate("""() => { for (const [where, name] of [[window, 'blur'], [document,
              'visibilitychange'], [window, 'resize'], [window, 'focus']]) where.dispatchEvent(new Event(name)); }""")
            await expect(popup).to_be_visible()
        await (await chooser.value).set_files(png("receipt.png"))
        await expect(popup.get_by_role("button", name="Remove receipt.png")).to_be_visible()
        await expect(send).to_be_enabled()

        # Closed without sending: no conversation, and the question about the photo and the draft are found again.
        question = popup.get_by_role("heading", name="Photo ready. What now?")
        await expect(question).to_be_visible()
        await close()
        await bar.click()
        await expect(question).to_be_visible()
        await expect(send).to_be_focused()
        await expect(popup.get_by_role("img", name="receipt.png")).to_have_js_property("naturalWidth", 64)
        await page.wait_for_timeout(600)
        await popup.get_by_role("button", name="Type", exact=True).click()
        await area.fill("Half written")
        await close()
        assert len(server.conversations) == count
        await bar.click()
        await ready()
        await expect(area).to_have_value("Half written")
        await expect(popup.get_by_role("button", name="Remove receipt.png")).to_be_visible()
        assert len(server.conversations) == count

        # The visible part gets shorter (keyboard of iOS): everything needed stays above it.
        if phone:
            sheet = popup.locator("header").locator("..")
            whole = await sheet.bounding_box()
            assert abs(whole["y"] + whole["height"] - height) < 1, whole
            for tall, top in ((336, 0), (336, 90)):
                await page.evaluate(KEYBOARD, [tall, top])
                m = await sheet.bounding_box()
                assert abs(m["y"] - top - 16) < 1 and abs(m["y"] + m["height"] - height + tall) < 1, m
                for piece in (popup.get_by_role("button", name="Close", exact=True), area, attach, shoot, send):
                    q = await piece.bounding_box()
                    assert q["y"] >= top and q["y"] + q["height"] <= height - tall, q
            await page.evaluate(KEYBOARD, [0, 0])
            assert await sheet.bounding_box() == whole

        # Only the attachment, without text; then the dialog starts again from a new chat.
        await area.fill("")
        await send.click()
        await expect(popup.get_by_role("article").get_by_text("All right.")).to_be_visible()
        assert len(server.conversations) == count + 1
        first = next(iter(server.conversations.values()))["messages"][0]
        assert first["text"] == "" and first["data"]["attachments"][0]["name"] == "receipt.png", first
        if phone:
            await expect(area).not_to_be_focused()
        await close()
        await bar.click()
        await ready()
        await expect(area).to_have_value("")
        await expect(popup.get_by_role("button", name="Remove ")).to_have_count(0)
        await close()
        assert len(server.conversations) == count + 1
        assert not ours(errors), errors
        await page.context.close()
    print("  opens at once: fine", flush=True)


async def check_opening(home: Home, browser: Browser) -> None:
    """The dialog is centred on the bar, stays on the screen, begins and ends on the bar."""
    for width, height in ((1713, 900), (1457, 600), (768, 1024)):
        page = await home.open(browser, width, height, True)
        for closes in (False, True):
            m = await page.evaluate(ANIMATION, closes)
            assert m["direction"] == ("reverse" if closes else "normal")
            left, top, right, bottom = m["window"]
            assert abs(left + right - m["bar"][0] - m["bar"][2]) < 2, m
            assert 0 <= left < right <= width and 0 <= top < bottom <= height, m
            assert all(abs(a - b) < 1.5 for a, b in zip(m["from"], m["bar"], strict=True)), m
            await page.wait_for_timeout(500)
            if not closes:
                # The columns change with the dialog open: it stays centred.
                for w in (1000, width):
                    await page.set_viewport_size({"width": w, "height": height})
                    await page.wait_for_timeout(500)
        await expect(page.get_by_role("dialog", name="Assistant")).to_have_count(0)
        await page.context.close()
    # Reduced motion: no animation.
    page = await home.open(browser, 1457, 900, True, reduced_motion="reduce")
    await page.get_by_role("button", name=BAR).click()
    assert await page.evaluate("""document.querySelector('household-assistant-popup').shadowRoot
      .querySelector('.window').getAnimations().length""") == 0
    await page.context.close()
    print("  opening of the dialog: fine", flush=True)


async def check_popup(home: Home, server: FakeServer, browser: Browser, folder: Path) -> None:
    for width, height, dark in ((1457, 900, True), (390, 844, False)):
        name = f"popup-{width}"
        page = await home.open(browser, width, height, dark)
        errors: list[str] = []
        page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
        bar = page.get_by_role("button", name=BAR)
        popup = page.get_by_role("dialog", name="Assistant")
        chat = popup.get_by_role("group", name="Messages")

        # Question visible at once, live answer, saved entry.
        server.events = [("tool", {"name": "energy"}), *in_pieces(ANSWER),
                         ("operation", {"id": OPERATION, "summary": "Filters: change recorded"}),
                         ("cost", {"cost": 0.012, "currency": "EUR"}), done(2)]
        server.go_ahead = asyncio.Event()
        await ask_from_bar(page, "When did I change the filters?")
        await expect(chat.get_by_text("When did I change the filters?")).to_be_visible()
        await expect(chat.get_by_text("Checking the energy use")).to_be_visible()
        server.go_ahead.set()
        await expect(popup.get_by_role("button", name="Undo: Filters")).to_be_visible()

        # Another question in the same conversation.
        server.go_ahead = None
        cost = popup.get_by_text("Cost of this chat:")
        await expect(cost).to_have_text("Cost of this chat: €0.012")
        server.events = [text("Every six months."), ("cost", {"cost": 0.025, "currency": "EUR"}), done(4)]
        await popup.get_by_role("textbox", name="Message").fill("And how often?")
        await popup.get_by_role("button", name="Send", exact=True).click()
        await expect(chat.get_by_text("Every six months.")).to_be_visible()
        await expect(cost).to_have_text("Cost of this chat: €0.025")
        await page.wait_for_timeout(200)
        await page.screenshot(path=folder / f"{name}-answer.png")
        last = next(iter(server.conversations.values()))
        assert [m["role"] for m in last["messages"]] == ["user", "assistant"] * 2

        # The focus does not leave the dialog.
        for key in ["Tab"] * 14 + ["Shift+Tab"] * 14:
            await page.keyboard.press(key)
            assert await page.evaluate("document.activeElement.localName") == "household-assistant-popup"

        # Four ways to close, and the focus goes back to the bar.
        address = page.url
        for way in ("Escape", "back", "outside", "X"):
            if way != "Escape":
                await bar.click()
                await expect(popup).to_be_visible()
                await page.wait_for_timeout(600)
            if way == "Escape":
                await page.keyboard.press("Escape")
            elif way == "back":
                await page.go_back()
            elif way == "outside":
                await page.mouse.click(width - 3, 5)
            else:
                await popup.get_by_role("button", name="Close", exact=True).click()
            await expect(popup).to_have_count(0)
            assert page.url == address, way
            assert await page.evaluate(f"({FIND})('household-assistant-bar').matches(':focus-within')")

        # Closed half-way: the answer goes on, and the page follows it live.
        server.events = [text("First half, "), text("second half."), done(2)]
        server.go_ahead = asyncio.Event()
        before = len(server.stopped)
        await ask_from_bar(page, "Long question")
        await expect(chat.get_by_text("Writing the answer")).to_be_visible()
        await expect(chat.get_by_text("First half,")).to_have_count(0)
        await page.keyboard.press("Escape")
        await expect(page.get_by_text("The answer goes on: you will find it in Assistant.").first).to_be_visible()
        await page.wait_for_timeout(300)
        await page.get_by_role("button", name="Open", exact=True).click()
        panel = page.get_by_role("group", name="Messages")
        await expect(panel.get_by_text("Writing the answer")).to_be_visible()
        await expect(page.get_by_role("button", name="Stop the answer")).to_be_visible()
        server.go_ahead.set()
        await expect(panel.get_by_text("First half, second half.")).to_be_visible()
        assert len(server.stopped) == before
        await page.go_back()
        await expect(bar).to_be_visible()

        # "Open in Assistant" goes on there, and "back" returns to the dashboard.
        server.go_ahead = None
        await ask_from_bar(page, "Take it with me")
        await expect(chat.get_by_text("First half, second half.")).to_be_visible()
        await page.wait_for_timeout(600)
        await popup.get_by_role("button", name="Open in Assistant").click()
        await expect(popup).to_have_count(0)
        await expect(panel.get_by_text("Take it with me")).to_be_visible()
        await page.wait_for_timeout(300)
        await page.screenshot(path=folder / f"{name}-page.png")
        await page.go_back()
        await expect(bar).to_be_visible()

        # A real picture, with the address signed by Home Assistant.
        server.media = {"thumbnail": ("image/png", photo()), "c" * 32: ("image/png", photo())}
        server.events = [("media", {"id": "c" * 32, "type": "image", "camera": "cam-entrance",
                                    "start": "2026-05-24T01:13:00Z", "end": None, "label": ""}),
                         text("Here it is."), done(2)]
        await ask_from_bar(page, "Look at the entrance")
        await popup.get_by_role("button", name="Enlarge: Entrance").click()
        viewer = page.get_by_role("dialog", name="Camera")
        await expect(viewer.get_by_role("img")).to_be_visible()
        await page.keyboard.press("Escape")
        await expect(viewer).to_have_count(0)
        await expect(popup).to_be_visible()
        await page.keyboard.press("Escape")
        await expect(popup).to_have_count(0)
        assert not ours(errors), errors
        await page.context.close()
    print("  dialog: fine", flush=True)


async def check_voice(home: Home, server: FakeServer, browser: Browser) -> None:
    """The choice really is in Home Assistant, and closing the dialog stops the voice."""
    async def saved() -> dict | None:
        return (await home.ws({"type": "frontend/get_user_data", "key": "household_assistant"}))[0]["value"]

    server.go_ahead = None
    server.events = [text("Every six months."), done(2)]
    assert not await saved()
    for width, height, dark in ((1457, 900, True), (390, 844, False)):
        page = await home.open(browser, width, height, dark)
        await page.evaluate(SPY_AUDIO)
        voice = Speech(15, 3)
        await page.route(f"**{API}/**/speech", voice)
        popup = page.get_by_role("dialog", name="Assistant")
        switch = page.get_by_role("switch", name="Read answers aloud")
        stop = popup.get_by_role("button", name="Stop reading")
        await page.get_by_role("button", name=BAR).click()
        await expect(switch).to_have_attribute("aria-checked", "false")
        await page.wait_for_timeout(600)
        await switch.click()
        await expect(switch).to_have_attribute("aria-checked", "true")
        await page.keyboard.press("Escape")
        await expect(popup).to_have_count(0)
        assert await saved() == {"read_aloud": True}

        for way in ("Escape", "back", "Open in Assistant"):
            await ask_from_bar(page, f"Read to me and then {way}")
            await expect(switch).to_have_attribute("aria-checked", "true")
            await page.wait_for_function("window.heard.length === 1")
            await expect(stop).to_be_visible()
            if way == "Escape":
                await page.keyboard.press("Escape")
            elif way == "back":
                await page.go_back()
            else:
                await page.wait_for_timeout(500)
                await popup.get_by_role("button", name=way).click()
            await expect(page.locator("household-assistant-popup")).to_have_count(0)
            assert await page.evaluate(SILENT), way
            count = len(voice.requests)
            await page.wait_for_timeout(1600)
            assert await page.evaluate("window.heard") == [15] and len(voice.requests) == count == 2, way
            voice.requests.clear()
            await page.evaluate("window.heard = []")
        # In the page the answer is there, with its button, but it does not start on its own.
        await expect(switch).to_have_attribute("aria-checked", "true")
        await expect(page.get_by_role("button", name="Listen to the answer")).to_be_visible()
        assert not voice.requests
        await page.context.close()
        # Another device of the same person finds the choice, and can change it.
        page = await home.open(browser, width, height, dark, "/household-assistant")
        switch = page.get_by_role("switch", name="Read answers aloud")
        await expect(switch).to_have_attribute("aria-checked", "true")
        await switch.click()
        await expect(switch).to_have_attribute("aria-checked", "false")
        await page.wait_for_timeout(300)
        assert await saved() == {"read_aloud": False}
        await page.context.close()
    print("  reading aloud: fine", flush=True)


async def check_commands(home: Home, server: FakeServer, browser: Browser, folder: Path) -> None:
    """A risky command through the real integration: only a yes runs it, and the page finds it again."""
    async def state() -> str:
        async with home.session.get(f"{HA}/api/states/input_boolean.test", headers=home.access) as r:
            return (await r.json())["state"]

    def command(action: str) -> list:
        return [("ha_request", {"id": uuid.uuid4().hex, "operation": "control_home", "arguments": {
            "commands": [{"entity": "input_boolean.test", "action": action}], "outside_content": False}}),
            text("I need a yes."), done(2)]

    server.go_ahead, server.waits_for_ha = None, True
    for width, height, dark in ((1457, 900, True), (390, 844, False)):
        page = await home.open(browser, width, height, dark)
        popup = page.get_by_role("dialog", name="Assistant")
        box: Locator = page.locator(".confirmation")
        outcome = page.locator(".confirmation-closed")
        yes, no = (box.get_by_role("button", name=n) for n in ("Yes, go ahead", "No, cancel"))
        assert await state() == "off"
        # No; then yes, once.
        server.events = command("turn_on")
        await ask_from_bar(page, "Turn the test on")
        await expect(box).to_be_visible()
        await page.wait_for_timeout(800)
        await page.screenshot(path=folder / f"command-{width}-question.png")
        assert await state() == "off"
        await no.click()
        await expect(outcome).to_be_visible()
        assert await state() == "off"
        server.events = command("turn_on")
        await popup.get_by_role("textbox", name="Message").fill("Try again")
        await popup.get_by_role("button", name="Send", exact=True).click()
        await expect(box).to_be_visible()
        await page.wait_for_timeout(800)
        await yes.dblclick()
        await expect(box).to_have_count(0)
        assert await state() == "on"
        # Opened in the page the question is still there; another message cancels it, and Home Assistant says so.
        server.events = command("turn_off")
        await popup.get_by_role("textbox", name="Message").fill("Turn the test off")
        await popup.get_by_role("button", name="Send", exact=True).click()
        await expect(box).to_be_visible()
        await popup.get_by_role("button", name="Open in Assistant").click()
        await expect(page.locator("household-assistant-popup")).to_have_count(0)
        await expect(box).to_be_visible()
        server.events = [text("All right."), done(8)]
        await page.get_by_role("textbox", name="Message").fill("never mind")
        await page.get_by_role("button", name="Send", exact=True).click()
        await expect(outcome.last).to_contain_text("ancelled")
        assert await state() == "on"
        async with home.session.post(f"{HA}/api/services/input_boolean/turn_off", headers=home.access,
                                     json={"entity_id": "input_boolean.test"}) as r:
            assert r.status == 200
        await page.context.close()
    server.waits_for_ha = False
    print("  confirmation of commands: fine", flush=True)


async def check_pages(home: Home, server: FakeServer, browser: Browser, folder: Path) -> None:
    """The pages from the sidebar; inside Home Assistant "back" closes one dialog at a time."""
    server.go_ahead, server.media = None, {}
    server.events = [text("All right."), done(2)]
    # The box is a whole line tall both opening the address and coming from the menu.
    for path in ("/household-assistant", "/lovelace/0"):
        page = await home.open(browser, 430, 900, False, path)
        if path != "/household-assistant":
            await page.locator("ha-menu-button").first.click()
            await page.wait_for_timeout(500)
            await page.locator("ha-sidebar [href='/household-assistant']").first.click()
        area = page.get_by_role("textbox", name="Message")
        await expect(area).to_be_visible()
        await page.wait_for_timeout(600)
        assert (await area.bounding_box())["height"] == 48, path
        await fits(page)
        await page.context.close()

    # Dialog open on a conversation deleted elsewhere.
    page = await home.open(browser, 1457, 900, True)
    await ask_from_bar(page, "First question")
    popup = page.get_by_role("dialog", name="Assistant")
    messages = popup.get_by_role("group", name="Messages")
    await expect(messages.get_by_text("All right.")).to_be_visible()
    deleted = next(iter(server.conversations))
    del server.conversations[deleted]
    server.deleted.add(deleted)
    await popup.get_by_role("textbox", name="Message").fill("Second question")
    await popup.get_by_role("button", name="Send", exact=True).click()
    await expect(messages.get_by_text("it was deleted")).to_be_visible()
    assert deleted not in server.conversations
    await page.context.close()

    page = await home.open(browser, 430, 900, True, "/household-assistant")
    drawer = page.get_by_role("dialog", name="Conversations")
    question = page.get_by_role("alertdialog")
    count = len(server.conversations)
    await page.get_by_role("button", name="Conversations", exact=True).click()
    bins = drawer.get_by_role("button", name="Delete: ")
    await expect(bins).to_have_count(count)
    await bins.first.click()
    await expect(question).to_be_visible()
    await page.go_back()
    await expect(question).to_have_count(0)
    await expect(drawer).to_be_visible()
    await page.go_back()
    await expect(drawer).to_have_count(0)
    assert page.url.endswith("/household-assistant")
    await page.get_by_role("button", name="Conversations", exact=True).click()
    await bins.first.click()
    await question.get_by_role("button", name="Delete").click()
    await expect(bins).to_have_count(count - 1)
    await drawer.get_by_role("button", name="Delete all").click()
    await question.get_by_role("button", name="Delete").click()
    await expect(bins).to_have_count(0)
    assert not server.conversations and page.url.endswith("/household-assistant")
    await page.context.close()

    # Recipes: from the sidebar address to one recipe and back.
    server.add_recipe("Pancakes", {"ingredients": ["200 g of flour"], "steps": ["Mix and fry."]})
    page = await home.open(browser, 1457, 900, True, "/household-recipes")
    await page.get_by_role("button", name="Pancakes").click()
    await expect(page.get_by_text("Mix and fry.")).to_be_visible()
    assert page.url.endswith("/household-recipes/1")
    await page.reload()
    await expect(page.get_by_text("Mix and fry.")).to_be_visible(timeout=15000)
    await page.go_back()
    await expect(page.get_by_role("searchbox", name="Search the recipes")).to_be_visible()
    await page.screenshot(path=folder / "home-recipes.png")
    await page.context.close()
    print("  pages: fine", flush=True)


def write_configuration(folder: Path, server: FakeServer, fingerprint: str) -> Path:
    config = folder / "config"
    (config / ".storage").mkdir(parents=True)
    (config / "custom_components").mkdir()
    (config / "custom_components/household_assistant").symlink_to(ROOT / "custom_components/household_assistant")
    (config / "configuration.yaml").write_text(
        f"homeassistant:\n  time_zone: UTC\nhttp:\n  server_host: 127.0.0.1\n  server_port: {PORT}\n"
        "frontend:\nconfig:\nenergy:\ninput_boolean:\n  test:\n    name: Test\n")
    # An installation of old standing: Home Assistant itself moves this dashboard to the address "lovelace".
    (config / ".storage/lovelace").write_text(json.dumps(
        {"version": 1, "minor_version": 1, "key": "lovelace", "data": {"config": {"views": [VIEW]}}}))
    (config / ".storage/core.config_entries").write_text(json.dumps(
        {"version": 1, "minor_version": 5, "key": "core.config_entries", "data": {"entries": [{
            "entry_id": "household1", "version": 1, "minor_version": 1, "domain": "household_assistant",
            "title": "Household Assistant", "options": {}, "pref_disable_new_entities": False,
            "pref_disable_polling": False, "source": "user", "unique_id": "household_assistant",
            "disabled_by": None, "created_at": "2026-01-01T00:00:00+00:00",
            "modified_at": "2026-01-01T00:00:00+00:00", "discovery_keys": {}, "subentries": [],
            "data": {"url": server.url, "token": TOKEN, "fingerprint": fingerprint, "provider": "mistral",
                     "keys": {"mistral": KEY}, "models": {"mistral": "mistral-5-flash"}}}]}}))
    return config


async def main() -> None:
    screenshots = Path(sys.argv[1])
    screenshots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        context, fingerprint = make_certificate(folder, "bar")
        server = FakeServer(context)
        await server.start()
        config = write_configuration(folder, server, fingerprint)
        log = (folder / "ha.log").open("w")
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "homeassistant", "-c", str(config), stdout=log, stderr=log,
            env={**os.environ, "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}"})
        failed = True
        try:
            async with ClientSession() as session, async_playwright() as pw:
                home = Home(folder, session)
                await home.log_in(process)
                # Without this Home Assistant goes back to the standard port after a few minutes.
                await home.ws({"type": "http/config/promote"})
                for n in range(5):
                    await session.post(f"{HA}/api/states/person.p{n}", headers=home.access, json={
                        "state": "home", "attributes": {"friendly_name": f"Person {n}"}})
                browser = await launch(pw)
                without = await check_places(home, browser, screenshots)
                await check_columns(home, browser, without)
                await check_options(home, browser, screenshots)
                await check_at_once(home, server, browser, screenshots)
                await check_opening(home, browser)
                await check_popup(home, server, browser, screenshots)
                await check_voice(home, server, browser)
                await check_commands(home, server, browser, screenshots)
                await check_pages(home, server, browser, screenshots)
                await browser.close()
            failed = False
        finally:
            if process.returncode is None:
                process.terminate()
                await asyncio.wait_for(process.wait(), 60)
            await server.stop()
            log.close()
            written = (folder / "ha.log").read_text()
            for secret in (KEY, TOKEN):
                assert secret not in written, "a secret in the log"
            lines = written.splitlines()
            if failed:
                print("End of the log of Home Assistant:", *lines[-60:], sep="\n", flush=True)
            else:
                print(*(line[:300] for line in lines if " ERROR " in line or "Traceback" in line), sep="\n")
    print("bar: fine")


if __name__ == "__main__":
    asyncio.run(main())
