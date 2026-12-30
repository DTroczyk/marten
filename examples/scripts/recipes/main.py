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
3. The recipe is rendered as Markdown (see ``render_recipe``).

All recipes go to ``recipes.md`` in ``RUN_OUTPUT_DIR`` (the run page shows it with a "Copy"
button) and to stdout. A link that fails is logged on stderr and leaves a short note in the
output; the run fails only when no recipe was produced.

Environment: ``PARAM_LINKS`` (one URL per line), ``PARAM_MODEL`` (Ollama model, optional),
``OLLAMA_URL`` (script secret, base URL of the Ollama API) and ``RUN_OUTPUT_DIR``.
Only the standard library is used.
"""

from __future__ import annotations

import html
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
EXTRACT_PROMPT = PROMPTS_DIR / "extract.md"
FORMAT_PROMPT = PROMPTS_DIR / "format.md"
# While prompts/format.md contains this marker, the output format is not decided yet and
# recipes are rendered with the neutral interim format of ``render_interim``.
FORMAT_PENDING_MARKER = "TODO(#137)"

OUTPUT_FILE = "recipes.md"
RECIPE_SEPARATOR = "\n\n---\n\n"
DEFAULT_MODEL = "qwen3:4b-instruct"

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
    """A link could not be turned into a recipe; the message is shown to the user."""


@dataclass
class InstructionGroup:
    """Steps of one part of a recipe; ``name`` is None when the recipe has no parts."""

    name: str | None
    steps: list[str] = field(default_factory=list)


@dataclass
class Recipe:
    """The structured data of one recipe, independent of the output format."""

    title: str
    url: str
    description: str | None = None
    recipe_yield: str | None = None
    prep_time: str | None = None
    cook_time: str | None = None
    total_time: str | None = None
    ingredients: list[str] = field(default_factory=list)
    instructions: list[InstructionGroup] = field(default_factory=list)


# --- Input ---------------------------------------------------------------------------------


def parse_links(raw: str) -> list[str]:
    """Return the links of ``raw`` (one per line) without blank lines and duplicates."""
    links: list[str] = []
    for line in raw.splitlines():
        link = line.strip()
        if link and link not in links:
            links.append(link)
    return links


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
            raise RecipeError("redirected to a link that is not http(s)")
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def fetch_page(url: str) -> str:
    """Download ``url`` and return its HTML as text (at most ``MAX_PAGE_BYTES`` of it)."""
    if not is_http(url):
        raise RecipeError("not an http(s) link")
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
                raise RecipeError("redirected to a link that is not http(s)")
            body: bytes = response.read(MAX_PAGE_BYTES)
            headers: Message = response.headers
    except urllib.error.HTTPError as error:
        raise RecipeError(f"HTTP {error.code} {error.reason}") from error
    except urllib.error.URLError as error:
        raise RecipeError(f"could not connect: {error.reason}") from error
    except TimeoutError as error:
        raise RecipeError(f"no answer within {FETCH_TIMEOUT} s") from error
    except (OSError, http.client.HTTPException) as error:
        raise RecipeError(f"download failed: {error}") from error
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
        raise RecipeError("the recipe on the page has no name")
    return Recipe(
        title=title,
        url=url,
        description=clean_text(node.get("description")) or None,
        recipe_yield=parse_yield(node.get("recipeYield")),
        prep_time=format_duration(node.get("prepTime")),
        cook_time=format_duration(node.get("cookTime")),
        total_time=format_duration(node.get("totalTime")),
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


def parse_yield(value: Any) -> str | None:
    """Read ``recipeYield``: a number, a text, a ``QuantitativeValue`` or a list of them.

    From a list, the longest text wins (``["4", "4 servings"]`` gives ``4 servings``).
    """
    candidates = [
        clean_text(f"{item.get('value', '')} {item.get('unitText', '')}")
        if isinstance(item, dict) and "value" in item
        else clean_text(item)
        for item in as_list(value)
    ]
    candidates = [text for text in candidates if text]
    return max(candidates, key=len) if candidates else None


DURATION = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$",
    re.IGNORECASE,
)


def parse_duration_minutes(value: Any) -> int | None:
    """Return the length of an ISO 8601 duration (``PT1H30M``) in whole minutes."""
    if not isinstance(value, str):
        return None
    match = DURATION.match(value.strip())
    if not match or not any(match.groupdict().values()):
        return None
    parts = {key: float(number or 0) for key, number in match.groupdict().items()}
    total = parts["days"] * 1440 + parts["hours"] * 60 + parts["minutes"] + parts["seconds"] / 60
    return round(total)


def format_duration(value: Any) -> str | None:
    """Render an ISO 8601 duration as ``1 h 30 min``; None when missing, invalid or zero."""
    minutes = parse_duration_minutes(value)
    if not minutes:
        return None
    hours, rest = divmod(minutes, 60)
    parts = ([f"{hours} h"] if hours else []) + ([f"{rest} min"] if rest else [])
    return " ".join(parts)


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


CODE_FENCE = re.compile(r"^```[\w-]*[ \t]*\n(?P<body>.*?)\n```$", re.DOTALL)


def strip_code_fence(text: str) -> str:
    """Remove one code fence around the whole of ``text`` (models like to add one)."""
    match = CODE_FENCE.match(text.strip())
    return match.group("body").strip() if match else text.strip()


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

    def chat(self, system: str, user: str, response_format: Any = None) -> str:
        """Send one system and one user message; return the model's answer text."""
        if not self.base_url:
            raise RecipeError("Ollama is needed but the OLLAMA_URL secret is not set")
        if urlsplit(self.base_url).scheme not in ("http", "https"):
            raise RecipeError("the OLLAMA_URL secret is not an http(s) URL")
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "options": {"temperature": 0, "num_ctx": OLLAMA_CONTEXT},
        }
        if response_format is not None:
            payload["format"] = response_format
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
            raise RecipeError(f"Ollama answered HTTP {error.code}: {detail}") from error
        except urllib.error.URLError as error:
            raise RecipeError(f"Ollama is not reachable: {error.reason}") from error
        except TimeoutError as error:
            raise RecipeError(f"Ollama gave no answer within {OLLAMA_TIMEOUT} s") from error
        except (OSError, http.client.HTTPException) as error:
            raise RecipeError(f"Ollama connection failed: {type(error).__name__}") from error
        except json.JSONDecodeError as error:
            raise RecipeError("Ollama sent an answer that is not JSON") from error
        message = answer.get("message") if isinstance(answer, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise RecipeError("Ollama sent an empty answer")
        return content.strip()


EXTRACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "title": {"type": "string"},
        "description": {"type": "string"},
        "recipe_yield": {"type": "string"},
        "prep_time": {"type": "string"},
        "cook_time": {"type": "string"},
        "total_time": {"type": "string"},
        "ingredients": {"type": "array", "items": {"type": "string"}},
        "steps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["found", "title", "ingredients", "steps"],
}


