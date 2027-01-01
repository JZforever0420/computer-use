"""Local stdio MCP. observe/act use the caller's model, without a second LLM."""

from __future__ import annotations

import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from mcp.server.fastmcp import FastMCP, Image
from pydantic import BaseModel, Field, StrictBool, StrictInt
from pydantic.json_schema import SkipJsonSchema

from .agent import Agent
from .backends import create_backend
from .brain import Brain, parse_action
from .config import load_config
from .edge import EdgeView, Mode, pixel_diff
from .execution import TargetUnavailable, tab_feedback, tab_focus
from .hotkey import HotkeyStop, parse_combo
from .models import Action, Element, Gesture, Observation
from .overlay import create_overlay
from .safety import RiskLevel, SafetyPolicy
from .skill import INSTRUCTIONS, TARGETED, Kind, is_ref, resolve, select
from .visual import OcrLocator


class _FrameStep(BaseModel, extra="forbid"):
    kind: Literal["click", "drag"]
    point: list[StrictInt] = Field(min_length=2, max_length=2)
    target: str = Field(min_length=1, max_length=240)
    end_point: list[StrictInt] | None = Field(default=None, min_length=2, max_length=2)


_IMAGE_ACTIONS = sys.platform in ("darwin", "win32")
_StepsArg = list[_FrameStep] | None if _IMAGE_ACTIONS else SkipJsonSchema[list[_FrameStep] | None]
_KindArg = Literal[Kind, "drag", "batch"] if _IMAGE_ACTIONS else Kind
_FrameArg = str if _IMAGE_ACTIONS else SkipJsonSchema[str]
_ControlNameArg = str if sys.platform == "darwin" else SkipJsonSchema[str]
_PointArg = list[StrictInt] | None if _IMAGE_ACTIONS else SkipJsonSchema[list[StrictInt] | None]
_NextFrameArg = StrictBool if _IMAGE_ACTIONS else SkipJsonSchema[StrictBool]
if sys.platform == "win32":
    from .win_visual import FeedbackMode as _NextFrameArg
_ActResult = str | list[str | Image] if _IMAGE_ACTIONS else str
# FastMCP publishes the function docstring even for arguments hidden by
# SkipJsonSchema. Advertise only operations available to the active host.
_WINDOWS_ACT = """Computer Use 操作电脑、点击、输入、滚动、等待或按快捷键。click or move by
exact target name or current ref. Named and single image clicks support
gesture=right, middle, double or triple. buttons batches 2..12 names on one fixed panel.
For 2..6 independent visible clicks or drags prefer ONE kind="batch", frame and
steps=[{kind,point:[x,y],target:"description",end_point:[x,y] for drag only}].
Use one full-window vision. For checkboxes use verified centers. Omit next_frame
for batch: expect a verified checkbox receipt or a result image.
key/type may use frame for a focus check alone. For visual feedback include frame.
Prefer next_frame="auto" for visual verification (drag crop or text readback).
true always requests full feedback. Omit when not needed, e.g. changing windows.
No submit, sensitive actions, dialogs or dependent steps. On partial progress
reassess only what remains. Single click, move, drag or scroll also accept
frame, point, target and end_point for drag. Reuse the new image and ID.
For multi-point paths, modifiers or key sequences use gesture.
Pass the entire intended text once. Local typing preserves grapheme clusters.
After interruption, check READBACK and only type the confirmed missing suffix.
set_value replaces a field. type inserts text at verified focus. key takes one
chord in keys, for example keys=["ctrl","f"]. scroll takes target and amount. wait takes seconds.
window guards a title fragment or ref. check looks for a label. Changed controls
and observed are fresh refs. verify reports pixel changes. expect_label checks
an exact label in expect_region [x,y,w,h]. force requires explicit approval."""
_MAC_VISUAL = ("REPLAN: local matches are hints. Inspect the intended window with vision "
               "and reason over the image. For a clear target use its latest frame, "
               "point=[x,y] in image pixels and target description with act. "
               "Otherwise inspect native controls or zoom. Never replay uncertain input.")
mcp = FastMCP("computer", instructions=INSTRUCTIONS)
_config = load_config()
_agent: Agent | None = None
_snapshot = Observation()
_hotkey: HotkeyStop | None = None
_stop_event = threading.Event()
_armed_until = 0.0


_interaction = None
_mac_frames = None


def _on_stop():
    if time.monotonic() < _armed_until:
        if _interaction and _agent:
            _agent.stop_source = "hotkey"
        _stop_event.set()
        _pointer_activity()
        if _interaction:
            threading.Thread(target=_interaction.release, daemon=True).start()
        if _agent and _agent.overlay:
            _agent.overlay.dismiss()


def _get_agent() -> Agent:
    global _agent
    if _agent is None:
        cfg = _config.agent
        if sys.platform == "darwin" and (_config.safety.apps or _config.safety.drop_targets):
            raise RuntimeError("Windows per-app policies cannot be enforced on macOS. Access blocked.")
        backend = create_backend()
        if sys.platform == "darwin":
            backend.paced = cfg.macos_pacing
        elif sys.platform == "win32":
            backend.paced = cfg.windows_pacing
        if hasattr(backend, "set_permissions"):
            backend.set_permissions(_config.safety)
        view = EdgeView(
            backend,
            enabled=cfg.use_visual_fallback,
            max_items=cfg.max_items,
            templates_dir=Path(cfg.templates_dir),
            ocr=OcrLocator(engine=cfg.ocr_engine, max_width=cfg.ocr_max_width),
        )
        _agent = Agent(
            backend=backend,
            view=view,
            max_steps=cfg.max_steps,
            output_dir=Path(cfg.output_dir),
            stop_file=Path(cfg.stop_file),
            use_visual_fallback=cfg.use_visual_fallback,
            safety=SafetyPolicy(enabled=_config.safety.enabled),
            stop_event=_stop_event,
        )
    return _agent


def _pointer_activity():
    # Called by the Windows low-level hook. No data, logging, locks or UI work.
    landing = getattr(_agent, "pointer_guard", None)
    if landing is not None:
        landing.mark_dirty()


