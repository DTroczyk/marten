TODO(#137): the output format is waiting for the maintainer's screenshots (the recipe as it looks in Google Docs, and what it looks like after selecting it and pasting it).

How this file is used:

- While this file contains the `TODO(#137)` marker, `main.py` does not call Ollama for formatting. It renders each recipe in a neutral interim format (`render_interim`: title, source link, servings and times, ingredients, steps).
- When the format is known, replace this whole file with the formatting instructions for Ollama and remove the marker. From then on, `render_recipe` in `main.py` sends this file as the system prompt and each recipe as JSON as the user message, and uses the model's answer as the recipe's Markdown. Nothing else in the code describes the format.

The instructions should say, for example: the exact Markdown layout of one recipe (headings, the line with source, servings and time, ingredient and step lists, notes), the output language (translating if needed), units, and that the answer is the Markdown only, without code fences or comments.

The recipe JSON has these fields: `title`, `url`, `description`, `recipe_yield`, `prep_time`, `cook_time`, `total_time` (text or null), `ingredients` (list of text) and `instructions` (list of groups, each with an optional `name` and a list of `steps`).
