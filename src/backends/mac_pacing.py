"""Timing for visible macOS actions. No event generation or application access."""

from __future__ import annotations

from math import ceil, hypot, sqrt


def trajectory(start, end, bounds):
    """Absolute deadlines and logical points on a gentle quadratic Bézier arc."""
    x, y = start
    dx, dy = end[0] - x, end[1] - y
    length = hypot(dx, dy)
    if not length:
        return
    duration = min(0.80, 0.09 + 0.021 * sqrt(length))
    count = ceil(duration * 60)
    # The curve stays inside the window when both endpoints are inside.
    # Stay close to the straight line for fine adjustments and long moves.
    bend = min(0.09, 36 / length) if length >= 30 else 0
    cx, cy = x + dx / 2 - dy * bend, y + dy / 2 + dx * bend
    left, top, width, height = bounds
    if width > 0 and height > 0 and left <= x < left + width and top <= y < top + height:
        cx = max(left, min(left + width - 1, cx))
        cy = max(top, min(top + height - 1, cy))
    previous = start
    for frame in range(1, count + 1):
        t = frame / count
        # Minimum-jerk timing slows at both ends without overshooting the control.
        u = t ** 3 * (10 - 15 * t + 6 * t * t)
        weight = 2 * u * (1 - u)
        point = (
            round(x + weight * (cx - x) + u * u * dx),
            round(y + weight * (cy - y) + u * u * dy),
        )
        if point == previous or (point == end and frame < count):
            continue
        yield duration * t, point
        previous = point


def graphemes(text):
    """Use Cocoa's own character boundaries, including flags and joined emoji."""
    if text.isascii():
        yield from text
        return
    from Foundation import NSString

    string = NSString.stringWithString_(text)
    index, end = 0, string.length()
    while index < end:
        span = string.rangeOfComposedCharacterSequenceAtIndex_(index)
        yield str(string.substringWithRange_(span))
        index += span.length  # UTF-16 offsets, independent of Python str indexing


def typing_steps(text, *, paced, native):
    """Return (delay before input, insertion). Keep long requests bounded."""
    if not paced and native:
        return [(0.0, text)] if text else []
    units = list(graphemes(text))
    # Use individual characters for ordinary typing and small groups for long text.
    # Keep Quartz events small even when the optional pacing is disabled.
    size = max(1, ceil(len(units) / 160)) if paced else 10
    if not native:
        size = min(size, 10)
    steps = []
    delay = 0.0
    run = 0
    for index in range(0, len(units), size):
        chunk = "".join(units[index : index + size])
        steps.append((delay, chunk))
        last = chunk[-1]
        if last in "\n。！？!?….":
            delay, run = 0.205, 0
        elif last in "，、；：,;:":
            delay, run = 0.145, 0
        elif last.isspace():
            delay, run = 0.095, 0
        else:
            delay = 0.071 - 0.005 * min(run, 4)
            run += 1
    # Cap only scheduled pauses. Never trim content or skip safety checks.
    scale = min(1.0, 10.0 / max(1.0, sum(pause for pause, _ in steps)))
    if not paced:
        scale = 0.0
    return [(pause * scale, chunk) for pause, chunk in steps]
