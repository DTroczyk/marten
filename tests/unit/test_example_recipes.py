"""Tests for the recipes example script (``examples/scripts/recipes/main.py``).

The script is not part of the package: it is loaded from its file, like Marten runs it.
"""

import importlib.util
import json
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

JSON_LD_RECIPE: dict[str, Any] = {
    "@context": "https://schema.org",
    "@graph": [
        {"@type": "WebSite", "name": "Kitchen"},
        {
            "@type": ["Recipe", "NewsArticle"],
            "name": "Pancakes &amp; jam",
            "description": "<p>Quick  breakfast.</p>",
            "recipeYield": ["4", "4 servings"],
            "prepTime": "PT10M",
            "cookTime": "PT20M",
            "totalTime": "PT1H30M",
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


@pytest.mark.parametrize(
    ("value", "minutes"),
    [
        ("PT1H30M", 90),
        ("PT90M", 90),
        ("P0DT1H", 60),
        ("P1D", 1440),
        ("PT45S", 1),
        ("pt0.5h", 30),
        ("PT", None),
        ("P", None),
        ("1 hour", None),
        ("", None),
        (None, None),
        (30, None),
    ],
)
def test_parse_duration_minutes(value: Any, minutes: int | None) -> None:
    assert recipes.parse_duration_minutes(value) == minutes


@pytest.mark.parametrize(
    ("value", "text"),
    [("PT1H30M", "1 h 30 min"), ("PT2H", "2 h"), ("PT5M", "5 min"), ("PT0M", None), ("x", None)],
)
def test_format_duration(value: str, text: str | None) -> None:
    assert recipes.format_duration(value) == text


def test_recipe_from_json_ld_graph() -> None:
    parser = recipes.parse_page(page(JSON_LD_RECIPE))
    node = recipes.find_json_ld_recipe(parser.json_ld)
    recipe = recipes.recipe_from_json_ld(node, "https://a.example/r")

    assert recipe.title == "Pancakes & jam"
    assert recipe.url == "https://a.example/r"
    assert recipe.description == "Quick breakfast."
    assert recipe.recipe_yield == "4 servings"
    assert (recipe.prep_time, recipe.cook_time, recipe.total_time) == (
        "10 min",
        "20 min",
        "1 h 30 min",
    )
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
    with pytest.raises(recipes.RecipeError, match="no recipe found"):
        recipes.recipe_from_extracted(data, "https://a.example/")


def test_format_is_pending_until_the_maintainer_supplies_it() -> None:
    assert recipes.format_is_pending(recipes.FORMAT_PROMPT.read_text(encoding="utf-8"))


def test_interim_format() -> None:
    node = recipes.find_recipe_node(JSON_LD_RECIPE)
    recipe = recipes.recipe_from_json_ld(node, "https://a.example/r")
    # Ollama without a URL would fail: the interim format must not call it.
    markdown = recipes.render_recipe(recipe, recipes.Ollama(None, "model"))
    assert markdown == (
        "# Pancakes & jam\n\nSource: <https://a.example/r>\n\n"
        "Servings: 4 servings · Preparation: 10 min · Cooking: 20 min · Total time: 1 h 30 min\n\n"
        "Quick breakfast.\n\n## Ingredients\n\n- 200 g flour\n- 2 eggs\n\n"
        "## Steps\n\n1. Mix.\n\n### Frying\n\n1. Heat the pan.\n2. Fry both sides."
    )


@pytest.mark.parametrize(
    "type_",
    ["Recipe", "schema:Recipe", "https://schema.org/Recipe", "http://schema.org/Recipe"],
)
def test_find_recipe_node_with_prefixed_type(type_: str) -> None:
    node = {"@type": type_, "name": "Soup"}
    assert recipes.find_recipe_node({"@graph": [{"@type": "WebPage"}, node]}) == node


def test_find_recipe_node_ignores_similar_types() -> None:
    assert recipes.find_recipe_node({"@type": "https://schema.org/NotARecipe"}) is None


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ({"@type": "QuantitativeValue", "value": 4, "unitText": "servings"}, "4 servings"),
        ({"@type": "QuantitativeValue", "value": "6"}, "6"),
        ([2, {"value": 2, "unitText": "loaves"}], "2 loaves"),
        (8, "8"),
        (None, None),
    ],
)
def test_parse_yield(value: Any, text: str | None) -> None:
    assert recipes.parse_yield(value) == text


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


@pytest.mark.parametrize(
    ("answer", "markdown"),
    [
        ("```markdown\n# Soup\n\n- water\n```", "# Soup\n\n- water"),
        ("```\n# Soup\n```\n", "# Soup"),
        ("# Soup\n\n```\ncode\n```", "# Soup\n\n```\ncode\n```"),
        ("  # Soup  ", "# Soup"),
    ],
)
def test_strip_code_fence(answer: str, markdown: str) -> None:
    assert recipes.strip_code_fence(answer) == markdown


SOUP_EXTRACTED = {
    "found": True,
    "title": "Grandma's soup",
    "recipe_yield": "2 servings",
    "ingredients": ["1 l water"],
    "steps": ["Boil the water."],
}


class _Site(BaseHTTPRequestHandler):
    """A small test site and a fake Ollama ``/api/chat``.

    ``chat_answer`` is the content the fake Ollama answers; ``chat_requests`` collects the
    request bodies it received.
    """

    chat_answer = json.dumps(SOUP_EXTRACTED)
    chat_requests: ClassVar[list[dict[str, Any]]] = []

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
        self.chat_requests.append(json.loads(self.rfile.read(length)))
        answer = json.dumps({"message": {"role": "assistant", "content": self.chat_answer}})
        self.send_response(200 if self.path == "/api/chat" else 404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(answer.encode("utf-8"))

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
    with pytest.raises(recipes.RecipeError, match="redirected to a link that is not http"):
        recipes.fetch_page(site + path)


def test_fetch_page_caps_the_size(monkeypatch: pytest.MonkeyPatch, site: str) -> None:
    monkeypatch.setattr(recipes, "MAX_PAGE_BYTES", 100)
    assert len(recipes.fetch_page(f"{site}/big")) == 100


def test_recipe_from_page_text_with_ollama(site: str) -> None:
    ollama = recipes.Ollama(f" {site}/ \n", "tiny-model")
    recipe = recipes.recipe_from_page_text("Grandma's soup", "https://a.example/", ollama)

    assert recipe.title == "Grandma's soup"
    assert recipe.recipe_yield == "2 servings"
    assert recipe.ingredients == ["1 l water"]
    assert recipe.instructions[0].steps == ["Boil the water."]
    (request,) = _Site.chat_requests
    assert request["model"] == "tiny-model"
    assert request["stream"] is False
    assert request["format"] == recipes.EXTRACT_SCHEMA
    assert request["messages"][0]["content"] == recipes.EXTRACT_PROMPT.read_text(encoding="utf-8")
    assert request["messages"][1]["content"] == "URL: https://a.example/\n\nGrandma's soup"


def test_render_recipe_with_a_format_uses_ollama(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str
) -> None:
    format_prompt = tmp_path / "format.md"
    format_prompt.write_text("Write the recipe as Markdown.", encoding="utf-8")
    monkeypatch.setattr(recipes, "FORMAT_PROMPT", format_prompt)
    monkeypatch.setattr(_Site, "chat_answer", "```markdown\n# Zupa\n```")
    recipe = recipes.Recipe(title="Soup", url="https://a.example/", ingredients=["water"])

    assert recipes.render_recipe(recipe, recipes.Ollama(site, "m")) == "# Zupa"
    (request,) = _Site.chat_requests
    assert request["messages"][0]["content"] == "Write the recipe as Markdown."
    assert json.loads(request["messages"][1]["content"])["title"] == "Soup"
    assert "format" not in request


def run_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, links: str, ollama_url: str) -> int:
    monkeypatch.setenv("PARAM_LINKS", links)
    monkeypatch.setenv("RUN_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("OLLAMA_URL", ollama_url)
    result: int = recipes.main()
    return result


# Nothing listens on port 9: Ollama is unavailable.
NO_OLLAMA = "http://127.0.0.1:9"


def test_main_continues_after_failed_links(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str, capsys: pytest.CaptureFixture[str]
) -> None:
    links = (
        f"{site}/missing\n{site}/plain\nftp://a.example/\n{site}/to-file\n{site}/to-ftp\n"
        f"{site}/recipe\n{site}/recipe\n"
    )
    assert run_main(monkeypatch, tmp_path, links, NO_OLLAMA) == 0

    markdown = (tmp_path / "recipes.md").read_text(encoding="utf-8")
    sections = markdown.split("\n\n---\n\n")
    assert len(sections) == 6
    assert sections[0] == f"> **Not processed:** <{site}/missing> (HTTP 404 Not Found)"
    assert sections[1].startswith(f"> **Not processed:** <{site}/plain> (Ollama is not reachable")
    assert sections[2] == "> **Not processed:** <ftp://a.example/> (not an http(s) link)"
    for section, path in zip(sections[3:5], ["/to-file", "/to-ftp"], strict=True):
        assert section == (
            f"> **Not processed:** <{site}{path}> (redirected to a link that is not http(s))"
        )
    assert sections[5].startswith("# Pancakes & jam")
    captured = capsys.readouterr()
    assert markdown in captured.out
    assert NO_OLLAMA not in captured.out + captured.err


def test_main_uses_ollama_for_pages_without_a_usable_recipe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str
) -> None:
    monkeypatch.setenv("PARAM_MODEL", "tiny-model")
    assert run_main(monkeypatch, tmp_path, f"{site}/plain\n{site}/empty-recipe", site) == 0

    sections = (tmp_path / "recipes.md").read_text(encoding="utf-8").split("\n\n---\n\n")
    assert [section.splitlines()[0] for section in sections] == ["# Grandma's soup"] * 2
    assert [request["model"] for request in _Site.chat_requests] == ["tiny-model"] * 2


def test_main_fails_when_no_recipe_was_produced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str
) -> None:
    assert run_main(monkeypatch, tmp_path, f"{site}/missing", NO_OLLAMA) == 1
    assert "Not processed" in (tmp_path / "recipes.md").read_text(encoding="utf-8")


def test_main_without_links(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert run_main(monkeypatch, tmp_path, " \n ", NO_OLLAMA) == 1
