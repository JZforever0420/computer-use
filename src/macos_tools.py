"""Guarded window selection, foreground vision and permission requests on macOS."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
from hashlib import blake2s
from typing import Literal

from mcp.server.fastmcp import Image
from pydantic import StrictBool

from .backends.macos import WindowBindingLost
from .execution import TargetUnavailable
from .models import Action, Observation
from .pointer_guard import _appearance_matches, _changed_part, _patch, pointer_identity
from .perception import compact_tree, merge_button_labels
from .vision_frames import VisionFrames, check_window

Permission = Literal["accessibility", "screen_recording", "input_monitoring"]


def _icon_rows(image):
    """Estimate centers of aligned icon rows, in the *returned* image only.

    Include monochrome outlines that a saturation-based grid will miss. Never
    snap coordinates, infer semantics or decide what is safe to click here.
    """
    import cv2
    import numpy as np
    from statistics import median

    if min(image.size) < 48:
        return ""
    gray = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY)
    # Detect both ink on light panels and outlines on dark panels.
    rows = []
    for mode in (cv2.THRESH_BINARY_INV, cv2.THRESH_BINARY):
        _, mask = cv2.threshold(gray, 146, 255, mode)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        points = sorted(
            (y + h // 2, x + w // 2) for x, y, w, h in map(cv2.boundingRect, contours)
            if 13 <= w <= 56 and 10 <= h <= 56 and max(w, h) <= 3 * min(w, h)
        )
        if len(points) > 1500:
            continue
        bands = []
        for y, x in points:
            if not bands or y - bands[-1][0][0] > 3:
                bands.append([])
            bands[-1].append((y, x))
        for band in bands:
            line = []
            for y, x in sorted(band, key=lambda p: p[1]):
                if line and x - line[-1][1] > 88:
                    line = []
                line.append((y, x))
                if len(line) == 3:
                    rows.append(line)
    # Reject isolated text or toolbar fragments. Require repeated alignment
    # with two nearby rows and report only measured centers (no extrapolation).
    if len(rows) > 150:
        return ""
    rows = sorted((round(median(y for y, _ in row)), [x for _, x in row[:14]]) for row in rows)
    hints = []
    for y, xs in rows:
        aligned = sum(
            sum(any(abs(x - u) <= 3 for u in other) for x in xs) >= 3
            for v, other in rows if 12 <= abs(v - y) <= 132
        )
        if aligned >= 2:
            hints.append(f"y={y} x=" + ",".join(map(str, xs)))
            if len(hints) == 20:
                break
    if not hints:
        return ""
    return ("Possible icon centers in THIS image, by row (some missing). "
            "Check visually. Use [x,y] directly without scaling.\n" + "\n".join(hints))


def _visual_hints(image):
    """Give the caller geometry for light fills and closed outlines, never labels."""
    import cv2
    import numpy as np

    icons = _icon_rows(image)
    if min(image.size) < 48:
        return icons
    rgb = np.asarray(image)
    # A saturation threshold alone misses pale flowchart nodes. Also look for
    # closed, unfilled shapes. Skip very busy photographs and clipped panels.
    r, g, b = cv2.split(rgb)
    spread = cv2.max(cv2.max(r, g), b) - cv2.min(cv2.min(r, g), b)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    boxes = []
    for mask in (cv2.compare(spread, 18, cv2.CMP_GE), cv2.compare(gray, 150, cv2.CMP_LT)):
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if len(contours) > 5000:
            continue
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            if (min(w, h) < 22 or max(w, h) < 42 or max(w, h) > 9 * min(w, h)
                    or w * h > image.width * image.height / 3
                    or not (0 < x < image.width - w and 0 < y < image.height - h)
                    or cv2.contourArea(contour) < w * h * 0.4):
                continue
            if not any(abs(x - u) + abs(y - v) + abs(w - a) + abs(h - b) < 12
                       for u, v, a, b in boxes):
                boxes.append((x, y, w, h))
            if len(boxes) > 18:
                return icons
    if not boxes:
        return icons
    geometry = "Possible shapes or panels in THIS image. Check visually. Center [x,y], bounds L,T,R,B:"
    for x, y, w, h in sorted(boxes, key=lambda z: (z[1], z[0])):
        geometry += f"\n[{x+w//2},{y+h//2}] {x},{y},{x+w-1},{y+h-1}"
    return "\n".join(filter(None, (icons, geometry)))


def _tiles(image, near=None):
    # Hash small tiles at the original logical resolution. Store neither a screenshot
    # nor a guess about what anything means. Recheck the area around the chosen pixel.
    w, h = image.size
    if near is None:
        xs, ys = range(0, w, 32), range(0, h, 32)
    else:
        x, y = near
        xs = range(max(0, (x - 16) // 32 * 32), min(w, x + 17), 32)
        ys = range(max(0, (y - 16) // 32 * 32), min(h, y + 17), 32)
    return {
        (x, y): blake2s(
            image.crop((x, y, min(w, x + 32), min(h, y + 32))).tobytes(), digest_size=16
        ).digest()
        for y in ys for x in xs
    }


def focus_before_read(backend):
    """Pin focus across an optional observation without granting any input."""
    if hasattr(backend, "observe_focus"):
        try:
            return backend.focus_token()
        except InterruptedError:
            raise
        except Exception:
            pass
    return None


class _MacFrames(VisionFrames):
    # A canvas can expose identical AX focus and style controls for a node
    # and its connector. A successful click proves neither selection.
    pending_click = None
    automatic_frame = ""
    frame_focus = None

    def clear(self):
        super().clear()
        self.frame_focus = None

    def focus_feedback(self, agent, expected, observe_focus):
        # Cropping must not silently read controls outside the requested area.
        if observe_focus and expected is not None:
            state = self._current(agent.backend, self.last_id)
            if (isinstance(state.identity, tuple) and len(state.identity) == 2
                    and state.identity[1] == state.bounds):
                if agent.backend.focus_token() != expected:
                    raise WindowBindingLost("Focus changed during capture.")
                evidence = observe_focus(agent, expected)
                if agent.backend.focus_token() != expected:
                    raise WindowBindingLost("Focus changed after capture.")
                # Only a full-window frame with an actual focus observation
                # can be used to prepare multiple inputs.
                self.frame_focus = state.id, expected
                return evidence
        return "Use observe(mode='tree') to verify focus before keys or typing."

    def after_input(self, action, target):
        if action.kind == "click" and target is not None:
            self.pending_click = (target.window, target.center)
        elif action.kind not in ("move", "wait", "scroll"):
            self.pending_click = None

    def check_deletion(self, backend, action, *, confirmed_frame=""):
        if not self.pending_click or action.kind != "key":
            return
        if not any(k.lower() in ("delete", "del", "backspace") for k in action.keys):
            return
        identity, point = self.pending_click
        message = (
            "No key sent. A style panel does not prove which object is selected. "
            "Use vision to inspect the selection around the last click, then "
            "observe(mode='tree') for focus. Reconsider before deleting."
        )
        try:
            state = self._current(backend, self.last_id)
            # Auto-returned images need an explicit acknowledgement by the
            # caller. A fresh standalone vision is still valid as before.
            if self.automatic_frame == state.id and confirmed_frame != state.id:
                raise TargetUnavailable(message)
            left, top, w, h = state.bounds
            x, y = point[0] - left, point[1] - top
            if (identity != state.identity or not state.tiles
                    or min(*state.size, w, h) < 32 or not (0 <= x < w and 0 <= y < h)):
                raise TargetUnavailable(message)
            hit = pointer_identity(backend, point)
            image, origin = backend.capture(state.bounds)
            check_window(backend, identity)
            if ((*origin, *image.size) != state.bounds
                    or hit != pointer_identity(backend, point)):
                raise TargetUnavailable(message)
            local = _tiles(image, (x, y))
            if not local or any(state.tiles.get(k) != digest for k, digest in local.items()):
                raise TargetUnavailable(message)
        except (RuntimeError, OSError, ValueError) as exc:
            raise TargetUnavailable(message) from exc


@dataclass(frozen=True, repr=False)
class _FramePoint:
    label: str
    center: tuple
    window: object
    identity: object
    patch: object
    labels: tuple
    destination: _FramePoint | None = None
    endpoint: str = "Target"
    source = "frame"

    def verify(self, backend, point, *, wait=None):
        check_window(backend, self.window)
        # Like frame_action, prime AX after switching between distant endpoints.
        # Neither a changed label nor a different hit can replace the original.
        if wait is not None:
            if backend.point_labels(point) != self.labels:
                raise TargetUnavailable(f"{self.endpoint} control labels changed during hover. No press.")
            wait(0.04)
            check_window(backend, self.window)
        reason = None
        if point != self.center:
            reason = "coordinates"
        elif (current := pointer_identity(backend, point)) != self.identity:
            reason = _changed_part(self.identity, current)
        elif backend.point_labels(point) != self.labels:
            reason = "control labels"
        elif not _appearance_matches(self.patch, _patch(backend, point)):
            reason = "appearance"
        if reason:
            raise TargetUnavailable(f"{self.endpoint} {reason} changed during hover. No press.")

    def check_hover_view(self, backend, cursor=None):
        """Check both endpoints. A pre-motion refusal keeps the original pointer."""
        expected = self.center if cursor is None else cursor
        if self.destination is None or backend.position() != expected:
            raise TargetUnavailable("Pointer moved before feedback.")
        for item in (self, self.destination):
            # pointer_identity checks occlusion. A changed hit within the same
            # focused canvas is precisely what the model needs to see.
            now = pointer_identity(backend, item.center)
            if (not isinstance(now, dict) or not isinstance(item.identity, dict)
                    or now.get("hit") is None
                    or any(k not in now or k not in item.identity or now[k] != item.identity[k]
                           for k in ("window", "focus"))):
                raise TargetUnavailable("Window or focus changed before feedback.")
        if backend.position() != expected:
            raise TargetUnavailable("Pointer moved during feedback.")


class DragImageChanged(TargetUnavailable):
    """Both endpoints are pinned, but the pixels changed before any motion."""

    def __init__(self, reason, start, cursor):
        super().__init__(reason)
        self.start = start
        self.cursor = cursor


def frame_action(agent, frames, frame, point, kind, description, end_point=None, amount=0):
    """Verify one click, move, scroll or same-frame drag. Do not infer coordinates using OCR."""
    backend = agent.backend
    if kind not in ("move", "click", "drag", "scroll") or not description.strip():
        raise ValueError("Provide click, move, scroll or drag and describe the visible target.")
    if (kind == "scroll") != bool(amount):
        raise ValueError("Use a nonzero amount only for scroll.")
    if (end_point is not None) != (kind == "drag"):
        raise ValueError("Provide end_point only for a drag, in the same frame.")
    state = frames._current(backend, frame)
    raw = [point, end_point] if kind == "drag" else [point]
    centers = frames.map_points(backend, frame, raw)
    if len(set(centers)) != len(raw):
        raise ValueError("Choose two distinct points for a drag.")
    targets = []
    if kind == "drag":
        focus = getattr(backend, "focus_token", lambda: None)
        original_focus, cursor = focus(), backend.position()
    for i, center in enumerate(centers):
        endpoint = ("Drag start", "Drag destination")[i] if kind == "drag" else "Target"
        if kind == "drag":
            # Switching between nearby points in an Electron canvas can briefly
            # return the previous AX group. First query each point for its labels,
            # then let accessibility update before collecting the identity to pin.
            check_window(backend, state.identity)
            initial_labels = backend.point_labels(center)
            agent._wait(0.04)
        identity = pointer_identity(backend, center)
        # A harmless description must not obscure a dangerous native label at either end.
        labels = backend.point_labels(center)
        if kind == "drag":
            if labels != initial_labels:
                raise TargetUnavailable(f"{endpoint} labels changed during lookup.")
            if backend.position() != cursor or focus() != original_focus:
                raise TargetUnavailable("Pointer or focus changed during drag lookup.")
        patch = _patch(backend, center)
        if patch is None or not state.tiles:
            raise TargetUnavailable("Cannot verify this image point.")
        targets.append(_FramePoint(" ".join(labels), center, state.identity, identity,
                                   patch, labels, endpoint=endpoint))
    image, origin = backend.capture(state.bounds)
    check_window(backend, state.identity)
    if (*origin, *image.size) != state.bounds:
        raise TargetUnavailable("Frame geometry changed.")
    changed = None
    for item in targets:
        x, y = item.center
        current = _tiles(image, (x - origin[0], y - origin[1]))
        if not current:
            raise TargetUnavailable("No image evidence at target.")
        if any(state.tiles.get(k) != v for k, v in current.items()):
            changed = f"{item.endpoint} changed since the image."
            if kind != "drag":
                raise TargetUnavailable(changed)
        if pointer_identity(backend, item.center) != item.identity:
            raise TargetUnavailable(f"{item.endpoint} identity changed before motion.")
    frames._current(backend, frame)
    if kind == "drag" and (backend.position() != cursor or focus() != original_focus):
        raise TargetUnavailable("Pointer or focus changed during drag lookup.")
    label = " ".join([description, *(item.label for item in targets)]).strip()
    start = replace(targets[0], label=label, destination=targets[1] if kind == "drag" else None)
    if changed:
        raise DragImageChanged(changed, start, cursor)
    return Action(kind=kind, x=start.center[0], y=start.center[1], amount=amount), start


_SINGLE_STEP_LABELS = {
    "save", "submit", "confirm", "replace", "ok", "apply", "sign in",
    "保存", "存储", "提交", "确认", "确定", "替换", "应用", "登录",
}


class FrameBatch:
    """One immutable frame for independent targets. Never rebase coordinates on a new view."""

    def __init__(self, agent, frames, frame, window, enabled):
        from copy import copy

        self.agent, self.backend = agent, agent.backend
        self.window, self.enabled = window, enabled
        self.state = frames._current(self.backend, frame)
        if not frames.frame_focus or frames.frame_focus[0] != frame:
            raise TargetUnavailable("Use a full-window vision with stable focus for a batch.")
        self.focus = frames.frame_focus[1]
        self.backend.require_key_focus()
        self.cursor = self.backend.position()
        # Consume the public token once. Only this invocation can keep comparing
        # against its original tiles and deadline, even between input events.
        self.source = copy(frames)
        frames.clear()
        self.guard()

    def guard(self):
        self.agent._wait(0)
        if not self.enabled():
            raise TargetUnavailable("Vision disabled.")
        self.source._current(self.backend, self.state.id)
        self.backend.check_batch_window()
        if self.window and not self.backend.window_matches(self.window):
            raise TargetUnavailable("Window title changed.")
        if self.focus is None or self.backend.focus_token() != self.focus:
            raise TargetUnavailable("Focus changed.")
        if self.backend.position() != self.cursor:
            raise InterruptedError("Pointer moved between steps.")

    def plan(self, steps):
        """Resolve all targets and assess both native labels and descriptions up front."""
        from .safety import RiskLevel, SafetyPolicy
        from .skill import is_ref

        plan = []
        used = set()
        policy = SafetyPolicy()  # Sensitive actions are always single-step, even with policy off.
        for i, step in enumerate(steps, 1):
            self.guard()
            if is_ref(step.target.strip()):
                raise TargetUnavailable(f"Step {i} needs a description, not a control ref.")
            action, start = frame_action(
                self.agent, self.source, self.state.id, step.point, step.kind,
                step.target, step.end_point,
            )
            end = start.destination or start
            if action.kind == "drag" and max(abs(a - b) for a, b in zip(start.center, end.center)) < 6:
                raise TargetUnavailable(f"Drag {i} too short.")
            # Repeated palette sources are fine. No clicks on a prior landing
            # and no chained drags of an object that did not exist in the frame.
            if any(max(abs(a - b) for a, b in zip(point, old)) < 6
                   for point in (start.center, end.center) for old in used):
                raise TargetUnavailable(f"Overlapping steps at {i}. Inspect the first result separately.")
            used.add(end.center)
            labels = (step.target, *start.labels, *(end.labels if start.destination else ()))
            if (any(x.strip().casefold().rstrip("….") in _SINGLE_STEP_LABELS for x in labels)
                    or policy.assess(action, element_name=start.label).level == RiskLevel.HIGH
                    or self.agent.safety.assess(action, element_name=start.label).level == RiskLevel.HIGH):
                raise PermissionError(f"Sensitive step {i}. Never batch a sensitive operation.")
            plan.append((action, start))
        self.guard()
        return plan

    def _changed(self, targets):
        """Compare the exact same unscaled tiles as an individual frame action."""
        image, origin = self.backend.capture(self.state.bounds)
        self.guard()
        if (*origin, *image.size) != self.state.bounds:
            raise TargetUnavailable("Frame geometry changed.")
        for item in targets:
            x, y = item.center
            current = _tiles(image, (x - origin[0], y - origin[1]))
            if not current or not self.state.tiles:
                raise TargetUnavailable("Cannot verify the requested point.")
            if any(self.state.tiles.get(k) != value for k, value in current.items()):
                return True
        return False

    def before_motion(self, start):
        self.guard()
        targets = (start, start.destination) if start.destination else (start,)
        if self._changed(targets):
            raise TargetUnavailable("A planned point changed since the original image.")
        for item in targets:
            item.verify(self.backend, item.center, wait=self.agent._wait if start.destination else None)
        self.guard()
        # Once movement is authorized, the expected hover position changes.
        # A refusal at that exact position is a replan, not user takeover.
        self.cursor = start.center

    def after_input(self, start):
        end = start.destination or start
        self.cursor = end.center
        self.agent._wait(0.60 if start.destination else 0.16)
        self.guard()
        pointer_identity(self.backend, end.center)
        # A change is evidence of activity only. The caller still judges the
        # result. With no evidence, do not send the remaining actions.
        if not self._changed((end,)):
            raise TargetUnavailable("No visible change at the landing. Inspect the result.")
        self.guard()


def with_progress(backend, result):
    """Do not read a different field or include the contents of a draft in a hint."""
    if hasattr(backend, "recovery_hint"):
        try:
            hint = backend.recovery_hint()
        except (OSError, RuntimeError, ValueError, LookupError):
            hint = "READBACK: unavailable. Inspect the original field. Do not replay."
        if isinstance(hint, str) and hint:
            return result + "\n" + hint
    return result


def permissions(backend):
    from Quartz import CGPreflightListenEventAccess

    return {**backend.permissions(), "input_monitoring": bool(CGPreflightListenEventAccess())}


def _prompt(permission: Permission):
    import ApplicationServices as services

    if permission == "accessibility":
        services.AXIsProcessTrustedWithOptions({services.kAXTrustedCheckOptionPrompt: True})
    elif permission == "screen_recording":
        services.CGRequestScreenCaptureAccess()
    elif permission == "input_monitoring":
        services.CGRequestListenEventAccess()
    else:
        raise ValueError("Unknown macOS permission")


def check_button_name(action, snapshot, control_name=""):
    """A correct AX hit cannot tell that the model copied an adjacent button's ref."""
    buttons = [
        e for e in snapshot.elements
        if e.enabled and e.role in ("AXButton", "AXCheckBox", "AXRadioButton")
    ]
    chosen = next((e for e in buttons if e.id == action.element_id), None)
    if action.kind != "invoke_element" or chosen is None:
        if control_name:
            raise TargetUnavailable("control_name requires a current native button ref.")
        return

    def canonical(label):
        return " ".join(label.split()).casefold()

    names = {canonical(s) for s in (chosen.name, *chosen.aliases) if s.strip()}
    if control_name:
        if canonical(control_name) not in names:
            raise TargetUnavailable("The button ref and control_name disagree. No press.")
        return
    # Only require a second selector where it distinguishes the alternatives.
    if names and any(
        el.id != chosen.id and canonical(el.name) and canonical(el.name) not in names
        for el in buttons
    ):
        raise TargetUnavailable(
            "Several named buttons. Use the intended exact name as target or supply "
            "the intended control_name with its current ref. No press."
        )


