# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Example local script: fetches recipes from the links in the ``links`` parameter.

Each link is processed in turn:

1. The page is downloaded (browser-like User-Agent, timeout, size cap).
2. The recipe is read from the page's schema.org ``Recipe`` JSON-LD. Pages without it are
   reduced to their visible text, which Ollama turns into the same structured data
   (prompt in ``prompts/extract.md``).
3. Ollama normalises the recipe (prompt in ``prompts/format.md``): Polish title,
   ingredients as name, household measure and grams, preparation as a few paragraphs.
   When that fails, a recipe from JSON-LD is kept as it is on the page, with a note.
4. The code renders the recipe in the maintainer's Google Docs layout (see
   ``render_recipe``), the same Markdown that Google Docs' "Download as Markdown" writes.

All recipes go to ``recipes.md`` in ``RUN_OUTPUT_DIR`` (the run page shows it with a "Copy"
button) and to stdout, followed by the notes for links that failed and the list of sources.
The run fails only when no recipe was produced.

Environment: ``PARAM_LINKS`` (one URL per line), ``PARAM_MODEL`` (Ollama model, optional),
``PARAM_FIRST_NUMBER`` (number of the first recipe's heading, optional), ``OLLAMA_URL``
(script secret, base URL of the Ollama API) and ``RUN_OUTPUT_DIR``.
Only the standard library is used. The recipe text and the notes are in Polish.
"""

from __future__ import annotations

import html
import http.client
import json
import math
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
EXTRACT_PROMPT = PROMPTS_DIR / "extract.md"
FORMAT_PROMPT = PROMPTS_DIR / "format.md"

OUTPUT_FILE = "recipes.md"
DEFAULT_MODEL = "qwen3:4b-instruct"
DEFAULT_FIRST_NUMBER = 1
# CommonMark list item numbers have at most 9 digits.
MAX_FIRST_NUMBER = 999_999_999

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
# Seconds per socket operation (connect, each read), not for the whole download: a server
# that trickles data can take longer, and only the script's own `timeout` bounds that.
FETCH_TIMEOUT = 30
MAX_PAGE_BYTES = 5 * 1024 * 1024
OLLAMA_TIMEOUT = 600  # seconds; a small model on a CPU can take minutes per page
OLLAMA_CONTEXT = 16384  # tokens; room for the page text plus the prompt and the answer
MAX_PAGE_TEXT = 20000  # characters of visible page text sent to Ollama


class RecipeError(Exception):
    """A link could not be turned into a recipe; the message (Polish) is shown to the user."""


@dataclass
class InstructionGroup:
    """Steps of one part of a recipe; ``name`` is None when the recipe has no parts."""

    name: str | None
    steps: list[str] = field(default_factory=list)


@dataclass
class Recipe:
    """A recipe as found on the page, in the page's language."""

    title: str
    url: str
    ingredients: list[str] = field(default_factory=list)
    instructions: list[InstructionGroup] = field(default_factory=list)


@dataclass
class Ingredient:
    """One row of the ingredients table: name, household measure and weight in grams."""

    name: str
    measure: str = ""
    grams: float | None = None


@dataclass
class FormattedRecipe:
    """A recipe ready for rendering: ingredient groups and preparation paragraphs."""

    title: str
    url: str
    groups: list[list[Ingredient]] = field(default_factory=list)
    paragraphs: list[str] = field(default_factory=list)


# --- Input ---------------------------------------------------------------------------------


def parse_links(raw: str) -> list[str]:
    """Return the links of ``raw`` (one per line) without blank lines and duplicates."""
    links: list[str] = []
    for line in raw.splitlines():
        link = line.strip()
        if link and link not in links:
            links.append(link)
    return links


def parse_first_number(raw: str) -> int:
    """The number of the first heading: a whole number from 1 to 999999999, default 1."""
    text = raw.strip()
    if not text:
        return DEFAULT_FIRST_NUMBER
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not value.is_integer() or not 1 <= value <= MAX_FIRST_NUMBER:
        raise ValueError(
            f"first_number must be a whole number from 1 to {MAX_FIRST_NUMBER}, not {text!r}"
        )
    return int(value)


# --- Fetching ------------------------------------------------------------------------------


def is_http(url: str) -> bool:
    """True when ``url`` is an http or https URL."""
    return urlsplit(url).scheme.lower() in ("http", "https")


class HttpOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows redirects only to http(s) URLs (the standard handler also follows ftp)."""

    def http_error_302(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Message
    ) -> Any:
        target = headers.get("location") or headers.get("uri") or ""
        if not is_http(urljoin(req.full_url, target)):
            fp.close()
            raise RecipeError("przekierowanie na link, który nie jest http(s)")
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def fetch_page(url: str) -> str:
    """Download ``url`` and return its HTML as text (at most ``MAX_PAGE_BYTES`` of it)."""
    if not is_http(url):
        raise RecipeError("to nie jest link http(s)")
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "pl,en;q=0.8",
        },
    )
    opener = urllib.request.build_opener(HttpOnlyRedirectHandler)
    try:
        # The scheme is checked above and on every redirect, and again on the final URL.
        with opener.open(request, timeout=FETCH_TIMEOUT) as response:
            if not is_http(response.geturl()):
                raise RecipeError("przekierowanie na link, który nie jest http(s)")
            body: bytes = response.read(MAX_PAGE_BYTES)
            headers: Message = response.headers
    except urllib.error.HTTPError as error:
        raise RecipeError(f"HTTP {error.code} {error.reason}") from error
    except urllib.error.URLError as error:
        raise RecipeError(f"brak połączenia: {error.reason}") from error
    except TimeoutError as error:
        raise RecipeError(f"brak odpowiedzi w ciągu {FETCH_TIMEOUT} s") from error
    except (OSError, http.client.HTTPException) as error:
        raise RecipeError(f"pobieranie nie powiodło się: {error}") from error
    return decode_page(body, headers.get_content_charset())


def decode_page(body: bytes, charset: str | None) -> str:
    """Decode a page using the HTTP charset, then a ``<meta>`` charset, then UTF-8."""
    if not charset:
        match = re.search(rb"""<meta[^>]+charset=["']?([\w-]+)""", body[:4096], re.IGNORECASE)
        charset = match.group(1).decode("ascii") if match else "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


# --- HTML parsing --------------------------------------------------------------------------

HIDDEN_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "iframe"})
BLOCK_TAGS = frozenset(
    {
        "p", "div", "br", "li", "ul", "ol", "tr", "td", "th", "table", "section", "article",
        "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "dt", "dd",
    }
)  # fmt: skip


