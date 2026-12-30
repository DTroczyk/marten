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
from typing import Any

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


class _Pages(BaseHTTPRequestHandler):
    """Serves a JSON-LD recipe at ``/recipe``, a page without one at ``/plain``, else 404."""

    def do_GET(self) -> None:
        pages = {
            "/recipe": page(JSON_LD_RECIPE),
            "/plain": page(body="<p>Grandma's soup: boil water.</p>"),
        }
        body = pages.get(self.path)
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write((body or "missing").encode("utf-8"))

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the test output quiet."""


@pytest.fixture
def site() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Pages)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def run_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, links: str) -> int:
    monkeypatch.setenv("PARAM_LINKS", links)
    monkeypatch.setenv("RUN_OUTPUT_DIR", str(tmp_path))
    # Nothing listens on port 9: Ollama is unavailable.
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:9")
    result: int = recipes.main()
    return result


def test_main_continues_after_failed_links(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str, capsys: pytest.CaptureFixture[str]
) -> None:
    links = f"{site}/missing\n{site}/plain\nftp://a.example/\n{site}/recipe\n{site}/recipe\n"
    assert run_main(monkeypatch, tmp_path, links) == 0

    markdown = (tmp_path / "recipes.md").read_text(encoding="utf-8")
    sections = markdown.split("\n\n---\n\n")
    assert len(sections) == 4
    assert sections[0] == f"> **Not processed:** <{site}/missing> (HTTP 404 Not Found)"
    assert sections[1].startswith(f"> **Not processed:** <{site}/plain> (Ollama is not reachable")
    assert sections[2] == "> **Not processed:** <ftp://a.example/> (not an http(s) link)"
    assert sections[3].startswith("# Pancakes & jam")
    captured = capsys.readouterr()
    assert markdown in captured.out
    assert "127.0.0.1:9" not in captured.out + captured.err


def test_main_fails_when_no_recipe_was_produced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str
) -> None:
    assert run_main(monkeypatch, tmp_path, f"{site}/missing") == 1
    assert "Not processed" in (tmp_path / "recipes.md").read_text(encoding="utf-8")


def test_main_without_links(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert run_main(monkeypatch, tmp_path, " \n ") == 1
