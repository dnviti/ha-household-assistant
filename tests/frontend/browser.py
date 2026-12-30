"""Tools shared by the browser checks: finger, fake microphone and voice, and what must hold on every screen."""

from __future__ import annotations

import asyncio
import contextlib
from email.parser import BytesParser
from email.policy import default as MAIL_POLICY
import io
import math
import re
import struct
import wave
import zlib

from playwright.async_api import Browser, Locator, Page, Playwright, Route, expect


async def launch(p: Playwright) -> Browser:
    """Installed Chrome with a fake microphone; "home.test" is this computer without a secure context."""
    return await p.chromium.launch(channel="chrome", args=[
        "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
        "--host-resolver-rules=MAP home.test 127.0.0.1"])


def photo() -> bytes:
    """A 64x48 PNG in two colours, without libraries."""
    rows = b"".join(b"\0" + (b"\x2f\x6f\x5e" * 40 + b"\xe8\xb0\x4a" * 24) for _ in range(48))

    def block(name: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + block(b"IHDR", struct.pack(">IIBBBBB", 64, 48, 8, 2, 0, 0, 0))
        + block(b"IDAT", zlib.compress(rows))
        + block(b"IEND", b"")
    )


def png(name: str) -> dict:
    return {"name": name, "mimeType": "image/png", "buffer": photo()}


def text(delta: str) -> tuple[str, dict]:
    return ("text", {"delta": delta})


def in_pieces(whole: str, size: int = 40) -> list[tuple[str, dict]]:
    return [text(whole[i : i + size]) for i in range(0, len(whole), size)]


def done(number: int) -> tuple[str, dict]:
    return ("done", {"message_id": number})


async def ask(page: Page, question: str) -> None:
    await page.get_by_role("textbox", name="Message").fill(question)
    await page.get_by_role("button", name="Send", exact=True).click()


# Everything that can be read or heard in the page, inside every shadow DOM.
WORDS = """() => { const words = [], walk = (r) => { for (const n of r.childNodes) {
  if (n.nodeType === 3) words.push(n.data);
  if (n.nodeType !== 1 || ['STYLE', 'SCRIPT'].includes(n.tagName)) continue;
  for (const a of ['aria-label', 'title', 'placeholder', 'alt']) words.push(n.getAttribute(a) ?? '');
  walk(n); if (n.shadowRoot) walk(n.shadowRoot); } }; walk(document.body); return words.join(' '); }"""


async def names_nobody(page: Page) -> None:
    """The chat never says who is behind it."""
    found = re.findall(r"(?i)mistral|gemini|google|\bmodels?\b", await page.evaluate(WORDS))
    assert not found, found


# What leaves the screen or is cut, inside every shadow DOM.
CUT = """() => { const bad = [], walk = (r) => { for (const e of r.querySelectorAll('*')) {
  if (e.shadowRoot) walk(e.shadowRoot);
  const b = e.getBoundingClientRect(), s = getComputedStyle(e);
  if (!b.width || s.visibility === 'hidden' || e.closest('.visually-hidden, .table, svg')) continue;
  const who = `${e.localName}.${e.className} “${e.textContent.slice(0, 30)}”`;
  if (b.right > innerWidth + 1 || b.left < -1) bad.push('outside ' + who);
  if (s.display !== 'inline' && [...e.childNodes].some((n) => n.nodeType === 3 && n.data.trim())
    && (e.scrollWidth > e.clientWidth + 1 || e.scrollHeight > e.clientHeight + 1)) bad.push('cut ' + who);
} }; walk(document); return bad; }"""


async def fits(page: Page) -> None:
    """Nothing scrolls sideways, in either page."""
    wide = await page.evaluate("""() => { const wide = [], walk = (r) => { for (const e of r.querySelectorAll('*')) {
      if (e.matches('.scroller, .view, header') && e.clientWidth && e.scrollWidth > e.clientWidth) wide.push(e.className);
      if (e.shadowRoot) walk(e.shadowRoot); } };
      walk(document); if (document.documentElement.scrollWidth > innerWidth) wide.push('page'); return wide; }""")
    assert not wide, f"scrolls sideways: {wide}"


class Finger:
    """Presses, moves and lifts: real touch on a phone, the mouse on a computer."""

    def __init__(self, page: Page, touch: bool) -> None:
        self.page, self.touch, self.cdp = page, touch, None

    async def _send(self, kind: str) -> None:
        self.cdp = self.cdp or await self.page.context.new_cdp_session(self.page)
        points = [] if kind in ("touchEnd", "touchCancel") else [{"x": self.x, "y": self.y}]
        await self.cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})

    async def press(self, node: Locator) -> None:
        box = await node.bounding_box()
        self.x, self.y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        if self.touch:
            await self._send("touchStart")
        else:
            await self.page.mouse.move(self.x, self.y)
            await self.page.mouse.down()

    async def move(self, x: float, y: float) -> None:
        self.x, self.y = self.x + x, self.y + y
        await (self._send("touchMove") if self.touch else self.page.mouse.move(self.x, self.y))

    async def lift(self) -> None:
        await (self._send("touchEnd") if self.touch else self.page.mouse.up())

    async def interrupt(self, node: Locator) -> None:
        """The system takes the gesture over: "pointercancel" arrives."""
        if self.touch:
            await self._send("touchCancel")
        else:
            await node.dispatch_event("pointercancel", {"pointerId": 1})
            await self.page.mouse.up()