class PageParser(HTMLParser):
    """Collects the JSON-LD blocks and the visible text of a page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.json_ld: list[str] = []
        self.text_parts: list[str] = []
        self._hidden_depth = 0
        self._in_json_ld = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script" and (dict(attrs).get("type") or "").lower() == "application/ld+json":
            self._in_json_ld = True
            self.json_ld.append("")
        if tag in HIDDEN_TAGS:
            self._hidden_depth += 1
        elif tag in BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_json_ld = False
        if tag in HIDDEN_TAGS:
            self._hidden_depth = max(0, self._hidden_depth - 1)
        elif tag in BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self.json_ld[-1] += data
        elif not self._hidden_depth:
            self.text_parts.append(data)

    def visible_text(self) -> str:
        """The page text without markup, one block per line, blank lines collapsed."""
        lines = (" ".join(line.split()) for line in "".join(self.text_parts).splitlines())
        return "\n".join(line for line in lines if line)


def parse_page(page: str) -> PageParser:
    """Parse ``page`` once for both its JSON-LD and its visible text."""
    parser = PageParser()
    parser.feed(page)
    parser.close()
    return parser


def page_text_for_model(parser: PageParser) -> str:
    """The visible text of a page, capped at ``MAX_PAGE_TEXT`` characters."""
    return parser.visible_text()[:MAX_PAGE_TEXT]


# --- JSON-LD -------------------------------------------------------------------------------


def find_json_ld_recipe(blocks: list[str]) -> dict[str, Any] | None:
    """Return the first schema.org ``Recipe`` object in the page's JSON-LD blocks."""
    for block in blocks:
        cleaned = block.strip().removeprefix("<![CDATA[").removesuffix("]]>").strip()
        try:
            data = json.loads(cleaned.rstrip(";"))
        except json.JSONDecodeError:
            continue
        recipe = find_recipe_node(data)
        if recipe is not None:
            return recipe
    return None


