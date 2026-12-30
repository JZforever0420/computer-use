"""Geometry estimates never perform input or serve as a success condition."""

import pytest
from PIL import Image, ImageDraw

from src.interaction import drag_evidence
from src.path_hints import stroke_hint


@pytest.mark.parametrize("rotate", [False, True])
@pytest.mark.parametrize(("bg", "fg"), [("white", "#145275"), ("#141414", "white")])
def test_sparse_polyline_in_either_orientation_is_measured_without_modification(rotate, bg, fg):
    image = Image.new("RGB", (520, 260), bg)
    ImageDraw.Draw(image).line([(32, 173), (138, 45), (305, 177), (462, 122)], fill=fg, width=4)
    if rotate:
        image = image.transpose(Image.Transpose.ROTATE_90)
    pixels = image.tobytes()
    hint = stroke_hint(image)
    assert "estimated vertices" in hint and hint.count("(") == 4
    assert "width/height ~" in hint and image.tobytes() == pixels


@pytest.mark.parametrize(
    "object_type", ["blank", "filled", "border", "dot", "box", "clipped", "loop"]
)
def test_skip_unreliable_shapes(object_type):
    image = Image.new("RGB", (520, 260), "white")
    draw = ImageDraw.Draw(image)
    if object_type == "filled":
        draw.ellipse((70, 45, 410, 188), fill="black")
    if object_type == "border":
        draw.rectangle((0, 0, 519, 259), outline="black")
    if object_type == "dot":
        draw.ellipse((60, 50, 65, 55), fill="black")
    if object_type == "box":
        draw.rectangle((70, 45, 410, 188), outline="black")
    if object_type == "clipped":
        draw.line([(0, 179), (80, 55), (170, 219)], fill="black", width=2)
    if object_type == "loop":
        draw.ellipse((70, 45, 410, 188), outline="black")
    assert not stroke_hint(image)


def test_dots_are_not_evidence_for_a_complete_stroke():
    before = Image.new("RGB", (380, 250), "white")
    after = before.copy()
    path = [(27, 30), (335, 30), (335, 210)]
    origin = (-1030, 230)
    desktop = [(x + origin[0], y + origin[1]) for x, y in path]
    draw = ImageDraw.Draw(after)
    for x, y in path:
        draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill="black")
    info, hits = drag_evidence((before, origin), (after, origin), desktop)
    assert all(hits) and "along path 0/6" in info and "Little change" in info
    draw.line(path, fill="black", width=3)
    info, hits = drag_evidence((before, origin), (after, origin), desktop)
    assert all(hits) and "along path 6/6" in info and "Little change" not in info


def test_faint_stroke_after_downsampling():
    large = Image.new("RGB", (1800, 1050), "white")
    draw = ImageDraw.Draw(large)
    draw.line([(300, 465), (615, 270), (1335, 684)], fill="black", width=1)
    small = large.resize((600, 350), Image.Resampling.LANCZOS)
    assert "estimated vertices" in stroke_hint(small)
