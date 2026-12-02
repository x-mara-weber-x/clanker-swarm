"""Five-word titles (the provider's one-shot call) and slugs."""

from __future__ import annotations

import re
from collections.abc import Callable

PROMPT = (
    "Summarize this task as a title of at most five words. "
    "Output only the title, nothing else.\n\nTask: {text}"
)
TIMEOUT = 30
SLUG_MAX = 40

OneShot = Callable[[str, str, float], str]


def _first_words(text: str) -> str:
    return " ".join(text.split()[:5])


def make_title(text: str, *, model: str, one_shot: OneShot) -> str:
    """The model's title for `text`; on any failure or an empty answer its first five words."""
    try:
        answer = one_shot(model, PROMPT.format(text=text), TIMEOUT).strip()
    except Exception:
        answer = ""
    return answer or _first_words(text)


def slugify(title: str) -> str:
    """`[a-z0-9-]`, at most 40 characters; `task` when nothing is left."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    slug = slug[:SLUG_MAX].rstrip("-")
    return slug or "task"