def has_type(node: dict[str, Any], name: str) -> bool:
    """True when ``node``'s ``@type`` includes ``name``, also as ``schema:Recipe`` or a URL."""
    return any(
        isinstance(value, str) and re.split(r"[/:#]", value.strip())[-1] == name
        for value in as_list(node.get("@type"))
    )


def find_recipe_node(node: Any) -> dict[str, Any] | None:
    """Search ``node`` (``@graph``, lists, nested objects) for an object of type Recipe."""
    if isinstance(node, list):
        for item in node:
            found = find_recipe_node(item)
            if found is not None:
                return found
        return None
    if not isinstance(node, dict):
        return None
    if has_type(node, "Recipe"):
        return node
    for value in node.values():
        found = find_recipe_node(value)
        if found is not None:
            return found
    return None


def recipe_from_json_ld(node: dict[str, Any], url: str) -> Recipe:
    """Turn a schema.org ``Recipe`` object into a ``Recipe``."""
    title = first_text(node.get("name"))
    if not title:
        raise RecipeError("przepis na stronie nie ma nazwy")
    return Recipe(
        title=title,
        url=url,
        ingredients=[
            text for item in as_list(node.get("recipeIngredient")) if (text := clean_text(item))
        ],
        instructions=parse_instructions(node.get("recipeInstructions")),
    )


def parse_instructions(value: Any) -> list[InstructionGroup]:
    """Read ``recipeInstructions``: text, steps, or sections (``HowToSection``) of steps."""
    groups: list[InstructionGroup] = []
    loose = InstructionGroup(name=None)
    for item in as_list(value):
        if isinstance(item, dict) and has_type(item, "HowToSection"):
            if loose.steps:
                groups.append(loose)
                loose = InstructionGroup(name=None)
            section = InstructionGroup(name=clean_text(item.get("name")) or None)
            section.steps = collect_steps(item.get("itemListElement"))
            if section.steps:
                groups.append(section)
        else:
            loose.steps.extend(collect_steps(item))
    if loose.steps:
        groups.append(loose)
    return groups


def collect_steps(value: Any) -> list[str]:
    """Flatten text, ``HowToStep`` objects and nested ``itemListElement`` lists into steps."""
    steps: list[str] = []
    for item in as_list(value):
        if isinstance(item, str):
            steps.extend(line for line in split_lines(item) if line)
        elif isinstance(item, dict):
            text = clean_text(item.get("text")) or clean_text(item.get("name"))
            if "itemListElement" in item and not item.get("text"):
                steps.extend(collect_steps(item["itemListElement"]))
            elif text:
                steps.append(text)
    return steps


# --- Text helpers --------------------------------------------------------------------------

TAG = re.compile(r"<[^>]+>")


def as_list(value: Any) -> list[Any]:
    """``value`` as a list: lists stay, None becomes empty, anything else is wrapped."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def split_lines(value: str) -> list[str]:
    """Split a text (which may contain HTML line breaks) into cleaned lines."""
    with_breaks = re.sub(r"<br\s*/?>|</p>|</li>", "\n", value, flags=re.IGNORECASE)
    return [clean_text(line) for line in with_breaks.splitlines()]


def first_text(value: Any) -> str:
    """The first non-empty text of a value that may be a list (e.g. several ``name``s)."""
    return next((text for item in as_list(value) if (text := clean_text(item))), "")


def clean_text(value: Any) -> str:
    """Text of a JSON-LD value with HTML tags and entities removed and spaces collapsed."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, dict):
        return clean_text(value.get("text") or value.get("name"))
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(TAG.sub(" ", value)).split())


# --- Ollama --------------------------------------------------------------------------------