def _takeover():
    if _interaction and (
        _interaction.active
        or _interaction.mouse.watching
        or (_agent and getattr(_agent.backend, "typing", False))
    ):
        if _agent and not _stop_event.is_set():
            _agent.stop_source = "physical_input"
        _stop_event.set()


def _ensure_listener():
    global _hotkey
    combo = parse_combo(_config.indicator.hotkey)
    if sys.platform == "darwin" and _hotkey is not None and not _hotkey.running:
        _hotkey.stop()
        _hotkey = None
    if _hotkey is None and combo:
        listener = HotkeyStop(combo=combo, on_stop=_on_stop)
        listener.start()
        if sys.platform == "win32":
            listener.watch_takeover(_takeover, on_pointer_input=_pointer_activity)
        _hotkey = listener


def _arm(agent):
    global _armed_until
    _ensure_listener()
    indicator = _config.indicator
    if indicator.overlay and agent.overlay is None:
        agent.overlay = create_overlay(indicator.hotkey)
        agent.overlay.start()
        if sys.platform == "darwin":
            agent.backend.overlay_pid = agent.overlay.worker_pid
    if sys.platform == "win32" and agent.overlay and hasattr(agent.overlay, "activity"):
        agent.overlay.activity("操作", busy=True)
    _armed_until = float("inf")


def _windows_idle(agent, *, end=False, held=False):
    global _armed_until
    if end or _stop_event.is_set():
        _armed_until = 0.0
        if agent.overlay:
            agent.overlay.dismiss()
    elif agent.overlay and hasattr(agent.overlay, "activity"):
        from .overlay_windows import ACTIVITY_TIMEOUT

        _armed_until = time.monotonic() + ACTIVITY_TIMEOUT
        agent.overlay.activity("拖动中" if held else "等待模型")
        if _stop_event.is_set():
            agent.overlay.dismiss()
    else:
        _armed_until = time.monotonic() + (30 if held else 1.35)
        if agent.overlay:
            agent.overlay.dismiss(1.35)


def _mac_finish(agent):
    """Explicit end of desktop use. A normal MCP result is only one step."""
    global _armed_until
    _armed_until = 0.0
    if agent.overlay:
        agent.overlay.finish()


def _mac_idle(agent):
    global _armed_until
    from .overlay_macos import ACTIVITY_TIMEOUT

    if agent._stop_reason():
        _mac_finish(agent)
        return
    if agent.overlay:
        agent.overlay.activity("等待模型")
    # The stop key must work while the caller is deciding, too.
    _armed_until = time.monotonic() + ACTIVITY_TIMEOUT
    # Esc may race with sending the status to the GUI process.
    if _stop_event.is_set():
        _mac_finish(agent)


@contextmanager
def _mac_reading(agent, label):
    """Only extend an existing interaction. A standalone read needs no hotkey."""
    global _armed_until
    if not agent.overlay or not hasattr(agent.overlay, "activity"):
        yield
        return
    _armed_until = float("inf")
    try:
        agent.overlay.activity(label, busy=True)
        yield
    finally:
        if sys.platform == "darwin":
            _mac_idle(agent)
        else:
            _windows_idle(agent)


def _rename_hint(agent, window: str) -> str:
    if not window.strip() or not hasattr(agent.backend, "changed_title_hint"):
        return ""
    try:
        return agent.backend.changed_title_hint(window)
    except (RuntimeError, OSError, ValueError, LookupError):  # Keep completed input successful.
        return ""


def _read(agent, mode="auto", query="", limit=None, region=None, *, positions=False):
    global _snapshot
    _snapshot = Observation()
    try:
        _snapshot, text = agent.view.read(mode, query, limit, region, compact=True, positions=positions)
        if sys.platform == "darwin":
            from .macos_tools import with_progress

            if mode in ("tree", "auto", "both", "ocr", "icon"):
                if not _snapshot.elements and not _snapshot.targets:
                    text += "\n" + _MAC_VISUAL
                elif _snapshot.targets:
                    text += "\nLocal matches are hints. If uncertain, inspect vision before acting."
                if _snapshot.elements:
                    text = with_progress(agent.backend, text)
        elif sys.platform == "win32" and hasattr(agent.backend, "typing_progress"):
            if progress := agent.backend.typing_progress():
                text += "\n" + progress
        return text
    except (RuntimeError, OSError, ImportError, ValueError) as exc:
        if sys.platform != "darwin":
            raise
        from .backends.macos import WindowBindingLost

        if isinstance(exc, (PermissionError, InterruptedError)):
            _reset_snapshot(agent)
            if _mac_frames:
                _mac_frames.clear()
            raise
        if agent._stop_reason():
            return "STOPPED: wait for the user's instruction."
        if isinstance(exc, WindowBindingLost):
            return _mac_replan(agent, f"NOT READY: {exc}", refresh=False)
        if mode not in ("auto", "ocr", "both", "icon") or (
            mode == "both" and isinstance(exc, RuntimeError)
        ):
            raise
        # A missing OCR engine or a bad local match is not the end of the task.
        return _mac_replan(agent, f"Local observation unavailable ({type(exc).__name__}). "
                           + _MAC_VISUAL, refresh=True)


def _mac_replan(agent, message, window="", *, refresh=True):
    """Return evidence to the host model, never replay an action in the server."""
    global _snapshot
    if sys.platform != "darwin":
        return message
    from .macos_tools import refresh_controls, with_progress

    _reset_snapshot(agent)
    if _mac_frames:
        _mac_frames.clear()
    if reason := agent._stop_reason():
        return f"STOPPED: {reason}. Wait for the user's instruction."
    if refresh and hasattr(agent.backend, "snapshot"):
        try:
            _snapshot, tree = refresh_controls(agent, window)
            if tree:
                result = (message + "\nREPLAN: fresh controls in the original window. Re-evaluate "
                          "remaining work. If these controls are insufficient, use vision. "
                          "Never replay uncertain input.\n" + tree)
                if message.startswith("UNVERIFIED"):
                    _reset_snapshot(agent)
                    result += "\nRead-only evidence. Observe again before further input."
                return with_progress(agent.backend, result)
        except Exception:  # No speculative OCR, new frontmost window or repeated input.
            _reset_snapshot(agent)
            if reason := agent._stop_reason():
                return f"STOPPED: {reason}. Wait for the user's instruction."
    return (message + "\nREPLAN: reselect the intended running window with switch_app if needed, "
            "then observe and reassess. If local evidence is insufficient, call vision. "
            "Never replay uncertain input.")


