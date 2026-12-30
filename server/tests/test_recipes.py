import json

import pytest
from test_archive import ENTRY

from household_server import languages
from household_server.errors import ServiceError
from household_server.recipes import as_text, from_other_entry, from_page, normalize

HERE = "https://cooking.example/cake"
BASE = {"@context": "https://schema.org", "@type": "Recipe", "name": "Test cake",
        "recipeIngredient": ["200 g of flour", "3 eggs"], "recipeInstructions": "Mix.\nBake at 180°."}


def ld(*blocks):
    return "<html><head>" + "".join(
        f'<script type="application/ld+json">{b if isinstance(b, str) else json.dumps(b)}</script>' for b in blocks) + "</head>"


def one(html):
    (r,) = from_page(html, HERE)
    return r


COMPLETE = BASE | {
    "description": "Soft &amp; <b>easy</b>", "recipeYield": ["8", "8 people"], "prepTime": "PT20M", "cookTime": "PT1H5M",
    "totalTime": "P0DT85M", "recipeCategory": "Desserts", "recipeCuisine": ["Italian"], "keywords": "cake, breakfast",
    "suitableForDiet": "https://schema.org/VegetarianDiet", "tool": [{"@type": "HowToTool", "name": "24 cm tin"}],
    "nutrition": {"@type": "NutritionInformation", "calories": "310 kcal", "fatContent": "12 g"},
    "author": [{"@type": "Person", "name": "Ada"}], "datePublished": "2026-03-01T10:00:00+01:00",
    "image": [{"@type": "ImageObject", "url": "/photo.jpg"}],
    "recipeInstructions": [
        {"@type": "HowToSection", "name": "For the cream", "itemListElement": [
            {"@type": "HowToStep", "text": "Warm <i>the milk</i>."}, {"@type": "HowToStep", "name": "Step 2", "text": "Add the yolks."}]},
        {"@type": "HowToStep", "name": "Bake", "text": "Cook 40 minutes."},
        {"@type": "HowToStep", "name": "Let it cool."},
        {"@type": "HowToStep", "name": "Serve the cake", "text": "Serve the cake warm."}]}


def test_every_field():
    r = one(ld(COMPLETE))
    assert r == {
        "title": "Test cake", "description": "Soft & easy", "keywords": ["cake", "breakfast"], "data": {
            "servings": "8 people", "times": {"prep": "20 minutes", "cook": "1 hour and 5 minutes", "total": "1 hour and 25 minutes"},
            "ingredients": ["200 g of flour", "3 eggs"],
            "steps": ["For the cream: Warm the milk.", "Add the yolks.", "Bake: Cook 40 minutes.", "Let it cool.",
                      "Serve the cake warm."],
            "category": "Desserts", "cuisine": "Italian", "diet": ["vegetarian"],
            "nutrition": {"calories": "310 kcal", "fat": "12 g"}, "tools": ["24 cm tin"], "author": "Ada",
            "published": "2026-03-01", "image": "https://cooking.example/photo.jpg", "source": HERE}}
    assert normalize(r["title"], r["data"]) == (r["title"], r["data"])
    t = as_text(r["data"] | {"description": r["description"], "notes": "With less sugar."})
    assert "- 200 g of flour\n- 3 eggs" in t and "\n5. Serve the cake warm." in t
    assert "Notes: With less sugar." in t and t.endswith(f"Source: Ada, {HERE}")


@pytest.mark.parametrize("html", [
    ld([{"@type": "WebSite"}, BASE]),
    ld({"@graph": [{"@type": "WebPage"}, BASE | {"@type": ["Thing", "Recipe"]}]}),
    ld({"@type": "WebPage", "mainEntity": BASE}),
    ld({"@type": "Article", "mainEntityOfPage": {"@type": "WebPage", "about": [BASE]}}),
    ld({"@type": "Organization", "name": "Site"}, "this is not json", BASE),
    ld(BASE | {"@type": "http://schema.org/Recipe"}), ld(BASE | {"@type": "recipe"}), ld(BASE | {"@type": "schema:Recipe"}),
    # Almost JSON: line breaks inside a text, extra commas, quotes as entities, comments around.
    ld(json.dumps(BASE).replace("\\n", "\n")), ld(json.dumps(BASE)[:-1] + ",}"),
    ld(json.dumps(BASE).replace('"', "&quot;")), ld("<!-- " + json.dumps(BASE) + " -->"),
    ld(BASE).replace('type="application/ld+json"', "id=x type='application/ld+json; charset=utf-8' data-a"),
    ld(BASE, BASE),  # repeated: only one
])
def test_where_the_recipe_is(html):
    d = one(html)["data"]
    assert d["ingredients"] == ["200 g of flour", "3 eggs"] and d["steps"] == ["Mix.", "Bake at 180°."]