class Ollama:
    """A minimal client of the Ollama chat API (``/api/chat``, no streaming)."""

    def __init__(self, base_url: str | None, model: str) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.model = model

    def chat(self, system: str, user: str, response_format: Any) -> str:
        """Send one system and one user message; return the model's answer text.

        ``response_format`` is the JSON schema that the answer must follow.
        """
        if not self.base_url:
            raise RecipeError("potrzebna jest Ollama, a sekret OLLAMA_URL nie jest ustawiony")
        if urlsplit(self.base_url).scheme not in ("http", "https"):
            raise RecipeError("sekret OLLAMA_URL nie jest adresem http(s)")
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "format": response_format,
            "options": {"temperature": 0, "num_ctx": OLLAMA_CONTEXT},
        }
        request = urllib.request.Request(  # noqa: S310 - scheme checked above
            f"{self.base_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        # Error messages never include the URL: it is a secret.
        try:
            # The scheme is checked above.
            with urllib.request.urlopen(request, timeout=OLLAMA_TIMEOUT) as response:  # noqa: S310
                answer = json.loads(response.read())
        except urllib.error.HTTPError as error:
            detail = error.read(500).decode("utf-8", errors="replace").strip()
            raise RecipeError(f"Ollama odpowiedziała HTTP {error.code}: {detail}") from error
        except urllib.error.URLError as error:
            reason = self.describe_reason(error.reason)
            raise RecipeError(f"Ollama jest niedostępna: {reason}") from error
        except TimeoutError as error:
            raise RecipeError(f"Ollama nie odpowiedziała w ciągu {OLLAMA_TIMEOUT} s") from error
        except (OSError, http.client.HTTPException) as error:
            raise RecipeError(f"błąd połączenia z Ollamą: {type(error).__name__}") from error
        except (ValueError, RecursionError) as error:  # also bad UTF-8 and too deep JSON
            raise RecipeError("odpowiedź Ollamy nie jest w formacie JSON") from error
        message = answer.get("message") if isinstance(answer, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise RecipeError("Ollama zwróciła pustą odpowiedź")
        return content.strip()

    def chat_json(self, system: str, user: str, response_format: Any) -> Any:
        """Like ``chat``, but return the answer parsed as JSON."""
        answer = self.chat(system, user, response_format)
        try:
            return json.loads(answer)
        except (ValueError, RecursionError) as error:
            raise RecipeError("Ollama nie zwróciła poprawnego JSON-a") from error

    def describe_reason(self, reason: Any) -> str:
        """Why Ollama could not be reached, without its host name (the URL is a secret).

        Only the error type is shown, plus the system's error text when it is not a TLS
        error and does not mention the host (a certificate mismatch names the host).
        """
        name = type(reason).__name__
        text = getattr(reason, "strerror", None)
        host = (urlsplit(self.base_url).hostname or "").lower()
        if (
            isinstance(text, str)
            and text
            and not isinstance(reason, ssl.SSLError)
            and (not host or host not in text.lower())
        ):
            return f"{name} ({text})"
        return name


EXTRACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "title": {"type": "string"},
        "ingredients": {"type": "array", "items": {"type": "string"}},
        "steps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["found", "title", "ingredients", "steps"],
}


def recipe_from_page_text(text: str, url: str, ollama: Ollama) -> Recipe:
    """Ask Ollama to extract the recipe from a page's visible text."""
    if not text:
        raise RecipeError("strona nie ma tekstu")
    prompt = EXTRACT_PROMPT.read_text(encoding="utf-8")
    data = ollama.chat_json(prompt, f"URL: {url}\n\n{text}", EXTRACT_SCHEMA)
    return recipe_from_extracted(data, url)


def recipe_from_extracted(data: Any, url: str) -> Recipe:
    """Turn the JSON that Ollama extracted (``EXTRACT_SCHEMA``) into a ``Recipe``."""
    if not isinstance(data, dict) or not data.get("found"):
        raise RecipeError("na stronie nie znaleziono przepisu")
    title = clean_text(data.get("title"))
    ingredients = [text for item in as_list(data.get("ingredients")) if (text := clean_text(item))]
    steps = [text for item in as_list(data.get("steps")) if (text := clean_text(item))]
    if not title or not (ingredients or steps):
        raise RecipeError("na stronie nie znaleziono przepisu")
    return Recipe(
        title=title,
        url=url,
        ingredients=ingredients,
        instructions=[InstructionGroup(name=None, steps=steps)] if steps else [],
    )


# --- Normalisation -------------------------------------------------------------------------

FORMAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "ingredient_groups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "measure": {"type": "string"},
                                "grams": {"type": ["number", "null"]},
                            },
                            "required": ["name", "measure", "grams"],
                        },
                    }
                },
                "required": ["items"],
            },
        },
        "paragraphs": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title", "ingredient_groups", "paragraphs"],
}


