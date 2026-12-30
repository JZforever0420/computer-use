"""Local stdio MCP. observe/act use the caller's model, without a second LLM."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from pydantic.json_schema import SkipJsonSchema

from .agent import Agent
from .backends import create_backend
from .brain import Brain, parse_action
from .config import load_config
from .edge import EdgeView, Mode, pixel_diff
from .hotkey import HotkeyStop, parse_combo
from .models import Action, Element, Gesture, Observation
from .overlay import create_overlay
from .safety import RiskLevel, SafetyPolicy
from .skill import INSTRUCTIONS, TARGETED, Kind, is_ref, resolve, select
from .visual import OcrLocator

mcp = FastMCP("computer", instructions=INSTRUCTIONS)
_config = load_config()
_agent: Agent | None = None
_snapshot = Observation()
_hotkey: HotkeyStop | None = None
_stop_event = threading.Event()
_armed_until = 0.0


_interaction = None


def _on_stop():
    if time.monotonic() < _armed_until:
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
        backend = create_backend()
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
    if _interaction and (_interaction.active or _interaction.mouse.watching):
        _stop_event.set()


def _ensure_listener():
    global _hotkey
    combo = parse_combo(_config.indicator.hotkey)
    if _hotkey is None and combo:
        _hotkey = HotkeyStop(combo=combo, on_stop=_on_stop)
        _hotkey.start()
        if sys.platform == "win32":
            _hotkey.watch_takeover(_takeover, on_pointer_input=_pointer_activity)


def _arm(agent):
    global _armed_until
    _ensure_listener()
    indicator = _config.indicator
    if indicator.overlay and agent.overlay is None:
        agent.overlay = create_overlay(indicator.hotkey)
        agent.overlay.start()
    _armed_until = float("inf")


def _read(agent, mode="auto", query="", limit=None, region=None, *, positions=False):
    global _snapshot
    _snapshot = Observation()
    _snapshot, text = agent.view.read(mode, query, limit, region, compact=True, positions=positions)
    return text


@mcp.tool()
def observe(
    query: str = "",
    mode: Mode = "auto",
    limit: int | None = None,
    region: list[int] | None = None,
    resume: bool = False,
    positions: bool = False,
    window: str = "",
) -> str:
    """Computer Use 桌面观察、查找按钮、输入框、文字和图标。Inspect the foreground. One observe(mode="tree",limit=80) gives window,
    focus and a compact control map. For a fixed panel read it once, then
    use act(kind="click",buttons=[names]). Refs expire after an action.
    Filter by query, limit (1..200), region [x,y,w,h]. auto tries controls,
    saved icons, then local OCR. icon requires a saved template name. pixels
    compares with the last pixels call. cursor returns the physical pointer location
    and pins it for verification before the next input.
    positions adds bounds. window guards the title. Resume only at user request.
    """
    if resume:
        _stop_event.clear()
    if _interaction and _interaction.mouse.held:
        return "Finish the active gesture with gesture(action='up')."
    agent = _get_agent()
    if reason := agent._stop_reason():
        return f"STOPPED: {reason}. Wait for the user's instruction."
    if window.strip() and not agent.backend.window_matches(window.strip()):
        return "NOT EXECUTED: window title mismatch. No screenshot taken."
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
    return _read(
        agent,
        mode,
        query,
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


@mcp.tool()
def act(
    action_json: SkipJsonSchema[Action | str | None] = None,
    force: bool = False,
    verify: bool = False,
    *,
    kind: Kind | None = None,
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
) -> str:
    """Computer Use 操作电脑、点击、输入、快捷键、保存和另存为。Operate the foreground window. Optional window guards a title fragment.
    kind=click: target by visible name or current ref. On a fixed panel prefer
    buttons=[2..12 names] in one call. Do not use refs across calls or mix
    targets and buttons. set_value replaces a named edit field with text.
    type inserts an entire string including newlines at focus (optional target).
    A verified field readback confirms exact text. Do not retype or repeat OCR.
    move takes target, key takes
    keys, scroll takes target and amount, wait takes seconds. check looks for a
    label. verify reports pixel changes. force requires explicit approval.
    Optional gesture for single targets: right, middle, double or triple.
    expect_label verifies one exact match in expect_region [x,y,w,h] before input.
    """
    global _snapshot, _armed_until
    agent = _get_agent()
    if reason := agent._stop_reason():
        return f"STOPPED: {reason}. Wait for the user's instruction."
    if _interaction:
        if _interaction.mouse.held:
            return "Finish the active gesture with gesture(action='up')."
        if kind != "wait" or action_json is not None:
            _interaction.frames.clear()
    if verify and not agent.view.enabled:
        return "Visual feedback is disabled. Retry without verify."
    if window.strip() and not agent.backend.window_matches(window.strip()):
        return "NOT EXECUTED: Foreground title does not match. Observe again."
    if gesture and (kind != "click" or buttons is not None or action_json is not None):
        raise ValueError("Use gesture only with a single click target.")
    if buttons is not None:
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
            candidates = _read(agent, query=target, limit=8)
        try:
            action = resolve(_snapshot, kind, target, text, keys, amount, seconds)
            if gesture:
                action.gesture = gesture
        except ValueError as exc:
            return f"NOT EXECUTED: {exc}\n{candidates}".strip()

    if buttons is None:
        actions = [action]
    _arm(agent)
    try:
        if window.strip() and not agent.backend.window_matches(window.strip()):
            return "NOT EXECUTED: Foreground changed during lookup."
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
                return "NOT EXECUTED: expected label not uniquely present. Check context."
        before = agent.backend.capture() if verify else None
        for index, action in enumerate(actions):
            record = agent.perform(
                action,
                _snapshot,
                step=index + 1,
                force=force,
                require_target=action_json is None,
                native_only=buttons is not None,
            )
            if not record.ok:
                if record.error and record.error.startswith("blocked by safety policy"):
                    return f"BLOCKED by safety policy: {record.error.split(': ', 1)[1]}. Ask for confirmation."
                _snapshot = Observation()
                if buttons:
                    return (
                        f"PARTIAL: completed={index}/{len(buttons)}. Inspect before continuing. "
                        f"Do not replay completed presses. {record.error}"
                    )
                return f"FAILED: {record.error}"
        if action.kind not in ("move", "wait"):
            _snapshot = Observation()
        result = (
            f"executed: {action.kind}"
            if not buttons
            else f"executed: completed={len(buttons)}/{len(buttons)}"
        )
        if record.feedback:
            result += " " + record.feedback
        feedback = action_json is None and kind in ("click", "set_value")
        if before or check.strip() or feedback:
            try:
                agent._wait(0.12)
                if before:
                    result += "\n" + pixel_diff(before, agent.backend.capture())
                if check.strip():
                    agent._wait(0)
                    fresh = _read(agent, query=check.strip(), limit=3)
                    if _snapshot.elements or _snapshot.targets:
                        result += "\nobserved: " + fresh
                    else:
                        result += "\nResult not seen yet. Observe again before retrying."
                elif feedback:
                    agent._wait(0)
                    _snapshot, changed = agent.view.changes()
                    if changed:
                        result += "\n" + changed
            except Exception as exc:  # noqa: BLE001 - preserve success even if the check fails
                result += f"\nCheck unavailable: {exc}. Do not repeat the action blindly."
        return result
    finally:
        _armed_until = time.monotonic() + 1.35
        if agent.overlay:
            agent.overlay.dismiss(0 if _stop_event.is_set() else 1.35)


def _arm_cross(agent):
    if _interaction and _interaction.mouse.held:
        raise RuntimeError("Complete the active drag before changing apps")
    _arm(agent)


def _disarm(agent):
    global _armed_until, _snapshot
    _snapshot = Observation()
    _armed_until = 0.0
    if _interaction:
        _interaction.frames.clear()
    if agent.overlay:
        agent.overlay.dismiss(0.35)


def _reset_snapshot():
    global _snapshot
    _snapshot = Observation()


def _finish_input(agent, held):
    global _armed_until
    _armed_until = time.monotonic() + (30.0 if held else 1.35)
    if agent.overlay:
        agent.overlay.dismiss(0.6)


if sys.platform == "win32":
    from .cross_app import register
    from .interaction import Interaction

    _interaction = Interaction()
    _interaction.register(mcp, _get_agent, _arm, _finish_input, _reset_snapshot, _config)

    register(mcp, _get_agent, _arm_cross, _disarm, _interaction)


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
    if _interaction:
        _interaction.frames.clear()
    try:
        records = agent.run(task)
        return "\n".join(
            f"step {r.step} [{r.observation_source}] {r.action.kind} -> "
            + ((r.action.result or "ok") if r.ok else f"FAILED: {r.error}")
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