_OBSERVE_UNITS = (
    "desktop coordinates (points on macOS)" if sys.platform == "darwin" else "desktop pixels"
)


@mcp.tool(
    description=(
        "Computer Use 操作电脑、查看桌面、控件、屏幕文字和图标。auto uses controls or local vision. "
        "tree shows native controls. ocr reads visible text. both gives controls and OCR "
        "with positions for comparing rows. When current refs already suffice, act on them. "
        "Query filters both sources, | separates up to 16 alternatives. "
        "limit 1..200 per source (both defaults to at most 12 each). "
        f"region=[x,y,w,h] in {_OBSERVE_UNITS}. positions adds bounds. icon uses a saved template. "
        "pixels compares regions. cursor checks the current pointer. window guards the "
        "foreground title or ref. Resume only at user request."
    )
)
def observe(
    query: str = "",
    mode: Mode = "auto",
    limit: int | None = None,
    region: list[int] | None = None,
    resume: bool = False,
    positions: bool = False,
    window: str = "",
) -> str:
    if resume:
        if _interaction and _agent:
            _agent.stop_source = None
            _interaction.frames.clear()
            _agent.pointer_guard.clear()
            _reset_snapshot(_agent)
        _stop_event.clear()
        if sys.platform == "darwin":
            _reset_snapshot(_get_agent())
            if _mac_frames:
                _mac_frames.clear()
    if _interaction and _interaction.mouse.held:
        return "Finish the active gesture with gesture(action='up')."
    agent = _get_agent()
    if reason := agent._stop_reason():
        return f"STOPPED: {reason}. Wait for the user's instruction."
    if window.strip() and not agent.backend.window_matches(window.strip()):
        return _mac_replan(
            agent, "NOT EXECUTED: window title mismatch. No screenshot taken."
            + _rename_hint(agent, window), window, refresh=False
        )
    if mode == "cursor" and _interaction is not None and hasattr(agent, "pointer_guard"):
        _ensure_listener()
        landing = agent.pointer_guard
        point = agent.backend.position()
        try:
            if landing.point is not None:
                landing.check(agent.backend)
            else:
                agent.backend.check_foreground()
                landing.arm(agent.backend, point)
        except RuntimeError:
            _interaction.frames.clear()
            return (
                f"cursor @ {agent.backend.position()} (unverified target; inspect before pressing)"
            )
        return f"cursor @ {landing.point}"
    fragments = tuple(part.strip() for part in query.split("|") if part.strip())
    multi = mode in ("auto", "tree", "both", "ocr") and len(fragments) > 1
    with _mac_reading(agent, "观察"):
        return _read(
            agent,
            mode,
            fragments if multi else query,
            limit,
            tuple(region) if region is not None else None,
            positions=positions,
        )


def _plan_buttons(agent, labels):
    """Resolve the entire sequence before the first press and pin the control handles."""
    if not 2 <= len(labels) <= 12 or any(not s.strip() or is_ref(s) for s in labels):
        raise ValueError("Provide 2..12 exact button names, not refs.")
    _read(agent, "tree", limit=200)
    actions = []
    for label in labels:
        try:
            button = select(_snapshot, "click", label)
        except ValueError as exc:
            raise ValueError(
                f"No unique button named {label!r}. Check the compact tree for exact names."
            ) from exc
        if not isinstance(button, Element) or button.role not in ("ButtonControl", "AXButton"):
            raise ValueError("Sequences require native buttons on the same panel.")
        action = Action(kind="invoke_element", element_id=button.id)
        risk = agent.safety.assess(action, element_name=" ".join([button.name, *button.aliases]))
        if risk.level == RiskLevel.HIGH:
            raise ValueError("Sensitive button. Confirm and use a single action.")
        actions.append(action)
    return actions


def _mac_focus(agent, expected, *, keyboard_only=False, report_empty=False):
    """Publish new AX evidence only after a read or a completed operation."""
    global _snapshot
    _reset_snapshot(agent)
    if expected is None:
        return "Focus unavailable. Use observe(mode='tree') before keys or typing."
    try:
        role, field, empty = agent.backend.observe_focus(expected, keyboard_only=keyboard_only)
        agent.backend.require_key_focus()
        agent._wait(0)
        message = f"Fresh AX focus: {role}."
        if field is not None and not keyboard_only:
            _snapshot = Observation(elements=[field])
            message += f" Focused field {field.id} @ {field.bounds} (desktop points) for type."
            if report_empty and empty is not None:
                message += f" Focused text field empty={empty}."
        return message + " Verify the intended focus. No extra observe needed for a key."
    except InterruptedError:
        _reset_snapshot(agent)
        raise
    except Exception:  # A missing focus hint must not turn success into a retry.
        _reset_snapshot(agent)
        return "Focus unconfirmed. Reassess with observe(mode='tree') before keys or typing."


