"""Safety policy: detect dangerous actions and require a second confirmation.

The model is also asked to self-check (see brain.py prompt), but this
layer is the hard stop: irreversible or sensitive actions are blocked
until a confirmer approves them. Confirmation channels differ by entry
point — interactive prompt in the CLI, reject-and-report in MCP (the
calling agent asks the user, then re-issues with force=True).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .models import Action


class RiskLevel(str, Enum):
    SAFE = "safe"
    HIGH = "high"  # requires second confirmation


@dataclass
class RiskAssessment:
    level: RiskLevel
    reason: str = ""


# Key combinations that are destructive or system-level (stored normalized).
_DANGEROUS_KEYS: set[tuple[str, ...]] = {
    ("command", "q"),  # quit the application
    ("command", "w"),  # close the current window or tab
    ("alt", "command", "esc"),  # force quit
    ("command", "ctrl", "q"),  # lock
    ("command", "q", "shift"),  # log out
    ("alt", "command", "q", "shift"),
    ("backspace", "command"),  # move to Trash
    ("command", "delete"),
    ("alt", "backspace", "command"),
    ("alt", "command", "delete"),
    ("backspace", "command", "shift"),  # empty Trash
    ("command", "delete", "shift"),
    ("alt", "backspace", "command", "shift"),
    ("alt", "command", "delete", "shift"),
    ("alt", "f4"),  # close window
    ("ctrl", "delete", "shift"),  # clear history / recycle bin ops
    ("alt", "ctrl", "delete"),  # security screen
    ("l", "win"),  # lock
    ("ctrl", "esc", "shift"),  # task manager (can kill processes)
}

# Substrings in typed / set text that suggest sensitive operations.
_SENSITIVE_TEXT = (
    "password", "密码", "passwd", "secret", "api key", "apikey",
    "rm -rf", "format", "格式化", "转账", "付款", "支付", "pay now",
    "delete all", "清空", "drop table",
)

# Element names that suggest irreversible actions.
_DANGEROUS_NAMES = (
    "delete", "删除", "uninstall", "卸载", "format", "格式化",
    "factory reset", "恢复出厂", "sign out", "注销", "log out",
    "send", "发送", "pay", "付款", "支付", "purchase", "购买",
    "discard", "放弃", "overwrite", "覆盖", "empty recycle", "清空回收站",
)


def _normalize(keys: list[str]) -> tuple[str, ...]:
    aliases = {
        "cmd": "command", "meta": "command", "⌘": "command",
        "option": "alt", "⌥": "alt", "control": "ctrl", "⌃": "ctrl",
        "⇧": "shift", "del": "delete", "escape": "esc",
        "shiftleft": "shift", "shiftright": "shift",
        "ctrlleft": "ctrl", "ctrlright": "ctrl",
        "optionleft": "alt", "optionright": "alt", "altleft": "alt", "altright": "alt",
    }
    names = (part.strip().lower() for key in keys for part in key.split("+") if part.strip())
    return tuple(sorted({aliases.get(name, name) for name in names}))


class SafetyPolicy:
    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = enabled

    def assess(self, action: Action, *, element_name: str = "") -> RiskAssessment:
        if not self.enabled:
            return RiskAssessment(RiskLevel.SAFE)
        if action.kind == "key" and action.keys and _normalize(action.keys) in _DANGEROUS_KEYS:
            return RiskAssessment(RiskLevel.HIGH, f"destructive key combo: {action.keys}")
        if action.kind in ("type", "set_value") and action.text:
            lowered = action.text.lower()
            for token in _SENSITIVE_TEXT:
                if token.lower() in lowered:
                    return RiskAssessment(RiskLevel.HIGH, f"sensitive text contains {token!r}")
        if action.kind in ("invoke_element", "set_value", "click", "drag") and element_name:
            lowered = element_name.lower()
            for token in _DANGEROUS_NAMES:
                if token.lower() in lowered:
                    return RiskAssessment(RiskLevel.HIGH, f"element name suggests irreversible action: {element_name!r}")
        return RiskAssessment(RiskLevel.SAFE)
