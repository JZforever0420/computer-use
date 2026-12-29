"""Rank UI labels for discovery only. Never use approximate text as an action ID."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from rapidfuzz.distance import DamerauLevenshtein

# Width variants are handled by NFKC. Preserve punctuation that can distinguish
# addresses, version numbers, shortcut names and account names.
_PUNCT = str.maketrans(
    {
        "。": ".",
        "、": ",",
        "【": "[",
        "】": "]",
        "「": '"',
        "」": '"',
        "『": '"',
        "』": '"',
        "“": '"',
        "”": '"',
        "‘": "'",
        "’": "'",
        "–": "-",
        "—": "-",
        "‑": "-",
        "‐": "-",
        "\u200b": None,
        "\ufeff": None,
    }
)


def fold(text: str) -> str:
    """Canonical form for bilingual search. Keep original labels for display."""
    text = unicodedata.normalize("NFKC", text).casefold().translate(_PUNCT)
    return "".join(text.split())


def rank(label: str, needle: str) -> int:
    """Match a folded query. Exact labels always precede substrings."""
    text = fold(label)
    if text == needle:
        return 0
    if needle in text:
        return 1
    return 2


def similar_labels(needle: str, labels: Iterable[str], limit: int = 3) -> list[str]:
    """Suggest a few whole-label typos. Never guess from short or numeric IDs."""
    if not 3 <= len(needle) <= 80 or limit < 1:
        return []
    if sum(c.isalpha() for c in needle) < 3 or (len(needle) < 5 and needle.isascii()):
        return []
    numbers = re.findall(r"\d+", needle)
    scores = {}
    for label in labels:
        if not label or len(label) > 100:
            continue
        text = fold(label)
        if text == needle or needle in text or len(text) < 3 or re.findall(r"\d+", text) != numbers:
            continue
        length = max(len(text), len(needle))
        cap = 1 if length < 10 else 2
        if abs(len(needle) - len(text)) > cap:
            continue
        distance = DamerauLevenshtein.distance(needle, text, score_cutoff=cap)
        if distance <= cap:
            scores.setdefault(text, (distance / length, " ".join(label.split())))
    return [label for _, label in sorted(scores.values())[: min(3, limit)]]