def _mac_next_frame(agent, previous, window, result, *, hover=None, cursor=None, include_focus=True,
                    required_focus=None):
    """Return evidence for the next decision. Never issue or replay input."""
    from .macos_tools import focus_before_read
    from .vision_frames import check_window

    backend = agent.backend

    def guard():
        agent._wait(0)
        if not agent.view.enabled or not _config.agent.vision:
            raise PermissionError("Vision disabled")
        check_window(backend, previous.identity)
        if required_focus is not None and backend.focus_token() != required_focus:
            raise TargetUnavailable("Focus changed before feedback.")
        if window and not backend.window_matches(window):
            raise RuntimeError("Window title changed")
        if hover is not None:
            hover.check_hover_view(backend, cursor)
            agent._wait(0)

    try:
        # Allow the renderer to replace its drag preview before returning the
        # image. This is interruptible and never delays a held mouse button.
        agent._wait(0.60 if result.startswith("executed: drag") else 0.16)
        guard()
        if include_focus:
            _reset_snapshot(agent)
        expected = focus_before_read(backend) if include_focus and hover is None else None
        info, data = _mac_frames.capture(
            backend, region=previous.bounds, max_side=max(previous.size), hints=False
        )
        current = _mac_frames._current(backend, _mac_frames.last_id)
        if (current.identity != previous.identity or current.bounds != previous.bounds
                or current.size != previous.size):
            raise RuntimeError("Frame changed")
        guard()
        if hover is not None:
            info += (" Inspect both endpoints and any handles revealed on hover. "
                     "Decide again from this image.")
        elif include_focus:
            info += "\n" + _mac_frames.focus_feedback(agent, expected, _mac_focus)
            guard()
        _mac_frames.automatic_frame = current.id
        if _mac_frames.pending_click:
            info += " Before Delete inspect selection, then include this frame and next_frame=true in the key call."
        info += " This is the new image. Inspect it now. Only wait or retake if still changing or unclear."
        return [result + "\n" + info, Image(data=data, format="png")]
    except Exception as exc:
        _reset_snapshot(agent)
        _mac_frames.clear()
        if hover is not None:
            if isinstance(exc, InterruptedError) or agent._stop_reason():
                return "STOPPED: wait for user instruction."
            return _mac_replan(agent, result, window, refresh=False)
        advice = ("STOPPED: wait for user instruction."
                  if isinstance(exc, InterruptedError) or agent._stop_reason()
                  else "REPLAN: inspect the original window before continuing.")
        return result + "\nNo image returned. Do not replay. " + advice


def _mac_batch(agent, frame, steps, window):
    """Return the dispatched prefix and one view. A refusal never runs the suffix."""
    from .macos_tools import FrameBatch

    if not _mac_frames or not frame or not steps or not 2 <= len(steps) <= 6:
        return "NOT EXECUTED: use one Mac frame and 2..6 independent steps. REPLAN."
    try:
        steps = [_FrameStep.model_validate(step) for step in steps]
    except ValueError:
        return "NOT EXECUTED: check each independent click/drag and its coordinates. REPLAN."

    total, done = len(steps), 0
    batch = None
    uncertain = False
    _arm(agent)
    try:
        if agent.overlay:
            agent.overlay.activity("核对连续动作", busy=True)
        batch = FrameBatch(agent, _mac_frames, frame, window,
                           lambda: agent.view.enabled and _config.agent.vision)
        _reset_snapshot(agent)
        plan = batch.plan(steps)
        for i, (action, start) in enumerate(plan, 1):
            batch.guard()
            # If the dispatcher itself raises (e.g. after input, writing the
            # audit record), never label this step safe to repeat.
            uncertain = True
            record = agent.perform(
                action, Observation(source="visual"), step=i, require_target=True,
                frame_target=start, before_motion=lambda target=start: batch.before_motion(target),
            )
            if not record.ok:
                uncertain = record.failure == "unverified"
                if record.error and record.error.startswith("blocked by safety policy"):
                    raise PermissionError(f"Sensitive step {i}.")
                raise TargetUnavailable(record.error or "Input refused.")
            _mac_frames.after_input(action, start)
            batch.after_input(start)
            done, uncertain = i, False
        return _mac_next_frame(
            agent, batch.state, window,
            f"executed: batch completed={done}/{total}. Inspect all results in this image.",
            required_focus=batch.focus,
        )
    except Exception as exc:
        _mac_frames.clear()
        _reset_snapshot(agent)
        progress = f"completed={done}/{total}."
        if uncertain:
            progress += f" Step {done + 1} UNVERIFIED, possibly dispatched."
        if done or uncertain:
            progress += " No later steps ran. Never replay completed or uncertain input."
        else:
            progress += " No press occurred."
        if agent._stop_reason() or isinstance(exc, InterruptedError):
            return f"STOPPED: {progress} Wait for the user's instruction."
        if isinstance(exc, PermissionError):
            return f"BLOCKED: {progress} {exc}"
        status = "PARTIAL" if done or uncertain else "NOT EXECUTED"
        reason = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
        result = f"{status}: {progress} {reason} REPLAN: inspect and decide only what remains."
        if batch is not None and not uncertain:
            if total - done >= 2:
                result += " If the remaining targets are clear and independent in the new view, plan a new batch."
            try:
                batch.guard()
            except (InterruptedError, RuntimeError, OSError, ValueError) as guard_error:
                if isinstance(guard_error, InterruptedError) or agent._stop_reason():
                    return f"STOPPED: {progress} Wait for the user's instruction."
            else:
                return _mac_next_frame(agent, batch.state, window, result, required_focus=batch.focus)
        return _mac_replan(agent, result, window, refresh=False)
    finally:
        _mac_idle(agent)


