"""Bounded text for the model. Pixels and recognition stay on this device."""

from __future__ import annotations

import itertools
import json
import re
from collections import Counter
from pathlib import Path
from typing import Literal

from PIL import ImageChops

from .matching import fold, rank, similar_labels
from .models import Observation, Target
from .perception import compact_tree, merge_button_labels, render_tree
from .visual import OcrLocator, TemplateLocator

Mode = Literal["auto", "tree", "pixels", "icon", "ocr", "cursor"]
Region = tuple[int, int, int, int]


def pixel_diff(before, after) -> str:
    """Compare RGB channels without OCR. Bounds are global (x, y, width, height)."""
    image, origin = after
    x, y = origin
    if before is None or before[1] != origin or before[0].size != image.size:
        return f"pixel baseline @ {(x, y, *image.size)} (new or moved region)"
    delta = ImageChops.difference(before[0], image)
    r, g, b = delta.split()
    mask = ImageChops.lighter(ImageChops.lighter(r, g), b).point(
        [0 if i <= 24 else 255 for i in range(256)]
    )
    box = mask.getbbox()
    if not box:
        return "pixels unchanged"
    left, top, right, bottom = box
    n = mask.histogram()[255]
    return (
        f"{n} pixels changed ({100 * n / (image.width * image.height):.2f}%) "
        f"@ {(x + left, y + top, right - left, bottom - top)}"
    )


def _hints(needle, labels, limit):
    # No e/v refs, coordinates or observation entries for fuzzy suggestions.
    # They cannot satisfy a postcondition or be used to authorize an action.
    suggestions = similar_labels(needle, labels, limit)
    if not suggestions:
        return ""
    return "\nSimilar labels only. Verify before a new search: " + json.dumps(
        suggestions, ensure_ascii=False
    )


def _rank_tree(items, needle):
    matches = []
    for el in items:
        score = min(rank(s, needle) for s in (el.name, *el.aliases, el.value))
        role = el.role.removesuffix("Control").removeprefix("AX")
        if score < 2 or fold(role) == needle:
            matches.append((score, el))
    matches.sort(
        key=lambda pair: (pair[0], not pair[1].enabled, not pair[1].focused, not pair[1].actions)
    )
    return [el for _, el in matches]


def ocr_line(text: str, center: tuple[int, int]) -> str:
    """Keep the signed position and name the direction on a virtual desktop."""
    x, y = center
    side = " [left of primary]" if x < 0 else ""
    above = " [above primary]" if y < 0 else ""
    return f"{text[:96]} @ {center}{side}{above}"


