"""Test secrets by recipe. A recipe is a list of fragments joined at run time, so no file in the repository contains a whole
key-shaped string (the repository's hygiene check, and every secret scanner, would rightly flag one).

    {"sample": ["tok-", "en-", {"repeat": ["Y", 30]}]}        ->   the text "tok-en-" followed by thirty Y

Texts in the spec (corpora, conformance vectors) name a recipe as `{{fake:NAME}}`; `expand` replaces each with the built string.
The recipes live in `spec/fakes.json`, so every runtime builds the same strings.
"""
import json
import re
from pathlib import Path
from typing import Mapping

_PLACEHOLDER = re.compile(r"\{\{fake:([a-z0-9_]+)\}\}")


def build(recipe: list) -> str:
    out = []
    for part in recipe:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part, dict) and set(part) == {"repeat"} and isinstance(part["repeat"], list) and len(part["repeat"]) == 2 \
                and isinstance(part["repeat"][0], str) and isinstance(part["repeat"][1], int) and 0 <= part["repeat"][1] <= 10_000:
            out.append(part["repeat"][0] * part["repeat"][1])
        else:
            raise ValueError("a recipe fragment is a string or {\"repeat\": [text, count]}")
    return "".join(out)


def load_fakes(path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {name: build(recipe) for name, recipe in data["recipes"].items()}


def expand(text: str, fakes: Mapping[str, str]) -> str:
    """Replace every {{fake:NAME}} with its built string; an unknown name is an error, never a silent pass-through."""
    def one(match):
        name = match.group(1)
        if name not in fakes:
            raise KeyError(f"no recipe named {name!r}")
        return fakes[name]
    return _PLACEHOLDER.sub(one, text)
