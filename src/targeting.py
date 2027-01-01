"""Closed-loop pointing. Only the final, verified landing may cause a click."""

from __future__ import annotations

from math import dist

from .execution import TargetUnavailable
from .models import Action, Observation, Target
from .pointer_guard import PointerGuard, pointer_identity
from .visual import TemplateLocator


def _norm(label):
    return "".join(label.casefold().split())


def target_at(action: Action, obs: Observation) -> Target | None:
    if action.kind not in ("click", "move"):
        return None
    point = action.x, action.y
    if action.element_id:
        el = next((el for el in obs.elements if el.id == action.element_id), None)
        if el is None or not el.enabled:
            return None
        return Target(source="control", label=el.name, element_id=el.id, center=point)
    label = _norm(action.target or "")
    for target in sorted(obs.targets, key=lambda t: dist(t.center, point)):
        if dist(target.center, point) <= 6 and (not label or label == _norm(target.label)):
            return target
    # A text child may sit inside a button. Prefer the smallest actionable
    # named control containing the point, not a window-sized document.
    matches = []
    for el in obs.elements:
        x, y, w, h = el.bounds
        if (
            el.actions
            and el.name
            and el.role not in ("DocumentControl", "TextControl")
            and x <= point[0] < x + w
            and y <= point[1] < y + h
            and (not label or _norm(el.name) == label)
        ):
            matches.append((w * h, el))
    if matches:
        el = min(matches, key=lambda pair: pair[0])[1]
        return Target(source="control", label=el.name, center=point, element_id=el.id)
    if label:
        return Target(source="ocr", label=action.target, center=point)
    return None


def _visual_point(view, target):
    if not view.enabled:
        raise RuntimeError("Visual target verification is disabled")
    cx, cy = target.center
    # A stable local search area prevents a jump across the desktop to a
    # second unrelated label. Respect any region supplied by the caller.
    left, top, right, bottom = cx - 300, cy - 150, cx + 300, cy + 150
    if target.region:
        x, y, w, h = target.region
        left, top = max(left, x), max(top, y)
        right, bottom = min(right, x + w), min(bottom, y + h)
    image, origin = view.backend.capture((left, top, right - left, bottom - top))
    if target.source == "icon":
        path = view._icon_path(target.label)
        point = TemplateLocator().find(image, path) if path else None
        if not point:
            raise TargetUnavailable("Icon lost or ambiguous. Inspect the current UI.")
        return point[0] + origin[0], point[1] + origin[1]
    label = _norm(target.label)
    hits = [h["center"] for h in view.ocr.search(image, origin, label) if _norm(h["text"]) == label]
    if len(hits) != 1:
        raise TargetUnavailable(
            "Text target lost or ambiguous. Check context or use another visible control."
        )
    return hits[0]


def _click_target(identity):
    """Ignore keyboard focus gained on the first click, retaining window and hit identity."""
    if isinstance(identity, dict):
        return {k: v for k, v in identity.items() if k != "focus"}
    if isinstance(identity, tuple) and len(identity) == 4:
        point, native, hit, _focus = identity
        # Windows also stores hwndFocus in _gui_focus. Keep capture, menus and flags.
        if isinstance(native, tuple) and len(native) == 12:
            gui = native[-1]
            if isinstance(gui, tuple) and len(gui) == 5:
                native = (*native[:-1], gui[1:])
        return point, native, hit
    return identity


def check_repeat_target(previous, current, completed: int) -> None:
    """The first press may grant focus. Further presses must keep that focus."""
    if completed == 1:
        previous, current = _click_target(previous), _click_target(current)
    if current != previous:
        raise RuntimeError("Partial gesture. Target changed. Do not replay.")


