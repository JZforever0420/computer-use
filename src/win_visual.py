"""Compact Windows evidence in the model's image coordinates. Never send input here."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
from math import dist
from typing import Annotated, Literal

import cv2
import numpy as np
from pydantic import BeforeValidator, StrictBool

from .matching import fold


def _feedback_mode(value):
    if value == "true":
        return True
    if value == "false":
        return False
    return value


FeedbackMode = Annotated[StrictBool | Literal["auto"], BeforeValidator(_feedback_mode)]


@dataclass(frozen=True)
class Icon:
    label: str
    center: tuple[int, int]
    bounds: tuple[int, int, int, int]


def projected_icons(controls, state):
    """Project native controls through the actual resize, including negative origins."""
    left, top, width, height = state.bounds
    w, h = state.size
    seen = set()
    icons = []
    for name, rect in controls:
        x, y, r, b = rect
        label = " ".join(name.split())
        if (
            not label
            or len(label) > 32
            or not (left <= x < r <= left + width and top <= y < b <= top + height)
        ):
            continue
        u, v = (r - x) * w / width, (b - y) * h / height
        if min(u, v) < 4 or max(u, v) > 110 or u > 4 * v:
            continue
        cx, cy = (x + r) // 2, (y + b) // 2
        pos = ((cx - left) * w // width, (cy - top) * h // height)
        if (label, pos) in seen:
            continue
        seen.add((label, pos))
        icons.append(Icon(label, pos, rect))
    return icons


def button_hints(icons, state):
    """Show only small, uniquely named controls close to other controls."""
    counts = Counter(icon.label for icon in icons)
    scale = state.size[0] / state.bounds[2]
    distinct = [
        i
        for i in icons
        if counts[i.label] == 1
        and 2 <= len(i.label) <= 12
        and not i.label.isdecimal()
        and not any(
            t in fold(i.label)
            for t in (
                "@",
                "登录",
                "账户",
                "帐户",
                "个人资料",
                "头像",
                "帐号",
                "账号",
                "profile",
                "signin",
                "account",
                "login",
            )
        )
        and i.center[1] >= 10
    ]
    near = []
    for item in distinct:
        x, y, r, b = item.bounds
        if max(r - x, b - y) * scale > 35:
            continue
        neighbors = sum(0 < dist(item.center, other.center) <= 46 for other in distinct)
        if neighbors >= 2:
            near.append(item)
    if not near:
        return ""
    # Prefer repeated rows of small icons over window chrome.
    near.sort(
        key=lambda icon: (
            -sum(0 < dist(icon.center, other.center) <= 36 for other in distinct),
            icon.center,
        )
    )
    near = near[:20]
    near.sort(key=lambda icon: (icon.center[1] // 5, icon.center[0]))
    parts = [f"{i.label}({i.center[0]},{i.center[1]})" for i in near[:24]]
    return "Native icon centers (image pixels, verify visually): " + " ".join(parts)


def _matches(label, description):
    word = fold(label)
    return bool(word and (word == description or len(word) >= 2 and word in description))


def conflict(point, description, caption, icons, state):
    """A nearby match is a hint, not permission to redirect a press."""
    intent = fold(description)
    if not intent or _matches(caption, intent):
        return ""
    x, y = point
    left, top, width, height = state.bounds
    w, h = state.size
    pixel = ((x - left) * w // width, (y - top) * h // height)
    nearby = [
        item for item in icons if _matches(item.label, intent) and dist(item.center, pixel) <= 50
    ]
    for item in nearby:
        l, t, r, b = item.bounds
        if l <= x < r and t <= y < b and not caption:
            return ""
    if not nearby and fold(caption) in {
        "关闭",
        "close",
        "退出",
        "quit",
        "删除",
        "delete",
        "发送",
        "send",
    }:
        return (
            f"Native hit {caption!r} differs from your description. Confirm the intended control."
        )
    if nearby:
        centers = " ".join(f"{i.label}{i.center}" for i in nearby[:4])
        return (
            f"Intended label conflicts with this hit ({caption or 'unnamed'}). "
            f"Possible centers in the original image: {centers}. Verify before choosing."
        )
    return ""


def straight_lines(image):
    """Find a short group of isolated parallel strokes. Avoid text, borders and filled shapes."""
    w, h = image.size
    if min(w, h) < 80 or w * h > 3_000_000:
        return ""
    gray = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY)
    bg = int(np.median(gray[::16, ::16]))
    mask = (gray < min(210, bg - 36) if bg >= 128 else gray > max(48, bg + 36)).astype(np.uint8)
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    if n > 4000:
        return ""
    strokes = [[], []]
    for box in stats[1:]:
        x, y, a, b, count = map(int, box)
        vertical = b > a
        size, thickness = max(a, b), min(a, b)
        if (
            min(x, y, w - x - a, h - y - b) < 4
            or size < max(38, 0.072 * (h if vertical else w))
            or thickness > min(14, size * 0.075)
            or count < a * b * 0.72
        ):
            continue
        strokes[int(vertical)].append((x, y, a, b))
    for v, group in enumerate(strokes):
        if not 2 <= len(group) <= 8:
            continue
        group.sort(key=lambda s: s[0] if v else s[1])
        if any(abs(a[1 - v] - b[1 - v]) < 12 for a, b in pairwise(group)):
            continue
        spans = [
            (y + b // 2, x, x + a - 1) if not v else (x + a // 2, y, y + b - 1)
            for x, y, a, b in group
        ]
        axis = "x,y1,y2" if v else "y,x1,x2"
        return (
            f"Possible parallel strokes ({axis}, image pixels): {spans}. Check against the image."
        )
    return ""
