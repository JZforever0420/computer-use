"""Generate synthetic rails. No GUI interaction or private screen data."""

import numpy as np
import pytest
from PIL import Image, ImageDraw

from src.track_hints import detect_track


def slider(positions=(100,), *, vertical=False, dark=False, outline=False, rect=False):
    im = Image.new("RGB", (271, 90), "#25242f" if dark else "white")
    d = ImageDraw.Draw(im)
    rail = "#b8b8b8" if dark else "#aaaaaa"
    thumb = "#04c5b1" if dark else "#004c4d"
    d.rounded_rectangle((30, 40, 230, 50), radius=5, outline=rail, fill=None if outline else rail)
    for p in positions:
        if rect:
            d.rectangle((p - 6, 35, p + 6, 55), fill=thumb)
        else:
            d.ellipse((p - 10, 35, p + 10, 55), fill=thumb)
    return im.transpose(Image.Transpose.ROTATE_270) if vertical else im


@pytest.mark.parametrize("x", [40, 85, 132, 220])
@pytest.mark.parametrize("dark", [True, False])
@pytest.mark.parametrize("outline", [True, False])
def test_circle_including_endpoints(x, dark, outline):
    im = slider([x], dark=dark, outline=outline)
    assert detect_track(im) == ((x, 45), (40, 45), (220, 45))


@pytest.mark.parametrize("x", [40, 161, 220])
def test_vertical_and_gray(x):
    im = slider([x], vertical=True).convert("L")
    assert detect_track(im) == ((44, x), (44, 40), (44, 220))


def test_rectangular_handle():
    im = slider([136], rect=True)
    assert detect_track(im) == ((136, 45), (36, 45), (224, 45))


def test_embedded_handle_same_color_as_one_side():
    im = slider([118])
    ImageDraw.Draw(im).rounded_rectangle((30, 40, 118, 50), radius=5, fill="#004c4d")
    assert detect_track(im) == ((118, 45), (40, 45), (220, 45))


def test_multiple_handles_or_controls_are_ambiguous():
    assert detect_track(slider([72, 154])) is None
    pair = Image.new("RGB", (280, 180), "white")
    pair.paste(slider([43]), (0, 0))
    pair.paste(slider([187]), (0, 90))
    assert detect_track(pair) is None


def test_noisy_clipped_or_missing():
    noise = np.random.default_rng(6).integers(0, 256, size=(170, 460, 3), dtype=np.uint8)
    assert detect_track(Image.fromarray(noise)) is None
    assert detect_track(slider().crop((35, 10, 260, 88))) is None
    assert detect_track(slider().crop((14, 41, 250, 90))) is None
    assert detect_track(slider([])) is None
    assert detect_track(Image.new("RGBA", (6, 2))) is None


def test_gaps_or_off_center_protrusions():
    gap = slider([120])
    ImageDraw.Draw(gap).rectangle((160, 20, 170, 75), fill="white")
    assert detect_track(gap) is None
    off_axis = slider([])
    ImageDraw.Draw(off_axis).ellipse((60, 23, 78, 41), fill="red")
    assert detect_track(off_axis) is None


def test_even_diameter_with_a_numeric_label_outside_the_track():
    # Geometry of a real 1.5x scaled UI, without requiring a local screenshot.
    im = Image.new("RGB", (335, 92), "white")
    draw = ImageDraw.Draw(im)
    draw.rounded_rectangle((24, 20, 215, 31), radius=6, fill="#efefef", outline="#b2b2b2")
    draw.ellipse((24, 14, 47, 37), fill="#043423")
    draw.text((237, 16), "0", fill="black")
    assert detect_track(im) == ((36, 26), (36, 26), (204, 26))
