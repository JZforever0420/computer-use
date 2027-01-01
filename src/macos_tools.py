"""Guarded window selection, foreground vision and permission requests on macOS."""

from __future__ import annotations

from typing import Literal

from mcp.server.fastmcp import Image
from pydantic import StrictBool

from .backends.macos import WindowBindingLost
from .execution import TargetUnavailable
from .models import Observation
from .perception import compact_tree, merge_button_labels
from .vision_frames import VisionFrames

Permission = Literal["accessibility", "screen_recording", "input_monitoring"]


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


def bind_action(backend, action, snapshot, *, legacy=False):
    """Resolve implicit input and legacy calls against the current observation, too."""
    if action.kind == "type":
        fields = [
            el for el in snapshot.elements if el.enabled and el.focused
            and el.role in {"AXTextField", "AXTextArea", "AXComboBox"}
        ]
        if len(fields) != 1 or action.element_id not in (None, fields[0].id):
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


def register(mcp, get_agent, reset_snapshot, config, *, arm=None, disarm=None):
    frames = VisionFrames()

    @mcp.tool()
    def switch_app(bundle_id: str, title: str = "", launch: StrictBool = False) -> str:
        """打开、启动或切换 Mac 应用。Open an installed Mac app by exact bundle ID.
        To open TextEdit from a cold start use bundle_id="com.apple.TextEdit", launch=true.
        Only set launch=true when asked to open the app. Reuse a running instance.
        Default is switch only. Omit title for a new window with an unknown name.
        Otherwise use its exact full title if known or if there are several windows.
        No file paths, URLs, commands, typing or screen capture. Observe before input.
        A failed switch blocks other windows. Pass an empty bundle_id and no
        title to release the selection when the task is over.
        """
        agent = get_agent()
        if reason := agent._stop_reason():
            return f"STOPPED: {reason}. Wait for the user's instruction."
        reset_snapshot()
        frames.clear()
        agent.pointer_guard.clear()
        agent.view.reset_window()
        agent.backend.begin_switch()
        try:
            if arm and bundle_id:
                arm(agent)
            if launch:
                return agent.backend.switch_app(bundle_id, title, launch=True)
            return agent.backend.switch_app(bundle_id, title)
        except InterruptedError as exc:
            return f"STOPPED: {exc}. Wait for the user's instruction."
        except (TargetUnavailable, WindowBindingLost) as exc:
            return (
                f"NOT READY: {exc} REPLAN: verify the original app and exact window. "
                "Do not repeat a launch or send input to a different window."
            )
        finally:
            if disarm and bundle_id:
                disarm(agent)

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
        Use observe for actionable refs. No full display capture or screenshot file."""
        agent = get_agent()
        agent._wait(0)
        if not agent.view.enabled or not config.agent.vision:
            raise ValueError("Image capture disabled")
        backend = agent.backend
        reset_snapshot()
        title = window.strip()
        if title and not backend.window_matches(title):
            frames.clear()
            raise ValueError("Window mismatch. No image captured.")
        if frame:
            if region is None:
                raise ValueError("Provide a region within the previous frame to zoom.")
            region = frames.map_region(backend, frame, region)
        info, data = frames.capture(
            backend, region=region, grid=grid, max_side=max_side, source_frame=frame or None
        )
        if title and not backend.window_matches(title):
            frames.clear()
            raise RuntimeError("Window changed. Image discarded.")
        agent._wait(0)
        return [info, Image(data=data, format="png")]

    return frames