class EdgeView:
    def __init__(
        self,
        backend,
        *,
        ocr=None,
        enabled=True,
        max_items=40,
        templates_dir: Path = Path(".computer-use/templates"),
    ):
        self.backend = backend
        self.ocr = ocr or OcrLocator()
        self.enabled = enabled
        self.max_items = max_items
        self.templates_dir = templates_dir
        self.previous = None
        self._refs = itertools.count(1)
        self._before = None

    @staticmethod
    def _state(elements):
        # IDs change at each observation. Match duplicate labels as a multiset
        # and never include editable values in unsolicited feedback.
        return Counter((el.role, el.name, el.enabled) for el in elements if el.name)

    def changes(self) -> tuple[Observation, str]:
        """A short, tree-only postcondition on the same foreground window."""
        empty = Observation()
        if self._before is None:
            return empty, ""
        if hasattr(self.backend, "check_foreground"):
            self.backend.check_foreground()
        elements = merge_button_labels(self.backend.observe().elements)
        current = self._state(elements)
        added = current - self._before
        self._before = current
        delta = []
        for el in elements:
            key = el.role, el.name, el.enabled
            if not added[key] or current[key] > 1:
                continue
            if el.role not in {
                "TextControl",
                "StatusBarControl",
                "AXStaticText",
                "AXStatusBar",
            } and (not el.actions or "set_value" in el.actions or el.role == "DocumentControl"):
                continue
            delta.append(el)
        if not delta:
            return empty, ""
        delta.sort(
            key=lambda e: (
                e.role not in {"TextControl", "StatusBarControl", "AXStaticText", "AXStatusBar"},
                not e.enabled,
            )
        )
        visible = delta[:4]
        text = render_tree(
            [
                e.model_copy(
                    update={"name": " ".join(e.name.split())[:72], "value": "", "depth": 0}
                )
                for e in visible
            ],
            include_bounds=False,
        )
        return Observation(
            elements=visible, truncated=len(delta) > 4
        ), f"changed controls {len(visible)}/{len(delta)}\n{text}"

    def _icon_path(self, query: str):
        if not re.fullmatch(r"[\w -]{1,80}", query):
            return None
        path = self.templates_dir / (query + ".png")
        if path.is_file() and path.resolve().parent == self.templates_dir.resolve():
            return path
        return None

    def read(
        self,
        mode: Mode = "auto",
        query: str = "",
        limit: int | None = None,
        region: Region | None = None,
        *,
        compact: bool = False,
        positions: bool = False,
    ) -> tuple[Observation, str]:
        if region is not None and (len(region) != 4 or min(region[2:]) <= 0):
            raise ValueError("region must be [x, y, positive width, positive height]")
        if limit is None:
            limit = self.max_items
        if not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        needle = fold(query)
        missed_labels = []
        self._before = None
        if mode == "cursor":
            self.backend.check_foreground()
            return Observation(source="visual"), f"cursor @ {self.backend.position()}"
        if mode in ("auto", "tree"):
            obs = self.backend.observe()
            obs.elements = merge_button_labels(obs.elements)
            self._before = self._state(obs.elements)
            items = list(obs.elements)
            if region:
                x, y, w, h = region
                items = [
                    e
                    for e in items
                    if x <= e.bounds[0] + e.bounds[2] // 2 < x + w
                    and y <= e.bounds[1] + e.bounds[3] // 2 < y + h
                ]
            if needle:
                scope = items
                items = _rank_tree(items, needle)
                if not items:
                    missed_labels = [s for el in scope for s in (el.name, *el.aliases)]
            containers = {
                "WindowControl",
                "PaneControl",
                "DocumentControl",
                "TitleBarControl",
                "AXWindow",
                "AXApplication",
            }
            useful = any(
                (e.role not in containers or e.focused and e.role == "DocumentControl")
                and (e.focused or e.value or e.name or e.actions)
                for e in items
            )
            if mode == "tree" or not self.enabled or useful:
                if not needle and len(items) > limit:
                    items.sort(key=lambda el: (not el.focused, not bool(el.actions)))
                shown = [
                    el.model_copy(
                        update={
                            "name": " ".join(el.name.split())[:96],
                            "value": " ".join(el.value.split())[:60],
                        }
                    )
                    for el in items[:limit]
                ]
                # Search drops the parents from the result. Keep their labels
                # when the user needs to distinguish controls with the same name.
                if needle and len(items) > 1:
                    by_id = {el.id: el for el in obs.elements}
                    for el in shown:
                        parent = by_id.get(el.parent_id)
                        for _ in range(12):
                            if parent is None:
                                break
                            if parent.name and parent.name != el.name:
                                el.name = " ".join(parent.name.split())[:42] + " › " + el.name
                                break
                            parent = by_id.get(parent.parent_id)
                text = (
                    compact_tree(shown, positions=positions)
                    if compact
                    else render_tree(shown, include_bounds=not needle or len(items) > 1)
                ) or "(no matching accessible controls)"
                return (
                    Observation(
                        source="tree", elements=items[:limit], truncated=len(items) > limit
                    ),
                    f"tree {len(shown)}/{len(items)}\n{text}"
                    + _hints(needle, missed_labels, limit),
                )
        if not self.enabled:
            raise ValueError("Visual fallback is disabled")
        visual = Observation(source="visual")
        path = self._icon_path(query) if mode in ("icon", "auto") and query else None
        if mode == "icon" and path is None:
            if query and not re.fullmatch(r"[\w -]{1,80}", query):
                raise ValueError("Provide a local icon name, not a file path")
            return visual, "No saved icon template. Use auto for text or provide a known icon name."
        if hasattr(self.backend, "remember_window"):
            self.backend.remember_window()
        image, origin = self.backend.capture(region)
        if mode == "pixels":
            frame = image, origin
            text = pixel_diff(self.previous, frame)
            self.previous = frame
            return visual, text
        if path:
            pt = TemplateLocator().find(image, path)
            if pt:
                point = pt[0] + origin[0], pt[1] + origin[1]
                visual.targets.append(
                    Target(
                        ref=f"v{next(self._refs)}",
                        source="icon",
                        label=query,
                        center=point,
                        region=region,
                    )
                )
                return visual, f"icon {visual.targets[0].ref} {query} @ {point}"
            if mode == "icon":
                return visual, "(no icon match)"
        # Rank the local result before limiting. A raw substring prefilter
        # would drop full-width variants that should precede other matches.
        labels = self.ocr.search(image, origin, "")
        hits = labels
        if needle:
            hits = [h for h in labels if rank(h["text"], needle) < 2]
            if not hits and (not labels or getattr(self.ocr, "using_native", False)):
                # Keep the existing native-to-bundled fallback on a miss.
                original = "".join(query.casefold().split())
                more = self.ocr.search(image, origin, original)
                hits = [h for h in more if rank(h["text"], needle) < 2]
            hits.sort(key=lambda h: rank(h["text"], needle))
        visual.truncated = len(hits) > limit
        visual.targets = [
            Target(
                ref=f"v{next(self._refs)}",
                source="ocr",
                label=h["text"],
                center=h["center"],
                region=region,
            )
            for h in hits[:limit]
        ]
        lines = [f"{t.ref} {ocr_line(t.label, t.center)}" for t in visual.targets]
        duplicates = len({fold(t.label) for t in visual.targets}) < len(visual.targets)
        if duplicates:
            lines.append("Repeated labels. If the intended position is unclear, ask before acting.")
        text = f"OCR {len(visual.targets)}/{len(hits)} (screen centers)\n" + "\n".join(lines)
        if not hits and needle:
            missed_labels.extend(h["text"] for h in labels)
            text += _hints(needle, missed_labels, limit)
        return visual, text
