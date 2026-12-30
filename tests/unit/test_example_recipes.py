"""Tests for the recipes example script (``examples/scripts/recipes/main.py``).

The script is not part of the package: it is loaded from its file, like Marten runs it.
"""

import importlib.util
import json
import ssl
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "examples" / "scripts" / "recipes" / "main.py"


def load_script() -> ModuleType:
    """Import the script under a private module name."""
    spec = importlib.util.spec_from_file_location("recipes_example", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses look the module up in sys.modules while the class is created
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


recipes = load_script()
Ingredient = recipes.Ingredient
FormattedRecipe = recipes.FormattedRecipe

JSON_LD_RECIPE: dict[str, Any] = {
    "@context": "https://schema.org",
    "@graph": [
        {"@type": "WebSite", "name": "Kitchen"},
        {
            "@type": ["Recipe", "NewsArticle"],
            "name": "Pancakes &amp; jam",
            "description": "<p>Quick  breakfast.</p>",
            "recipeIngredient": ["200 g flour", " 2 eggs ", ""],
            "recipeInstructions": [
                {"@type": "HowToStep", "text": "Mix."},
                {
                    "@type": "HowToSection",
                    "name": "Frying",
                    "itemListElement": [
                        {"@type": "HowToStep", "text": "Heat the pan."},
                        {"@type": "HowToStep", "name": "Fry", "text": "Fry both sides."},
                    ],
                },
            ],
        },
    ],
}


def page(json_ld: Any = None, body: str = "") -> str:
    """An HTML page with an optional JSON-LD block."""
    script = f'<script type="application/ld+json">{json.dumps(json_ld)}</script>' if json_ld else ""
    return f"<html><head><title>T</title>{script}</head><body>{body}</body></html>"


def test_parse_links_skips_blank_lines_and_duplicates() -> None:
    raw = " https://a.example/1 \n\n\thttps://b.example/2\r\nhttps://a.example/1\n  \n"
    assert recipes.parse_links(raw) == ["https://a.example/1", "https://b.example/2"]


@pytest.mark.parametrize(("raw", "number"), [("", 1), (" ", 1), ("5", 5), ("12.0", 12)])
def test_parse_first_number(raw: str, number: int) -> None:
    assert recipes.parse_first_number(raw) == number


@pytest.mark.parametrize("raw", ["0", "-2", "2.5", "five", "nan", "inf", "1000000000", "1e300"])
def test_parse_first_number_rejects_other_values(raw: str) -> None:
    with pytest.raises(ValueError, match="whole number from 1 to 999999999"):
        recipes.parse_first_number(raw)


def test_recipe_from_json_ld_graph() -> None:
    parser = recipes.parse_page(page(JSON_LD_RECIPE))
    node = recipes.find_json_ld_recipe(parser.json_ld)
    recipe = recipes.recipe_from_json_ld(node, "https://a.example/r")

    assert recipe.title == "Pancakes & jam"
    assert recipe.url == "https://a.example/r"
    assert recipe.ingredients == ["200 g flour", "2 eggs"]
    assert [(group.name, group.steps) for group in recipe.instructions] == [
        (None, ["Mix."]),
        ("Frying", ["Heat the pan.", "Fry both sides."]),
    ]


def test_find_json_ld_recipe_in_nested_object_and_skips_broken_blocks() -> None:
    nested = {"@type": "WebPage", "mainEntity": {"@type": "Recipe", "name": "Soup"}}
    html = page(body="") + '<script type="application/ld+json">{broken</script>'
    html += f'<script type="application/ld+json">[{json.dumps(nested)}];</script>'
    node = recipes.find_json_ld_recipe(recipes.parse_page(html).json_ld)
    assert node == {"@type": "Recipe", "name": "Soup"}


def test_find_json_ld_recipe_without_recipe() -> None:
    parser = recipes.parse_page(page({"@type": "Article", "name": "News"}))
    assert recipes.find_json_ld_recipe(parser.json_ld) is None


@pytest.mark.parametrize(
    ("value", "groups"),
    [
        ("Mix.<br>Bake.\n\nServe.", [(None, ["Mix.", "Bake.", "Serve."])]),
        (["Mix.", "Bake."], [(None, ["Mix.", "Bake."])]),
        (
            {"@type": "ItemList", "itemListElement": [{"@type": "HowToStep", "text": "Mix."}]},
            [(None, ["Mix."])],
        ),
        (None, []),
    ],
)
def test_parse_instructions_variants(
    value: Any, groups: list[tuple[str | None, list[str]]]
) -> None:
    result = recipes.parse_instructions(value)
    assert [(group.name, group.steps) for group in result] == groups


def test_recipe_without_name_is_an_error() -> None:
    with pytest.raises(recipes.RecipeError):
        recipes.recipe_from_json_ld({"@type": "Recipe"}, "https://a.example/")


def test_visible_text_drops_scripts_and_styles() -> None:
    html = page(
        {"@type": "Recipe", "name": "x"},
        "<style>p{}</style><h1>Soup</h1><script>var a;</script><p>Boil   water.</p>"
        "<ul><li>salt</li><li>pepper</li></ul>",
    )
    assert recipes.parse_page(html).visible_text() == "T\nSoup\nBoil water.\nsalt\npepper"


def test_recipe_from_extracted() -> None:
    recipe = recipes.recipe_from_extracted(
        {"found": True, "title": "Soup", "ingredients": ["water"], "steps": ["Boil."]},
        "https://a.example/",
    )
    assert recipe.title == "Soup"
    assert recipe.instructions[0].steps == ["Boil."]


@pytest.mark.parametrize(
    "data",
    [{"found": False}, {"found": True, "title": "", "steps": ["x"]}, {"found": True, "title": "x"}],
)
def test_recipe_from_extracted_without_recipe(data: dict[str, Any]) -> None:
    with pytest.raises(recipes.RecipeError, match="nie znaleziono przepisu"):
        recipes.recipe_from_extracted(data, "https://a.example/")


@pytest.mark.parametrize(
    "type_",
    ["Recipe", "schema:Recipe", "https://schema.org/Recipe", "http://schema.org/Recipe"],
)
def test_find_recipe_node_with_prefixed_type(type_: str) -> None:
    node = {"@type": type_, "name": "Soup"}
    assert recipes.find_recipe_node({"@graph": [{"@type": "WebPage"}, node]}) == node


def test_find_recipe_node_ignores_similar_types() -> None:
    assert recipes.find_recipe_node({"@type": "https://schema.org/NotARecipe"}) is None


def test_recipe_name_given_as_a_list() -> None:
    node = {"@type": "Recipe", "name": ["", "Soup", "Zupa"], "recipeIngredient": ["water"]}
    assert recipes.recipe_from_json_ld(node, "https://a.example/").title == "Soup"


@pytest.mark.parametrize(
    ("body", "charset", "text"),
    [
        ('<meta charset="iso-8859-2"><p>Żurek</p>'.encode("iso-8859-2"), None, "Żurek"),
        (
            "<meta http-equiv='Content-Type' content='text/html; charset=windows-1250'>Łódź".encode(
                "windows-1250"
            ),
            None,
            "Łódź",
        ),
        ("<p>Żurek</p>".encode(), "no-such-codec", "Żurek"),
        ('<meta charset="no-such-codec"><p>Żurek</p>'.encode(), None, "Żurek"),
        ("<p>Żurek</p>".encode("iso-8859-2"), "iso-8859-2", "Żurek"),
    ],
)
def test_decode_page(body: bytes, charset: str | None, text: str) -> None:
    assert text in recipes.decode_page(body, charset)


# --- Rendering -----------------------------------------------------------------------------

# The three recipes of the maintainer's screenshot, as Ollama should normalise them.
SCREENSHOT_RECIPES = [
    FormattedRecipe(
        title="Tofu zmieniające życie",
        url="https://a.example/tofu",
        groups=[
            [
                Ingredient("Tofu naturalne", "2 kostki", 360),
                Ingredient("Mąka ziemniaczana", "3 łyżki"),
                Ingredient("Sos sojowy", "3 łyżki"),
                Ingredient("Cukier", "3 łyżki"),
                Ingredient("Imbir", "2 - 3 centymetry"),
                Ingredient("Czosnek", "1 - 2 ząbki"),
            ]
        ],
        paragraphs=[
            "Tofu pokroić w kostkę, włożyć do pudełka, wsypać mąkę ziemniaczaną i potrząsać tak"
            " długo, aż równo obtaczą się w mące. Na dnie największej patelni rozgrzać dużo"
            " oleju. Wyłożyć tofu i smażyć 3 - 4 minuty z każdej strony.",
            "W międzyczasie zrobić sos: do szklanki dodać sos sojowy, cukier i wodę, zetrzeć"
            " imbir i czosnek, porządnie wymieszać.",
            "Sos podgrzać na mniejszej patelni, dodać tofu i mieszać, aż oblepi się sosem."
            " Podawać z dodatkami np makaronem i kapustą kiszoną.",
        ],
    ),
    FormattedRecipe(
        title="Jogurt malinowy z orzechami",
        url="https://a.example/jogurt",
        groups=[
            [
                Ingredient("Jogurt naturalny", "150 gram", 150),
                Ingredient("Maliny mrożone", "1 garść", 70),
                Ingredient("Gorzka czekolada", "2 kostki", 20),
            ]
        ],
        paragraphs=[
            "Jogurt naturalny połączyć z malinami i zblendować na jednolitą konsystencję."
            " Posypać posiekaną czekoladą."
        ],
    ),
    FormattedRecipe(
        title="Proste placuszki bananowe",
        url="https://a.example/placuszki",
        groups=[
            [
                Ingredient("Banan", "1 sztuka", 120),
                Ingredient("Jajko", "1 sztuka"),
                Ingredient("Mąka orkiszowa jasna", "1 łyżka", 22),
                Ingredient("Sól", "1 szczypta"),
            ],
            [
                Ingredient("Oliwa z oliwek", "1 łyżka"),
                Ingredient("Serek wiejski lub pół twarogu", "1 sztuka/0,5 sztuki"),
            ],
        ],
        paragraphs=[
            "Banana zblendować z mąką, jajkiem i solą. Smażyć na natłuszczonej, rozgrzanej"
            " patelni do zarumienienia. Placuszki podać z serkiem wiejskim."
        ],
    ),
]

SCREENSHOT_MARKDOWN = """\
5. # **Tofu zmieniające życie**

| Tofu naturalne | 2 kostki | 360g |
| :---- | :---- | ----: |
| Mąka ziemniaczana | 3 łyżki |  |
| Sos sojowy | 3 łyżki |  |
| Cukier | 3 łyżki |  |
| Imbir | 2 - 3 centymetry |  |
| Czosnek | 1 - 2 ząbki |  |

Tofu pokroić w kostkę, włożyć do pudełka, wsypać mąkę ziemniaczaną i potrząsać tak długo, \
aż równo obtaczą się w mące. Na dnie największej patelni rozgrzać dużo oleju. Wyłożyć tofu \
i smażyć 3 - 4 minuty z każdej strony.

W międzyczasie zrobić sos: do szklanki dodać sos sojowy, cukier i wodę, zetrzeć imbir \
i czosnek, porządnie wymieszać.

Sos podgrzać na mniejszej patelni, dodać tofu i mieszać, aż oblepi się sosem. Podawać \
z dodatkami np makaronem i kapustą kiszoną.

---

6. # **Jogurt malinowy z orzechami**

| Jogurt naturalny | 150 gram | 150g |
| :---- | :---- | ----: |
| Maliny mrożone | 1 garść | 70g |
| Gorzka czekolada | 2 kostki | 20g |

Jogurt naturalny połączyć z malinami i zblendować na jednolitą konsystencję. Posypać \
posiekaną czekoladą.

---

7. # **Proste placuszki bananowe**

| Banan | 1 sztuka | 120g |
| :---- | :---- | ----: |
| Jajko | 1 sztuka |  |
| Mąka orkiszowa jasna | 1 łyżka | 22g |
| Sól | 1 szczypta |  |
|  |  |  |
| Oliwa z oliwek | 1 łyżka |  |
| Serek wiejski lub pół twarogu | 1 sztuka/0,5 sztuki |  |

Banana zblendować z mąką, jajkiem i solą. Smażyć na natłuszczonej, rozgrzanej patelni \
do zarumienienia. Placuszki podać z serkiem wiejskim.

---

> Nie udało się przetworzyć: <https://a.example/missing> (HTTP 404 Not Found)

**Źródła**

- Tofu zmieniające życie — <https://a.example/tofu>
- Jogurt malinowy z orzechami — <https://a.example/jogurt>
- Proste placuszki bananowe — <https://a.example/placuszki>
"""


def test_screenshot_recipes_render_like_the_google_docs_export() -> None:
    notes = [recipes.render_failure("https://a.example/missing", "HTTP 404 Not Found")]
    assert recipes.render_document(SCREENSHOT_RECIPES, notes, 5) == SCREENSHOT_MARKDOWN


def test_output_has_no_table_of_contents_or_anchors() -> None:
    """Google Docs builds the table of contents from the H1 headings itself."""
    markdown = recipes.render_document(SCREENSHOT_RECIPES, [], 1)
    assert "{#" not in markdown
    assert "](#" not in markdown
    assert "Spis treści" not in markdown
    headings = [line for line in markdown.splitlines() if "# " in line]
    assert headings == [
        "1. # **Tofu zmieniające życie**",
        "2. # **Jogurt malinowy z orzechami**",
        "3. # **Proste placuszki bananowe**",
    ]


@pytest.mark.parametrize(
    ("grams", "text"),
    [
        (None, ""),
        (360, "360g"),
        (12.5, "12,5g"),
        (0.333, "0,3g"),
        (1e6, "1000000g"),
        (0.04, ""),
        (0, ""),
        (0.05, "0,1g"),
        (1e20, "100000000000000000000g"),
    ],
)
def test_format_grams(grams: float | None, text: str) -> None:
    assert recipes.format_grams(grams) == text


def test_table_with_one_ingredient_and_pipes() -> None:
    table = recipes.render_table([[Ingredient("Sól | pieprz", "do smaku", None)]])
    assert table == ["| Sól \\| pieprz | do smaku |  |", "| :---- | :---- | ----: |"]


@pytest.mark.parametrize(
    ("text", "escaped"),
    [
        ("Sos *sweet chili*", "Sos \\*sweet chili\\*"),
        ("**Bold** __x__", "\\*\\*Bold\\*\\* \\_\\_x\\_\\_"),
        ("a\\b [link](x) <b> `code`", "a\\\\b \\[link\\](x) \\<b\\> \\`code\\`"),
    ],
)
def test_md_inline(text: str, escaped: str) -> None:
    assert recipes.md_inline(text) == escaped


def test_title_and_cells_are_escaped() -> None:
    recipe = FormattedRecipe(
        title="Tofu **extra** _ostre_",
        url="https://a.example/",
        groups=[[Ingredient("Sos a\\|b", "2 * łyżki", None), Ingredient("Sól_morska")]],
    )
    markdown = recipes.render_document([recipe], [], 1)
    assert markdown.startswith(
        "1. # **Tofu \\*\\*extra\\*\\* \\_ostre\\_**\n\n"
        "| Sos a\\\\\\|b | 2 \\* łyżki |  |\n| :---- | :---- | ----: |\n| Sól\\_morska |  |  |\n"
    )
    assert "- Tofu \\*\\*extra\\*\\* \\_ostre\\_ — <https://a.example/>" in markdown


def test_an_escaped_pipe_cannot_split_a_cell() -> None:
    row = recipes.table_row(["a\\|b", "x", ""])
    # Every | inside the cell is preceded by an odd number of backslashes.
    assert row == "| a\\\\\\|b | x |  |"


@pytest.mark.parametrize(
    ("text", "escaped"),
    [
        ("1. Pokroić.", "1\\. Pokroić."),
        ("12) Smażyć.", "12\\) Smażyć."),
        ("1.5 szklanki mleka dodać.", "1\\.5 szklanki mleka dodać."),
        ("- Pokroić.", "\\- Pokroić."),
        ("+ Pokroić.", "\\+ Pokroić."),
        ("* Pokroić.", "\\* Pokroić."),
        ("# Sos", "\\# Sos"),
        ("> Uwaga", "\\> Uwaga"),
        ("---", "\\---"),
        ("***", "\\*\\*\\*"),
        ("___", "\\_\\_\\_"),
        ("===", "\\==="),
        ("Smażyć 3 - 4 minuty.", "Smażyć 3 - 4 minuty."),
        ("2 jajka ubić.", "2 jajka ubić."),
    ],
)
def test_paragraphs_stay_paragraphs(text: str, escaped: str) -> None:
    assert recipes.md_paragraph(text) == escaped


def test_paragraphs_are_escaped_in_the_recipe() -> None:
    recipe = FormattedRecipe(title="T", url="https://a.example/", paragraphs=["1. Pokroić."])
    assert recipes.render_recipe(recipe, 1) == "1. # **T**\n\n1\\. Pokroić.\n\n---"


@pytest.mark.parametrize(
    ("url", "autolink"),
    [
        ("https://a.example/a b", "<https://a.example/a%20b>"),
        ("https://a.example/<x>", "<https://a.example/%3Cx%3E>"),
        ("https://a.example/a\tb", "<https://a.example/a%09b>"),
        ("https://a.example/ok?q=1", "<https://a.example/ok?q=1>"),
    ],
)
def test_odd_urls_are_encoded_in_notes_and_sources(url: str, autolink: str) -> None:
    assert recipes.render_failure(url, "x") == f"> Nie udało się przetworzyć: {autolink} (x)"
    note = recipes.render_unnormalised(url, "x")
    assert note == f"> Przepis bez obróbki (oryginalny język i miary): {autolink} (x)"
    recipe = FormattedRecipe(title="T", url=url, paragraphs=["P."])
    assert recipes.render_document([recipe], [], 1).endswith(f"- T — {autolink}\n")


def test_table_starts_a_group_with_an_empty_row() -> None:
    groups = [[Ingredient("A")], [Ingredient("B")], [Ingredient("C", "1 łyżka", 5)]]
    assert recipes.render_table(groups) == [
        "| A |  |  |",
        "| :---- | :---- | ----: |",
        "|  |  |  |",
        "| B |  |  |",
        "|  |  |  |",
        "| C | 1 łyżka | 5g |",
    ]


def test_recipe_without_ingredients_has_no_table() -> None:
    recipe = FormattedRecipe(title="Herbata", url="https://a.example/", paragraphs=["Zaparzyć."])
    assert recipes.render_recipe(recipe, 3) == "3. # **Herbata**\n\nZaparzyć.\n\n---"


def test_document_without_recipes_has_only_notes() -> None:
    note = recipes.render_failure("https://a.example/", "to nie jest link http(s)")
    assert recipes.render_document([], [note], 1) == note + "\n"


def test_plain_recipe_keeps_the_page_text() -> None:
    node = recipes.find_recipe_node(JSON_LD_RECIPE)
    plain = recipes.plain_recipe(recipes.recipe_from_json_ld(node, "https://a.example/r"))
    assert recipes.render_recipe(plain, 1) == (
        "1. # **Pancakes & jam**\n\n"
        "| 200 g flour |  |  |\n| :---- | :---- | ----: |\n| 2 eggs |  |  |\n\n"
        "Mix.\n\nFrying:\n\nHeat the pan.\n\nFry both sides.\n\n---"
    )


# --- The model's answer --------------------------------------------------------------------

PANCAKES_FORMATTED: dict[str, Any] = {
    "title": " Naleśniki  z dżemem ",
    "ingredient_groups": [
        {
            "items": [
                {"name": "Mąka pszenna", "measure": "1 szklanka", "grams": 200},
                {"name": "Jajko", "measure": "2 sztuki", "grams": None},
                {"name": " ", "measure": "", "grams": None},
            ]
        },
        {"items": []},
        {"items": [{"name": "Dżem", "measure": "", "grams": 0}]},
    ],
    "paragraphs": ["Wymieszać.", "", "Smażyć z obu stron."],
}


def test_formatted_from_model() -> None:
    recipe = recipes.formatted_from_model(PANCAKES_FORMATTED, "https://a.example/")
    assert recipe == FormattedRecipe(
        title="Naleśniki z dżemem",
        url="https://a.example/",
        groups=[
            [Ingredient("Mąka pszenna", "1 szklanka", 200.0), Ingredient("Jajko", "2 sztuki")],
            [Ingredient("Dżem", "", None)],
        ],
        paragraphs=["Wymieszać.", "Smażyć z obu stron."],
    )


def one_item(fields: dict[str, Any]) -> dict[str, Any]:
    """A model answer with one ingredient: a valid one with ``fields`` changed."""
    item = {"name": "a", "measure": "", "grams": None} | fields
    return {"title": "x", "ingredient_groups": [{"items": [item]}], "paragraphs": ["x"]}


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"title": "", "ingredient_groups": [], "paragraphs": ["x"]},
        {"title": 5, "ingredient_groups": [], "paragraphs": ["x"]},
        {"title": "x", "ingredient_groups": [], "paragraphs": []},
        {"title": "x", "ingredient_groups": {}, "paragraphs": ["x"]},
        {"title": "x", "ingredient_groups": ["x"], "paragraphs": ["x"]},
        {"title": "x", "ingredient_groups": [{"items": "x"}], "paragraphs": ["x"]},
        {"title": "x", "ingredient_groups": [{"items": [1]}], "paragraphs": ["x"]},
        one_item({"name": 1}),
        one_item({"grams": "5"}),
        one_item({"grams": True}),
        one_item({"grams": -1}),
        one_item({"grams": 10**400}),
        one_item({"measure": None}),
        {"title": "x", "ingredient_groups": [{"items": [{"name": "a", "measure": ""}]}]},
        {"title": "x", "ingredient_groups": [{"items": [{"name": "a", "grams": 5}]}]},
        {"title": "x", "ingredient_groups": [], "paragraphs": [None]},
    ],
)
def test_formatted_from_model_rejects_invalid_answers(data: Any) -> None:
    with pytest.raises(recipes.RecipeError, match="niepoprawne dane"):
        recipes.formatted_from_model(data, "https://a.example/")


