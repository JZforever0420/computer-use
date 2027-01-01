"""Single-use Windows image actions. Only geometry and local checksums outlive a capture."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import dist
from zlib import crc32

import numpy as np
from mcp.server.fastmcp import Image

from .models import Action, Element
from .pointer_guard import _appearance_matches, _Patch, pointer_identity
from .safety import RiskLevel, SafetyPolicy
from .skill import is_ref
from .vision_frames import VisionFrames, check_window

_TILE = 32


def _tiles(image):
    # Native pixels, before downscaling, grid lines or annotations.
    rgb = np.asarray(image.convert("RGB"))
    h, w = rgb.shape[:2]
    block = _TILE
    padded = np.pad(rgb, ((0, -h % block), (0, -w % block), (0, 0)))
    rows, cols = padded.shape[0] // block, padded.shape[1] // block
    patches = padded.reshape(rows, block, cols, block, 3).transpose(0, 2, 1, 3, 4)
    contiguous = patches.reshape(rows * cols, -1)
    return {(i % cols, i // cols): crc32(patch) for i, patch in enumerate(contiguous)}


def _focus(b):
    return b.focus_token() if hasattr(b, "focus_token") else None


@dataclass(frozen=True)
class Evidence:
    state: object
    full: bool
    focus: object
    field: Element | None = None

    def guard(self, b, window="", *, keyboard=False):
        check_window(b, self.state.identity)
        if window and not b.window_matches(window):
            raise RuntimeError("Original window changed")
        if keyboard and (self.focus is None or _focus(b) != self.focus):
            raise RuntimeError("Keyboard focus changed or unavailable")


class WindowsFrames(VisionFrames):
    def __init__(self, **options):
        super().__init__(fingerprint=_tiles, **options)
        self.evidence = None

    def clear(self):
        super().clear()
        self.evidence = None

    def capture(self, backend, **options):
        full = not options.get("display") and options.get("region") is None
        focus = _focus(backend) if full else None
        info, data = super().capture(backend, **options)
        field = None
        if full and focus is not None and _focus(backend) == focus:
            if hasattr(backend, "focused_edit"):
                try:
                    field = backend.focused_edit(focus)
                except Exception:  # noqa: BLE001 - an optional UIA hint cannot authorize typing
                    focus = None
            if focus is not None and _focus(backend) == focus:
                info += ' Stable focus. For independent visible clicks/drags prefer one act(kind="batch", frame, steps).'
                if field is not None:
                    info += f" Focused {field.role} {field.id} @ {field.bounds} desktop pixels. Verify before type."
            else:
                focus = field = None
        else:
            focus = None
        self._guard(backend, self._frame.identity)
        self.evidence = Evidence(self._frame, full, focus, field)
        return info, data

    def source(self, agent, frame, config, window="", *, keyboard=False):
        if not frame or not agent.view.enabled or not config.agent.vision:
            raise ValueError("A current window frame and enabled vision are required.")
        state = self._current(agent.backend, frame)
        source = self.evidence
        if not source or source.state is not state or state.display:
            raise ValueError("Use a fresh window image, not a display frame.")
        source.guard(agent.backend, window, keyboard=keyboard)
        return source

    def feedback(self, agent, source, window, message, *, delay=0.16, keyboard=False):
        """Never turn a completed input into a retry if its feedback is unavailable."""
        b, state = agent.backend, source.state
        try:
            agent._wait(delay)
            if hasattr(b, "frame_rename") and (renamed := b.frame_rename(state.identity)):
                identity, hint = renamed
                message += " " + hint
                # A key can open a different document in the same window. Only a
                # verified write in the original field permits title-only drift.
                if (
                    not window
                    and keyboard
                    and source.field is not None
                    and "verified by field readback" in message
                    and _focus(b) == source.focus
                ):
                    state = replace(state, identity=identity)
                    source = replace(source, state=state)
            source.guard(b, window, keyboard=keyboard)
            b.check_access("image")
            info, png = self.capture(
                b, region=None if source.full else state.bounds, max_side=max(state.size)
            )
            fresh = self._current(b, self.last_id)
            source.guard(b, window, keyboard=keyboard)
            agent._wait(0)
            if (state.bounds, state.size, state.identity) != (
                fresh.bounds,
                fresh.size,
                fresh.identity,
            ):
                raise RuntimeError("Image area changed")
            return [
                message + "\n" + info + " Inspect this new result directly.",
                Image(data=png, format="png"),
            ]
        except Exception as exc:  # noqa: BLE001 - preserve the action's disposition
            self.clear()
            stopped = isinstance(exc, InterruptedError) or agent._stop_reason()
            status = (
                "STOPPED. Wait for the user." if stopped else "REPLAN. Check the original window."
            )
            return f"{message}\nNo image returned ({type(exc).__name__}). Do not replay. {status}"


def _nearby(state, point):
    left, top, width, height = state.bounds
    x, y = point[0] - left, point[1] - top
    if not 0 <= x < width or not 0 <= y < height or not state.tiles:
        raise ValueError("Point outside original window")
    return {
        (i, j)
        for i in range(max(0, x - 12) // _TILE, min(width - 1, x + 12) // _TILE + 1)
        for j in range(max(0, y - 12) // _TILE, min(height - 1, y + 12) // _TILE + 1)
    }


def _samples(image, state, points):
    # PIL pads out-of-bounds pixels with zeros just like the full-frame pass.
    # Nothing from these transient crops survives the action.
    tiles, patches = {}, {}
    for point in points:
        for i, j in _nearby(state, point):
            box = (i * _TILE, j * _TILE, (i + 1) * _TILE, (j + 1) * _TILE)
            tiles[i, j] = crc32(image.crop(box).convert("RGB").tobytes())
        x, y = point[0] - state.bounds[0], point[1] - state.bounds[1]
        crop = image.crop((x - 32, y - 24, x + 33, y + 25)).convert("RGB")
        patches[point] = _Patch((32, 24), np.asarray(crop))
    return tiles, patches


_SEPARATE = {
    "ok",
    "save",
    "save as",
    "submit",
    "send",
    "delete",
    "replace",
    "confirm",
    "apply",
    "sign in",
    "保存",
    "另存为",
    "提交",
    "发送",
    "删除",
    "替换",
    "确认",
    "确定",
    "应用",
    "登录",
    "关闭",
    "close",
}


def _label(b, point):
    if not hasattr(b, "point_label"):
        return ""
    return b.point_label(point)


def _validate_label(step, labels, batch):
    risk = SafetyPolicy()
    action = Action(kind=step.kind, x=0, y=0, amount=getattr(step, "amount", 0))
    for label in (step.target, *labels):
        if risk.assess(action, element_name=label).level == RiskLevel.HIGH:
            raise PermissionError("Sensitive input must be checked separately.")
        if batch and label.strip().casefold().rstrip("….") in _SEPARATE:
            raise PermissionError("Keep confirmation and document actions out of a batch.")


def _hit(backend, point):
    # Focus is checked independently. A completed click can focus its own control.
    from .targeting import _click_target

    return _click_target(pointer_identity(backend, point))


@dataclass(frozen=True)
class Planned:
    step: object
    points: list
    hits: list
    labels: list


class ImageActions:
    """Pin a frame once, then verify every input against that original evidence."""

    def __init__(self, agent, bridge, config, window):
        self.agent, self.b, self.bridge = agent, agent.backend, bridge
        self.config, self.window = config, window
        self.frames = bridge.frames
        self.source = None
        self.cursor = self.focus = None
        self.dispatched = False
        self.completed = 0
        self.caption = None

    def guard(self, *, cursor=False):
        self.agent._wait(0)
        if not self.agent.view.enabled or not self.config.agent.vision:
            raise PermissionError("Vision disabled")
        if self.frames._clock() >= self.source.state.expires:
            raise RuntimeError("Image expired")
        self.source.guard(self.b, self.window)
        if self.focus is not None and self.focus != _focus(self.b):
            raise RuntimeError("Keyboard focus changed")
        if cursor and self.b.position() != self.cursor:
            raise InterruptedError("Pointer moved between steps")

    def plan(self, frame, steps, batch):
        source = self.frames.source(self.agent, frame, self.config, self.window, keyboard=batch)
        if batch and not source.full:
            raise ValueError("Batch requires a full window.")
        self.source, self.cursor, self.focus = source, self.b.position(), source.focus
        self.b.check_access("control")
        if batch:
            self.b.check_batch_window()
        plans, used = [], []
        for step in steps:
            self.guard(cursor=True)
            if not step.target.strip() or is_ref(step.target.strip()):
                raise ValueError("Describe the visible target of each image step.")
            if (step.kind == "drag") != (step.end_point is not None):
                raise ValueError("Only drag requires end_point.")
            raw = [step.point] + ([step.end_point] if step.end_point is not None else [])
            points = self.frames.map_points(self.b, frame, raw)
            self.b.check_points(points, "")
            if len(points) == 2 and dist(*points) < 6:
                raise ValueError("Drag too short.")
            if any(dist(p, q) < 6 for p in points for q in used):
                raise ValueError("Overlapping actions. Inspect the first result separately.")
            used.append(points[-1])
            hits = [_hit(self.b, p) for p in points]
            labels = [_label(self.b, p) for p in points]
            _validate_label(step, labels, batch)
            plans.append(Planned(step, points, hits, labels))
        self.guard(cursor=True)
        return plans

    def capture(self, points):
        self.guard(cursor=True)
        state = self.source.state
        image, origin = self.b.capture_visual(None if self.source.full else state.bounds)
        if (*origin, *image.size) != state.bounds:
            raise RuntimeError("Image bounds changed")
        self.guard(cursor=True)
        return _samples(image, state, points)

    def verify(self, plan):
        self.guard(cursor=True)
        for p, hit, label in zip(plan.points, plan.hits, plan.labels, strict=True):
            if _hit(self.b, p) != hit or _label(self.b, p) != label:
                raise RuntimeError("Target changed or became covered.")
        self.guard(cursor=True)

    def one(self, plan, batch):
        kind, points = plan.step.kind, plan.points
        if batch:
            self.b.check_batch_window()
        self.b.check_access("control")
        self.verify(plan)
        current, before = self.capture(points)
        if any(self.source.state.tiles[k] != v for k, v in current.items()):
            raise RuntimeError("Planned point changed since the original image.")
        if self.agent.overlay:
            self.agent.overlay.banner("正在使用电脑  ·  " + ("拖动" if kind == "drag" else "定位"))
        start, end = points[0], points[-1]

        at_press = {}

        def press():
            self.cursor = start
            self.b.check_access("control")
            tiles, hover = self.capture(points)
            if any(not _appearance_matches(before[p], hover[p]) for p in points):
                raise RuntimeError("The target changed on hover. Inspect the new image.")
            at_press.update(tiles)
            self.verify(plan)
            if not batch and kind == "click" and hasattr(self.b, "action_caption"):
                self.caption = self.b.action_caption(start)
            if batch:
                self.b.check_batch_window()
            self.agent._wait(0)
            self.dispatched = True

        def fast_guard():
            self.agent._wait(0)
            self.b.check_foreground()

        if getattr(self.b, "paced", False):
            self.b.move_to(*start)
            self.cursor = start
            self.verify(plan)
        if kind == "scroll":
            if self.b.position() != start:
                self.b.move_to(*start)
            press()
            self.b.scroll(*start, plan.step.amount)
        elif kind != "move" or self.b.position() != start:
            self.bridge.mouse.run(
                kind,
                points=points,
                wait=self.agent._wait,
                guard=fast_guard,
                before_press=press if kind != "move" else None,
                duration=min(1.6, max(0.5, dist(start, end) / 900)) if kind == "drag" else 0,
            )
        self.cursor = end
        if kind == "move":
            self.agent._wait(0.085)
            self.guard(cursor=True)
            self.agent.pointer_guard.arm(self.b, end)
        elif self.agent.overlay:
            self.agent.overlay.ripple(*end)
        if batch:
            self.agent._wait(0.26 if kind == "drag" else 0.16)
            self.source.guard(self.b, self.window)
            # A checkbox may gain focus on click. Never adopt focus that
            # moved to an unrelated field, dialog or application.
            actual = _focus(self.b)
            if actual != self.focus:
                if kind != "click" or not actual or not self.b.focus_at_point(end, actual):
                    raise RuntimeError("Focus left the intended control.")
                self.focus = actual
            self.b.check_batch_window()
            after, _ = self.capture([end])
            if all(at_press[k] == v for k, v in after.items()):
                raise RuntimeError("No visible change near the landing.")
            self.guard(cursor=True)
        self.completed += 1
        self.dispatched = False

    def run(self, frame, steps, batch, feedback, *, verify=False):
        total = len(steps)
        try:
            if self.agent.pointer_guard.point is not None:
                self.agent.pointer_guard.check(self.b)
            plans = self.plan(frame, steps, batch)
            self.frames.clear()
            if self.agent.pointer_guard.point is not None:
                self.agent.pointer_guard.check(self.b)
            self.agent.pointer_guard.clear()
            self.bridge.active = True
            for plan in plans:
                self.one(plan, batch)
            result = (
                f"executed: batch completed={total}/{total}. Verify all results."
                if batch
                else f"executed: {steps[0].kind}"
            )
            if self.caption is not None:
                if self.caption:
                    result += f" Native control at press: {self.caption!r}. Check it against the intended control."
                else:
                    result += " No named native control at press. Inspect the result before assuming selection."
            if not batch and (verify or steps[0].kind == "drag"):
                self.agent._wait(0.15)
                self.source.guard(self.b, self.window)
                after, _ = self.capture(plans[0].points)
                changed = sum(self.source.state.tiles[k] != v for k, v in after.items())
                result += f" Local change in {changed}/{len(after)} target tiles."
                if not changed and steps[0].kind == "drag":
                    result += " No trail confirmed. Inspect the active mode and visible result before changing strategy."
        except Exception as exc:  # noqa: BLE001 - preserve partial dispatch information
            if self.frames.last_id == frame:
                self.frames.clear()
            progress = f"completed={self.completed}/{total}."
            if self.dispatched:
                progress += f" Step {self.completed + 1} UNVERIFIED, possibly dispatched."
            if isinstance(exc, InterruptedError) or self.agent._stop_reason():
                return f"STOPPED: {progress} Wait for user instruction."
            if isinstance(exc, PermissionError):
                return f"BLOCKED: {progress} {exc}"
            status = "PARTIAL" if self.completed or self.dispatched else "NOT EXECUTED"
            reason = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
            result = f"{status}: {progress} {reason} REPLAN. No later steps ran. Never replay uncertain input."
            if not self.source:
                return result
        finally:
            self.bridge.active = False
        if feedback or batch:
            return self.frames.feedback(
                self.agent, self.source, self.window, result, delay=0.08 if batch else 0.18
            )
        return result