def recipe_for_model(recipe: Recipe) -> str:
    """The recipe as the JSON user message of the normalisation prompt."""
    data = {
        "title": recipe.title,
        "ingredients": recipe.ingredients,
        "instructions": [
            {"name": group.name, "steps": group.steps} for group in recipe.instructions
        ],
    }
    return json.dumps(data, ensure_ascii=False, indent=2)


def normalise_recipe(recipe: Recipe, ollama: Ollama) -> FormattedRecipe:
    """Ask Ollama to normalise ``recipe`` (``prompts/format.md``) and check its answer."""
    prompt = FORMAT_PROMPT.read_text(encoding="utf-8")
    data = ollama.chat_json(prompt, recipe_for_model(recipe), FORMAT_SCHEMA)
    return formatted_from_model(data, recipe.url)


def invalid_answer(reason: str) -> RecipeError:
    """The error for an answer of the model that does not follow ``FORMAT_SCHEMA``."""
    return RecipeError(f"Ollama zwróciła niepoprawne dane ({reason})")


def model_text(value: Any, what: str) -> str:
    """A text field of the model's answer, cleaned; anything but text is invalid."""
    if not isinstance(value, str):
        raise invalid_answer(f"{what} nie jest tekstem")
    return clean_text(value)


def model_grams(value: Any) -> float | None:
    """The ``grams`` field: a positive finite number, or None for unknown (also 0)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise invalid_answer("gramy nie są liczbą")
    try:
        grams = float(value)
    except (ValueError, OverflowError) as error:
        raise invalid_answer("gramy poza zakresem") from error
    if not math.isfinite(grams) or grams < 0:
        raise invalid_answer("gramy poza zakresem")
    return grams or None


def model_list(value: Any, what: str) -> list[Any]:
    """A list field of the model's answer; anything but a list is invalid."""
    if not isinstance(value, list):
        raise invalid_answer(f"{what} nie jest listą")
    return value


def formatted_from_model(data: Any, url: str) -> FormattedRecipe:
    """Check the model's answer strictly against ``FORMAT_SCHEMA`` and turn it into a recipe.

    Empty names, groups and paragraphs are dropped; a wrong type anywhere is an error, and
    so is an answer without a title or without any ingredient and paragraph.
    """
    if not isinstance(data, dict):
        raise invalid_answer("odpowiedź nie jest obiektem")
    title = model_text(data.get("title"), "tytuł")
    if not title:
        raise invalid_answer("brak tytułu")
    groups: list[list[Ingredient]] = []
    for group in model_list(data.get("ingredient_groups"), "grupy składników"):
        if not isinstance(group, dict):
            raise invalid_answer("grupa składników nie jest obiektem")
        items: list[Ingredient] = []
        for item in model_list(group.get("items"), "składniki"):
            if not isinstance(item, dict):
                raise invalid_answer("składnik nie jest obiektem")
            missing = [key for key in ("name", "measure", "grams") if key not in item]
            if missing:
                raise invalid_answer(f"składnik bez pól: {', '.join(missing)}")
            name = model_text(item.get("name"), "nazwa składnika")
            measure = model_text(item.get("measure"), "miara składnika")
            grams = model_grams(item.get("grams"))
            if name:
                items.append(Ingredient(name=name, measure=measure, grams=grams))
        if items:
            groups.append(items)
    paragraphs = [
        text
        for paragraph in model_list(data.get("paragraphs"), "akapity")
        if (text := model_text(paragraph, "akapit"))
    ]
    if not (groups or paragraphs):
        raise invalid_answer("brak składników i przygotowania")
    return FormattedRecipe(title=title, url=url, groups=groups, paragraphs=paragraphs)


