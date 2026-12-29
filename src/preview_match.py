"""Match a single rescaled thumbnail inside a supplied screen crop, entirely in RAM."""

from __future__ import annotations

import cv2
import numpy as np
from PIL import Image


def _rgb(image):
    if "A" in image.getbands() or "transparency" in image.info:
        layer = image.convert("RGBA")
        image = Image.new("RGB", layer.size, "white")
        image.paste(layer, mask=layer.getchannel("A"))
    return np.asarray(image.convert("RGB"))


def _size(source, side):
    h, w = source.shape[:2]
    scale = side / max(w, h)
    return max(1, round(w * scale)), max(1, round(h * scale))


def _resize(source, size):
    method = cv2.INTER_AREA if size[0] <= source.shape[1] else cv2.INTER_LINEAR
    return cv2.resize(source, size, interpolation=method)


def _blur(image, sigma=0.8):
    return cv2.GaussianBlur(image.astype(np.float32), (0, 0), sigma)


def _score_map(plane, thumb, margin):
    # Ignore the outside edge: a desktop background can bleed into a blurred
    # preview, particularly for a photo or a viewport with rounded corners.
    m = min(margin, min(thumb.shape) // 6)
    if m < 1:
        return None
    inner = thumb[m:-m, m:-m]
    if inner.std() < 0.6:
        return None
    return cv2.matchTemplate(plane[m:-m, m:-m], inner - inner.mean(), cv2.TM_CCOEFF_NORMED)


def _overlap(a, b):
    x, y, w, h = a
    left, top, width, height = b
    return abs(x + w / 2 - left - width / 2) < 0.42 * max(width, w) and abs(
        y + h / 2 - top - height / 2
    ) < 0.42 * max(height, h)


def _candidates(source, screen):
    # Search a pyramid of screens using a small bank of kernels. Reducing both
    # to a common scale keeps faint strokes aligned across fractional DPI ratios.
    sh, sw = screen.shape
    kernels = []
    for side in range(30, 52, 3):
        w, h = _size(source, side)
        if min(w, h) < 8:
            continue
        thumb = _blur(_resize(source, (w, h)))
        kernels.append(thumb)
    candidates = []
    for i in range(7):
        scale = 0.6**i
        if scale * 500 < 28:
            break
        width, height = round(sw * scale), round(sh * scale)
        if min(width, height) < 8:
            break
        plane = _blur(_resize(screen, (width, height)))
        for thumb in kernels:
            h, w = thumb.shape
            if h > height or w > width or max(w, h) > scale * 540:
                continue
            scores = _score_map(plane, thumb, 2)
            if scores is None:
                continue
            for _ in range(4):
                _, score, _, (x, y) = cv2.minMaxLoc(scores)
                if score < 0.48:
                    break
                candidates.append(
                    (
                        score,
                        (
                            round(x * sw / width),
                            round(y * sh / height),
                            round(w * sw / width),
                            round(h * sh / height),
                        ),
                    )
                )
                scores[
                    max(0, y - h // 3) : y + h // 3 + 1, max(0, x - w // 3) : x + w // 3 + 1
                ] = -1
    unique = []
    for score, rect in sorted(candidates, reverse=True):
        if not any(_overlap(rect, known) for known in unique):
            unique.append(rect)
            yield rect
            if len(unique) == 8:
                break


def _refine(source, screen, rect, minimum, maximum):
    x, y, w, h = rect
    length = max(w, h)
    pad = max(5, round(length * 0.13))
    left, top = max(0, x - pad), max(0, y - pad)
    roi = screen[top : y + h + pad, left : x + w + pad]
    sigma = 0.65 + length / 350
    plane = _blur(roi, sigma)
    best = 0.0, rect
    step = max(1, length // 90)
    for increment in [step, 1] if step > 1 else [1]:
        length = max(best[1][2:])
        span = max(3, round(length * 0.09)) if increment == step else step
        for side in range(max(minimum, length - span), min(maximum, length + span) + 1, increment):
            tw, th = _size(source, side)
            if tw > plane.shape[1] or th > plane.shape[0]:
                continue
            thumb = _blur(_resize(source, (tw, th)), sigma)
            scores = _score_map(plane, thumb, round(2.5 * sigma))
            if scores is None:
                continue
            _, score, _, (dx, dy) = cv2.minMaxLoc(scores)
            if score > best[0]:
                best = score, (left + dx, top + dy, tw, th)
    return best


def _agreement(source, patch):
    # Final comparison uses color and detail, preventing a grayscale match on
    # an unrelated piece of UI with the same general brightness gradient.
    size = _size(patch, min(112, max(patch.shape[:2])))
    expected = _blur(_resize(source, size), 0.7)
    actual = _blur(_resize(patch, size), 0.7)
    if np.max(np.abs(expected.mean((0, 1)) - actual.mean((0, 1)))) > 30:
        return 0.0
    expected -= expected.mean((0, 1))
    actual -= actual.mean((0, 1))
    energy = float(np.sum(expected**2))
    observed = float(np.sum(actual**2))
    if energy < 3 * size[0] * size[1] or not 0.18 * energy <= observed <= 4 * energy:
        return 0.0
    # A small colored emblem can disappear inside an otherwise identical
    # monochrome drawing. Validate the chromatic component separately.
    chroma = expected - expected.mean(axis=2, keepdims=True)
    power = float(np.sum(chroma**2))
    if power > 0.005 * energy and np.max(np.abs(chroma)) > 7:
        seen = actual - actual.mean(axis=2, keepdims=True)
        if np.sum(chroma * seen) <= 0.45 * (power * float(np.sum(seen**2))) ** 0.5:
            return 0.0
    corr = float(np.sum(expected * actual)) / (energy * observed) ** 0.5
    return min(1.0, corr)


def preview_match(
    source: Image.Image, screen: Image.Image
) -> tuple[int, int, int, int, float] | None:
    """Find the sole high-confidence copy, in screen-local x,y,width,height,score.

    A preview must preserve aspect ratio and have a long edge of 30–500 pixels.
    Blank sources, duplicate candidates and weak matches return None.
    """
    if min(*source.size, *screen.size) < 8 or max(screen.size) < 30:
        return None
    src, dst = _rgb(source), _rgb(screen)
    if max(src.shape[:2]) > 1100:
        src = _resize(src, _size(src, 1100))
    sample = _resize(src, _size(src, 96))
    deviations = sample.std((0, 1))
    if max(deviations) < 2:
        return None
    # Use the most informative channel for coarse localization, including for
    # marks with little luminance contrast. Recheck all channels before returning.
    channel = int(deviations.argmax())
    mono = np.ascontiguousarray(src[:, :, channel])
    scene = np.ascontiguousarray(dst[:, :, channel])
    found = None
    for guess in _candidates(mono, scene):
        score, rect = _refine(mono, scene, guess, 30, 500)
        if score < 0.73:
            continue
        x, y, w, h = rect
        color = _agreement(src, dst[y : y + h, x : x + w])
        confidence = 0.4 * score + 0.6 * color
        if color < 0.79 or confidence < 0.83:
            continue
        if found is not None and not _overlap(rect, found[:4]):
            return None
        if found is None or confidence > found[4]:
            found = x, y, w, h, round(min(confidence, 1.0), 4)
    return found