def recipe_from_page_text(text: str, url: str, ollama: Ollama) -> Recipe:
    """Ask Ollama to extract the recipe from a page's visible text."""
    if not text:
        raise RecipeError("the page has no text")
    prompt = EXTRACT_PROMPT.read_text(encoding="utf-8")
    answer = ollama.chat(prompt, f"URL: {url}\n\n{text}", response_format=EXTRACT_SCHEMA)
    try:
        data = json.loads(answer)
    except json.JSONDecodeError as error:
        raise RecipeError("Ollama did not return the recipe as JSON") from error
    return recipe_from_extracted(data, url)


def recipe_from_extracted(data: Any, url: str) -> Recipe:
    """Turn the JSON that Ollama extracted (``EXTRACT_SCHEMA``) into a ``Recipe``."""
    if not isinstance(data, dict) or not data.get("found"):
        raise RecipeError("no recipe found on the page")
    title = clean_text(data.get("title"))
    ingredients = [text for item in as_list(data.get("ingredients")) if (text := clean_text(item))]
    steps = [text for item in as_list(data.get("steps")) if (text := clean_text(item))]
    if not title or not (ingredients or steps):
        raise RecipeError("no recipe found on the page")
    return Recipe(
        title=title,
        url=url,
        description=clean_text(data.get("description")) or None,
        recipe_yield=clean_text(data.get("recipe_yield")) or None,
        prep_time=clean_text(data.get("prep_time")) or None,
        cook_time=clean_text(data.get("cook_time")) or None,
        total_time=clean_text(data.get("total_time")) or None,
        ingredients=ingredients,
        instructions=[InstructionGroup(name=None, steps=steps)] if steps else [],
    )


