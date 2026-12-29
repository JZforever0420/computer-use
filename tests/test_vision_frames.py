"""Synthetic frames only. Never inspect or control the real desktop."""

import io

import pytest
from PIL import Image, ImageDraw

from src.vision_frames import VisionFrames


class FakeDesktop:
    def __init__(self):
        self.hwnd = self.saved = 11
        self.bounds = (-1200, -57, 501, 303)
        self.monitor = (-1920, -100, 1920, 1080)
        self.dpi = 144
        self.captured = []
        self.after_capture = None

    def remember_window(self):
        self.saved = self.hwnd

    def check_foreground(self):
        if self.saved != self.hwnd:
            raise RuntimeError("Lost foreground")

    def frame_identity(self):
        return self.hwnd, self.bounds, self.monitor, self.dpi

    def capture(self, region):
        return self._read(region, self.bounds, "window")

    def capture_display(self, region):
        return self._read(region, self.monitor, "display")

    def _read(self, region, bounds, scope):
        x, y, w, h = bounds
        if region:
            rx, ry, rw, rh = region
            right, bottom = min(x + w, rx + rw), min(y + h, ry + rh)
            x, y = max(x, rx), max(y, ry)
            w, h = right - x, bottom - y
            if min(w, h) <= 0:
                raise ValueError("No overlap")
        self.captured.append((scope, x, y, w, h))
        image = Image.new("RGB", (w, h), "white")
        pen = ImageDraw.Draw(image)
        pen.rectangle((20, 60, 59, 99), fill="#ff0000")
        pen.ellipse((220, 60, 259, 99), fill="#0000ff")
        if self.after_capture:
            self.after_capture()
        return image, (x, y)


def test_window_png_origin_and_geometry_no_upscale_or_persistence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    desktop = FakeDesktop()
    frames = VisionFrames()
    assert not frames.last_id
    text, png = frames.capture(desktop)
    with Image.open(io.BytesIO(png)) as frame:
        assert frame.format == "PNG"
        assert frame.size == (501, 303)
        assert frame.getpixel((32, 68)) == (255, 0, 0)
    assert frames.last_id in text and "501x303" in text
    assert "[-1200,-57,501,303]" in text
    assert not frames.last_display
    assert frames.map_points(desktop, frames.last_id, [[0, 0], [500, 302]]) == [
        (-1200, -57),
        (-700, 245),
    ]
    assert not list(tmp_path.iterdir())


def test_scale_rounding_independent_per_axis_and_covering_zoom():
    desktop = FakeDesktop()
    frames = VisionFrames()
    _, png = frames.capture(desktop, max_side=167)
    old = frames.last_id
    with Image.open(io.BytesIO(png)) as image:
        assert image.size == (167, 101)
    assert frames.map_points(desktop, old, [[0, 0], [166, 100]]) == [(-1199, -56), (-701, 244)]
    assert frames.map_region(desktop, old, [0, 0, 167, 101]) == list(desktop.bounds)
    region = frames.map_region(desktop, old, [9, 10, 17, 25])
    assert region == [-1173, -27, 51, 75]
    frames.capture(desktop, region=region)
    assert desktop.captured[-1] == ("window", *region)
    assert frames.map_points(desktop, frames.last_id, [[17, 23]]) == [(-1156, -4)]
    with pytest.raises(RuntimeError, match="replaced"):
        frames.map_points(desktop, old, [[0, 0]])


def test_subpixel_edges_round_outward_and_clipped_region_uses_actual_origin():
    desktop = FakeDesktop()
    frames = VisionFrames()
    frames.capture(desktop, region=[-1210, -67, 110, 100], max_side=60)
    assert frames.map_region(desktop, frames.last_id, [1, 1, 1, 1]) == [-1199, -56, 3, 3]
    assert frames.map_region(desktop, frames.last_id, [0, 0, 60, 54]) == [-1200, -57, 100, 90]


def test_display_is_explicit_and_zoom_keeps_monitor_scope():
    desktop = FakeDesktop()
    frames = VisionFrames()
    frames.capture(desktop, display=True, max_side=960)
    assert frames.last_display
    assert desktop.captured == [("display", *desktop.monitor)]
    p = frames.map_region(desktop, frames.last_id, [825, 60, 50, 40])
    assert p == [-270, 20, 100, 80]
    frames.capture(desktop, display=frames.last_display, region=p)
    assert desktop.captured[-1] == ("display", *p)
    assert frames.map_points(desktop, frames.last_id, [[0, 0]]) == [(-270, 20)]


@pytest.mark.parametrize(
    "field,value",
    [
        ("hwnd", 443),
        ("bounds", (0, 0, 501, 303)),
        ("dpi", 96),
        ("monitor", (-1920, -80, 1920, 1080)),
    ],
)
def test_frame_invalidated_after_window_or_dpi_change(field, value):
    desktop = FakeDesktop()
    frames = VisionFrames()
    frames.capture(desktop)
    token = frames.last_id
    setattr(desktop, field, value)
    with pytest.raises(RuntimeError):
        frames.map_points(desktop, token, [[10, 10]])
    assert frames.last_id == ""


def test_focus_change_during_capture_invalidates_previous_token():
    desktop = FakeDesktop()
    frames = VisionFrames()
    frames.capture(desktop)
    desktop.after_capture = lambda: setattr(desktop, "hwnd", 99)
    with pytest.raises(RuntimeError, match="foreground"):
        frames.capture(desktop)
    assert not frames.last_id


