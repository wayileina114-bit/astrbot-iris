"""Core drawing prompt library metadata and pure text normalization helpers."""

import re
import unicodedata

LIBRARY_VERSION = "cat-native-drawing.v1"

_MULTISPACE_RE = re.compile(r"\s+")
_COMMA_SPLIT_RE = re.compile(r"[,，\n]+")


def normalize_prompt_text(prompt: str) -> str:
    """Normalize whitespace in a drawing prompt without altering its meaning."""
    if not isinstance(prompt, str):
        raise ValueError("Drawing prompt must be text")
    lines = [
        _MULTISPACE_RE.sub(" ", line).strip()
        for line in prompt.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ]
    return "\n".join(line for line in lines if line).strip()


def split_prompt_tags(prompt: str) -> list[str]:
    """Split a tag-style drawing prompt into trimmed non-empty tags."""
    if not isinstance(prompt, str):
        raise ValueError("Drawing prompt must be text")
    return [tag.strip() for tag in _COMMA_SPLIT_RE.split(prompt) if tag.strip()]


def dedupe_prompt_tags(tags: list[str]) -> list[str]:
    """Deduplicate drawing tags case-insensitively while preserving order."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in tags:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = " ".join(
            unicodedata.normalize("NFKC", cleaned).replace("_", " ").casefold().split()
        )
        if key and key not in seen:
            seen.add(key)
            result.append(cleaned)
    return result


def join_prompt_parts(*parts: str, separator: str = ", ") -> str:
    """Join non-empty prompt segments using a clean separator."""
    cleaned = [part.strip() for part in parts if isinstance(part, str) and part.strip()]
    return separator.join(cleaned)
