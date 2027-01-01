"""Bounded text for the model. Pixels and recognition stay on this device."""

from __future__ import annotations

import itertools
import json
import re
from collections import Counter
from pathlib import Path

from PIL import ImageChops

from .matching import fold, rank, similar_labels
from .models import Observation, Target, ViewMode
from .perception import compact_tree, merge_button_labels, render_tree
from .visual import OcrLocator, TemplateLocator

Mode = ViewMode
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


def _rank_tree(items, terms):
    matches = []
    for el in items:
        score = min(rank(s, term) for s in (el.name, *el.aliases, el.value) for term in terms)
        role = el.role.removesuffix("Control").removeprefix("AX")
        if score < 2 or fold(role) in terms:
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
        self._refs = itertools.count(1)
        self.reset_window()

    def reset_window(self):
        """Forget previous pixels and control comparisons without recycling refs."""
        self._window = getattr(self.backend, "observation_window", None)
        self.previous = None
        self._before = None
        self._last_evidence = None

    def _sync_window(self):
        if self._window != getattr(self.backend, "observation_window", None):
            self.reset_window()

    @staticmethod
    def _state(elements):
        # IDs change at each observation. Match duplicate labels as a multiset
        # and never include editable values in unsolicited feedback.
        return Counter((el.role, el.name, el.enabled) for el in elements if el.name)

    def changes(self, *, origin=None) -> tuple[Observation, str]:
        """A short, tree-only postcondition on the same foreground window."""
        empty = Observation()
        self._sync_window()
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
        # A toggle or edit can invalidate every reference in the form.
        # Include new fields and siblings even when another control appeared.
        # Keep the control names and current IDs, never echo editable values.
        parent = None
        source_id = None
        if origin and origin.name:
            matches = [
                e
                for e in elements
                if (e.role, e.name, e.bounds) == (origin.role, origin.name, origin.bounds)
            ]
            if len(matches) == 1:
                parent, source_id = matches[0].parent_id, matches[0].id
        fields = [
            e
            for e in elements
            if e.enabled
            and e.name
            and "set_value" in e.actions
            and (
                added[(e.role, e.name, e.enabled)]
                or (parent and e.parent_id == parent and e.id != source_id)
            )
        ]
        # Clicking into an editor expires its ref even when the labels
        # did not change. Keep only fresh focus evidence, never field text.
        if origin and origin.role in {"AXTextField", "AXTextArea", "EditControl"}:
            matches = [
                e
                for e in elements
                if e.focused
                and e.enabled
                and (e.role, e.name, e.bounds) == (origin.role, origin.name, origin.bounds)
            ]
            if len(matches) == 1:
                fields = [matches[0]] + [e for e in fields if e.id != matches[0].id]
        if not delta and not fields:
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
        parts = [f"changed controls {len(visible)}/{len(delta)}\n{text}"] if delta else []
        if fields:
            shown = [
                e.model_copy(update={"value": "", "name": " ".join(e.name.split())[:72]})
                for e in fields[:4]
            ]
            parts.append(
                "observed: editable controls (fresh refs)\n" + compact_tree(shown, positions=True)
            )
        return Observation(
            elements=visible + fields[:4], truncated=len(delta) > 4 or len(fields) > 4
        ), "\n".join(parts)

    def _icon_path(self, query: str):
        if not re.fullmatch(r"[\w -]{1,80}", query):
            return None
        path = self.templates_dir / (query + ".png")
        if path.is_file() and path.resolve().parent == self.templates_dir.resolve():
            return path
        return None

    def _both(self, query, limit, region, compact):
        """Collect both channels only on request. Never merge labels into a click."""
        from .vision_frames import check_window, window_identity

        identity = window_identity(self.backend)
        tree, native = self._read("tree", query, limit, region, compact=compact, positions=True)
        check_window(self.backend, identity)
        if not self.enabled:
            return tree, native + "\nOCR disabled. Only native controls are shown."
        baseline = self._before
        try:
            visual, pixels = self._read("ocr", query, limit, region, compact=compact)
        except (PermissionError, InterruptedError):
            raise
        except (RuntimeError, OSError) as exc:
            # Preserve partial evidence if the window is still the same. Never
            # convert a permissions failure or a window change into a match.
            check_window(self.backend, identity)
            self._before = baseline
            return (
                tree,
                native
                + f"\nVisual channel unavailable ({type(exc).__name__}). Native results only.",
            )
        check_window(self.backend, identity)
        self._before = baseline
        return (
            Observation(
                source="both",
                elements=tree.elements,
                targets=visual.targets,
                truncated=tree.truncated or visual.truncated,
            ),
            f"{native}\n{pixels}\nSame window. Compare positions. The two sources may describe one item.",
        )

    def read(
        self,
        mode: Mode = "auto",
        query: str | tuple[str, ...] = "",
        limit: int | None = None,
        region: Region | None = None,
        *,
        compact: bool = False,
        positions: bool = False,
    ) -> tuple[Observation, str]:
        obs, text = self._read(mode, query, limit, region, compact=compact, positions=positions)
        if (obs.elements or obs.targets) and not obs.truncated:
            # Keep just a local fingerprint. A new ref number is not new evidence.
            key = hash(
                (
                    tuple(
                        (e.role, e.name, tuple(e.aliases), e.value, e.bounds, e.enabled, e.focused)
                        for e in obs.elements
                    ),
                    tuple((t.label, t.source, t.center) for t in obs.targets),
                )
            )
            if self._last_evidence == key:
                text += "\nSame labels, positions and states. 新编号有效，重复观察没有获得新线索。"
                available = [e.id for e in obs.elements if e.enabled and e.actions]
                if available:
                    text += " 可用控件 " + ", ".join(available[:6])
                    text += "。若还缺信息，结合目标判断能否从相关入口安全展开下一层。"
            self._last_evidence = key
        else:
            self._last_evidence = None
        return obs, text

    def _read(self, mode, query, limit, region, *, compact, positions=False):
        if region is not None and (len(region) != 4 or min(region[2:]) <= 0):
            raise ValueError("region must be [x, y, positive width, positive height]")
        if limit is None:
            limit = min(self.max_items, 12) if mode == "both" else self.max_items
        if not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        if mode == "both":
            return self._both(query, limit, region, compact)
        # Multiple fragments are for explicit discovery only. Action targets
        # and postcondition checks still use one literal string.
        if isinstance(query, tuple):
            terms = tuple(dict.fromkeys(fold(term) for term in query if fold(term)))
            if not 1 <= len(terms) <= 16:
                raise ValueError("Use 1..16 search fragments")
            query = "|".join(query)
        else:
            terms = (fold(query),)
        needle = fold(query)
        missed_labels = []
        self._before = None
        if mode == "cursor":
            self.backend.check_foreground()
            return Observation(source="visual"), f"cursor @ {self.backend.position()}"
        if mode in ("auto", "tree"):
            obs = self.backend.observe()
            self._sync_window()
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
                items = _rank_tree(items, terms)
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
                    # A deep document often follows many empty toolbar placeholders.
                    # Surface its controls before shell chrome when space is limited.
                    body = set()
                    for element in obs.elements:
                        if (
                            element.role in {"DocumentControl", "AXWebArea"}
                            or element.parent_id in body
                        ):
                            body.add(element.id)
                    items.sort(
                        key=lambda el: (
                            not el.focused,
                            not bool(el.name or el.aliases or el.value),
                            el.id not in body,
                            not bool(el.actions),
                            not el.enabled,
                        )
                    )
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
        self._sync_window()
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

            def match_score(hit):
                return min(rank(hit["text"], term) for term in terms)

            hits = [h for h in labels if match_score(h) < 2]
            if (
                not hits
                and len(terms) == 1
                and (not labels or getattr(self.ocr, "using_native", False))
            ):
                # Keep the existing native-to-bundled fallback on a miss.
                original = "".join(query.casefold().split())
                more = self.ocr.search(image, origin, original)
                hits = [h for h in more if rank(h["text"], needle) < 2]
            hits.sort(key=match_score)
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
            lines.append(
                "Repeated labels. Compare positions and neighboring context before selecting."
            )
        text = f"OCR {len(visual.targets)}/{len(hits)} (screen centers)\n" + "\n".join(lines)
        if not hits and needle:
            missed_labels.extend(h["text"] for h in labels)
            text += _hints(needle, missed_labels, limit)
        return visual, text
