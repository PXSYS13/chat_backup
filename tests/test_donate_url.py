"""Адрес донатов: одна опечатка уводит деньги на чужую страницу."""

from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DONATE_URL = "https://dalink.to/davronsvv"
_LINK = re.compile(r"dalink\.to(?:/[\w.~%-]*)?", re.IGNORECASE)
_SKIP_DIRS = {".git", ".venv", "venv", "env", "node_modules", "dist", "build", "data", "exports", "__pycache__"}
_TEXT = {".py", ".md", ".html", ".js", ".mjs", ".ts", ".tsx", ".css", ".json", ".toml", ".yml", ".yaml", ".txt", ".svg"}


def _links() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.endswith("_data")]
        for name in files:
            path = Path(folder) / name
            if path.suffix.lower() not in _TEXT or path == Path(__file__).resolve():
                continue
            links = set(_LINK.findall(path.read_text(encoding="utf-8", errors="replace")))
            if links:
                found[path.relative_to(ROOT).as_posix()] = links
    return found


def test_every_donation_link_is_the_authors_page() -> None:
    wrong = {name: links for name, links in _links().items() if links != {DONATE_URL.removeprefix("https://")}}
    assert not wrong


def test_donation_link_is_where_people_look() -> None:
    found = _links()
    for name in ("README.md", "docs/INSTRUCTION.md", "docs/index.html", "chatbk/web/static/app.js",
                 "frontend/src/components/SupportPrompt.tsx", "frontend/src/components/SupportModal.tsx"):
        assert name in found, f"в {name} пропала ссылка на поддержку"
