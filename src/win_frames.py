"""Single-use Windows image actions. Only geometry and local checksums outlive a capture."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import dist
from time import monotonic
from zlib import crc32

import numpy as np
from mcp.server.fastmcp import Image

from .models import Action, Element
from .pointer_guard import _appearance_matches, _Patch, pointer_identity
from .safety import RiskLevel, SafetyPolicy
from .skill import is_ref
from .vision_frames import VisionFrames, check_window
from .win_visual import (
    DisabledControl,
    aligned_squares,
    button_hints,
    conflict,
    hollow_handle,
    projected_icons,
    visual_hints,
)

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
        super().__init__(fingerprint=_tiles, image_hint=self._hints, **options)
        self.evidence = None
        self.pending_edit = False

    def _hints(self, image):
        hints = visual_hints(image)
        self._squares = aligned_squares(image)
        return hints

    def _checkbox_hints(self, b):
        if not self._squares or not hasattr(b, "checkbox_state"):
            return ""
        points = self.map_points(b, self.last_id, self._squares)
        seen = set()
        hints = []
        deadline = monotonic() + 0.25
        for p, xy in zip(points, self._squares, strict=True):
            if monotonic() > deadline:
                break
            item = b.checkbox_state(p)
            if item and item[0] not in seen:
                seen.add(item[0])
                hints.append(f"{xy}={'on' if item[-1] else 'off'}")
        return (
            "Verified checkbox centers (image pixels, prefer batch without next_frame; read returned checks): "
            + " ".join(hints)
            if hints
            else ""
        )

    def clear(self):
        super().clear()
        self._squares = []
        self.evidence = None
        self.pending_edit = False

    def review_escape(self, keys):
        # This concerns only model-generated plain Escape, never a user's
        # stop hotkey. An intentional cancellation can be requested again.
        if self.pending_edit and keys and [k.casefold() for k in keys] in (["esc"], ["escape"]):
            self.pending_edit = False
            return (
                "NOT EXECUTED: endpoint handles suggest a pending edit. Escape may discard it. "
                "Verify the visible result and commit the edit if it must remain. "
                "Repeat Escape only to intentionally cancel."
            )
        return ""

    def capture(self, backend, **options):
        show_controls = options.pop("show_controls", True)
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
        if show_controls and not self._frame.display:
            state = self._frame
            try:
                if hint := self._checkbox_hints(backend):
                    info += "\n" + hint
            except (AttributeError, LookupError, ValueError, TypeError):
                pass
            if hasattr(backend, "icon_controls") and (
                state.bounds[2] > state.size[0] * 1.2 or not full or options.get("grid")
            ):
                try:
                    icons = projected_icons(backend.icon_controls(), state)
                except (AttributeError, LookupError, ValueError, TypeError):
                    icons = []
                if hint := button_hints(icons, state):
                    info += "\n" + hint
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

    def feedback(
        self, agent, source, window, message, *, delay=0.16, keyboard=False, auto=False, region=None
    ):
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
            if auto and keyboard and "verified by field readback" in message:
                self.clear()
                return message + " Local text verified. No image needed."
            b.check_access("image")
            crop = region if auto and source.full and message.startswith("executed:") else None
            info, png = self.capture(
                b,
                region=crop or (None if source.full else state.bounds),
                max_side=min(832, max(state.size)) if crop else max(state.size),
                show_controls=False,
            )
            fresh = self._current(b, self.last_id)
            source.guard(b, window, keyboard=keyboard)
            agent._wait(0)
            if fresh.identity != state.identity or (
                crop is not None and tuple(crop) != fresh.bounds
            ):
                raise RuntimeError("Image area changed")
            if crop is None and (state.bounds, state.size) != (fresh.bounds, fresh.size):
                raise RuntimeError("Image scale changed")
            if crop:
                info += (
                    " Local result includes all requested drag paths. Coordinates now refer to this crop."
                    " If the output is clear, continue without taking another image."
                )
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
        self.icon_at_point = None
        self.original_hover = None
        self.hover_restored = False
        self.readback = False
        self.handles = False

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
        icons = None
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
            if step.kind == "click" and hasattr(self.b, "icon_controls"):
                caption = self.b.action_caption(points[0]) or ""
                if not caption or caption.casefold() not in step.target.casefold():
                    if icons is None:
                        icons = projected_icons(self.b.icon_controls(), source.state)
                    if warning := conflict(points[0], step.target, caption, icons, source.state):
                        raise RuntimeError(warning)
                    if not batch and not caption:
                        # A graphical control can expose its name on a parent
                        # while hit testing returns an unnamed child.
                        x, y = points[0]
                        matches = {
                            icon.label
                            for icon in icons
                            if icon.bounds[0] <= x < icon.bounds[2]
                            and icon.bounds[1] <= y < icon.bounds[3]
                            and icon.label.casefold() in step.target.casefold()
                        }
                        if len(matches) == 1:
                            self.icon_at_point = matches.pop()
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

    def _restore_hover(self, plan):
        """A prior step can remove the original tint. Require the exact pixels again."""
        if not self.completed or self.original_hover is None:
            return None
        point, original = self.original_hover
        if plan.points != [point] or self.b.checkbox_state(point) != original:
            return None
        self.verify(plan)
        self.b.move_to(*point)
        self.cursor = point
        self.agent._wait(0.12)
        self.verify(plan)
        self.b.check_batch_window()
        if self.b.checkbox_state(point) != original:
            return None
        current, before = self.capture([point])
        if any(self.source.state.tiles[k] != v for k, v in current.items()):
            return None
        self.hover_restored = True
        return before

    def one(self, plan, batch):
        kind, points = plan.step.kind, plan.points
        if batch:
            self.b.check_batch_window()
        self.b.check_access("control")
        self.verify(plan)
        current, before = self.capture(points)
        if any(self.source.state.tiles[k] != v for k, v in current.items()):
            before = self._restore_hover(plan) if batch else None
            if before is None:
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

        previous_hit = None

        def check_click(point, completed):
            from .targeting import check_repeat_target

            nonlocal previous_hit
            current = pointer_identity(self.b, point)
            if completed:
                check_repeat_target(previous_hit, current, completed)
            previous_hit = current

        def fast_guard():
            self.agent._wait(0)
            self.b.check_foreground()

        if getattr(self.b, "paced", False):
            if kind == "drag":
                # Approach with real pointer samples, so a new surface sees
                # pointer entry and hover before the first button-down.
                self.bridge.mouse.run(
                    "move",
                    points=[start],
                    guard=fast_guard,
                    wait=self.agent._wait,
                    duration=min(0.48, max(0.12, dist(self.cursor, start) / 2200)),
                )
                self.agent._wait(0.08)
            else:
                self.b.move_to(*start)
            self.cursor = start
            self.verify(plan)
        if kind == "scroll":
            if self.b.position() != start:
                self.b.move_to(*start)
            press()
            self.b.scroll(*start, plan.step.amount)
        elif kind != "move" or self.b.position() != start:
            # Split long segments without changing either endpoint. The
            # native sampler eases at waypoints, giving a long stroke a
            # reliable middle sample and the same timing as a pointer path.
            path = points
            if kind == "drag" and dist(start, end) >= 80:
                path = [
                    start,
                    tuple(round((a + b) / 2) for a, b in zip(start, end, strict=True)),
                    end,
                ]
            gesture = getattr(plan.step, "gesture", None)
            motion = kind if gesture in (None, "left") else f"{gesture}_click"
            self.bridge.mouse.run(
                motion,
                points=path,
                check_click=check_click if gesture in ("double", "triple") else None,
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
        if batch or kind == "drag":
            self.agent._wait(0.26 if kind == "drag" else 0.16)
            self.source.guard(self.b, self.window)
            actual = _focus(self.b)
            if actual != self.focus:
                owned = actual and (
                    (kind == "click" and self.b.focus_at_point(end, actual))
                    or (
                        kind == "drag"
                        and hasattr(self.b, "focus_on_surface")
                        and self.b.focus_on_surface(points, actual)
                    )
                )
                if not owned:
                    raise RuntimeError("Focus left the intended control.")
                self.focus = actual
        if batch:
            self.b.check_batch_window()
            after, patches = self.capture(points)
            self.handles = kind == "drag" and all(hollow_handle(patches[p].rgb) for p in points)
            if all(at_press[k] == after[k] for k in _nearby(self.source.state, end)):
                raise RuntimeError("No visible change near the landing.")
            self.guard(cursor=True)
        self.completed += 1
        self.dispatched = False

    def run(self, frame, steps, batch, feedback, *, verify=False):
        started = monotonic()
        self.interruption = None
        result = self._execute(frame, steps, batch, feedback, verify=verify)
        if hasattr(self.bridge, "_log"):
            text = result[0] if isinstance(result, list) else result
            try:
                self.bridge._log(
                    self.agent,
                    "image_action",
                    action="batch" if batch else steps[0].kind,
                    requested=len(steps),
                    completed=self.completed,
                    unverified=self.dispatched,
                    returned_image=isinstance(result, list),
                    status=text.partition(":")[0],
                    stop_source=self.interruption,
                    hover_restored=self.hover_restored,
                    checkbox_readback=self.readback,
                    ms=round((monotonic() - started) * 1000),
                )
            except OSError:
                # A log write failure does not undo the gesture.
                pass
        return result

    def _checkboxes(self, plans):
        # Only a distinct set of named, two-state controls can replace a screenshot.
        if not hasattr(self.b, "checkbox_state") or any(
            p.step.kind != "click" or getattr(p.step, "gesture", None) not in (None, "left")
            for p in plans
        ):
            return None
        readings = []
        for plan in plans:
            item = self.b.checkbox_state(plan.points[0])
            if not item or any(old[0] == item[0] or old[2] == item[2] for old in readings):
                return None
            readings.append(item)
        return readings

    def _execute(self, frame, steps, batch, feedback, *, verify):
        total = len(steps)
        auto = feedback == "auto" or (
            batch and not feedback and self.config.agent.windows_batch_feedback == "auto"
        )
        try:
            if self.agent.pointer_guard.point is not None:
                self.agent.pointer_guard.check(self.b)
            plans = self.plan(frame, steps, batch)
            initial = self._checkboxes(plans) if auto or batch else None
            if initial and batch:
                x, y = self.cursor
                for plan, state in zip(plans[1:], initial[1:], strict=True):
                    left, top, right, bottom = state[1]
                    if left <= x < right and top <= y < bottom:
                        self.original_hover = (plan.points[0], state)
                        break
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
            if not batch and getattr(steps[0], "gesture", None):
                result += f" ({steps[0].gesture})"
            if self.caption is not None:
                if self.caption:
                    result += f" Native control at press: {self.caption!r}. Check it against the intended control."
                elif self.icon_at_point:
                    result += f" The point was inside the bounds of {self.icon_at_point!r}. Verify its state if needed."
                else:
                    result += " No named native control at press. Inspect the result before assuming selection."
            if not batch and not feedback:
                result += " Image ID expired. If you need another view, use vision without frame."
            if not batch and (verify or steps[0].kind == "drag"):
                self.agent._wait(0.15)
                self.source.guard(self.b, self.window)
                after, patches = self.capture(plans[0].points)
                self.handles = steps[0].kind == "drag" and all(
                    hollow_handle(p.rgb) for p in patches.values()
                )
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
                if self.agent._stop_reason():
                    self.interruption = getattr(self.agent, "stop_source", None) or "stop_signal"
                elif "Pointer moved" in str(exc):
                    self.interruption = "pointer_motion"
                elif "occluded" in str(exc) or "window" in str(exc).lower():
                    self.interruption = "window_changed"
                elif "already held" in str(exc):
                    self.interruption = "held_input"
                else:
                    self.interruption = "interrupted"
                # A pointer mismatch can be detected in the native motion
                # loop without a hotkey event. Keep the next tool stopped too.
                if not self.agent._stop_reason():
                    self.agent.stop_source = self.interruption
                    self.agent.stop_event.set()
                self.frames.clear()
                self.agent.pointer_guard.clear()
                return f"STOPPED: {progress} Source={self.interruption}. Wait for user instruction."
            if isinstance(exc, PermissionError):
                return f"BLOCKED: {progress} {exc}"
            status = "PARTIAL" if self.completed or self.dispatched else "NOT EXECUTED"
            reason = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
            result = f"{status}: {progress} {reason} REPLAN. No later steps ran. Never replay uncertain input."
            if not self.source:
                return result
            if (
                auto
                and isinstance(exc, DisabledControl)
                and not self.completed
                and not self.dispatched
            ):
                return result + " No input sent. Image expired."
        else:
            if auto and initial:
                try:
                    self.agent._wait(0.08)
                    self.source.guard(self.b, self.window)
                    final = self._checkboxes(plans)
                    self.source.guard(self.b, self.window)
                    self.agent._wait(0)
                    if final and all(
                        a[:3] == b[:3] and a[3] != b[3] for a, b in zip(initial, final, strict=True)
                    ):
                        self.readback = True
                        receipt = ", ".join(
                            f"{label!r}={'checked' if checked else 'unchecked'}"
                            for _, _, label, checked in final
                        )
                        return (
                            result.replace(" Verify all results.", "")
                            + f" Native checkbox readback: {receipt}. Image expired."
                            " Check only missing result text. Do not take another image for these controls."
                        )
                except (RuntimeError, OSError, ValueError):
                    pass  # Normal feedback rechecks stop, window and access.
        finally:
            self.bridge.active = False
        if self.handles:
            result += " Endpoint handles visible. Escape may discard the last edit. Verify it is committed before saving."
        if feedback or batch:
            crop = None
            if auto and self.completed == total and all(p.step.kind == "drag" for p in plans):
                crop = drag_crop(self.source.state, [pt for plan in plans for pt in plan.points])
            answer = self.frames.feedback(
                self.agent,
                self.source,
                self.window,
                result,
                delay=0.08 if batch else 0.18,
                auto=auto,
                region=crop,
            )
            self.frames.pending_edit = self.handles and isinstance(answer, list)
            return answer
        self.frames.pending_edit = self.handles
        return result


def drag_crop(state, points):
    """Keep all drag endpoints and margin. Never promote a crop to a full frame."""
    x, y, w, h = state.bounds
    xs, ys = zip(*points, strict=True)
    pad = max(48, round(max(w, h) * 0.035))
    x0, y0 = max(x, min(xs) - pad), max(y, min(ys) - pad)
    x1, y1 = min(x + w, max(xs) + pad + 1), min(y + h, max(ys) + pad + 1)
    if (x1 - x0) * (y1 - y0) > w * h * 0.60:
        return None
    return x0, y0, x1 - x0, y1 - y0
