"""Small RGBA layers shared by the desktop indicator and its offline preview.

All positions are in global desktop coordinates. The renderer has no GUI or
clock dependencies, so timing and placement can be tested without a desktop.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFilter, ImageFont

Point = tuple[int, int]
Rect = tuple[int, int, int, int]
ACCENT = (236, 125, 81)
FADE = 0.23


@dataclass(frozen=True)
class Layer:
    name: str
    left: int
    top: int
    image: Image.Image
    opacity: int = 255


def _ease(t: float) -> float:
    return 1 - (1 - max(0.0, min(t, 1.0))) ** 3


@lru_cache(maxsize=2)
def _mac_face(bold: bool) -> tuple[str, int] | None:
    """Ask Core Text for the active PingFang collection and SC face."""
    import CoreText as ct

    name = "PingFangSC-Semibold" if bold else "PingFangSC-Regular"
    font = ct.CTFontCreateWithName(name, 14, None)
    url = ct.CTFontCopyAttribute(font, ct.kCTFontURLAttribute)
    if url:
        for index, face in enumerate(ct.CTFontManagerCreateFontDescriptorsFromURL(url) or ()):
            if ct.CTFontDescriptorCopyAttribute(face, ct.kCTFontNameAttribute) == name:
                return str(url.path()), index
    return None


@lru_cache(maxsize=16)
def _font(size: int, bold: bool = False):
    if sys.platform == "win32":
        names = ("msyhbd.ttc" if bold else "msyh.ttc", "segoeui.ttf")
    elif sys.platform == "darwin":
        # macOS may store PingFang in a versioned system asset directory.
        try:
            if face := _mac_face(bold):
                return ImageFont.truetype(face[0], size, index=face[1])
        except (ImportError, AttributeError, OSError, ValueError):
            pass
        weight = "Medium" if bold else "Light"
        names = (
            f"/System/Library/Fonts/STHeiti {weight}.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/PingFang.ttc",
        )
    else:
        names = ("DejaVuSans.ttf",)
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _fit(text: str, font, width: int) -> str:
    text = " ".join(text.split())[:100]
    if font.getlength(text) <= width:
        return text
    while text and font.getlength(text + "…") > width:
        text = text[:-1]
    return text + "…"


@lru_cache(maxsize=12)
def _pill(scale: float, text: str, hotkey: str) -> Image.Image:
    # Fixed width across steps keeps the stop key still when the status changes.
    s = 3 * scale
    width, height = round(320 * s), round(72 * s)
    canvas = Image.new("RGBA", (width, height))
    d = ImageDraw.Draw(canvas)
    box = (round(13 * s), round(10 * s), width - round(13 * s), round(52 * s))
    d.rounded_rectangle(
        (box[0], box[1] + 4 * s, box[2], box[3] + 4 * s), 21 * s, fill=(26, 15, 10, 115)
    )
    canvas = canvas.filter(ImageFilter.GaussianBlur(5 * s))
    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle(
        box, 21 * s, fill=(38, 36, 34, 251), outline=(91, 84, 78, 245), width=round(s)
    )
    font = _font(round(13.5 * s), True)
    small = _font(round(12 * s))
    key_font = _font(round(11 * s), True)
    center = round(31 * s)
    right = width - round(30 * s)
    if hotkey:
        d.text((right, center), "停止", fill="#e3dfda", font=small, anchor="rm")
        right -= round(31 * s)
        key_width = max(round(30 * s), round(key_font.getlength(hotkey) + 10 * s))
        left = max(round(146 * s), right - key_width)
        d.rounded_rectangle(
            (left, center - 10 * s, right, center + 10 * s),
            5 * s,
            fill="#43403d",
            outline="#69635e",
            width=round(s),
        )
        d.text(
            ((left + right) // 2, center),
            _fit(hotkey, key_font, right - left - 6 * s),
            fill="#faf8f5",
            font=key_font,
            anchor="mm",
        )
        right = left - round(12 * s)
        d.line((right, center - 8 * s, right, center + 8 * s), fill="#56514d", width=round(s))
    d.text(
        (56 * s, center), _fit(text, font, right - 67 * s), fill="#fffaf4", font=font, anchor="lm"
    )
    return canvas.resize((round(320 * scale), round(72 * scale)), Image.Resampling.LANCZOS)


@lru_cache(maxsize=120)
def _spinner(size: int, frame: int) -> Image.Image:
    """A small rotating sunburst with an asymmetric wave of tapered rays."""
    center = size * 2
    img = Image.new("RGBA", (center * 2, center * 2))
    d = ImageDraw.Draw(img)
    phase = 2 * math.pi * frame / 48
    for i in range(12):
        angle = math.pi * i / 6 + phase / 12
        length = 0.80 + 0.12 * math.cos(phase * 2 - 2 * angle)
        dx, dy = math.cos(angle), math.sin(angle)
        d.line(
            [(center * (1 + dx * t), center * (1 + dy * t)) for t in (0.18, length)],
            fill=(249, 151, 108),
            width=round(center * 0.16),
        )
    return img.resize((size, size), Image.Resampling.LANCZOS)


@lru_cache(maxsize=12)
def _outline(width: int, height: int, scale: float, focus: bool, prominent=False) -> tuple:
    """Render outlines as four strips, even around a 4K display or large pane."""
    depth = min(round((9 if focus else 22) * scale), width // 2, height // 2)
    if depth < 1:
        return ()
    strips = []
    for x, y, w, h in (
        (0, 0, width, depth),
        (0, height - depth, width, depth),
        (0, depth, depth, height - 2 * depth),
        (width - depth, depth, depth, height - 2 * depth),
    ):
        if w <= 0 or h <= 0:
            continue
        # Distance to a rounded rectangle, sampled at pixel centers. Drawing
        # concentric integer arcs leaves pinholes along the corners.
        import numpy as np

        px = np.arange(x, x + w, dtype=np.float32)[None, :] + 0.5
        py = np.arange(y, y + h, dtype=np.float32)[:, None] + 0.5
        radius = min((10 if focus else 16) * scale, width / 2, height / 2)
        dx = radius - np.minimum(px, width - px)
        dy = radius - np.minimum(py, height - py)
        dist = (
            radius
            - np.hypot(np.maximum(0, dx), np.maximum(0, dy))
            - np.minimum(np.maximum(dx, dy), 0)
        ) / scale
        rgba = np.empty((h, w, 4), dtype=np.uint8)
        rgba[:, :, :3] = ACCENT if focus else (250, 125, 75)
        if focus:
            offset = np.abs(dist - 4)
            alpha = np.maximum(
                233 * np.clip((1 - offset) * scale + 0.5, 0, 1), 70 * np.exp(-offset / 2)
            )
        else:
            if prominent:
                # The first few logical points remain visible against a bright
                # desktop even during the low phase of the breathing animation.
                rgba[:, :, :3] = (255, 108, 48)
                alpha = 253 * np.exp(-np.maximum(0, dist - 4.0) / 6.5)
            else:
                alpha = 225 * np.exp(-np.maximum(0, dist - 1.1) / 4.6)
            alpha *= np.clip(dist * scale + 0.5, 0, 1)
        rgba[:, :, 3] = np.rint(alpha)
        img = Image.fromarray(rgba)
        strips.append((x, y, img))
    return tuple(strips)


@lru_cache(maxsize=4)
def _halo(size: int) -> Image.Image:
    img = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(img)
    for i in range(size // 2):
        t = 1 - 2 * i / size
        draw.ellipse(
            (i, i, size - i - 1, size - i - 1), fill=(*ACCENT, round(148 * math.exp(-4.7 * t * t)))
        )
    return img


@lru_cache(maxsize=72)
def _ring(radius: int, stroke: int) -> Image.Image:
    n = radius * 2 + 4
    img = Image.new("RGBA", (n * 3, n * 3))
    ImageDraw.Draw(img).ellipse(
        (6, 6, n * 3 - 7, n * 3 - 7), fill=(*ACCENT, 26), outline=(*ACCENT, 246), width=stroke * 3
    )
    return img.resize((n, n), Image.Resampling.LANCZOS)


class Scene:
    prominent_edges = False
    banner_inset = 0

    def __init__(self, hotkey: str = "Esc") -> None:
        self.hotkey = hotkey
        self.text = ""
        self.started = 0.0
        self.until = -math.inf
        self.focus: tuple[Rect, float] | None = None
        self.ripples: list[tuple[int, int, float]] = []
        self.target: Point | None = None
        self.origin: Point | None = None
        self.moved = 0.0

    def active(self, now: float) -> bool:
        return now < self.until + FADE

    def update(self, cmd: tuple, now: float, mouse: Point) -> None:
        kind, *args = cmd
        if kind == "dismiss":
            self.until = min(self.until, now + args[0])
            return
        if not self.active(now):
            self.started = now
            self.target = self.origin = self.focus = None
            self.text = ""
            self.ripples.clear()
        if kind == "banner":
            self.text = args[0]
            self.until = math.inf
        elif kind == "highlight":
            self.focus = (args[0], now)
        elif kind == "cursor":
            self.origin = self.position(now, mouse)
            self.moved = now
            self.target = tuple(args)
            self.focus = None
        elif kind == "ripple":
            self.ripples = [*self.ripples[-2:], (*args, now)]
        if self.until < now:
            self.until = now + 1.2

    def position(self, now: float, mouse: Point) -> Point:
        if not self.target or not self.origin or now - self.moved > 1.3:
            return mouse
        t = _ease((now - self.moved) / 0.16)
        x, y = self.origin
        return round(x + (self.target[0] - x) * t), round(y + (self.target[1] - y) * t)

    def layers(self, now: float, monitor: Rect, scale: float, mouse: Point):
        if not self.active(now):
            return
        left, top, right, bottom = monitor
        age = now - self.started
        enter = _ease(age / 0.26)
        leave = _ease((now - self.until) / FADE)
        alpha = round(255 * enter * (1 - leave))
        glow = 0.80 + 0.18 * math.cos(2 * math.pi * age / 2.6)
        strips = _outline(right - left, bottom - top, scale, False, self.prominent_edges)
        for i, (x, y, img) in enumerate(strips):
            yield Layer(f"edge{i}", left + x, top + y, img, round(alpha * glow))
        if self.focus:
            (x, y, w, h), start = self.focus
            t = now - start
            pad = round(8 * scale)
            if 0 < w <= 16384 and 0 < h <= 16384 and t < 1.18:
                a = round(alpha * _ease(t / 0.12) * (1 - _ease((t - 0.78) / 0.4)))
                for i, (dx, dy, img) in enumerate(_outline(w + 2 * pad, h + 2 * pad, scale, True)):
                    yield Layer(f"focus{i}", x - pad + dx, y - pad + dy, img, a)
        cx, cy = self.position(now, mouse)
        halo = _halo(round(74 * scale))
        fade = 1.0
        if self.target and now - self.moved <= 1.3 and math.dist(self.target, mouse) > 8 * scale:
            fade = 1 - _ease((now - self.moved - 0.94) / 0.36)
        elif self.target and now - self.moved > 1.3 and math.dist(self.target, mouse) > 8 * scale:
            fade = _ease((now - self.moved - 1.3) / 0.2)
        yield Layer("halo", cx - halo.width // 2, cy - halo.height // 2, halo, round(alpha * fade))
        for i, (x, y, start) in enumerate(self.ripples):
            t = (now - start) / 0.52
            if 0 <= t < 1:
                r = round((6 + 26 * _ease(t)) * scale)
                img = _ring(r, round(2 * scale))
                yield Layer(
                    f"ring{i}",
                    x - img.width // 2,
                    y - img.height // 2,
                    img,
                    round(alpha * (1 - t) ** 1.6),
                )
        if self.text:
            pill = _pill(scale, self.text, self.hotkey)
            x = (left + right - pill.width) // 2
            y = top + self.banner_inset + round(scale * (6 - 13 * (1 - enter + leave)))
            a = alpha
            # Keep controls behind the indicator legible when being targeted.
            if x < cx < x + pill.width and y < cy < y + pill.height:
                a = round(alpha * 0.32)
            yield Layer("pill", x, y, pill, a)
            mark = _spinner(round(24 * scale), int(age * 30) % 48)
            yield Layer("mark", x + round(23 * scale), y + round(19 * scale), mark, a)
