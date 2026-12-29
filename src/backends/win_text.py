"""Literal Windows input and conservative, local-only text verification."""

from __future__ import annotations

import ctypes
import struct


def normalize_lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def send_literal(auto, text, guard, *, send=None):
    """Use the actual Win32 batch count. Never replay an uncertain prefix."""
    if send is None:
        send = ctypes.windll.user32.SendInput
    flags = auto.KeyboardEventFlag
    text = normalize_lines(text)
    for start in range(0, len(text), 64):
        guard()
        batch = []
        for (unit,) in struct.iter_unpack("<H", text[start : start + 64].encode("utf-16-le")):
            # A real Return is needed for line breaks in native editors.
            vk, scan, flag = (13, 0, 0) if unit == 10 else (0, unit, flags.KeyUnicode)
            batch.append(auto.KeyboardInput(vk, scan, flag))
            batch.append(auto.KeyboardInput(vk, scan, flag | flags.KeyUp))
        array = (auto.INPUT * len(batch))(*batch)
        sent = send(len(batch), array, ctypes.sizeof(auto.INPUT))
        if sent != len(batch):
            raise RuntimeError(
                f"Partial input possible ({sent}/{len(batch)} events). "
                "Read the field before continuing. Do not replay the text."
            )


def matches_edit(before: str | None, after: str | None, text: str, replace: bool) -> bool:
    """Check an exact replacement or one contiguous insertion, including spaces."""
    if after is None:
        return False
    text, after = normalize_lines(text), normalize_lines(after)
    if replace:
        return after == text
    if before is None:
        return False
    before = normalize_lines(before)
    if before == after or not text:
        return False
    # A UIA range can include an extra final paragraph delimiter. Compare the
    # unchanged prefix and suffix, allowing the insertion to replace a selection.
    pos = after.find(text)
    while pos != -1:
        tail = after[pos + len(text) :]
        if (
            len(before) >= pos + len(tail)
            and before.startswith(after[:pos])
            and before.endswith(tail)
        ):
            return True
        pos = after.find(text, pos + 1)
    return False