# --- With a fake site and a fake Ollama ----------------------------------------------------

SOUP_EXTRACTED = {
    "found": True,
    "title": "Grandma's soup",
    "ingredients": ["1 l water"],
    "steps": ["Boil the water."],
}
SOUP_FORMATTED = {
    "title": "Zupa babci",
    "ingredient_groups": [{"items": [{"name": "Woda", "measure": "1 litr", "grams": 1000}]}],
    "paragraphs": ["Zagotować wodę."],
}


class _Site(BaseHTTPRequestHandler):
    """A small test site and a fake Ollama ``/api/chat``.

    The fake Ollama answers ``format_answer`` to requests with the normalisation schema and
    ``extract_answer`` to the others; ``chat_requests`` collects the request bodies.
    ``raw_response``, when set, replaces the whole response body.
    """

    extract_answer = json.dumps(SOUP_EXTRACTED)
    format_answer = json.dumps(SOUP_FORMATTED)
    chat_requests: ClassVar[list[dict[str, Any]]] = []
    raw_response: bytes | None = None

    def do_GET(self) -> None:
        redirects = {"/to-file": "file:///etc/passwd", "/to-ftp": "ftp://127.0.0.1:9/recipe"}
        if self.path in redirects:
            self.send_response(302)
            self.send_header("Location", redirects[self.path])
            self.end_headers()
            return
        pages = {
            "/recipe": page(JSON_LD_RECIPE),
            "/plain": page(body="<p>Grandma's soup: boil water.</p>"),
            "/empty-recipe": page(
                {"@type": "Recipe", "name": "Teaser"}, "<p>Grandma's soup: boil water.</p>"
            ),
            "/big": page(body="<p>" + "x" * 1000 + "</p>"),
        }
        body = pages.get(self.path)
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write((body or "missing").encode("utf-8"))

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        request = json.loads(self.rfile.read(length))
        self.chat_requests.append(request)
        normalising = request.get("format") == recipes.FORMAT_SCHEMA
        content = self.format_answer if normalising else self.extract_answer
        answer = json.dumps({"message": {"role": "assistant", "content": content}})
        self.send_response(200 if self.path == "/api/chat" else 404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.raw_response or answer.encode("utf-8"))

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the test output quiet."""


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setattr(_Site, "chat_requests", [])
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("path", ["/to-file", "/to-ftp"])
def test_fetch_page_refuses_redirects_to_other_schemes(site: str, path: str) -> None:
    with pytest.raises(recipes.RecipeError, match=r"przekierowanie na link, który nie jest http"):
        recipes.fetch_page(site + path)


def test_fetch_page_caps_the_size(monkeypatch: pytest.MonkeyPatch, site: str) -> None:
    monkeypatch.setattr(recipes, "MAX_PAGE_BYTES", 100)
    assert len(recipes.fetch_page(f"{site}/big")) == 100


def test_recipe_from_page_text_with_ollama(site: str) -> None:
    ollama = recipes.Ollama(f" {site}/ \n", "tiny-model")
    recipe = recipes.recipe_from_page_text("Grandma's soup", "https://a.example/", ollama)

    assert recipe.title == "Grandma's soup"
    assert recipe.ingredients == ["1 l water"]
    assert recipe.instructions[0].steps == ["Boil the water."]
    (request,) = _Site.chat_requests
    assert request["model"] == "tiny-model"
    assert request["stream"] is False
    assert request["format"] == recipes.EXTRACT_SCHEMA
    assert request["messages"][0]["content"] == recipes.EXTRACT_PROMPT.read_text(encoding="utf-8")
    assert request["messages"][1]["content"] == "URL: https://a.example/\n\nGrandma's soup"


def test_normalise_recipe_with_ollama(site: str) -> None:
    node = recipes.find_recipe_node(JSON_LD_RECIPE)
    recipe = recipes.recipe_from_json_ld(node, "https://a.example/r")

    formatted = recipes.normalise_recipe(recipe, recipes.Ollama(site, "tiny-model"))

    assert formatted == FormattedRecipe(
        title="Zupa babci",
        url="https://a.example/r",
        groups=[[Ingredient("Woda", "1 litr", 1000.0)]],
        paragraphs=["Zagotować wodę."],
    )
    (request,) = _Site.chat_requests
    assert request["model"] == "tiny-model"
    assert request["stream"] is False
    assert request["options"]["temperature"] == 0
    assert request["format"] == recipes.FORMAT_SCHEMA
    assert request["messages"][0] == {
        "role": "system",
        "content": recipes.FORMAT_PROMPT.read_text(encoding="utf-8"),
    }
    assert json.loads(request["messages"][1]["content"]) == {
        "title": "Pancakes & jam",
        "ingredients": ["200 g flour", "2 eggs"],
        "instructions": [
            {"name": None, "steps": ["Mix."]},
            {"name": "Frying", "steps": ["Heat the pan.", "Fry both sides."]},
        ],
    }


def test_format_prompt_is_final() -> None:
    prompt = recipes.FORMAT_PROMPT.read_text(encoding="utf-8")
    assert "TODO" not in prompt
    assert "ingredient_groups" in prompt


@pytest.mark.parametrize(
    "body",
    [b"\xff\xfe not utf-8", b"[" * 100_000 + b"]" * 100_000, b"{not json"],
)
def test_unreadable_ollama_responses_are_recipe_errors(
    monkeypatch: pytest.MonkeyPatch, site: str, body: bytes
) -> None:
    monkeypatch.setattr(_Site, "raw_response", body)
    with pytest.raises(recipes.RecipeError, match="nie jest w formacie JSON"):
        recipes.Ollama(site, "m").chat("s", "u", {})


def test_too_deep_model_json_is_a_recipe_error(monkeypatch: pytest.MonkeyPatch, site: str) -> None:
    monkeypatch.setattr(_Site, "format_answer", "[" * 100_000 + "]" * 100_000)
    with pytest.raises(recipes.RecipeError, match="poprawnego JSON"):
        recipes.Ollama(site, "m").chat_json("s", "u", recipes.FORMAT_SCHEMA)


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        (
            ConnectionRefusedError(111, "Connection refused"),
            "ConnectionRefusedError (Connection refused)",
        ),
        (OSError(0, "certificate is not valid for 'Ollama.Secret.lan'"), "OSError"),
        (ssl.SSLCertVerificationError(1, "verify failed"), "SSLCertVerificationError"),
        ("Hostname mismatch, ollama.secret.lan", "str"),
        (OSError("no errno"), "OSError"),
    ],
)
def test_unreachable_ollama_hides_the_host(reason: Any, text: str) -> None:
    ollama = recipes.Ollama("http://ollama.secret.lan:11434", "m")
    assert ollama.describe_reason(reason) == text


def run_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, links: str, ollama_url: str) -> int:
    monkeypatch.setenv("PARAM_LINKS", links)
    monkeypatch.setenv("RUN_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("OLLAMA_URL", ollama_url)
    result: int = recipes.main()
    return result


def read_output(tmp_path: Path) -> str:
    return (tmp_path / "recipes.md").read_text(encoding="utf-8")


# Nothing listens on port 9: Ollama is unavailable.
NO_OLLAMA = "http://127.0.0.1:9"


def test_main_continues_after_failed_links_and_keeps_json_ld_without_ollama(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str, capsys: pytest.CaptureFixture[str]
) -> None:
    links = (
        f"{site}/missing\n{site}/plain\nftp://a.example/\n{site}/to-file\n{site}/to-ftp\n"
        f"{site}/recipe\n{site}/recipe\n"
    )
    assert run_main(monkeypatch, tmp_path, links, NO_OLLAMA) == 0

    markdown = read_output(tmp_path)
    recipe, rest = markdown.split("\n\n---\n\n")
    assert recipe.startswith("1. # **Pancakes & jam**\n\n| 200 g flour |  |  |\n")
    notes = rest.split("\n\n")
    assert notes[0] == f"> Nie udało się przetworzyć: <{site}/missing> (HTTP 404 Not Found)"
    assert notes[1].startswith(f"> Nie udało się przetworzyć: <{site}/plain> (Ollama jest niedost")
    assert notes[2] == "> Nie udało się przetworzyć: <ftp://a.example/> (to nie jest link http(s))"
    for note, path in zip(notes[3:5], ["/to-file", "/to-ftp"], strict=True):
        assert note == (
            f"> Nie udało się przetworzyć: <{site}{path}> "
            "(przekierowanie na link, który nie jest http(s))"
        )
    assert notes[5].startswith(
        f"> Przepis bez obróbki (oryginalny język i miary): <{site}/recipe> (Ollama jest niedost"
    )
    assert notes[6:] == ["**Źródła**", f"- Pancakes & jam — <{site}/recipe>\n"]
    captured = capsys.readouterr()
    assert markdown in captured.out
    assert NO_OLLAMA not in captured.out + captured.err


def test_main_normalises_with_ollama_and_numbers_the_recipes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str
) -> None:
    monkeypatch.setenv("PARAM_MODEL", "tiny-model")
    monkeypatch.setenv("PARAM_FIRST_NUMBER", "4")
    links = f"{site}/plain\n{site}/missing\n{site}/empty-recipe\n{site}/recipe"
    assert run_main(monkeypatch, tmp_path, links, site) == 0

    markdown = read_output(tmp_path)
    headings = [line for line in markdown.splitlines() if "# **" in line]
    assert headings == ["4. # **Zupa babci**", "5. # **Zupa babci**", "6. # **Zupa babci**"]
    assert "| Woda | 1 litr | 1000g |\n| :---- | :---- | ----: |\n\nZagotować wodę." in markdown
    assert "Przepis bez obróbki" not in markdown
    schemas = [request["format"] for request in _Site.chat_requests]
    extract, normalise = recipes.EXTRACT_SCHEMA, recipes.FORMAT_SCHEMA
    assert schemas == [extract, normalise, extract, normalise, normalise]
    assert {request["model"] for request in _Site.chat_requests} == {"tiny-model"}


@pytest.mark.parametrize(
    "answer", ["not json", json.dumps({"title": "", "ingredient_groups": [], "paragraphs": []})]
)
def test_main_keeps_the_recipe_when_the_model_answer_is_invalid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str, answer: str
) -> None:
    monkeypatch.setattr(_Site, "format_answer", answer)
    assert run_main(monkeypatch, tmp_path, f"{site}/recipe", site) == 0

    markdown = read_output(tmp_path)
    assert markdown.startswith("1. # **Pancakes & jam**\n\n| 200 g flour |  |  |\n")
    assert f"> Przepis bez obróbki (oryginalny język i miary): <{site}/recipe> (" in markdown


def test_main_rejects_an_invalid_first_number(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str
) -> None:
    monkeypatch.setenv("PARAM_FIRST_NUMBER", "2.5")
    assert run_main(monkeypatch, tmp_path, f"{site}/recipe", NO_OLLAMA) == 1
    assert not (tmp_path / "recipes.md").exists()


def test_main_fails_when_no_recipe_was_produced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str
) -> None:
    assert run_main(monkeypatch, tmp_path, f"{site}/missing", NO_OLLAMA) == 1
    assert read_output(tmp_path) == (
        f"> Nie udało się przetworzyć: <{site}/missing> (HTTP 404 Not Found)\n"
    )


def test_main_without_links(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert run_main(monkeypatch, tmp_path, " \n ", NO_OLLAMA) == 1