@pytest.mark.parametrize("steps, expected", [
    ("<ol><li>One.</li><li>Two is <b>here</b> &egrave;.</li></ol>", ["One.", "Two is here è."]),
    ("1. One.\n2) Two.", ["One.", "Two."]), (["One.", "Two."], ["One.", "Two."]), ("All together.", ["All together."]),
    ({"@type": "ItemList", "itemListElement": [{"@type": "HowToStep", "text": "One."}]}, ["One."]),
    ([{"@type": "HowToStep", "itemListElement": {"@type": "HowToDirection", "text": "One."}}], ["One."]),
    ([{"@id": "#s1"}], ["From the reference."]), ([{"@type": "HowToSection", "name": "Empty"}], None), (None, None),
])
def test_shapes_of_the_steps(steps, expected):
    html = ld({"@graph": [BASE | {"recipeInstructions": steps}, {"@type": "HowToStep", "@id": "#s1", "text": "From the reference."}]})
    assert one(html)["data"].get("steps") == expected


@pytest.mark.parametrize("duration, expected", [
    ("PT90M", "1 hour and 30 minutes"), ("PT0M", None), ("P1DT2H", "26 hours"), ("PT1H", "1 hour"), ("25min", "25 minutes"),
    ("1 h 10 min", "1 hour and 10 minutes"), ("30", None), ("one night and 2 days", "one night and 2 days"), ("PT1M", "1 minute"),
    (None, None)])
def test_times(duration, expected):
    assert one(ld(BASE | {"cookTime": duration}))["data"].get("times", {}).get("cook") == expected


def test_words_in_the_language_of_the_person():
    languages.current.set(languages.get("it"))
    try:
        r = one(ld(COMPLETE))["data"]
        assert r["times"]["cook"] == "1 ora e 5 minuti" and r["diet"] == ["vegetariana"] and "grassi" in r["nutrition"]
        assert "Ingredienti:\n- 200 g" in as_text(r)
    finally:
        languages.current.set(languages.get("en"))


def test_old_strange_or_missing_fields():
    old = {k: v for k, v in BASE.items() if k != "recipeIngredient"} | {
        "ingredients": "200 g of flour<br>3 eggs", "recipeYield": {"@type": "QuantitativeValue", "value": 6, "unitText": "slices"},
        "author": "Ada", "image": "javascript:alert(1)", "nutrition": "nothing"}
    d = one(ld(old))["data"]
    assert d["ingredients"] == ["200 g of flour", "3 eggs"] and d["servings"] == "6 slices" and d["author"] == "Ada"
    assert set(one(ld(BASE))["data"]) == {"ingredients", "steps", "source"} and "image" not in d
    # A reference without content, or a page that only talks about it, is not a recipe.
    assert from_page(ld({"@type": "Recipe", "name": "Other", "url": "/other"}), HERE) == []
    assert from_page("<p>recipe</p>", HERE) == [] == from_page(ld("[" * 5000 + '"recipe"'), HERE)


def test_several_recipes_and_sizes():
    many = [BASE | {"name": f"Cake {n}", "recipeIngredient": ["x" * 5000] * 300} for n in range(9)]
    r = from_page(ld(many), HERE)
    assert [x["title"] for x in r] == [f"Cake {n}" for n in range(5)]
    assert len(r[0]["data"]["ingredients"]) == 100 and len(r[0]["data"]["ingredients"][0]) == 300


MICRODATA = """<div itemscope itemtype="http://schema.org/Recipe"><h1 itemprop="name">Test cake</h1>
<meta itemprop="cookTime" content="PT40M"><img itemprop="image" src="/f.jpg"><time itemprop="datePublished" datetime="2026-01-02">yesterday
</time><span itemprop="author" itemscope itemtype="http://schema.org/Person"><b itemprop="name">Ada</b></span>
<ul><li itemprop="recipeIngredient">200 g  of <b>flour</b></li><li itemprop="recipeIngredient">3 eggs</li></ul>
<div itemprop="recipeInstructions"><ol><li>Mix.<li>Bake at 180&deg;.</ol></div><script>var recipe = 1</script></div>"""
RDFA = """<div vocab="http://schema.org/" typeof="Recipe"><h1 property="name">Test cake</h1><meta property="cookTime"
content="PT40M"/><img property="image" src="/f.jpg"/><meta property="datePublished" content="2026-01-02">
<span property="author" typeof="Person"><b property="name">Ada</b></span><p property="recipeIngredient">200 g of flour</p>
<p property="recipeIngredient">3 eggs</p><p property="recipeInstructions">Mix.<br>Bake at 180°.</p></div>"""