def bind_action(backend, action, snapshot, *, legacy=False):
    """Resolve implicit input and legacy calls against the current observation, too."""
    if action.kind == "type":
        fields = [
            el for el in snapshot.elements if el.enabled and el.focused
            and el.role in {"AXTextField", "AXTextArea", "AXComboBox"}
        ]
        if (len(fields) != 1 or action.element_id not in (None, fields[0].id)
                or (legacy and action.target not in (None, "", fields[0].id))):
            raise TargetUnavailable("Need one current, focused input field. No text sent.")
        return action.model_copy(update={"element_id": fields[0].id})
    if action.kind == "key" and hasattr(backend, "require_key_focus"):
        backend.require_key_focus()
    if legacy and action.kind in {"click", "move", "scroll"}:
        hits = [e for e in snapshot.elements if e.enabled and e.id == action.element_id]
        if len(hits) == 1:
            x, y, w, h = hits[0].bounds
            if min(w, h) > 0 and (x + w // 2, y + h // 2) == (action.x, action.y):
                return action
        matches = [t for t in snapshot.targets if t.center == (action.x, action.y)
                   and t.label == action.target and not action.element_id]
        if len(matches) != 1:
            raise TargetUnavailable("Unverified coordinates. Choose a fresh observed target.")
    return action


def refresh_controls(agent, window):
    """One read-only refresh. Never follow focus into a different window or echo values."""
    backend = agent.backend
    if window.strip() and not backend.window_matches(window.strip()):
        raise TargetUnavailable("Different window.")
    elements = merge_button_labels(backend.snapshot(same_window=True))
    agent._wait(0)
    if window.strip() and not backend.window_matches(window.strip()):
        raise TargetUnavailable("Window changed during refresh.")
    candidates = [el for el in elements if el.actions or el.focused]
    candidates.sort(key=lambda e: (not e.focused, not e.enabled))
    # Assess risk with complete labels, including text beyond the display limit.
    current = [el.model_copy(update={"value": ""}) for el in candidates[:12]]
    shown = [
        el.model_copy(update={"name": " ".join(el.name.split())[:80]}) for el in current
    ]
    return Observation(elements=current, truncated=len(candidates) > 12), compact_tree(
        shown, positions=True
    )


def register(
    mcp, get_agent, reset_snapshot, config, *, arm=None, disarm=None, reading=None, finish=None,
    observe_focus=None,
):
    frames = _MacFrames(fingerprint=_tiles, image_hint=_visual_hints)

    @mcp.tool()
    def switch_app(
        bundle_id: str, title: str = "", launch: StrictBool = False,
        position: Literal["left", "right", "center", "restore"] | None = None,
    ) -> str:
        """打开、启动或切换 Mac 应用。Open an installed Mac app by exact bundle ID.
        Unknown ID? For a running app, pass its exact display name as bundle_id
        without launch to find the ID. Include a known filename as title to get
        a matching full title. Check the hint before selecting. No shell needed.
        To open TextEdit from a cold start use bundle_id="com.apple.TextEdit", launch=true.
        Only set launch=true when asked to open the app. Reuse a running instance.
        Default is switch only. Omit title for a new window with an unknown name.
        Otherwise use its exact full title if known or if there are several windows.
        Reselecting without a title or with the same title restores the original
        window identity. Never release to bypass a failed recovery.
        No file paths, URLs, commands, typing or screen capture. Verify the
        returned focus or observe if insufficient. Use the title on the first lookup.
        Optional position moves only the already selected front window within its
        current display. left, right or center preserve size. restore moves it
        back. This cannot launch an app or manipulate other windows.
        A failed switch blocks other windows. At task end, call switch_app
        with bundle_id="" alone to release all selections and end the indicator.
        """
        agent = get_agent()
        if reason := agent._stop_reason():
            return f"STOPPED: {reason}. Wait for the user's instruction."
        if position and (launch or not bundle_id.strip()):
            return "NOT EXECUTED: position requires a selected app and cannot be combined with launch."
        if not bundle_id and (title or launch):
            return 'NOT EXECUTED: use bundle_id="" alone to finish.'
        frames.clear()
        agent.pointer_guard.clear()
        agent.view.reset_window()
        # A move needs the previous focus token and binding intact until checked.
        if not position:
            reset_snapshot()
            agent.backend.begin_switch()
        try:
            if arm and bundle_id:
                arm(agent)
            if not bundle_id:
                frames.pending_click = None
                return agent.backend.switch_app("", "")
            if agent.overlay:
                agent.overlay.activity("调整窗口" if position else "切换窗口", busy=True)
            if position:
                return agent.backend.reposition(position, bundle_id=bundle_id, title=title)
            options = {"launch": True} if launch else {}
            if observe_focus:
                options["focus_observer"] = lambda field: observe_focus(agent, field, report_empty=True)
            result = agent.backend.switch_app(bundle_id, title, **options)
            return result if launch else with_progress(agent.backend, result)
        except InterruptedError as exc:
            return f"STOPPED: {exc}. Wait for the user's instruction."
        except (TargetUnavailable, WindowBindingLost) as exc:
            return (
                f"NOT READY: {exc} REPLAN: verify the original app and exact window. "
                "Do not repeat a launch or send input to a different window."
            )
        finally:
            if position:
                reset_snapshot()
            if disarm and bundle_id:
                disarm(agent)
            if finish and not bundle_id:
                finish(agent)

    @mcp.tool()
    def request_access(prompt: Permission | None = None) -> dict[str, bool]:
        """Computer Use 权限检查与按需申请。With no arguments only check macOS access.
        After user consent, set prompt to ONE missing permission for the current task:
        accessibility for controls, screen_recording for images/OCR, input_monitoring
        for the stop shortcut. Does not read the screen or approve dialogs. If still
        false, let the user finish in Privacy & Security, reopen Claude and recheck."""
        backend = get_agent().backend
        status = permissions(backend)
        if prompt is None or status[prompt]:
            return status
        # A system prompt can change focus. Do not retain actionable references.
        reset_snapshot()
        frames.clear()
        _prompt(prompt)
        return permissions(backend)

    @mcp.tool(structured_output=False)
    def vision(
        window: str = "",
        region: list[int] | None = None,
        frame: str = "",
        grid: bool = False,
        max_side: int = 1280,
    ):
        """Computer Use 看屏幕、截图、识图、局部放大。Return the visible foreground
        window area to the model. Other windows on top may be visible. Guard with
        a window title fragment. region=[x,y,width,height] in Mac desktop points,
        or supply frame and region in the previous image's pixels to zoom.
        If OCR or the tree misses a visible target, reason over this image.
        Use act(kind="click" or "move", frame=the returned ID, point=[x,y],
        target="visible target description") with this image's pixels.
        For drag, use kind="drag" and add end_point=[x,y] from this same image.
        No full display capture or screenshot file."""
        agent = get_agent()
        agent._wait(0)
        with reading(agent, "查看画面") if reading else nullcontext():
            return capture(agent, window, region, frame, grid, max_side)

    def capture(agent, window, region, frame, grid, max_side):
        if not agent.view.enabled or not config.agent.vision:
            raise ValueError("Image capture disabled")
        backend = agent.backend
        reset_snapshot()
        title = window.strip()
        if title and not backend.window_matches(title):
            frames.clear()
            return ["Window mismatch. No image captured. REPLAN: restore the original window "
                    "with switch_app, then request a fresh image."]
        try:
            if frame:
                if region is None:
                    raise ValueError("Provide a region within the previous frame to zoom.")
                region = frames.map_region(backend, frame, region)
            expected = focus_before_read(backend) if observe_focus and region is None else None
            info, data = frames.capture(
                backend, region=region, grid=grid, max_side=max_side, source_frame=frame or None,
                hints=False,
            )
            focus = frames.focus_feedback(agent, expected, observe_focus)
            frames._current(backend, frames.last_id)
            if title and not backend.window_matches(title):
                raise WindowBindingLost("Window changed. Image discarded.")
            agent._wait(0)
        except InterruptedError:
            reset_snapshot()
            frames.clear()
            return ["STOPPED: wait for user instruction."]
        except (RuntimeError, ValueError, OSError, ImportError) as exc:
            reset_snapshot()
            frames.clear()
            return [f"No image returned ({type(exc).__name__}). REPLAN: verify the original "
                    "window with switch_app and observe(mode='tree'). For a stale frame "
                    "or grid failure call vision again without frame or grid."]
        info += ("\nUse your own judgment. For a visible target missed by local tools, "
                 "act with this frame, image point=[x,y] and target description. "
                 "For 2-6 independent visible drags or clicks on a stable full window, prefer "
                 "one act(kind='batch', frame=..., steps=[{kind,point,target,end_point for drag}, ...]). "
                 "Otherwise use a single move, click, scroll (amount) or drag (end_point=[x,y]). "
                 "For small targets try grid=true. Prefer next_frame=true to inspect the result "
                 "without a separate vision call.\n" + focus)
        if frames.pending_click:
            info += (" Before deleting a clicked object, verify its selection handles in this "
                     "image and confirm the intended focus.")
        return [info, Image(data=data, format="png")]

    return frames