@mcp.tool(
    description=_WINDOWS_ACT if sys.platform == "win32" else None,
    structured_output=False if _IMAGE_ACTIONS else None,
)
def act(
    action_json: SkipJsonSchema[Action | str | None] = None,
    force: bool = False,
    verify: bool = False,
    *,
    kind: _KindArg | None = None,
    target: str = "",
    text: str | None = None,
    keys: list[str] | None = None,
    amount: int = 0,
    seconds: float = 1,
    check: str = "",
    buttons: list[str] | None = None,
    gesture: Gesture | None = None,
    window: str = "",
    expect_label: str = "",
    expect_region: list[int] | None = None,
    frame: _FrameArg = "",
    point: _PointArg = None,
    end_point: _PointArg = None,
    next_frame: _NextFrameArg = False,
    control_name: _ControlNameArg = "",
    steps: _StepsArg = None,
) -> _ActResult:
    """Computer Use 操作电脑、点击、输入、滚动、等待或按快捷键。click or move by exact target name
    or current ref. Only named/ref clicks accept right, middle, double or triple. buttons
    batches 2..12 names on one fixed panel. On Mac prefer target=exact button
    name. Among multiple named buttons, a click by ref requires control_name
    copied from the intended button. For typing use type at verified focus.
    On Mac, even for 逐字输入 / character-by-character typing, pass the entire
    intended string to ONE type call. The Mac types each character locally.
    Each input expires all refs. Never send separate tool calls per letter.
    Pointer moves are smooth by default. Mac click includes smooth motion,
    hover and a verified press. If local recognition is inconclusive on Mac,
    inspect vision and pass kind=click or move, frame, point=[x,y] in the latest
    image's pixels and a target description. For a same-window Mac drag use
    kind=drag, frame, point=[x,y], end_point=[x,y] and target describing both
    endpoints. Frame clicks are single only. Omit gesture.
    Mac: prefer ONE act(kind="batch", frame=latest_full_window_id, steps=[...])
    for 2..6 independent visible drags/clicks whose targets are already clear.
    Each step has kind, point, target description and (drag only) end_point.
    Example steps=[{"kind":"drag","point":[20,90],"end_point":[230,210],"target":"first box"},
    {"kind":"drag","point":[20,90],"end_point":[510,210],"target":"second box"}].
    Reuse a fixed source, never a prior landing. No typing, shortcuts, dialogs,
    submit, delete, force or actions depending on new content in a batch.
    The Mac checks each step, halts on change and returns progress and one
    updated image when safe. Inspect it, replan only what remains. Otherwise
    use one gesture per frame.
    REPLAN means reconsider using fresh evidence,
    not a request for manual approval. Do not replay an uncertain action.
    set_value replaces the whole field in one operation. For key, verify focus,
    omit target and pass one chord in keys (e.g. ["command","f"] on macOS).
    scroll takes target and amount. On Mac a frame point on the visible pane
    also works for scroll, with positive amount down, negative up.
    For visual work on Mac prefer next_frame=true for frame clicks, moves,
    drags and scrolls. Inspect this updated image directly. A key can also
    request next_frame=true with the latest frame and no point, after checking
    focus. For visual work after type, include its full-window frame,
    focused field ref and next_frame=true to see the verified result.
    Fresh AX focus is a new observation. Reuse it if it confirms the
    intended field, without a redundant tree call. A refused drag may include a new hover
    view for REPLAN. Inspect the result. A line touching a shape does not
    prove it is attached.
    wait takes seconds. window guards a title
    fragment or ref. check looks for a label. Changed controls are fresh
    observations with usable refs. verify reports
    pixel changes. expect_label checks an exact label
    in expect_region [x,y,w,h]. force requires explicit approval.
    """
    global _snapshot
    agent = _get_agent()
    if reason := agent._stop_reason():
        return f"STOPPED: {reason}. Wait for the user's instruction."
    if _interaction and _interaction.mouse.held:
        return "Finish the active gesture with gesture(action='up')."
    win_view = None
    win_auto = next_frame == "auto"
    win_feedback = bool(next_frame)
    if sys.platform == "win32":
        if kind == "key" and not keys:
            return ('NOT EXECUTED: missing keys. Supply one chord as a JSON array in keys, '
                    'for example ["ctrl","f"]. Never infer keys from text or a screenshot.')
        if control_name:
            return (
                "NOT EXECUTED: Windows controls use a name or ref. For images use a frame gesture."
            )
        visual = (
            steps is not None
            or kind in ("drag", "batch")
            or point is not None
            or end_point is not None
        )
        if visual:
            from .win_frames import ImageActions

            batch = steps is not None or kind == "batch"
            if (
                not frame
                or not _interaction
                or action_json is not None
                or force
                or buttons is not None
                or text is not None
                or keys is not None
                or (gesture and (batch or kind != "click"))
                or seconds != 1
                or check
                or expect_label
                or expect_region is not None
                or (amount and kind != "scroll")
            ):
                return "NOT EXECUTED: Windows image gesture needs one frame and no other input."
            if batch:
                if (
                    kind not in (None, "batch")
                    or not steps
                    or not 2 <= len(steps) <= 6
                    or target
                    or point is not None
                    or end_point is not None
                ):
                    return "NOT EXECUTED: use kind=batch, full window frame and 2..6 independent steps."
                try:
                    tasks = [_FrameStep.model_validate(step) for step in steps]
                except ValueError:
                    return "NOT EXECUTED: check the independent batch steps."
            else:
                if (
                    kind not in ("click", "move", "drag", "scroll")
                    or point is None
                    or not target.strip()
                    or (kind == "scroll" and not amount)
                ):
                    return "NOT EXECUTED: provide point, description and a supported image action."
                tasks = [
                    SimpleNamespace(
                        kind=kind,
                        point=point,
                        end_point=end_point,
                        target=target,
                        amount=amount,
                        gesture=gesture,
                    )
                ]
            _arm_cross(agent)
            _reset_snapshot(agent)
            try:
                return ImageActions(agent, _interaction, _config, window.strip()).run(
                    frame, tasks, batch, next_frame, verify=verify
                )
            finally:
                _finish_input(agent, False)
        if frame or next_frame:
            if not frame and kind in ("key", "type") and window.strip() and _interaction:
                frame = _interaction.frames.last_id
            if (
                not frame
                or not _interaction
                or kind not in ("key", "type")
                or action_json is not None
                or buttons is not None
                or verify
                or check
                or force
                or expect_label
                or expect_region is not None
                or amount
                or seconds != 1
                or (kind == "key" and (target or text is not None or not keys))
                or (kind == "type" and (not text or keys or (target and not is_ref(target))))
            ):
                return (
                    "NOT EXECUTED: Windows key/type needs a current frame for feedback. "
                    "Use one chord or focused text. Without frame or window omit next_frame."
                )
            try:
                win_view = _interaction.frames.source(
                    agent, frame, _config, window.strip(), keyboard=True
                )
            except (ValueError, RuntimeError, OSError) as exc:
                return f"NOT EXECUTED: {exc} Inspect the intended field before input."
            if kind == "type" and target:
                if win_view.field is None or target != win_view.field.id:
                    return "NOT EXECUTED: use the focused edit ref from this image."
                _snapshot = Observation(elements=[win_view.field])
            frame, next_frame = "", False
    if steps is not None or kind == "batch":
        if (sys.platform != "darwin" or kind not in (None, "batch") or force or verify
                or action_json is not None or buttons is not None or target or control_name
                or point is not None or end_point is not None or gesture or text is not None
                or keys is not None or amount or seconds != 1 or check or expect_label
                or expect_region is not None):
            return "NOT EXECUTED: use only Mac batch, frame, steps and optional window. REPLAN."
        return _mac_batch(agent, frame, steps, window.strip())
    if next_frame and (sys.platform != "darwin" or not frame
                       or kind not in ("click", "move", "drag", "scroll", "key", "type")):
        return ("NOT EXECUTED: next_frame requires a current Mac frame. For a key "
                "without one, verify focus and omit next_frame. Do not reuse an expired frame.")
    if verify and not agent.view.enabled:
        return "Visual feedback is disabled. Retry without verify."
    if window.strip() and not agent.backend.window_matches(window.strip()):
        return _mac_replan(
            agent, "NOT EXECUTED: Foreground title does not match. Observe again."
            + _rename_hint(agent, window), window, refresh=False
        )
    if gesture and (kind != "click" or buttons is not None or action_json is not None):
        raise ValueError("Use gesture only with a single click target.")
    if control_name and (
        sys.platform != "darwin" or kind != "click" or not is_ref(target.strip())
        or not target.strip().startswith("e") or frame or point is not None
        or action_json is not None or buttons is not None
    ):
        return "NOT EXECUTED: use control_name only with kind=click and a Mac button ref."
    # A literal name (or a sequence) performs its own tree lookup. Do not
    # carry a name like "OK" into a new dialog that opened since observation.
    previous_surface = None
    if sys.platform == "darwin" and hasattr(agent.backend, "observed_surface"):
        previous_surface = agent.backend.observed_surface()
    frame_target = None
    previous_frame = None
    # A key can request the same image area as feedback. It still needs an
    # independent, already observed focus. Do not read or repair focus here.
    key_view = next_frame and kind == "key"
    type_view = next_frame and kind == "type"
    if type_view:
        # No literal lookup or fresh binding. The latest full-window image
        # must already have established this exact focused field.
        if (_mac_frames is None or not _mac_frames.frame_focus
                or _mac_frames.frame_focus[0] != frame or not is_ref(target.strip())
                or not target.strip().startswith("e") or not text or point is not None
                or end_point is not None or keys is not None or buttons is not None
                or action_json is not None or force or verify or check or amount or seconds != 1
                or expect_label or expect_region is not None or not agent.view.enabled
                or not _config.agent.vision):
            return "NOT EXECUTED: use type with its current focused field, text and full-window frame."
        try:
            previous_frame = _mac_frames._current(agent.backend, frame)
            agent.backend.require_key_focus()
            if agent.backend.focus_token() != _mac_frames.frame_focus[1]:
                raise TargetUnavailable("Focused field changed.")
        except (RuntimeError, OSError, ValueError) as exc:
            return _mac_replan(agent, f"NOT EXECUTED: {exc}", window)
    if key_view:
        if (_mac_frames is None or point is not None or end_point is not None or target
                or buttons is not None or action_json is not None or force or text is not None
                or amount or seconds != 1 or not keys or expect_label or expect_region is not None):
            return "NOT EXECUTED: use one key chord, frame and next_frame without other input."
        if not agent.view.enabled or not _config.agent.vision:
            return "NOT EXECUTED: image capture disabled."
        try:
            previous_frame = _mac_frames._current(agent.backend, frame)
        except (RuntimeError, OSError, ValueError) as exc:
            return _mac_replan(agent, f"NOT EXECUTED: {exc} Inspect a new vision frame.", window)
    if not (key_view or type_view) and (frame or point is not None or end_point is not None or kind == "drag"):
        if sys.platform != "darwin" or _mac_frames is None:
            return "NOT EXECUTED: this action requires a Mac vision frame."
        if (not frame or point is None or buttons is not None or action_json is not None
                or text is not None or keys or (amount and kind != "scroll")
                or gesture or force or seconds != 1
                or expect_label or expect_region is not None or is_ref(target.strip())):
            return _mac_replan(agent, "NOT EXECUTED: do not combine a frame point with "
                               "a ref, gesture, force, other input or an OCR guard.", window)
        from .macos_tools import DragImageChanged, frame_action

        try:
            if next_frame:
                if not agent.view.enabled or not _config.agent.vision:
                    return "NOT EXECUTED: image capture disabled."
                previous_frame = _mac_frames._current(agent.backend, frame)
            action, frame_target = frame_action(
                agent, _mac_frames, frame, point, kind, target, end_point, amount
            )
        except DragImageChanged as exc:
            if previous_frame is None:
                return _mac_replan(agent, f"NOT EXECUTED: {exc} Inspect a new vision frame.", window)
            with _mac_reading(agent, "重新观察"):
                return _mac_next_frame(
                    agent, previous_frame, window.strip(),
                    f"NOT EXECUTED: {exc} REPLAN: no motion or press.",
                    hover=exc.start, cursor=exc.cursor,
                )
        except (RuntimeError, OSError, ValueError, TypeError) as exc:
            return _mac_replan(agent, f"NOT EXECUTED: {exc} Inspect a new vision frame.", window)
        _snapshot = Observation(source="visual")
    elif buttons is not None:
        if kind is None:
            kind = "click"
        if (
            kind != "click"
            or action_json is not None
            or target
            or text is not None
            or keys
            or amount
            or force
        ):
            raise ValueError("Use kind=click with buttons alone, without force.")
        try:
            actions = _plan_buttons(agent, buttons)
        except ValueError as exc:
            return f"NOT EXECUTED: {exc}"
    elif action_json is not None:
        # Older clients can still send the original argument. Keep it out
        # of the advertised schema so models never need double-encoded JSON.
        if kind or target or text is not None or keys or amount or seconds != 1:
            raise ValueError("Use flat fields or the legacy action_json argument, not both")
        action = parse_action(action_json) if isinstance(action_json, str) else action_json
    else:
        if not kind:
            raise ValueError("kind is required")
        target = target.strip()
        candidates = ""
        if (kind in TARGETED or kind == "type") and target and not is_ref(target):
            candidates = _read(agent, query=target, limit=8, positions=True)
            if sys.platform == "darwin" and candidates.startswith(("STOPPED", "NOT READY", "Local observation unavailable")):
                return "NOT EXECUTED: " + candidates
        try:
            action = resolve(_snapshot, kind, target, text, keys, amount, seconds)
            if gesture:
                action.gesture = gesture
        except ValueError as exc:
            context = candidates
            if not context and is_ref(target) and (_snapshot.elements or _snapshot.targets):
                context = "Use current refs. Compare nearby labels and control states."
            message = f"NOT EXECUTED: {exc}\n{context}".strip()
            if sys.platform == "darwin":
                if is_ref(target):
                    if _snapshot.elements or _snapshot.targets:
                        return message + "\nREPLAN: keep the latest refs or inspect vision. Never replay uncertain input."
                    return _mac_replan(agent, message, window)
                if "REPLAN" not in message:
                    message += "\n" + _MAC_VISUAL
            return message

    if previous_surface is not None and previous_surface != agent.backend.observed_surface():
        return _mac_replan(
            agent, "NOT EXECUTED: dialog or window changed during lookup. Inspect its options.",
            window, refresh=False,
        )
    if buttons is None:
        if sys.platform == "darwin":
            from .backends.macos import WindowBindingLost
            from .macos_tools import bind_action, check_button_name

            if action_json is not None or is_ref(target.strip()):
                try:
                    check_button_name(action, _snapshot, control_name)
                except TargetUnavailable as exc:
                    return f"NOT EXECUTED: {exc} REPLAN: verify the intended button before clicking."
            try:
                action = bind_action(agent.backend, action, _snapshot, legacy=action_json is not None)
            except (TargetUnavailable, WindowBindingLost) as exc:
                return _mac_replan(agent, f"NOT EXECUTED: {exc}", window)
        actions = [action]
    # A connection test must not install a global hook or spawn a GUI on macOS.
    quiet_wait = (
        sys.platform == "darwin"
        and actions[0].kind == "wait"
        and actions[0].seconds <= 2
        and agent.overlay is None
    )
    if not quiet_wait:
        _arm(agent)
    try:
        if sys.platform == "darwin" and agent.overlay:
            agent.overlay.activity("核对目标", busy=True)
        if window.strip() and not agent.backend.window_matches(window.strip()):
            return _mac_replan(
                agent, "NOT EXECUTED: Foreground changed during lookup.", window, refresh=False
            )
        if expect_label.strip() or expect_region is not None:
            if (
                not window.strip()
                or not expect_label.strip()
                or not expect_region
                or len(expect_region) != 4
                or min(expect_region[2:]) < 1
                or not agent.view.enabled
            ):
                return "NOT EXECUTED: guard requires window, exact label and region."
            agent.backend.check_foreground()
            img, origin = agent.backend.capture(tuple(expect_region))
            found = agent.view.ocr.search(img, origin, "".join(expect_label.casefold().split()))
            agent.backend.check_foreground()
            if sum(t["text"].strip() == expect_label.strip() for t in found) != 1:
                return _mac_replan(
                    agent, "NOT EXECUTED: expected label not uniquely present. Check context.", window
                )
        before = agent.backend.capture() if verify else None
        expired_frame = ""
        if _mac_frames and actions[0].kind != "wait":
            try:
                _mac_frames.check_deletion(agent.backend, actions[0],
                                           confirmed_frame=frame if key_view else "")
            except TargetUnavailable as exc:
                return _mac_replan(agent, f"NOT EXECUTED: {exc}", window, refresh=False)
            _mac_frames.clear()
        if _interaction and actions[0].kind != "wait":
            if (
                actions[0].kind == "key"
                and hasattr(_interaction.frames, "review_escape")
                and (warning := _interaction.frames.review_escape(actions[0].keys))
            ):
                return warning
            # A failed lookup produced no input. Keep a valid frame for a visual alternative.
            expired_frame = getattr(_interaction.frames, "last_id", "")
            _interaction.frames.clear()
        typing_focus = None
        if sys.platform == "darwin" and kind == "type":
            from .macos_tools import focus_before_read

            typing_focus = focus_before_read(agent.backend)
        focus = tab_focus(agent.backend, actions[0].keys if actions[0].kind == "key" else None)
        for index, action in enumerate(actions):
            record = agent.perform(
                action,
                _snapshot,
                step=index + 1,
                force=force,
                require_target=action_json is None,
                native_only=buttons is not None,
                **({"frame_target": frame_target} if frame_target else {}),
                **(
                    {
                        "before_motion": lambda: win_view.guard(
                            agent.backend, window.strip(), keyboard=True
                        )
                    }
                    if win_view
                    else {}
                ),
            )
            if not record.ok:
                if record.error and record.error.startswith("blocked by safety policy"):
                    if sys.platform == "win32" and hasattr(agent.backend, "remember_blocked_close"):
                        agent.backend.remember_blocked_close(action.keys)
                    return (
                        f"BLOCKED by safety policy: {record.error.split(': ', 1)[1]}. "
                        "Stop this operation, including equivalent clicks. Only if the user "
                        "explicitly approved this exact action and target may act use force. "
                        "Otherwise ask for confirmation."
                    )
                _reset_snapshot(agent)
                if agent._stop_reason():
                    progress = f" completed={index}/{len(buttons)}." if buttons else ""
                    return f"STOPPED: {record.error}.{progress} Wait for the user's instruction."
                if buttons:
                    return (
                        f"PARTIAL: completed={index}/{len(buttons)}. Inspect before continuing. "
                        f"Do not replay completed presses. {record.error}"
                    )
                if record.failure == "not_executed":
                    # The same control tree can represent a canvas, a node and
                    # its connection handle. Return the requested image when a
                    # pre-press check refused a drag, never on partial dispatch.
                    if previous_frame is not None and action.kind == "drag":
                        return _mac_next_frame(
                            agent, previous_frame, window.strip(),
                            f"NOT EXECUTED: {record.error} REPLAN: no drag started.",
                            hover=frame_target,
                        )
                    return _mac_replan(agent, f"NOT EXECUTED: {record.error}", window)
                if record.failure == "unverified":
                    return _mac_replan(
                        agent, f"UNVERIFIED: {record.error}. Inspect the result before any further "
                        "input. Do not replay.", window
                    )
                return _mac_replan(agent, f"FAILED: {record.error}", window)
        if _mac_frames:
            _mac_frames.after_input(action, frame_target)
        origin = None
        if action.kind in ("set_value", "invoke_element"):
            origin = next((e for e in _snapshot.elements if e.id == action.element_id), None)
        if action.kind not in ("move", "wait"):
            # Drop the backend focus token too. A new observation or post-click
            # readback can establish the next keyboard target.
            _reset_snapshot(agent)
        result = (
            f"executed: {action.kind}"
            if not buttons
            else f"executed: completed={len(buttons)}/{len(buttons)}"
        )
        if record.feedback:
            result += " " + record.feedback
        if frame_target and action.kind == "click":
            result += (" Click only. A style panel does not identify the selection. "
                       "Before Delete, inspect selection handles in a post-click image and verify focus.")
        if sys.platform == "darwin" and action.kind == "type":
            result += " Refs expired. Do not retype. For more text, inspect the field first."
            if not type_view:
                result += " For a key now omit frame and next_frame."
            elif typing_focus is None or "verified by field readback" not in (record.feedback or ""):
                return result + " REPLAN: inspect the field. No automatic image after uncertain input."
            if "readback unconfirmed" in result:
                result += " REPLAN: check this field with vision before deciding what remains."
        result += tab_feedback(agent.backend, focus, agent._wait)
        if win_view:
            if kind == "type" and "verified by field readback" not in result:
                return result + " REPLAN. Read the original field before further input."
            if win_feedback:
                return _interaction.frames.feedback(
                    agent, win_view, window.strip(), result, keyboard=kind == "type", auto=win_auto
                )
        if expired_frame:
            result += f" Frame {expired_frame} expired after input."
        feedback = action_json is None and kind in ("click", "set_value") and not next_frame
        if before or check.strip() or feedback:
            try:
                agent._wait(0.12)
                if before:
                    result += "\n" + pixel_diff(before, agent.backend.capture())
                if check.strip():
                    agent._wait(0)
                    if sys.platform == "darwin" and hasattr(agent.backend, "check_foreground"):
                        agent.backend.check_foreground()
                    fresh = _read(agent, query=check.strip(), limit=3)
                    if _snapshot.elements or _snapshot.targets:
                        result += "\nobserved: " + fresh
                    else:
                        if sys.platform == "darwin":
                            result += "\nResult not seen yet. Do not replay. " + fresh
                        else:
                            result += "\nResult not seen yet. Observe again before retrying."
                elif feedback:
                    agent._wait(0)
                    _snapshot, changed = agent.view.changes(origin=origin)
                    if changed:
                        result += "\n" + changed
            except Exception as exc:  # noqa: BLE001 - preserve success even if the check fails
                result += f"\nCheck unavailable: {exc}. Do not repeat the action blindly."
                if sys.platform == "darwin":
                    return _mac_replan(agent, result, window, refresh=False)
        if previous_frame is not None:
            return _mac_next_frame(agent, previous_frame, window.strip(), result,
                                   include_focus=not check.strip(),
                                   required_focus=typing_focus if type_view else None)
        if (sys.platform == "darwin" and not check.strip() and not force
                and hasattr(agent.backend, "observe_focus")
                and (kind == "key" or (kind == "type" and typing_focus is not None
                                      and "verified by field readback" in (record.feedback or "")))):
            from .macos_tools import focus_before_read

            try:
                if kind == "key":
                    agent._wait(0.12)
                current = typing_focus if kind == "type" else focus_before_read(agent.backend)
                result += "\n" + _mac_focus(agent, current, keyboard_only=kind == "type")
            except InterruptedError:
                _reset_snapshot(agent)
                return result + " STOPPED after dispatch. Wait for user instruction."
        return result + _rename_hint(agent, window)
    finally:
        if not quiet_wait and sys.platform == "darwin":
            _mac_idle(agent)
        elif not quiet_wait:
            _windows_idle(agent)


