"""Guarded window selection, foreground vision and permission requests on macOS."""

from __future__ import annotations

from typing import Literal

from mcp.server.fastmcp import Image

from .execution import TargetUnavailable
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


def register(mcp, get_agent, reset_snapshot, config, *, arm=None, disarm=None):
    frames = VisionFrames()

    @mcp.tool()
    def switch_app(bundle_id: str, title: str = "") -> str:
        """切换到 Mac 上已经打开的应用窗口。例如文本编辑 TextEdit 的 bundle_id
        为 com.apple.TextEdit。Activate one running app by exact macOS bundle ID.
        Use the exact full title if known or if there is more than one window.
        Does not launch, type, or capture the screen. Observe again before input.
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
            return agent.backend.switch_app(bundle_id, title)
        except TargetUnavailable as exc:
            return f"NOT READY: {exc} Do not send input."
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
        title = window.strip()
        if title and not backend.window_matches(title):
            frames.clear()
            raise ValueError("Window mismatch. No image captured.")
        if frame:
            if region is None:
                raise ValueError("Provide a region within the previous frame to zoom.")
            region = frames.map_region(backend, frame, region)
        reset_snapshot()
        info, data = frames.capture(
            backend, region=region, grid=grid, max_side=max_side, source_frame=frame or None
        )
        if title and not backend.window_matches(title):
            frames.clear()
            raise RuntimeError("Window changed. Image discarded.")
        agent._wait(0)
        return [info, Image(data=data, format="png")]

    return frames
