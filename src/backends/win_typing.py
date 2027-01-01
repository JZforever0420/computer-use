"""Bounded Unicode typing and local verification at the original selection."""

from __future__ import annotations

from dataclasses import dataclass, field
from math import ceil
from time import monotonic

import regex

from .win_text import normalize_lines


def chunks(text, paced):
    units = regex.findall(r"\X", normalize_lines(text))
    width = max(1, ceil(len(units) / 160)) if paced else 64
    previous = ""
    delay_budget = 10.0
    for i in range(0, len(units), width):
        value = "".join(units[i : i + width])
        delay = 0
        if previous and paced:
            delay = 0.105 if previous in "\n，、。！？,;:!?" else 0.036
        delay = min(delay, delay_budget)
        delay_budget -= delay
        yield delay, value
        previous = value[-1]


@dataclass(frozen=True, repr=False)
class Selection:
    body: str
    start: int
    end: int


def selection(pattern):
    ranges = pattern.GetSelection()
    if len(ranges) != 1:
        return None
    doc = pattern.DocumentRange
    prefix, suffix = doc.Clone(), doc.Clone()
    # UIA offsets use provider-specific character units. Read text instead
    # of treating a Python index as a native UTF-16 or grapheme offset.
    if not prefix.MoveEndpointByRange(1, ranges[0], 0, waitTime=0):
        return None
    if not suffix.MoveEndpointByRange(0, ranges[0], 1, waitTime=0):
        return None
    body, left, selected, right = (
        normalize_lines(part.GetText(8193)) for part in (doc, prefix, ranges[0], suffix)
    )
    if len(body) > 8192 or body != left + selected + right:
        return None
    return Selection(body, len(left), len(left) + len(selected))


@dataclass(repr=False)
class PendingEdit:
    owner: object
    original: Selection
    requested: str
    sent: int = 0
    until: float = field(default_factory=lambda: monotonic() + 300)

    def confirmed(self, owner, now):
        if owner != self.owner or owner is None or now is None or monotonic() >= self.until:
            return None
        prior = self.original
        count = now.start - prior.start
        if now.start != now.end or not 0 <= count <= self.sent:
            return None
        expected = prior.body[: prior.start] + self.requested[:count] + prior.body[prior.end :]
        if expected != now.body or (prior.body == now.body and prior.start != prior.end):
            return None
        if count and count not in {m.end() for m in regex.finditer(r"\X", self.requested)}:
            return None
        return count
