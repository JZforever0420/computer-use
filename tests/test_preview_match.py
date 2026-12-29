"""Synthetic observations; no application, filesystem image or screen access."""

import io

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

from src.preview_match import preview_match


def drawing(*, color="#dd3355", transparent=False):
    im = Image.new("RGBA", (340, 580), (255, 255, 255, 0 if transparent else 255))
    d = ImageDraw.Draw(im)
    d.line([(38, 52), (280, 229), (49, 423), (209, 475), (145, 542)], fill="black", width=3)
    d.rectangle((256, 80, 320, 138), outline=color, width=4)
    return im


def photo():
    noise = np.random.default_rng(9).integers(0, 256, (65, 92, 3), dtype=np.uint8)
    image = Image.fromarray(noise).resize((550, 370), Image.Resampling.BICUBIC)
    return image.filter(ImageFilter.GaussianBlur(3.5))


def canvas():
    im = Image.new("RGB", (720, 540), "#f2f2f4")
    pen = ImageDraw.Draw(im)
    pen.rectangle((30, 34, 155, 90), fill="white")
    pen.text((34, 42), "Nearby label", fill="#121316")
    pen.ellipse((17, 430, 96, 510), fill="#ec8021")
    return im


def show(screen, source, long, left=181, top=17, method=Image.Resampling.LANCZOS):
    size = tuple(round(n * long / max(source.size)) for n in source.size)
    thumbnail = source.resize(size, method)
    on_white = Image.new("RGB", size, "white")
    on_white.paste(
        thumbnail, mask=thumbnail.getchannel("A") if "A" in thumbnail.getbands() else None
    )
    screen.paste(on_white, (left, top))
    return left, top, *size


@pytest.mark.parametrize("get_source", [drawing, photo])
@pytest.mark.parametrize("long", [30, 42, 74, 147, 231, 300, 500])
def test_resized_copy_reports_original_screen_coordinates(get_source, long):
    source = get_source()
    screen = canvas()
    expected = show(screen, source, long)
    result = preview_match(source, screen)
    assert result is not None
    assert max(abs(a - b) for a, b in zip(result[:4], expected, strict=True)) <= 2
    assert 0.83 <= result[4] <= 1


def test_jpeg_artifacts_around_photo():
    source = photo()
    screen = canvas()
    show(screen, source, 173, method=Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    screen.save(buf, format="JPEG", quality=75)
    with Image.open(buf) as jpeg:
        result = preview_match(source, jpeg)
    assert result and abs(result[0] - 181) <= 2 and abs(result[1] - 17) <= 2


def test_alpha_and_corner_position_no_padding_required():
    source = drawing(transparent=True)
    screen = canvas()
    show(screen, source, 171, 0, 0)
    result = preview_match(source, screen)
    assert result and result[0] <= 1 and result[1] <= 1


@pytest.mark.parametrize("size", [63, 185, 318])
def test_multiple_copies_are_ambiguous(size):
    im = drawing()
    screen = canvas()
    show(screen, im, 185, 420, 23)
    show(screen, im, size, 115, 145)
    assert preview_match(im, screen) is None


@pytest.mark.parametrize("color", ["white", "blue"])
def test_different_secondary_mark_rejected(color):
    screen = canvas()
    show(screen, drawing(color=color), 183)
    assert preview_match(drawing(), screen) is None


def test_empty_uniform_and_unrelated_inputs():
    assert preview_match(Image.new("RGB", (80, 60), "red"), canvas()) is None
    assert preview_match(drawing(), Image.new("RGB", (6, 8))) is None
    assert preview_match(drawing(), canvas()) is None
    assert preview_match(drawing(), photo()) is None
    assert preview_match(photo(), canvas()) is None