def plain_recipe(recipe: Recipe) -> FormattedRecipe:
    """The recipe as found on the page, without Ollama: one row and one paragraph per line.

    Each ingredient line goes whole into the name column. A named instruction section
    gets its name as a paragraph of its own before its steps.
    """
    paragraphs: list[str] = []
    for group in recipe.instructions:
        if group.name:
            paragraphs.append(f"{group.name}:")
        paragraphs.extend(group.steps)
    groups = [[Ingredient(name=text) for text in recipe.ingredients]] if recipe.ingredients else []
    return FormattedRecipe(title=recipe.title, url=recipe.url, groups=groups, paragraphs=paragraphs)


# --- Output --------------------------------------------------------------------------------
#
# The layout is the one Google Docs writes with "Download as Markdown" for the maintainer's
# recipe document, so that the output pastes back into it faithfully:
#
#     5. # **Tofu zmieniające życie**
#
#     | Tofu naturalne | 2 kostki | 360g |
#     | :---- | :---- | ----: |
#     | Mąka ziemniaczana | 3 łyżki |  |
#
#     Tofu pokroić w kostkę ...
#
#     ---
#
# The first ingredient is the table's header row; an empty row separates ingredient groups.

ALIGNMENT_ROW = "| :---- | :---- | ----: |"
EMPTY_ROW = "|  |  |  |"
SEPARATOR = "---"


def format_grams(grams: float | None) -> str:
    """Grams as the maintainer writes them: ``360g``, ``12,5g``; empty when unknown or ~0."""
    if grams is None:
        return ""
    text = f"{grams:.1f}".removesuffix(".0")
    return "" if text == "0" else text.replace(".", ",") + "g"


MD_SPECIAL = re.compile(r"([\\*_\[\]<>`])")


def md_inline(text: str) -> str:
    """``text`` with the Markdown characters ``\\ * _ [ ] < >`` and backtick escaped."""
    return MD_SPECIAL.sub(r"\\\1", text)


# A line start that CommonMark would read as a list item, heading, quote or thematic break.
# ``*``, ``_`` and ``>`` are already escaped by ``md_inline``.
BLOCK_START = re.compile(r"^(?:\d{1,9}(?=[.)])|[-+#=])")


def md_paragraph(text: str) -> str:
    """A paragraph's text escaped so it stays a paragraph (no list, heading or rule)."""
    escaped = md_inline(text)
    match = BLOCK_START.match(escaped)
    if not match:
        return escaped
    if match.group().isdigit():
        end = match.end()
        return f"{escaped[:end]}\\{escaped[end:]}"
    return f"\\{escaped}"


def md_url(url: str) -> str:
    """``url`` as a Markdown autolink, with spaces, ``<`` and ``>`` percent-encoded."""
    return "<" + re.sub(r"[\s<>]", lambda match: quote(match.group()), url) + ">"


def table_cell(text: str) -> str:
    """A table cell's text, escaped; ``|`` too (line breaks are already collapsed)."""
    return md_inline(text).replace("|", "\\|")


def table_row(cells: list[str]) -> str:
    """One Markdown table row; an empty cell is written as two spaces, like Google does."""
    return "| " + " | ".join(table_cell(cell) for cell in cells) + " |"


def render_table(groups: list[list[Ingredient]]) -> list[str]:
    """The ingredients table: first ingredient as the header, empty rows between groups."""
    rows: list[str] = []
    for index, group in enumerate(groups):
        if index:
            rows.append(EMPTY_ROW)
        rows += [table_row([item.name, item.measure, format_grams(item.grams)]) for item in group]
    if not rows:
        return []
    return [rows[0], ALIGNMENT_ROW, *rows[1:]]


def render_recipe(recipe: FormattedRecipe, number: int) -> str:
    """One recipe: numbered heading, ingredients table, paragraphs, then ``---``."""
    blocks = [f"{number}. # **{md_inline(recipe.title)}**"]
    table = render_table(recipe.groups)
    if table:
        blocks.append("\n".join(table))
    blocks += [md_paragraph(paragraph) for paragraph in recipe.paragraphs]
    blocks.append(SEPARATOR)
    return "\n\n".join(blocks)