# Keeps the streams opened by the microphone and, on demand, refuses the permission or makes it wait.
SPY_MICROPHONE = """() => {
  window.streams = []; window.asked = 0; window.refuse = null; window.wait = null;
  const real = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  window.vibrated = []; navigator.vibrate = (ms) => window.vibrated.push(ms);
  navigator.mediaDevices.getUserMedia = async (constraints) => {
    window.asked += 1; window.constraints = constraints;
    if (window.refuse) throw new DOMException('test', window.refuse);
    await window.wait;
    const stream = await real(constraints);
    window.streams.push(stream);
    return stream;
  };
}"""
ALL_OFF = ("window.streams.length > 0"
           " && window.streams.every((s) => s.getTracks().every((t) => t.readyState === 'ended'))")
VISIBILITY = """(state) => { Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state });
  document.dispatchEvent(new Event('visibilitychange')); }"""


class Transcription:
    """Answers in the browser instead of /transcription and keeps the requests."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, bytes]] = []
        self.status, self.body = 200, {"text": ""}
        self.go_ahead: asyncio.Event | None = None

    async def __call__(self, route: Route) -> None:
        request = route.request
        assert request.method == "POST"
        self.requests.append((request.headers["content-type"], request.post_data_buffer))
        status, body = self.status, self.body
        if self.go_ahead:
            await self.go_ahead.wait()
        with contextlib.suppress(Exception):  # the page may have cancelled the request already
            await route.fulfill(status=status, json=body)

    def seconds(self) -> float:
        """Checks that the last request is a WAV as agreed; returns its length."""
        kind, body = self.requests[-1]
        message = BytesParser(policy=MAIL_POLICY).parsebytes(b"Content-Type: " + kind.encode() + b"\r\n\r\n" + body)
        assert message.get_content_type() == "multipart/form-data"
        [part] = message.iter_parts()
        assert part.get_param("name", header="content-disposition") == "file"
        assert (part.get_filename(), part.get_content_type()) == ("dictation.wav", "audio/wav")
        data = part.get_payload(decode=True)
        with wave.open(io.BytesIO(data)) as w:
            assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000)
            assert len(data) == 44 + w.getnframes() * 2 <= 8 * 1024 * 1024
            assert any(w.readframes(w.getnframes())), "only silence"
            return w.getnframes() / 16000


def recording(seconds: float, rate: int = 48000) -> bytes:
    """A stereo sound, as the recorder of a phone would leave it."""
    output = io.BytesIO()
    with wave.open(output, "wb") as w:
        w.setparams((2, 2, rate, 0, "NONE", ""))
        w.writeframes(b"".join(
            struct.pack("<hh", v := int(8000 * math.sin(n / 17)), v) for n in range(int(rate * seconds))))
    return output.getvalue()


# Notes what is really heard: every part is a sound of a different length. `refuse` blocks the audio like a
# phone without a tap; `late` makes play() answer late.
SPY_AUDIO = """() => {
  window.heard = []; window.refuseSound = false; window.late = null; window.urls = new Set(); window.silences = 0;
  const { play } = HTMLMediaElement.prototype, seen = new Set();
  HTMLMediaElement.prototype.play = async function () {
    if (!seen.has(this)) {
      seen.add(this);
      this.addEventListener('playing', () => this.src.startsWith('blob:') && window.heard.push(Math.round(this.duration * 10)));
    }
    window.player = this;
    if (this.src.startsWith('data:')) window.silences += 1;
    if (window.refuseSound) throw new DOMException('test', 'NotAllowedError');
    const playing = play.call(this);
    playing.catch(() => {});
    await window.late;
    return playing;
  };
  const { createObjectURL, revokeObjectURL } = URL;
  URL.createObjectURL = (b) => { const u = createObjectURL(b); if (b.type.startsWith('audio/')) window.urls.add(u); return u; };
  URL.revokeObjectURL = (u) => { window.urls.delete(u); revokeObjectURL(u); };
}"""
SILENT = "!window.player || (window.player.paused && !window.player.src && !window.urls.size)"


class Speech:
    """Answers in the browser instead of /speech: part n is a sound of `lengths[n]` tenths of a second."""

    def __init__(self, *lengths: int) -> None:
        self.lengths, self.requests, self.cost = lengths, [], 0.0
        self.failures: dict[int, tuple[int, str, str]] = {}
        self.go_ahead: asyncio.Event | None = None

    async def __call__(self, route: Route) -> None:
        request = route.request
        assert request.method == "POST" and request.headers["content-type"] == "application/json"
        [message] = re.findall(r"/conversations/[0-9a-f-]{36}/messages/(\d+)/speech$", request.url)
        assert list(request.post_data_json) == ["part"]
        n = request.post_data_json["part"]
        self.requests.append((int(message), n))
        if self.go_ahead:
            await self.go_ahead.wait()
        with contextlib.suppress(Exception):  # the page may have cancelled the request already
            if n in self.failures:
                status, code, reason = self.failures[n]
                await route.fulfill(status=status, json={"message": reason, "code": code})
                return
            self.cost += 0.01
            await route.fulfill(status=200, body=recording(self.lengths[n] / 10, 8000), headers={
                "Content-Type": "audio/wav", "Cache-Control": "no-store", "X-Parts": str(len(self.lengths)),
                "X-Cost": f"{self.cost:.3f}", "X-Currency": "EUR"})


async def choose_files(page: Page, opener: Locator, *files: dict) -> None:
    async with page.expect_file_chooser() as chooser:
        await opener.click()
    await (await chooser.value).set_files(list(files))


async def scrolls_into_view(node: Locator) -> None:
    await node.scroll_into_view_if_needed()
    # Scrolling stops at whole pixels: a hair may be missing.
    await expect(node).to_be_in_viewport(ratio=0.98)
