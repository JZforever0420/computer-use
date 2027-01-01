"""Snapshot-to-gesture bridge for the desktop MCP. No model calls here."""

from __future__ import annotations

import itertools
import json
import time
from datetime import UTC, datetime
from typing import Literal

from mcp.server.fastmcp import Image

from .execution import tab_feedback, tab_focus
from .gestures import Gestures, SequenceInterrupted, key_sequence, normalize_keys
from .models import Action
from .pointer_guard import pointer_identity
from .safety import RiskLevel
from .targeting import check_repeat_target
from .win_frames import WindowsFrames, drag_crop
from .win_visual import FeedbackMode

Motion = Literal[
    "drag",
    "down",
    "up",
    "move",
    "click",
    "double_click",
    "triple_click",
    "right_click",
    "middle_click",
    "scroll",
    "key",
    "hold_key",
]


def drag_region(points):
    xs, ys = zip(*points, strict=True)
    return min(xs) - 10, min(ys) - 10, max(xs) - min(xs) + 21, max(ys) - min(ys) + 21


def drag_evidence(before, after, points):
    from PIL import ImageChops

    if before[1] != after[1] or before[0].size != after[0].size:
        return "region moved", []
    image = ImageChops.difference(before[0], after[0])
    r, g, b = image.split()
    delta = ImageChops.lighter(ImageChops.lighter(r, g), b).point(
        [0 if x < 25 else 255 for x in range(256)]
    )
    left, top = after[1]
    changed = [
        bool(delta.crop((x - left - 9, y - top - 9, x - left + 10, y - top + 10)).getbbox())
        for x, y in points
    ]
    message = f"{delta.histogram()[255]} changed pixels, change near {sum(changed)}/{len(changed)} waypoints"
    if len(points) > 2:
        # Changes at vertices alone can be cursor dots or handles. Sample the
        # interior of each segment without interpreting the user's drag intent.
        samples = []
        for (x, y), (u, v) in itertools.pairwise(points):
            if max(abs(u - x), abs(v - y)) < 36:
                continue
            for fraction in (0.25, 0.5, 0.75):
                a = round(x + (u - x) * fraction) - left
                b = round(y + (v - y) * fraction) - top
                samples.append(bool(delta.crop((a - 5, b - 5, a + 6, b + 6)).getbbox()))
        if samples:
            message += f", along path {sum(samples)}/{len(samples)} samples"
            if 2 * sum(samples) < len(samples):
                message += ". Little change along the path. For a stroke, inspect the canvas and active tool before considering a slower or segmented drag"
    return message, changed


