"""One-shot dispatch of an already prepared, explicitly approved draft.

The model supplies only an opaque local approval ID. Recipient, exact text,
window identity, bounds and OCR regions are fixed by the approving operator.
No typing, re-creating a draft, application launch or automatic retry.
"""

from __future__ import annotations

import json
import re
import time

from .models import Action, Observation


def _compact(s):
    return "".join(s.split())


def _read(agent, region):
    agent._wait(0)
    agent.backend.check_foreground()
    image, origin = agent.backend.capture(tuple(region))
    lines = agent.view.ocr.read(image, origin)
    agent.backend.check_foreground()
    return [v["text"].strip() for v in lines]


def dispatch_once(agent, ticket: str, activate, info: dict):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{16,64}", ticket):
        return "BLOCKED: invalid approval ID"
    folder = agent.output_dir / "approvals"
    approved = folder / (ticket + ".json")
    used = folder / (ticket + ".used")
    info["ok"] = False
    if used.exists():
        return "BLOCKED: approval consumed, do not retry"
    if not approved.is_file() or approved.is_symlink() or not agent.view.enabled:
        return "BLOCKED: approved draft or local recognition unavailable"
    cfg = json.loads(approved.read_text(encoding="utf-8-sig"))
    if cfg["expires"] <= time.time():
        return "BLOCKED: approval expired"
    expected = _compact(cfg["text"])
    marker = _compact(cfg["marker"])
    if not expected or not marker or marker not in expected or not cfg["recipient"].strip():
        return "BLOCKED: incomplete approval"
    title = cfg["window"]
    if not activate(title).startswith("Active window"):
        return "NOT EXECUTED: target not visible"
    b = agent.backend
    if tuple(b.bind_current(title)) != tuple(cfg["bounds"]) or b.binding != tuple(cfg["identity"]):
        return "NOT EXECUTED: window identity or geometry changed"
    agent._wait(0.18)
    if _read(agent, cfg["header"]) != [cfg["recipient"]]:
        return "NOT EXECUTED: recipient header not unique or different"
    if any(marker in _compact(t) for t in _read(agent, cfg["outbox"])):
        return "NOT EXECUTED: possible duplicate already visible"
    draft = _read(agent, cfg["draft"])
    if len(draft) != 1 or _compact(draft[0]) != expected:
        return "NOT EXECUTED: no exact draft match"
    if _read(agent, cfg["header"]) != [cfg["recipient"]]:
        return "NOT EXECUTED: header changed"
    agent._wait(0)
    b.check_foreground()
    if time.time() >= cfg["expires"] or not approved.is_file():
        return "BLOCKED: approval expired or revoked"
    try:
        with used.open("x", encoding="ascii") as claim:
            claim.write(str(time.time()))
    except FileExistsError:
        return "BLOCKED: already claimed"
    info["claimed"] = True
    record = agent.perform(Action(kind="key", keys=["enter"]), Observation())
    if not record.ok:
        return "UNVERIFIED: key dispatch uncertain. Approval consumed, never retry."
    info.update(ok=True, submitted=True)
    try:
        agent._wait(0.5)
        cleared = not any(marker in _compact(t) for t in _read(agent, cfg["draft"]))
        outgoing = sum(marker in _compact(t) for t in _read(agent, cfg["outbox"]))
        info.update(cleared=cleared, matches=outgoing)
        return f"Submitted once. Draft cleared={cleared}. Outgoing OCR matches={outgoing}. Never retry."
    except (InterruptedError, OSError, RuntimeError):
        return "Submitted once. Visual verification unavailable, never retry."