def _arm_cross(agent):
    if _interaction and _interaction.mouse.held:
        raise RuntimeError("Complete the active drag before changing apps")
    _arm(agent)


def _disarm(agent, *, preserve_view=False, end=False):
    global _armed_until, _snapshot
    _armed_until = 0.0
    if not preserve_view:
        _snapshot = Observation()
        if _interaction:
            _interaction.frames.clear()
    _windows_idle(agent, end=end)


def _reset_snapshot(agent=None):
    global _snapshot
    _snapshot = Observation()
    active = agent or _agent
    if active is not None and hasattr(active.backend, "invalidate_observation"):
        active.backend.invalidate_observation()


def _finish_input(agent, held):
    _windows_idle(agent, held=held)


if sys.platform == "win32":
    from .cross_app import register
    from .interaction import Interaction

    _interaction = Interaction()
    _interaction.register(mcp, _get_agent, _arm, _finish_input, _reset_snapshot, _config)

    register(mcp, _get_agent, _arm_cross, _disarm, _interaction)
elif sys.platform == "darwin":
    from .macos_tools import register

    _mac_frames = register(
        mcp, lambda: _get_agent(), _reset_snapshot, _config, arm=_arm_cross, disarm=_mac_idle,
        reading=_mac_reading, finish=_mac_finish, observe_focus=_mac_focus,
    )