@pytest.mark.parametrize("html", [MICRODATA, RDFA])
def test_microdata_and_rdfa(html):
    assert one(html) == {"title": "Test cake", "description": "", "keywords": [], "data": {
        "times": {"cook": "40 minutes"}, "ingredients": ["200 g of flour", "3 eggs"], "steps": ["Mix.", "Bake at 180°."],
        "author": "Ada", "published": "2026-01-02", "image": "https://cooking.example/f.jpg", "source": HERE}}


def test_a_single_structure():
    title, data = normalize("  Grandma's   cake ", {
        "ingredients": [" 3  eggs ", ""], "steps": ["Beat.\n"], "times": {"cook": " 20 minutes", "total": ""},
        "servings": "", "diet": [], "nutrition": {}, "notes": "  From aunt.\n\n\n\nGood. "})
    assert title == "Grandma's cake"
    assert data == {"times": {"cook": "20 minutes"}, "ingredients": ["3 eggs"], "steps": ["Beat."], "notes": "From aunt.\n\nGood."}
    whole = {"ingredients": ["3 eggs"], "steps": ["Beat."]}
    for wrong in ({"doses": "4"}, {"ingredients": "3 eggs"}, {"steps": [1]}, {"times": "20 minutes"}, {"times": {"rest": "1 hour"}},
                  {"servings": 4}, {"photo": 1}, {"ingredients": ["x"] * 101}, {"ingredients": ["x" * 301]}, {"notes": "x" * 20_001}):
        with pytest.raises(ServiceError):
            normalize("Cake", whole | wrong)
    for lacks, word in (({"ingredients": []}, "ingredients"), ({"steps": ["  "]}, "steps")):
        with pytest.raises(ServiceError) as err:
            normalize("Cake", whole | lacks)
        assert err.value.code == "recipe_incomplete" and word in err.value.message
    with pytest.raises(ServiceError):
        normalize(" ", whole)


def test_another_entry_becomes_a_recipe():
    """What does not fit the structure stays in the notes."""
    assert from_other_entry("", None) == {}
    assert from_other_entry("Fan oven.\n\nRecipe of aunt Ada.", {"ingredients": ["3 eggs"], "doses": "4", "steps": "Bake"}) == {
        "ingredients": ["3 eggs"], "notes": "From the earlier text:\ndoses: 4\nsteps: Bake\nFan oven.\nRecipe of aunt Ada."}


async def test_the_same_structure_for_told_recipes(house, mariadb):
    await house.configure()
    recipe = {"type": "recipe", "title": "Grandma's cake"}
    message, error, _ = await house.tool("save_entry", recipe | {"data": {"doses": "4"}})
    assert error and "servings" in message
    message, error, _ = await house.tool("save_entry", recipe | {"data": {"ingredients": ["3 eggs"]}})
    assert error and "steps" in message and "without inventing it" in message
    whole = {"ingredients": [" 3 eggs "], "steps": ["Beat."], "servings": ""}
    message, error, _ = await house.tool("save_entry", recipe | {"text": "In my words", "data": whole})
    assert error and "data.notes" in message
    assert mariadb.sql("SELECT COUNT(*) n FROM entries") == [{"n": 0}]
    r, error, _ = await house.tool("save_entry", recipe | {"data": whole})
    assert not error, r
    entry = mariadb.sql("SELECT * FROM entries")[0]
    assert json.loads(entry["data"]) == {"ingredients": ["3 eggs"], "steps": ["Beat."]}
    assert entry["text"] == "Ingredients:\n- 3 eggs\n\nSteps:\n1. Beat."

    # From the chat only the fields passed change, and the text is composed again.
    r, error, _ = await house.tool("update_entry", {"id": r["id"], "version": 1, "data": {"notes": "Good."}})
    assert not error, r
    entry = mariadb.sql("SELECT * FROM entries")[0]
    assert json.loads(entry["data"])["ingredients"] == ["3 eggs"] and "Notes: Good." in entry["text"]
    for wrong, word in (({"append_text": "More"}, "data.notes"), ({"data": {"steps": []}}, "steps")):
        message, error, _ = await house.tool("update_entry", {"id": entry["id"], "version": 2} | wrong)
        assert error and word in message


async def test_a_note_turned_into_a_recipe_loses_nothing(house, mariadb):
    await house.configure()
    r, _, _ = await house.tool("save_entry", ENTRY)
    change = {"id": r["id"], "version": 1, "type": "recipe"}
    assert "steps" in (await house.tool("update_entry", change))[0]
    _, error, _ = await house.tool("update_entry", change | {"data": {"ingredients": ["3 eggs"], "steps": ["Beat."]}})
    assert not error
    data = json.loads(mariadb.sql("SELECT data FROM entries")[0]["data"])
    assert data["notes"] == "From the earlier text:\nmodel: F12\nChange the filter every six months."


async def test_the_other_entries_want_the_text(house):
    await house.configure()
    message, error, _ = await house.tool("save_entry", {"type": "note", "title": "Without"})
    assert error and "text" in message