def point_and_verify(
    view,
    point,
    target,
    *,
    click,
    wait,
    overlay=None,
    gesture=None,
    pointer_guard: PointerGuard | None = None,
    before_press=None,
) -> str:
    """Re-read the live target after hover. Never retry the actual click."""
    backend = view.backend
    seen = set()
    anchor = pointer_guard.point if click and pointer_guard is not None else None

    def _components(identity):
        # Real backends return (point, native, hit, focus); test doubles
        # may return {"window", "hit", "focus"}. Normalize to (native, hit, focus).
        if isinstance(identity, dict):
            return identity.get("window"), identity.get("hit"), identity.get("focus")
        if isinstance(identity, tuple) and len(identity) == 4:
            return identity[1], identity[2], identity[3]
        # Custom backends may expose only an opaque identity. Fail closed on change.
        return identity, None, None

    def verify_landing(landing, identity, *, tolerate_hit=False):
        current = pointer_identity(backend, landing)
        if tolerate_hit and identity is not None and current is not None:
            # The target may legitimately have moved during the re-read;
            # only the hit control is expected to differ. Window, native
            # hit test and keyboard focus must still be unchanged.
            native, _, focus = _components(identity)
            cur_native, _, cur_focus = _components(current)
            if native != cur_native or focus != cur_focus:
                raise RuntimeError("Window or focus changed during verification. No click.")
        elif identity != current:
            raise RuntimeError("Window, focus or hit target changed during verification. No click.")
        wait(0)
        if backend.position() != landing:
            raise RuntimeError("Pointer moved during verification. Stopped without clicking.")
        return current

    previous = None
    for attempt in range(1, 4):
        wait(0)  # recheck stop even when no overlay is configured
        if point in seen:
            raise TargetUnavailable("Pointer corrections oscillated. No click. Check the layout.")
        seen.add(point)
        if overlay and previous is not None:
            overlay.banner("正在使用电脑  ·  校准")
            overlay.cursor(*point)
            wait(0.16)
            verify_landing(*previous)
        if hasattr(backend, "check_foreground"):
            backend.check_foreground()
        # A verified hover already here must not be re-created by moving
        # the pointer back after the model has finished deliberating.
        if point != anchor:
            backend.move_to(*point)
            wait(0.085)
        identity = pointer_identity(backend, point)
        if backend.position() != point:
            raise RuntimeError("Pointer moved externally. Stopped without clicking.")
        expected = point
        if target and target.source == "frame":
            # Only an in-process, single-use target issued by the frame guard.
            # Never redirect the model's point to nearby OCR text.
            target.verify(backend, point)
        elif target:
            expected = (
                backend.control_point(target.element_id, point)
                if target.source == "control"
                else _visual_point(view, target)
            )
        correction = (
            target
            and expected != point
            and (target.source == "control" or dist(expected, point) > 3)
        )
        wait(0)
        if anchor == point:
            pointer_guard.check(backend)
        if not click and not correction and pointer_guard is not None:
            # Pin our corrected destination, never the observed cursor.
            pointer_guard.arm(backend, point)
        if correction:
            # A verified relocation may change the hit object just once. Pin the
            # post-lookup identity so a further swap during the overlay cancels it.
            previous = point, verify_landing(point, identity, tolerate_hit=True)
            anchor = None
            point = expected
            continue
        verify_landing(point, identity)
        if click:
            if before_press is not None:
                before_press()
            if gesture in ("right", "middle"):
                backend.click_current(gesture)
            else:
                count = {"double": 2, "triple": 3}.get(gesture, 1)
                for index in range(count):
                    if index:
                        wait(0.055)
                        # pointer_identity also rechecks the foreground and occlusion.
                        current = pointer_identity(backend, point)
                        check_repeat_target(identity, current, index)
                        identity = current
                        wait(0)
                        if backend.position() != point:
                            raise RuntimeError("Partial gesture. Pointer moved. Do not replay.")
                    backend.click_current()
            if overlay:
                overlay.ripple(*point)
        method = target.source if target else "position only"
        return f"{method} @ {point}, {attempt} attempt(s)"
    raise TargetUnavailable("Target still moving after 3 attempts. No click. Observe again.")