def _step_result(record):
    if record.ok:
        if record.action.kind == "done":
            return record.action.result or "done"
        return record.feedback or "ok"
    status = {"not_executed": "NOT EXECUTED", "unverified": "UNVERIFIED"}.get(
        record.failure, "FAILED"
    )
    return f"{status}: {record.error}"


def run_task(task: str) -> str:
    """Autonomous loop using a separately configured OpenAI-compatible model."""
    global _snapshot, _armed_until
    agent = _get_agent()
    _snapshot = Observation()
    if agent.brain is None:
        cfg = _config.llm
        agent.brain = Brain(
            base_url=cfg.base_url,
            api_key=_config.resolved_api_key(),
            model=cfg.model,
            temperature=cfg.temperature,
        )
    _arm_cross(agent)
    if _mac_frames:
        _mac_frames.clear()
    if _interaction:
        _interaction.frames.clear()
    try:
        records = agent.run(task)
        return "\n".join(
            f"step {r.step} [{r.observation_source}] {r.action.kind} -> {_step_result(r)}"
            for r in records
        )
    finally:
        _armed_until = 0.0


if os.environ.get("COMPUTER_USE_DIRECT_ONLY") != "1":
    mcp.tool()(run_task)


def main():
    try:
        mcp.run()
    finally:
        if _interaction:
            _interaction.release()
        if _hotkey:
            _hotkey.stop()
        if _agent and _agent.overlay:
            _agent.overlay.stop()


if __name__ == "__main__":
    main()