def render_failure(url: str, reason: str) -> str:
    """The note for a link that produced no recipe."""
    return f"> Nie udało się przetworzyć: {md_url(url)} ({reason})"


def render_unnormalised(url: str, reason: str) -> str:
    """The note for a recipe kept as it is on the page because Ollama could not normalise it."""
    return f"> Przepis bez obróbki (oryginalny język i miary): {md_url(url)} ({reason})"


def render_document(recipes: list[FormattedRecipe], notes: list[str], first_number: int) -> str:
    """The whole ``recipes.md``: the recipes, then the notes, then the list of sources."""
    blocks = [render_recipe(recipe, number) for number, recipe in enumerate(recipes, first_number)]
    blocks += notes
    if recipes:
        sources = "\n".join(
            f"- {md_inline(recipe.title)} — {md_url(recipe.url)}" for recipe in recipes
        )
        blocks.append(f"**Źródła**\n\n{sources}")
    return "\n\n".join(blocks) + "\n"


# --- Main ----------------------------------------------------------------------------------


def log(message: str) -> None:
    """Write a progress or error line to the run log (stderr)."""
    print(message, file=sys.stderr, flush=True)


def json_ld_recipe(parser: PageParser, url: str) -> Recipe | None:
    """The page's schema.org Recipe, or None when it has none or one without content."""
    node = find_json_ld_recipe(parser.json_ld)
    if node is None:
        log("  no schema.org Recipe on the page")
        return None
    try:
        recipe = recipe_from_json_ld(node, url)
    except RecipeError as error:
        log(f"  the schema.org Recipe is not usable: {error}")
        return None
    if not (recipe.ingredients or recipe.instructions):
        log("  the schema.org Recipe has no ingredients and no steps")
        return None
    log("  found a schema.org Recipe")
    return recipe


def process_link(url: str, ollama: Ollama) -> tuple[FormattedRecipe, str | None]:
    """Fetch one link and return its recipe, plus a note when it could not be normalised."""
    parser = parse_page(fetch_page(url))
    recipe = json_ld_recipe(parser, url)
    if recipe is None:
        log("  asking Ollama to extract the recipe from the page text")
        recipe = recipe_from_page_text(page_text_for_model(parser), url, ollama)
    log(f"  recipe: {recipe.title}")
    log("  asking Ollama to normalise the recipe")
    try:
        return normalise_recipe(recipe, ollama), None
    except RecipeError as error:
        log(f"  not normalised, kept as on the page: {error}")
        return plain_recipe(recipe), render_unnormalised(url, str(error))


def main() -> int:
    """Process every link and write the Markdown; exit code 1 when no recipe was made."""
    links = parse_links(os.environ.get("PARAM_LINKS", ""))
    if not links:
        log("No links given.")
        return 1
    try:
        first_number = parse_first_number(os.environ.get("PARAM_FIRST_NUMBER", ""))
    except ValueError as error:
        log(str(error))
        return 1
    model = os.environ.get("PARAM_MODEL", "").strip() or DEFAULT_MODEL
    ollama = Ollama(os.environ.get("OLLAMA_URL"), model)

    produced: list[FormattedRecipe] = []
    notes: list[str] = []
    for index, url in enumerate(links, 1):
        log(f"[{index}/{len(links)}] {url}")
        try:
            recipe, note = process_link(url, ollama)
        except RecipeError as error:
            log(f"  failed: {error}")
            notes.append(render_failure(url, str(error)))
            continue
        except Exception as error:  # an unexpected page must not stop the remaining links
            log(f"  failed unexpectedly: {type(error).__name__}: {error}")
            notes.append(render_failure(url, f"nieoczekiwany błąd: {type(error).__name__}"))
            continue
        produced.append(recipe)
        if note:
            notes.append(note)

    markdown = render_document(produced, notes, first_number)
    output = Path(os.environ.get("RUN_OUTPUT_DIR", ".")) / OUTPUT_FILE
    output.write_text(markdown, encoding="utf-8")
    print(markdown)
    log(f"{len(produced)} of {len(links)} link(s) produced a recipe; wrote {output.name}")
    return 0 if produced else 1


if __name__ == "__main__":
    sys.exit(main())