class Interaction:
    def __init__(self):
        self.active = False
        self.frames = WindowsFrames()
        self.mouse = Gestures(hold_timeout=30)

    def release(self):
        self.active = False
        self.mouse.release()
        self.frames.clear()

    def _log(self, agent, tool, **fields):
        agent.output_dir.mkdir(parents=True, exist_ok=True)
        with (agent.output_dir / "interaction.jsonl").open("a", encoding="utf8") as file:
            file.write(
                json.dumps(dict(ts=datetime.now(UTC).isoformat(), tool=tool, **fields)) + "\n"
            )

    def register(self, mcp, get_agent, arm, finish, reset_snapshot, config):
        @mcp.tool(structured_output=False)
        def vision(
            window: str = "",
            region: list[int] | None = None,
            frame: str = "",
            grid: bool = False,
            display: bool = False,
            max_side: int = 1280,
            focus: str = "",
        ):
            """Computer Use 看屏幕、截图、识图和局部放大。Return a real image to the current model, plus frame id and size.
            For an existing window pass focus=exact title or w-ref to switch and capture
            together. Only use focus on a fresh window image, never with frame/window/display.
            window only guards current foreground. display=true
            captures the current monitor only when requested. Zoom via frame and region
            [x,y,width,height] in its image pixels. Without frame use desktop pixels.
            grid=true overlays a pixel grid and local shape hints. No disk screenshot."""
            agent = get_agent()
            agent._wait(0)
            if not agent.view.enabled or not config.agent.vision:
                raise ValueError("Image capture disabled")
            b = agent.backend
            if self.mouse.held:
                raise ValueError("Release held input before taking another screenshot")
            if focus:
                if frame or window or display or not focus.strip():
                    raise ValueError(
                        "Use focus with an exact title or w-ref on a new window image only"
                    )
                from .app_switch import focus_for_image

                self.frames.clear()
                reset_snapshot()
                old_binding = getattr(b, "binding", None)
                arm(agent)
                try:
                    window = focus_for_image(b, focus, lambda: agent._wait(0))
                    if (
                        old_binding is not None
                        and old_binding != getattr(b, "binding", None)
                        and hasattr(agent, "pointer_guard")
                    ):
                        agent.pointer_guard.clear()
                finally:
                    finish(agent, False)
            if window and not b.window_matches(window):
                self.frames.clear()
                raise ValueError("Window mismatch. No image captured.")
            if frame:
                display = self.frames.last_display
                region = self.frames.map_region(b, frame, region)
            if display and config.safety.apps:
                raise PermissionError("App policies require window-only captures.")
            if display and not config.agent.display_capture:
                raise ValueError("Display capture disabled")
            if hasattr(b, "check_access"):
                try:
                    b.remember_window()
                    b.check_access("image")
                    b.check_foreground()
                except Exception:
                    self.frames.clear()
                    raise
            reset_snapshot()
            start = time.monotonic()
            info, data = self.frames.capture(
                b,
                region=region,
                display=display,
                grid=grid,
                max_side=max_side,
                source_frame=frame or None,
            )
            if window and not b.window_matches(window):
                self.frames.clear()
                raise RuntimeError("Window changed. Image discarded.")
            agent._wait(0)
            self._log(
                agent,
                "vision",
                frame=self.frames.last_id,
                bytes=len(data),
                zoom=bool(frame),
                focused=bool(focus),
                display=display,
                grid=grid,
                ms=round(1000 * (time.monotonic() - start)),
            )
            return [info, Image(data=data, format="png")]

        @mcp.tool(structured_output=False)
        def gesture(
            action: Motion,
            frame: str = "",
            points: list[list[int]] | None = None,
            window: str = "",
            keys: list[str] | None = None,
            sequence: list[str] | None = None,
            modifiers: list[str] | None = None,
            duration: float = 0,
            repeat: int = 1,
            direction: Literal["left", "right", "up", "down"] = "down",
            amount: int = 1,
            drop_window: str = "",
            track_fraction: float | None = None,
            dismiss_after: float | None = None,
            next_frame: FeedbackMode = False,
        ) -> str | list[str | Image]:
            """Computer Use 拖动、拖拽、放下、点击、鼠标和按键操作。Real pointer or keyboard input. Use the latest vision frame and
            points=[[x,y],...] in that image. drag takes start, optional waypoints,
            then end in ONE call. Otherwise coordinates are desktop pixels. Use
            drop_window for cross-window drops. down,move,up split a drag (30s timeout).
            After a standalone move, click without points to recheck and use that landing.
            If verification fails, observe again before retrying.
            For middle_click, one point clicks, duration holds, a path holds while moving.
            Browser auto-scroll usually needs a middle click then a separate mouse move.
            For right_click optionally set dismiss_after=0..20 seconds to inspect and then
            close a verified popup without selecting anything. No dismissal by default.
            An unambiguous slider can take track_fraction=0..1 (left/top to right/bottom)
            or explicit visible points. key uses keys for ONE chord (optional repeat).
            For separate presses on a fixed panel use key with window and sequence instead
            (1..24 entries, e.g. ["2","3","tab","ctrl+a"]). hold_key uses seconds.
            scroll uses direction and amount.
            Optional ctrl,shift,alt modifiers. Use next_frame="auto" with a frame for a drag result crop.
            Use true for a matching full result image. For independent image steps use act batch. Never replay blindly."""
            agent = get_agent()
            start = time.monotonic()
            b = agent.backend
            was_held = self.mouse.held
            landing = getattr(agent, "pointer_guard", None)
            anchor = None
            feedback = None
            keep_frame = False
            info = {"action": action, "frame": frame, "ok": False}

            def recheck(stage):
                try:
                    landing.check(b)
                except RuntimeError as exc:
                    info["landing_rejected"] = getattr(exc, "reason", "window_or_unavailable")
                    info["rejected_at"] = stage
                    if getattr(exc, "candidate", None) is not None:
                        info["relocation_hint"] = exc.candidate
                    if anchor is not None and getattr(exc, "reason", "") == "pointer":
                        info["observed_point"] = b.position()
                    if anchor is not None:
                        info["expected_point"] = anchor
                    raise

            try:
                agent._wait(0)
                if action in ("key", "hold_key") and not keys and sequence is None:
                    keep_frame = not was_held
                    raise ValueError(
                        'No input: missing keys. Specify one chord as keys=["ctrl","f"], not modifiers alone.'
                    )
                if (
                    action == "key"
                    and not was_held
                    and not modifiers
                    and (warning := self.frames.review_escape(sequence or keys))
                ):
                    keep_frame = True
                    return warning
                if next_frame:
                    # A keyboard action has no coordinates to reinterpret.
                    # Reuse only a still valid focus-checked image in the named window.
                    if not frame and action == "key" and window.strip():
                        frame = self.frames.last_id
                    if (
                        not frame
                        or was_held
                        or action in ("down", "up", "hold_key")
                        or drop_window
                        or dismiss_after is not None
                    ):
                        keep_frame = not was_held
                        raise ValueError(
                            "No input. next_frame needs one same-window frame and a complete gesture. "
                            "For a key without an image, omit next_frame."
                        )
                    feedback = self.frames.source(
                        agent, frame, config, window, keyboard=action == "key"
                    )
                if dismiss_after is not None and (
                    action != "right_click" or not 0 <= dismiss_after <= 20
                ):
                    raise ValueError("dismiss_after requires right_click and 0..20 seconds")
                if window and not b.window_matches(window):
                    raise RuntimeError("Window mismatch. No input sent.")
                if landing is not None and not was_held and action not in ("move", "up"):
                    # Rebinding the foreground first can hide a change during inference.
                    anchor = landing.point
                    if anchor is not None:
                        recheck("entry")
                        info["landing_checked"] = True
                    elif landing.rejected and not frame and action not in ("key", "hold_key"):
                        raise RuntimeError(
                            "Previous landing rejected. Move to a newly verified target or use a fresh frame. No input."
                        )
                    elif (
                        action
                        in (
                            "click",
                            "double_click",
                            "triple_click",
                            "right_click",
                            "middle_click",
                            "down",
                        )
                        and not points
                    ):
                        raise ValueError(
                            "Provide points, move to a target or verify the cursor before pressing."
                        )
                if not frame and not was_held:
                    b.remember_window()
                allowed = (
                    b.drop_label()
                    if action == "click" and not modifiers and hasattr(b, "drop_label")
                    else ""
                )
                if not allowed and hasattr(b, "check_access"):
                    b.check_access("control")
                if sequence is not None:
                    if (
                        action != "key"
                        or not window.strip()
                        or keys
                        or modifiers
                        or repeat != 1
                        or duration
                        or points
                        or frame
                    ):
                        raise ValueError(
                            "Use key with window and sequence alone for separate presses"
                        )
                    chords = key_sequence(sequence)
                    literal = "".join(
                        c[-1] if len(c[-1]) == 1 and c[:-1] in ([], ["shift"]) else " "
                        for c in chords
                    )
                    if (
                        agent.safety.assess(Action(kind="type", text=literal)).level
                        == RiskLevel.HIGH
                    ):
                        raise PermissionError("Blocked sensitive input in sequence.")
                elif action in ("key", "hold_key"):
                    chords = [normalize_keys([*(modifiers or []), *(keys or [])])]
                else:
                    chords = []
                for chord in chords:
                    risk = agent.safety.assess(Action(kind="key", keys=chord))
                    if risk.level == RiskLevel.HIGH:
                        raise PermissionError(
                            "BLOCKED high-risk chord. No equivalent clicks. "
                            "Only an explicitly approved action may use act with force."
                        )
                raw = points or []
                if any(len(p) != 2 for p in raw):
                    raise ValueError("Each point is [x,y]")
                if track_fraction is not None:
                    if not frame or action != "drag" or raw:
                        raise ValueError("track_fraction requires drag, a zoom frame and no points")
                    xy = self.frames.track_points(b, frame, track_fraction)
                else:
                    xy = self.frames.map_points(b, frame, raw) if frame else [tuple(p) for p in raw]
                if allowed:
                    from .window_access import verified_label_point

                    if len(xy) != 1 or was_held:
                        raise PermissionError("One explicit navigation target required")
                    xy = [verified_label_point(agent, xy[0], allowed)]
                info["points"] = xy
                cross = (
                    b.drop_guard(xy, drop_window)
                    if drop_window and action == "drag" and hasattr(b, "drop_guard")
                    else None
                )
                if not cross and (
                    action not in ("key", "hold_key")
                    and (action != "up" or xy)
                    and hasattr(b, "check_points")
                ):
                    b.check_points(xy or [b.position()], drop_window if action == "drag" else "")
                if drop_window and action != "drag":
                    raise ValueError("drop_window is for drag only")

                def check_window():
                    agent._wait(0)
                    cross() if cross else b.check_foreground()
                    if sequence is not None and not b.window_matches(window):
                        raise RuntimeError("Window changed during key sequence")

                check_window()
                arm(agent)
                if agent.overlay:
                    label = "拖动" if action in ("drag", "down", "up") or was_held else "操作"
                    agent.overlay.banner("正在使用电脑  ·  " + label)
                before = None
                if (
                    action == "drag"
                    and 2 <= len(xy) <= 128
                    and not drop_window
                    and agent.view.enabled
                ):
                    rect = drag_region(xy)
                    if rect[2] * rect[3] <= 8_000_000:
                        before = b.capture(rect)
                if was_held and not self.mouse.held:
                    raise InterruptedError("Drag hold expired before continuation.")
                origin = None
                if action == "right_click" and hasattr(b, "_auto") and hasattr(b, "_foreground"):
                    from .menu_probe import menu_origin

                    origin = menu_origin(b)
                    menu_point = xy[0] if xy else b.position()
                self.active = True
                if (
                    action == "move"
                    and not was_held
                    and landing is not None
                    and not landing.rejected
                ):
                    landing.clear()
                if (
                    not was_held
                    and landing is not None
                    and anchor is None
                    and frame
                    and xy
                    and action != "move"
                ):
                    # A valid mapped point from a new image supersedes a rejected landing.
                    landing.clear()

                # The first native guard runs after path validation and before any
                # motion or modifier. A deliberate move to a new target consumes
                # the old landing here; never compare it to points along a drag.
                pending = anchor is not None
                press_here = (
                    pending
                    and action not in ("scroll", "key", "hold_key")
                    and (not xy or xy[0] == anchor)
                )

                def guard():
                    nonlocal pending
                    check_window()
                    if feedback and action == "key":
                        feedback.guard(b, window, keyboard=True)
                    if pending:
                        pending = False
                        recheck("dispatch")
                        if not press_here:
                            landing.clear()
                        agent._wait(0)

                def before_press():
                    # Only the first button-down: it can itself change the target.
                    recheck("press")
                    info["checked_before_press"] = True
                    landing.clear()
                    agent._wait(0)

                # A popup or another control can replace the original hit
                # without changing the top-level HWND or pointer position.
                previous_hit = None

                def check_click(point, completed):
                    nonlocal previous_hit
                    current = pointer_identity(b, point)
                    if completed:
                        check_repeat_target(previous_hit, current, completed)
                    previous_hit = current

                focus = tab_focus(b, chords[0] if len(chords) == 1 and action == "key" else None)
                message = self.mouse.run(
                    action,
                    points=xy,
                    keys=keys or [],
                    modifiers=modifiers or [],
                    duration=duration,
                    repeat=repeat,
                    **({"sequence": sequence} if sequence is not None else {}),
                    direction=direction,
                    amount=amount,
                    guard=guard,
                    wait=agent._wait,
                    cross_window=bool(drop_window),
                    before_drop=(lambda: cross(True)) if cross else None,
                    **({"before_press": before_press} if press_here else {}),
                    **(
                        {"check_click": check_click}
                        if action in ("double_click", "triple_click")
                        else {}
                    ),
                )
                if action == "move" and not was_held and landing is not None:
                    agent._wait(0.08)
                    landing.arm(b, xy[-1])
                    info["landing_armed"] = True
                info["ok"] = True
                if origin is not None:
                    try:
                        from .menu_probe import detect

                        agent._wait(0.20)
                        popup = detect(b, origin, menu_point)
                        info["menu_opened"] = bool(popup)
                        if popup:
                            message += ". Context menu visible"
                            if dismiss_after is not None:
                                agent._wait(dismiss_after)

                                def menu_guard():
                                    agent._wait(0)
                                    if not popup.current(b):
                                        raise InterruptedError("Original menu no longer active")

                                b.check_access("control", origin.hwnd)
                                self.mouse.run(
                                    "key", keys=["esc"], guard=menu_guard, wait=agent._wait
                                )
                                agent._wait(0.18)
                                b.check_foreground()
                                info["menu_closed"] = not popup.current(b)
                                message += (
                                    ". Menu closed without selecting"
                                    if info["menu_closed"]
                                    else ". Dismissal not confirmed"
                                )
                        else:
                            message += ". Popup not confirmed; no dismissal attempted."
                    except Exception as exc:  # noqa: BLE001 - don't replay the click
                        message += f". Menu check unavailable ({type(exc).__name__}); do not repeat blindly."
                if drop_window and hasattr(b, "release_binding"):
                    b.release_binding()
                self.active = False
                if before is not None:
                    try:
                        agent._wait(0.16)
                        b.check_foreground()
                        evidence, hits = drag_evidence(before, b.capture(rect), xy)
                        info["waypoints_changed"] = hits
                        message += f". {evidence}. Check the actual result visually."
                    except Exception as exc:  # noqa: BLE001 - do not replay a completed drag
                        message += f". Result check unavailable ({type(exc).__name__}). Inspect before retry."
                if agent.overlay and xy and action not in ("down", "move"):
                    agent.overlay.ripple(*xy[-1])
                message += tab_feedback(b, focus, agent._wait)
                if feedback:
                    answer = self.frames.feedback(
                        agent,
                        feedback,
                        window,
                        f"executed: {message}",
                        delay=0.08 if before else 0.16,
                        auto=next_frame == "auto",
                        region=drag_crop(feedback.state, xy)
                        if action == "drag" and next_frame == "auto"
                        else None,
                    )
                    keep_frame = isinstance(answer, list)
                    return answer
                if self.frames.last_id and action not in ("move", "down"):
                    message = message.rstrip(".") + ". Frame expired after input."
                return f"executed: {message}"
            except SequenceInterrupted as exc:
                info["completed"] = exc.completed
                status = "STOPPED" if agent._stop_reason() else "PARTIAL"
                return f"{status}: {exc} Do not replay completed steps."
            finally:
                if not info["ok"] and self.mouse.held:
                    self.mouse.release()
                if not keep_frame and not self.mouse.held and (action != "move" or not info["ok"]):
                    self.frames.clear()
                self.active = False
                reset_snapshot()
                finish(agent, self.mouse.held)
                self._log(
                    agent,
                    "gesture",
                    **info,
                    held=self.mouse.held,
                    ms=round(1000 * (time.monotonic() - start)),
                )