# --- Output --------------------------------------------------------------------------------


def format_is_pending(format_prompt: str) -> bool:
    """True while ``prompts/format.md`` still waits for the maintainer's format."""
    return FORMAT_PENDING_MARKER in format_prompt


def render_recipe(recipe: Recipe, ollama: Ollama) -> str:
    """Render one recipe as Markdown.

    This is the one place where the output format is chosen. While ``prompts/format.md``
    contains ``FORMAT_PENDING_MARKER``, the neutral interim format of ``render_interim`` is
    used and Ollama is not called. Once the format is described there and the marker is
    removed, Ollama formats (and translates) every recipe following that file.
    """
    format_prompt = FORMAT_PROMPT.read_text(encoding="utf-8")
    if format_is_pending(format_prompt):
        return render_interim(recipe)
    recipe_json = json.dumps(asdict(recipe), ensure_ascii=False, indent=2)
    return strip_code_fence(ollama.chat(format_prompt, recipe_json))


def render_interim(recipe: Recipe) -> str:
    """The neutral interim format: the extracted data as plain Markdown."""
    lines = [f"# {recipe.title}", "", f"Source: <{recipe.url}>"]
    facts = [
        ("Servings", recipe.recipe_yield),
        ("Preparation", recipe.prep_time),
        ("Cooking", recipe.cook_time),
        ("Total time", recipe.total_time),
    ]
    details = " · ".join(f"{label}: {value}" for label, value in facts if value)
    if details:
        lines += ["", details]
    if recipe.description:
        lines += ["", recipe.description]
    if recipe.ingredients:
        lines += ["", "## Ingredients", ""] + [f"- {item}" for item in recipe.ingredients]
    if recipe.instructions:
        lines += ["", "## Steps"]
        for group in recipe.instructions:
            if group.name:
                lines += ["", f"### {group.name}"]
            lines += [""] + [f"{number}. {step}" for number, step in enumerate(group.steps, 1)]
    return "\n".join(lines)


def render_failure(url: str, reason: str) -> str:
    """The short note left in the output for a link that produced no recipe."""
    return f"> **Not processed:** <{url}> ({reason})"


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


def process_link(url: str, ollama: Ollama) -> str:
    """Fetch one link and return its recipe rendered as Markdown."""
    parser = parse_page(fetch_page(url))
    recipe = json_ld_recipe(parser, url)
    if recipe is None:
        log("  asking Ollama to extract the recipe from the page text")
        recipe = recipe_from_page_text(page_text_for_model(parser), url, ollama)
    log(f"  recipe: {recipe.title}")
    return render_recipe(recipe, ollama)


def main() -> int:
    """Process every link and write the Markdown; exit code 1 when no recipe was made."""
    links = parse_links(os.environ.get("PARAM_LINKS", ""))
    if not links:
        log("No links given.")
        return 1
    model = os.environ.get("PARAM_MODEL", "").strip() or DEFAULT_MODEL
    ollama = Ollama(os.environ.get("OLLAMA_URL"), model)

    sections: list[str] = []
    produced = 0
    for number, url in enumerate(links, 1):
        log(f"[{number}/{len(links)}] {url}")
        try:
            sections.append(process_link(url, ollama))
            produced += 1
        except RecipeError as error:
            log(f"  failed: {error}")
            sections.append(render_failure(url, str(error)))
        except Exception as error:  # an unexpected page must not stop the remaining links
            log(f"  failed unexpectedly: {type(error).__name__}: {error}")
            sections.append(render_failure(url, f"unexpected error: {type(error).__name__}"))

    markdown = RECIPE_SEPARATOR.join(sections) + "\n"
    output = Path(os.environ.get("RUN_OUTPUT_DIR", ".")) / OUTPUT_FILE
    output.write_text(markdown, encoding="utf-8")
    print(markdown)
    log(f"{produced} of {len(links)} link(s) produced a recipe; wrote {output.name}")
    return 0 if produced else 1


if __name__ == "__main__":
    sys.exit(main())