def test_expiration_unknown_token_and_manual_clear():
    desktop = FakeDesktop()
    now = [1.0]
    frames = VisionFrames(clock=lambda: now[0], ttl=2.0)
    frames.capture(desktop)
    t = frames.last_id
    with pytest.raises(RuntimeError):
        frames.map_points(FakeDesktop(), t, [[20, 10]])
    with pytest.raises(RuntimeError):
        frames.map_points(desktop, "not-the-frame", [[20, 10]])
    now[0] = 3.0
    with pytest.raises(RuntimeError, match="expired"):
        frames.map_region(desktop, t, [0, 0, 20, 10])
    frames.capture(desktop)
    t = frames.last_id
    frames.clear()
    with pytest.raises(RuntimeError):
        frames.map_points(desktop, t, [[1, 1]])


@pytest.mark.parametrize(
    "point", [[-1, 0], [501, 0], [500, 303], [1.0, 2], [0, False], [], [1, 2, 3]]
)
def test_reject_invalid_points_without_clamping(point):
    desktop = FakeDesktop()
    frames = VisionFrames()
    frames.capture(desktop)
    with pytest.raises(ValueError):
        frames.map_points(desktop, frames.last_id, [point])


@pytest.mark.parametrize("region", [[0, 0, 0, 4], [0, 0, 4, -1], [1, 2, 3], [], [None, 1, 2, 3]])
def test_reject_malformed_regions_before_capture(region):
    desktop = FakeDesktop()
    frames = VisionFrames()
    with pytest.raises(ValueError):
        frames.capture(desktop, region=region)
    assert desktop.captured == []


def test_reject_oversized_zoom_and_incorrect_backend_crop():
    desktop = FakeDesktop()
    frames = VisionFrames()
    frames.capture(desktop)
    with pytest.raises(ValueError):
        frames.map_region(desktop, frames.last_id, [450, 270, 80, 200])
    desktop.capture = lambda region: (Image.new("RGB", (200, 50)), (10, 20))
    with pytest.raises(ValueError, match="outside"):
        frames.capture(desktop, region=[10, 20, 50, 50])
    assert not frames.last_id


def test_grid_hints_describe_synthetic_drag_endpoints():
    desktop = FakeDesktop()
    frames = VisionFrames()
    plain, png = frames.capture(desktop)
    text, marked = frames.capture(desktop, grid=True)
    assert "Grid step" not in plain
    assert "Grid step" in text
    assert "quad #ff0000 center [40,80]" in text
    assert "round #0000ff center [240,80]" in text
    assert marked != png
    assert frames.map_points(desktop, frames.last_id, [[40, 80], [240, 80]]) == [
        (-1160, 23),
        (-960, 23),
    ]


def test_zoom_rechecks_after_remembering_window(monkeypatch):
    desktop = FakeDesktop()
    frames = VisionFrames()
    frames.capture(desktop)
    parent = frames.last_id
    region = frames.map_region(desktop, parent, [2, 3, 20, 50])

    def switch():
        desktop.hwnd = desktop.saved = 99

    monkeypatch.setattr(desktop, "remember_window", switch)
    with pytest.raises(RuntimeError, match="context changed"):
        frames.capture(desktop, region=region, source_frame=parent)
    assert len(desktop.captured) == 1 and not frames.last_id


def test_zoom_cannot_expand_a_window_capture_to_a_display_capture():
    desktop = FakeDesktop()
    frames = VisionFrames()
    frames.capture(desktop)
    with pytest.raises(RuntimeError, match="context changed"):
        frames.capture(
            desktop, display=True, source_frame=frames.last_id, region=[-1200, 0, 12, 12]
        )
    assert len(desktop.captured) == 1


def test_grid_uses_actual_swatch_color_without_hsv_round_trip():
    desktop = FakeDesktop()

    def fixture(region):
        image = Image.new("RGB", (300, 200), "#eeeeee")
        ImageDraw.Draw(image).rectangle((70, 80, 119, 139), fill="#cab347")
        return image, (20, 20)

    desktop.capture = fixture
    meta, _ = VisionFrames().capture(desktop, grid=True)
    assert "#cab347" in meta


def test_zoomed_track_pixel_mapping_and_stale_thumb(monkeypatch):
    desktop = FakeDesktop()
    frames = VisionFrames()
    thumb_x = 86

    def capture_slider(region):
        x, y, w, h = region
        image = Image.new("RGB", (w, h), "white")
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((30, 40, 230, 50), radius=5, fill="#aaa")
        draw.ellipse((thumb_x - 10, 35, thumb_x + 10, 55), fill="#004c4d")
        return image, (x, y)

    monkeypatch.setattr(desktop, "capture_visual", capture_slider, raising=False)
    text, _ = frames.capture(desktop, region=[-1130, -52, 271, 90], grid=True)
    assert "Track detected" in text
    token = frames.last_id
    for fraction, target_x in [(0, -1090), (0.7, -964), (1, -910)]:
        assert frames.track_points(desktop, token, fraction) == [(-1044, -7), (target_x, -7)]
    for invalid in [-0.05, 1.01, float("nan")]:
        with pytest.raises(ValueError):
            frames.track_points(desktop, token, invalid)
    thumb_x += 10
    with pytest.raises(ValueError, match="Slider changed"):
        frames.track_points(desktop, token, 0.5)


def test_no_guessing_track_from_whole_window():
    desktop = FakeDesktop()
    frames = VisionFrames()
    frames.capture(desktop)
    with pytest.raises(ValueError, match="No unique track"):
        frames.track_points(desktop, frames.last_id, 0.2)
