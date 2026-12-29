"""Per-process session grants for desktop observation, screenshots and input."""

from __future__ import annotations

import time


class Grants:
    def __init__(self, policy, clock=time.monotonic):
        self.policy = policy
        self.rules = {k.casefold(): v for k, v in policy.apps.items()}
        self.clock = clock
        self.grants = {}

    def check(self, exe, pid, operation, ask):
        name = exe.casefold()
        if name in {
            "consent.exe",
            "logonui.exe",
            "lockapp.exe",
            "credentialuibroker.exe",
            "winlogon.exe",
        }:
            raise PermissionError("Protected desktop window")
        mode = self.rules.get(name, self.rules.get("*", "control"))
        if mode == "drop" and operation == "control":
            raise PermissionError(
                "Draft-only destination. No click, key or submit. For a file use drag_file with an exact header."
            )
        if mode == "deny" or (mode == "read" and operation in {"control", "drop"}):
            raise PermissionError("Application access denied by local policy")
        if mode != "ask":
            return
        key = (name, pid, operation)
        now = self.clock()
        grant = self.grants.get(key)
        if (
            grant
            and now - grant[0] < 60 * self.policy.session_minutes
            and now - grant[1] < 60 * self.policy.idle_minutes
        ):
            self.grants[key] = (grant[0], now)
            return
        if not ask(exe, operation):
            raise PermissionError("Desktop permission not granted")
        self.grants[key] = (self.clock(), self.clock())


def verified_label_point(agent, point, label):
    """Only correct a single left click near an explicitly allowed navigation label."""
    backend = agent.backend
    if not label or not agent.view.enabled:
        raise PermissionError("No allowed label for this destination")
    backend.check_access("read")
    backend.check_foreground()
    x, y = point
    # Check one row near the proposed point. Refuse multiple exact labels.
    image, origin = backend.capture_visual((x - 260, y - 92, 520, 184))
    hits = agent.view.ocr.search(image, origin, "".join(label.casefold().split()))
    matches = [h["center"] for h in hits if h["text"].strip() == label]
    if len(matches) != 1:
        raise PermissionError("No unique allowed label at this point. Do not click.")
    cx, cy = matches[0]
    if abs(cx - x) > 160 or abs(cy - y) > 36:
        raise PermissionError("Allowed label too far from click. Inspect again.")
    backend.check_foreground()
    backend.check_points([(cx, cy)])
    return cx, cy
