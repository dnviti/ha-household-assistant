"""The "Recipes" page in Chrome, with a fake `hass`.

    python tests/frontend/check_recipes.py SCREENSHOT_FOLDER [NAME]

Needs Google Chrome and the `playwright` package. NAME (for example `390-dark`) runs one screen only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
import re
import sys

from browser import CUT, choose_files, done, fits, launch, names_nobody, photo, png, text
from fake_backend import UNREACHABLE, FakeBackend
from playwright.async_api import Browser, Page, async_playwright, expect

ROOT = "/household-recipes"
HOSTILE = '<img src=x onerror="window.hit=1">'
# The real screen lock cannot be observed: requests and releases are counted.
SCREEN = """window.lock = { taken: 0, left: 0 };
Object.defineProperty(navigator, 'wakeLock', { configurable: true, value: { request: async () => {
  window.lock.taken += 1;
  const lock = { released: false, release: async () => { lock.released = true; window.lock.left += 1; } };
  return lock;
} } });"""
STEPS = [
    "Warm the milk with the butter until it melts, without boiling it.",
    "In a bowl mix flour, sugar and baking powder; add the eggs one at a time.",
    "Pour in the milk slowly, then the apples in thin slices.",
    "Bake in a hot oven at 180 °C for about 40 minutes, until a skewer comes out dry.",
]


def fill_archive(backend: FakeBackend) -> None:
    backend.attachments[1] = ("notebook cake.png", "image/png", photo())
    backend.attachments[2] = ("cake.png", "image/png", photo())
    backend.add_recipe(
        "Sunday apple cake",
        {
            "servings": "8", "category": "Desserts", "cuisine": "British", "diet": ["vegetarian"],
            "times": {"prep": "20 minutes", "cook": "40 minutes", "total": "1 hour"},
            "ingredients": ["4 russet apples", "300 g of flour", "150 g of sugar", "3 eggs", "1 sachet of baking powder",
                            "100 g of butter", "150 ml of milk", "Lemon zest"],
            "steps": STEPS * 2, "tools": ["24 cm cake tin", "Whisk"],
            "nutrition": {"calories": "320 kcal"}, "author": "Aunt Rose", "published": "1987",
            "source": "https://example.com/apple-cake",
        },
        description="Tall and soft, good for a lazy afternoon.", notes="With small apples use five.",
        keywords=["teatime", "oven"], photo=2,
        attachments=[{"id": 1, "name": "notebook cake.png", "mime": "image/png"},
                     {"id": 2, "name": "cake.png", "mime": "image/png"}],
    )
    backend.add_recipe("Purée of peas", {
        "category": "Sides", "times": {"total": "30 minutes"}, "servings": "6 people",
        "ingredients": ["500 g of peas", "1 onion", "Vegetable stock"],
        "steps": ["Soften the onion.", "Cook gently."], "source": "family notebook",
    })
    backend.add_recipe(f"Cream {HOSTILE}", {
        "ingredients": [HOSTILE], "steps": ["<script>window.hit=2</script>"], "source": "javascript:window.hit=3",
    }, description=HOSTILE, notes=HOSTILE)


async def check(page: Page, backend: FakeBackend, name: str, folder: Path, query: str) -> None:
    async def shoot(what: str) -> None:
        await page.wait_for_timeout(350)
        await fits(page)
        await page.screenshot(path=folder / f"recipes-{name}-{what}.png")

    narrow = name.startswith("390")
    button = lambda n, **k: page.get_by_role("button", name=n, **k)  # noqa: E731
    cards_list = page.get_by_role("list", name="Recipes")
    cards = cards_list.get_by_role("button")
    search = page.get_by_role("searchbox", name="Search the recipes")

    async def screen() -> dict:
        await page.wait_for_timeout(50)
        return await page.evaluate("window.lock")

    async def address(end: str) -> None:
        await expect(page).to_have_url(re.compile(re.escape(backend.url + ROOT + end) + r"(\?.*)?$"))

    # Server off, then empty, then the list.
    backend.down = True
    await page.goto(f"{backend.url}{ROOT}?{query}")
    await expect(page.get_by_role("alert")).to_contain_text(UNREACHABLE)
    await shoot("0-failure")
    backend.down = False
    await button("Try again").click()
    await expect(page.get_by_text("No recipes yet")).to_be_visible()
    await expect(search).to_be_hidden()
    await shoot("0-empty")
    fill_archive(backend)
    await page.reload()
    await expect(cards).to_have_count(3)
    await expect(cards.filter(has_text="Sunday apple cake")).to_contain_text("1 hour · 8 servings")
    await expect(cards_list.locator("img.loaded")).to_have_count(1)
    await expect(button("Open the Home Assistant menu")).to_have_count(1 if narrow else 0)
    await shoot("1-list")

    # Search without accents and capitals, on title, ingredients, category and keywords.
    for wanted, count in (("PUREE", 1), ("russet", 1), ("sides", 1), ("teatime", 1), ("apples flour", 1),
                          ("zzz", 0), ("", 3)):
        await search.fill(wanted)
        await expect(cards).to_have_count(count)
    await search.fill("zzz")
    await expect(page.get_by_text("No recipe matches")).to_be_visible()
    await search.fill("")
    filters = page.get_by_role("list", name="Categories").get_by_role("button")
    await expect(filters).to_have_text(["All", "Desserts", "Sides"])
    await filters.nth(1).click()
    await expect(cards).to_have_count(1)
    await expect(page.get_by_text("1 recipe of 3")).to_be_visible()
    await expect(filters.nth(1)).to_have_attribute("aria-pressed", "true")
    await expect(filters.nth(1)).to_be_focused()
    await shoot("1b-filter")
    await filters.first.click()

    # Hostile text: only text, and the javascript address does not become a link.
    await cards.filter(has_text="Cream").click()
    await address("/3")
    await expect(page.get_by_role("heading", name=f"Cream {HOSTILE}")).to_be_visible()
    await expect(page.get_by_role("link")).to_have_count(0)
    assert await page.evaluate("window.hit ?? null") is None
    await button("Go back").click()
    await address("")

    # One recipe: address, ticks, source, attachments, screen on, back and reload.
    await cards.filter(has_text="Sunday apple cake").click()
    await address("/1")
    await expect(page.get_by_role("heading", name="Sunday apple cake")).to_be_visible()
    for words in ("Aunt Rose", "With small apples", "calories: 320 kcal", "24 cm cake tin"):
        await expect(page.get_by_text(words)).to_be_visible()
    await expect(page.get_by_role("link", name="https://example.com/apple-cake")).to_have_attribute(
        "rel", "noopener noreferrer")
    await expect(page.get_by_role("link", name="notebook cake.png")).to_be_visible()
    await expect(page.get_by_role("link", name="cake.png", exact=True)).to_have_count(0)
    await expect(page.locator(".head img.loaded")).to_be_visible()
    assert (await screen()) == {"taken": 2, "left": 1}
    apples = page.get_by_role("checkbox", name="4 russet apples")
    await apples.check()
    await apples.press("Space")
    await expect(apples).not_to_be_checked()
    await apples.press("Space")
    await expect(apples).to_be_checked()
    await shoot("2-recipe")
    if not narrow:
        # Scrolling the steps the ingredients stay in sight.
        await page.get_by_text("Bake in a hot oven").last.scroll_into_view_if_needed()
        await expect(apples).to_be_in_viewport()
    else:
        await page.get_by_role("heading", name="Method").scroll_into_view_if_needed()
    await shoot("2b-recipe-scrolled")
    await page.go_back()
    await address("")
    await expect(cards).to_have_count(3)
    assert (await screen())["left"] == 2
    await page.go_forward()
    await expect(page.get_by_role("heading", name="Sunday apple cake")).to_be_visible()
    await expect(apples).not_to_be_checked()
    await page.reload()
    await expect(page.get_by_role("heading", name="Sunday apple cake")).to_be_visible()
    await page.goto(f"{backend.url}{ROOT}/999?{query}")
    await expect(page.get_by_role("heading", name="This recipe is no longer here")).to_be_visible()
    await button("All recipes").click()
    await address("")

    # By hand, all from the keyboard, with pasted lines.
    await button("New recipe").press("Enter")
    ways = page.get_by_role("dialog", name="New recipe")
    await expect(ways).to_be_visible()
    await shoot("3-ways")
    await page.keyboard.press("Escape")
    await expect(ways).to_have_count(0)
    await address("")
    await button("New recipe").click()
    await ways.get_by_role("button", name="By hand").press("Enter")
    await address("/new")
    title = page.get_by_role("textbox", name="Title")
    save = button("Save", exact=True)
    await save.click()
    for words in ("A title is needed.", "At least one ingredient is needed.", "At least one step is needed."):
        await expect(page.get_by_text(words)).to_be_visible()
    await expect(title).to_be_focused()
    await expect(title).to_have_attribute("aria-invalid", "true")
    await shoot("4-form-errors")
    assert not backend.calls("POST", "/recipes")
    await title.fill("Courgette omelette")
    await title.press("Enter")
    assert not backend.calls("POST", "/recipes")
    first = page.get_by_role("textbox", name="Ingredient 1", exact=True)
    await first.fill("4 eggs")
    await first.press("Enter")
    second = page.get_by_role("textbox", name="Ingredient 2", exact=True)
    await expect(second).to_be_focused()
    await second.evaluate("""(n) => { const d = new DataTransfer();
      d.setData('text/plain', '- 2 courgettes\\r\\n• 1.5 spoons of oil\\n\\n3) salt\\n');
      n.dispatchEvent(new ClipboardEvent('paste', { clipboardData: d, bubbles: true, cancelable: true })); }""")
    ingredients = page.get_by_role("textbox", name=re.compile(r"^Ingredient \d+$"))
    await expect(ingredients).to_have_count(4)
    # Once the field is corrected, the mark of the error goes.
    assert await first.get_attribute("aria-invalid") is None
    widths = await ingredients.first.evaluate("n => [n.offsetWidth, n.parentElement.offsetWidth]")
    assert widths[0] >= widths[1] - (0 if narrow else 3 * 44), widths

    async def lines() -> list[str]:
        return [await ingredients.nth(i).input_value() for i in range(await ingredients.count())]

    assert await lines() == ["4 eggs", "2 courgettes", "1.5 spoons of oil", "salt"]
    await expect(button("Move ingredient 1 up")).to_be_disabled()
    await button("Move ingredient 4 up").press("Enter")
    assert await lines() == ["4 eggs", "2 courgettes", "salt", "1.5 spoons of oil"]
    await expect(button("Move ingredient 3 up")).to_be_focused()
    await page.keyboard.press("Enter")
    await page.keyboard.press("Enter")
    assert await lines() == ["salt", "4 eggs", "2 courgettes", "1.5 spoons of oil"]
    await expect(button("Move ingredient 1 down")).to_be_focused()
    await button("Remove ingredient 1").press("Enter")
    assert await lines() == ["4 eggs", "2 courgettes", "1.5 spoons of oil"]
    await expect(ingredients.first).to_be_focused()
    step = page.get_by_role("textbox", name="Step 1", exact=True)
    await step.fill("Cut the courgettes.")
    await step.press("Shift+Enter")
    await step.press_sequentially("In rounds.")
    await step.press("Enter")
    await page.get_by_role("textbox", name="Step 2", exact=True).fill("Cook everything.")
    await page.get_by_role("textbox", name="Servings").fill("2")
    await page.get_by_role("textbox", name="Total").fill("25 minutes")
    await page.get_by_role("combobox", name="Category").fill("Mains")
    await page.get_by_role("textbox", name="Diet").fill("vegetarian, gluten free")
    assert await page.locator("datalist option").evaluate_all("n => n.map(o => o.value)") == ["Desserts", "Sides"]
    await choose_files(page, button("Add a photo"), png("omelette.png"))
    await expect(button("Remove the photo")).to_be_visible()
    await shoot("4-form")
    await page.get_by_role("textbox", name="Step 2", exact=True).scroll_into_view_if_needed()
    await shoot("4c-lines")

    # Unsaved changes: back, "Cancel", the sidebar of Home Assistant and a reload all ask.
    question = page.get_by_role("alertdialog", name="Leave without saving?")
    stay = question.get_by_role("button", name="Keep writing")

    async def sidebar() -> None:
        await page.evaluate("""() => { history.pushState(null, '', '/household-assistant');
          window.dispatchEvent(new CustomEvent('location-changed', { detail: { replace: false } })); }""")

    for way in (page.go_back, sidebar, button("Cancel", exact=True).click, button("Go back").click):
        await way()
        await expect(question).to_be_visible()
        await stay.click()
        await expect(question).to_have_count(0)
        # The history entry of the dialog goes a moment later.
        await page.wait_for_function("!history.state?.recipesDialog")
        await address("/new")
        await expect(title).to_have_value("Courgette omelette")
    assert await page.evaluate(
        "() => { const e = new Event('beforeunload', { cancelable: true }); dispatchEvent(e);"
        " return e.defaultPrevented; }")
    await save.click()
    await address("/4")
    await expect(page.get_by_role("heading", name="Courgette omelette")).to_be_visible()
    sent = backend.calls("POST", "/recipes")[0][1]
    assert sent == {
        "title": "Courgette omelette", "description": "", "notes": "", "keywords": [], "photo": 3,
        "data": {"servings": "2", "times": {"total": "25 minutes"}, "category": "Mains",
                 "diet": ["vegetarian", "gluten free"],
                 "ingredients": ["4 eggs", "2 courgettes", "1.5 spoons of oil"],
                 "steps": ["Cut the courgettes.\nIn rounds.", "Cook everything."]}}, sent
    await page.go_back()
    await address("")
    await expect(cards).to_have_count(4)

    # Title already taken: it is told next to the title, without talking about versions.
    await button("New recipe").click()
    await ways.get_by_role("button", name="By hand").click()
    await title.fill("Purée of peas")
    await first.fill("a")
    await step.fill("b")
    await save.click()
    taken = page.get_by_text("There is already a recipe with this title.")
    await expect(taken).to_be_visible()
    await expect(title).to_be_focused()
    await expect(title).to_have_attribute("aria-invalid", "true")
    await expect(button("Reload the recipe")).to_have_count(0)
    await title.fill("Other")
    await expect(taken).to_be_hidden()
    await button("Cancel", exact=True).click()
    await question.get_by_role("button", name="Leave").click()
    await address("")

    # Editing: the fields the form does not show stay.
    await cards.filter(has_text="Sunday apple cake").click()
    await button("Edit the recipe").click()
    await address("/1/edit")
    await expect(title).to_have_value("Sunday apple cake")
    # Without changes one goes back without questions.
    await button("Cancel", exact=True).click()
    await address("/1")
    await button("Edit the recipe").click()
    # Saving without changes just closes.
    await save.click()
    await address("/1")
    assert not backend.calls("PUT", "/recipes/1")
    await button("Edit the recipe").click()
    await title.fill("Apple cake")
    await page.get_by_role("textbox", name="Cooking").fill("")
    await shoot("5-edit")
    await save.click()
    await address("/1")
    await expect(page.get_by_role("heading", name="Apple cake", exact=True)).to_be_visible()
    sent = backend.calls("PUT", "/recipes/1")[-1][1]
    assert sent["version"] == 1 and sent["keywords"] == ["teatime", "oven"] and sent["photo"] == 2
    data = sent["data"]
    assert (data["author"], data["published"], data["nutrition"]) == (
        "Aunt Rose", "1987", {"calories": "320 kcal"}), data
    assert data["times"] == {"prep": "20 minutes", "total": "1 hour"}, data
    await page.go_back()
    await address("")
    await page.go_forward()

    # The person changes language: unsaved changes make it wait, then the page follows.
    speak = """(language) => { const panel = document.querySelector('household-recipes-panel');
      panel.hass = { ...panel.hass, language, locale: { ...panel.hass.locale, language } }; }"""
    await button("Edit the recipe").click()
    await title.fill("Not saved yet")
    await page.evaluate(speak, "it")
    await page.wait_for_timeout(300)
    await expect(title).to_have_value("Not saved yet")
    await title.fill("Apple cake")
    await page.evaluate(speak, "it")
    await expect(page.get_by_role("textbox", name="Titolo")).to_have_value("Apple cake")
    await address("/1/edit")
    await page.evaluate(speak, "en")
    await expect(title).to_have_value("Apple cake")
    await button("Cancel", exact=True).click()
    await address("/1")

    # Someone else saves meanwhile: it is explained, reloaded, and what was written comes back.
    await button("Edit the recipe").click()
    await title.fill("My title")
    backend.recipes[1].update(version=7, title="Title of someone else")
    await save.click()
    await expect(page.get_by_role("alert")).to_contain_text("Someone else changed this recipe")
    await expect(title).to_have_value("My title")
    await shoot("6-conflict")
    await button("Reload the recipe").click()
    await expect(title).to_have_value("Title of someone else")
    await shoot("6b-reloaded")
    await button("Put back what I wrote").click()
    await expect(title).to_have_value("My title")
    await save.click()
    await address("/1")
    assert backend.recipes[1]["title"] == "My title" and backend.recipes[1]["version"] == 8

    # Delete and undo.
    confirm = page.get_by_role("alertdialog", name="Delete this recipe?")
    await button("Delete the recipe").click()
    await expect(confirm).to_be_visible()
    await shoot("7-question")
    await page.keyboard.press("Escape")
    await expect(confirm).to_have_count(0)
    assert backend.recipes[1]["active"]
    await button("Delete the recipe").click()
    await confirm.get_by_role("button", name="Delete").click()
    await address("")
    await expect(page.get_by_text("Recipe deleted.")).to_be_visible()
    await expect(cards).to_have_count(3)
    await shoot("7b-deleted")
    await button("Undo", exact=True).click()
    await expect(cards).to_have_count(4)
    await expect(page.get_by_text("Recipe restored.")).to_be_visible()
    await button("Close the message").click()

    # "Ask the assistant": the text is ready but does not leave.
    popup = page.get_by_role("dialog", name="Assistant")
    box = popup.get_by_role("textbox", name="Message")
    await cards.filter(has_text="Purée").click()
    await button("Ask the assistant").click()
    await expect(box).to_have_value("About the recipe “Purée of peas”: ")
    await expect(box).to_be_focused()
    # The beginning alone is not a message: it is completed by voice or typing.
    send = popup.get_by_role("button", name="Send", exact=True)
    await expect(popup.get_by_role("button", name="Hold to talk")).to_be_visible()
    await expect(send).to_be_hidden()
    await box.press("Enter")
    await box.press_sequentially("x")
    await expect(send).to_be_visible()
    await box.press("Backspace")
    await expect(send).to_be_hidden()
    assert not backend.sent()
    await popup.get_by_role("button", name="Close").click()
    await expect(popup).to_have_count(0)
    await address("/2")
    await button("Go back").click()
    await address("")

    # From a link: the request leaves at once and the list is updated when the answer is finished.
    def saved_by_ai(name: str) -> Callable[[dict], None]:
        return lambda _message: backend.add_recipe(name, {"ingredients": ["a"], "steps": ["b"]}) and None

    backend.on_message = saved_by_ai("Soup from the website")
    soup = max(backend.recipes) + 1
    backend.events = [
        ("operation", {"id": "op-soup", "summary": "New entry “Soup from the website”", "recipe_id": soup}),
        ("operation", {"id": "op-other", "summary": "To be undone", "recipe_id": soup}),
        ("operation", {"id": "op-entry", "summary": "Any entry"}),
        text("The soup is saved."), done(2)]
    await button("New recipe").click()
    await ways.get_by_role("button", name="From a link").click()
    link = ways.get_by_role("textbox", name="Address of the recipe")
    await expect(link).to_be_focused()
    await link.fill("not an address")
    await link.press("Enter")
    await expect(ways.get_by_role("alert")).to_contain_text("http://")
    await link.fill("https://example.com/soup")
    await shoot("8-link")
    await link.press("Enter")
    await expect(popup.get_by_text("Save this recipe: https://example.com/soup")).to_be_visible()
    await expect(popup.get_by_text("The soup is saved.").first).to_be_visible()
    await expect(cards_list.get_by_text("Soup from the website")).to_have_count(1)
    await shoot("8b-popup")
    # "Saved": only recipes can be opened, and not after they were undone.
    await expect(popup.get_by_role("button", name="Open recipe")).to_have_count(2)
    await popup.get_by_role("button", name="Undo: To be undone").click()
    await expect(popup.get_by_role("button", name="Open recipe")).to_have_count(1)
    entries = await page.evaluate("history.length")
    await popup.get_by_role("button", name="Open recipe: New entry").click()
    await expect(popup).to_have_count(0)
    await address(f"/{soup}")
    await expect(page.get_by_role("heading", name="Soup from the website")).to_be_visible()
    # It took the place of the dialog in the history: a single "back" returns to the list.
    assert await page.evaluate("history.length") == entries
    await button("Go back").click()
    await address("")
    await expect(cards).to_have_count(5)

    # From a photo, closing while the answer arrives: the list is updated all the same.
    backend.on_message = None
    backend.go_ahead = asyncio.Event()
    await button("New recipe").click()
    async with page.expect_file_chooser() as chooser:
        await ways.get_by_role("button", name="From a photo").click()
    # What to do with it was already chosen: the question about the photo must not appear, not even briefly.
    await page.evaluate("""() => { window.questions = 0; const look = () => {
      const chat = document.querySelector('household-assistant-popup')?.shadowRoot
        .querySelector('household-assistant-chat');
      if (chat && !chat.shadowRoot.querySelector('.photo-choices').hidden) window.questions += 1;
      requestAnimationFrame(look); }; look(); }""")
    before = len(backend.sent())
    await (await chooser.value).set_files([png("notebook.png")])
    await expect(popup.get_by_text("Save this recipe", exact=True)).to_be_visible()
    while len(backend.sent()) == before:
        await page.wait_for_timeout(20)
    assert backend.sent()[before:] == [{"text": "Save this recipe", "attachments": [4]}]
    assert await page.evaluate("window.questions") == 0
    await names_nobody(page)
    await popup.get_by_role("button", name="Close").click()
    await expect(popup).to_have_count(0)
    saved_by_ai("Biscuits from the notebook")({})
    backend.go_ahead.set()
    await expect(cards_list.get_by_text("Biscuits from the notebook")).to_be_visible(timeout=10000)
    backend.go_ahead = None


async def check_large_text(browser: Browser, backend: FakeBackend, folder: Path) -> None:
    """Small screens, large text, longer words: nothing is cut on any of the pages."""
    for width, style in ((320, "font-size:16px"), (320, "font-size:32px"), (360, "-webkit-text-size-adjust:200%")):
        context = await browser.new_context(viewport={"width": width, "height": 640}, has_touch=True, is_mobile=True,
                                            device_scale_factor=2)
        page = await context.new_page()
        for path in ("", "/1", "/1/edit"):
            await page.goto(f"{backend.url}{ROOT}{path}?narrow=true&language=it&theme=dark")
            await page.add_style_tag(content=f"html{{{style}}}")
            await expect(page.locator({"": ".card", "/1": ".steps", "/1/edit": "form"}[path]).first).to_be_attached()
            await page.wait_for_timeout(350)
            name = re.sub(r"[^0-9a-z]+", "-", f"{width}-{style}{path}")
            await page.screenshot(path=folder / f"recipes-text-{name}.png")
            bad = await page.evaluate(CUT)
            assert not bad, (name, bad)
            await fits(page)
        await context.close()
    print("large text: fine")


async def main() -> None:
    folder = Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await launch(p)
        for name, width, height, theme in (
            ("390-dark", 390, 844, "dark"),
            ("1200-dark", 1200, 800, "dark"),
            ("390-light", 390, 844, "light"),
        ):
            if sys.argv[2:] and name not in sys.argv[2:]:
                continue
            backend = FakeBackend()
            await backend.start()
            narrow = width < 860
            context = await browser.new_context(
                viewport={"width": width, "height": height}, device_scale_factor=2 if narrow else 1)
            await context.add_init_script(SCREEN)
            page = await context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
            # The 404, 409 and 503 caused on purpose end up in the console as resources not loaded.
            page.on("console", lambda m, errors=errors: m.type == "error"
                    and not m.text.startswith("Failed to load resource") and errors.append(m.text))
            requests: list[str] = []
            page.on("request", lambda r, requests=requests: requests.append(r.url))
            try:
                await check(page, backend, name, folder, f"theme={theme}&narrow={str(narrow).lower()}")
                if name == "390-dark":
                    await check_large_text(browser, backend, folder)
            except BaseException:
                await page.screenshot(path=folder / f"recipes-{name}-FAILED.png")
                print(errors)
                raise
            foreign = [u for u in requests if not u.startswith((f"{backend.url}/", "data:", "blob:"))]
            assert not errors, errors
            assert not foreign, foreign
            print(f"recipes {name}: fine", flush=True)
            await context.close()
            await backend.stop()
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
