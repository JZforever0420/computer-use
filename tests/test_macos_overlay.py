"""Exercise the Mac task indicator without opening windows."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import overlay_art, overlay_macos


def test_font_selects_simplified_chinese_face_in_active_collection(monkeypatch):
    path = "/system/asset/PingFang.ttc"
    url = SimpleNamespace(path=lambda: path)
    ct = SimpleNamespace(
        CTFontCreateWithName=lambda name, size, matrix: name,
        CTFontCopyAttribute=lambda font, key: url,
        kCTFontURLAttribute="url",
        CTFontManagerCreateFontDescriptorsFromURL=lambda url: [
            "PingFangHK-Regular", "PingFangSC-Semibold", "PingFangSC-Regular"
        ],
        CTFontDescriptorCopyAttribute=lambda face, key: face,
        kCTFontNameAttribute="name",
    )
    monkeypatch.setitem(sys.modules, "CoreText", ct)
    assert overlay_art._mac_face.__wrapped__(False) == (path, 2)
    assert overlay_art._mac_face.__wrapped__(True) == (path, 1)


def test_font_uses_chinese_fallback_when_core_text_unavailable(monkeypatch):
    monkeypatch.setattr(overlay_art, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(overlay_art, "_mac_face", Mock(side_effect=ImportError))
    load = Mock()
    monkeypatch.setattr(overlay_art.ImageFont, "truetype", load)
    overlay_art._font.__wrapped__(16, True)
    load.assert_called_once_with("/System/Library/Fonts/STHeiti Medium.ttc", 16)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS system fonts")
@pytest.mark.parametrize("bold", [True, False])
def test_stop_label_has_distinct_visible_glyphs(bold):
    font = overlay_art._font(32, bold)
    first, second = (bytes(font.getmask(letter)) for letter in "停止")
    assert any(first) and any(second) and first != second


def _layers(scene, now, mouse=(70, 200)):
    return {l.name: l for l in scene.layers(now, (0, 0, 640, 360), 1.0, mouse)}


def test_task_stays_animated_between_calls_and_only_activity_extends_timeout(monkeypatch):
    overlay = overlay_macos.MacOSOverlay()
    scene = overlay_macos._MacScene()
    mouse = (70, 200)
    monkeypatch.setattr(overlay_macos, "time", SimpleNamespace(monotonic=lambda: 10))
    overlay.activity("观察")
    scene.update(overlay._queue.get_nowait(), 10.4, mouse)
    early = _layers(scene, 11)
    late = _layers(scene, 43.4)
    assert early.keys() == late.keys() == {"halo", "edge0", "edge1", "edge2", "edge3", "pill", "mark"}
    assert early["edge0"].opacity != late["edge0"].opacity
    assert early["mark"].image != late["mark"].image
    assert early["pill"].opacity == late["pill"].opacity == 255
    assert scene.until == 310
    monkeypatch.setattr(overlay_macos, "time", SimpleNamespace(monotonic=lambda: 49))
    overlay.activity("等待模型")
    scene.update(overlay._queue.get_nowait(), 49, mouse)
    assert "等待模型" in scene.text and scene.started == 10.4
    scene.update(("banner", "正在使用电脑  ·  点击"), 52, mouse)
    assert scene.until == 349 and scene.active(348.9)
    for t in (52.5, 100, 240, 348.9):
        visible = _layers(scene, t)
        assert visible["pill"].opacity == 255
        assert "halo" in visible and "edge3" in visible
    assert not _layers(scene, 349 + overlay_art.FADE)


def test_pointer_follows_real_pointer_between_gestures_and_only_marks_expire():
    scene = overlay_macos._MacScene()
    mouse = (115, 213)
    scene.update(("activity", "观察", 45), 0, mouse)
    scene.update(("cursor", 500, 300), 1, mouse)
    scene.update(("highlight", (480, 290, 40, 20), ""), 1, mouse)
    fading = _layers(scene, 1.15, mouse)
    halo = fading["halo"]
    assert halo.left + halo.image.width // 2 == mouse[0]
    assert halo.top + halo.image.height // 2 == mouse[1]
    assert scene.target is None and "focus0" in fading
    scene.update(("ripple", 500, 300), 1.5, (500, 300))
    assert "ring0" in _layers(scene, 1.6)
    assert scene.interval(1.6) == 1 / 60
    waiting = _layers(scene, 3, (400, 280))
    assert waiting.keys() == {"halo", "edge0", "edge1", "edge2", "edge3", "pill", "mark"}
    ring = waiting["halo"]
    assert (ring.left + 37, ring.top + 37) == (400, 280)
    assert ring.image is overlay_art._halo(74)
    assert 175 < ring.opacity < _layers(scene, 44)["halo"].opacity
    assert "halo" not in _layers(scene, 45)
    assert scene.interval(3) == 1 / 30


@pytest.mark.parametrize("shutdown", ["finish", "dismiss"])
def test_stop_removes_pointer_feedback_and_fades_task(monkeypatch, shutdown):
    overlay = overlay_macos.MacOSOverlay()
    scene = overlay_macos._MacScene()
    mouse = (70, 200)
    monkeypatch.setattr(overlay_macos, "time", SimpleNamespace(monotonic=lambda: 2))
    overlay.activity("观察")
    overlay.cursor(*mouse)
    overlay.ripple(*mouse)
    overlay.highlight((50, 190, 40, 20))
    for _ in range(4):
        scene.update(overlay._queue.get_nowait(), 2, mouse)
    assert "halo" in _layers(scene, 2.3)
    getattr(overlay, shutdown)()
    scene.update(overlay._queue.get_nowait(), 2.3, mouse)
    assert _layers(scene, 2.4).keys() == {"edge0", "edge1", "edge2", "edge3", "pill", "mark"}
    assert not _layers(scene, 2.6)
    assert scene.interval(2.6) == 0.05


def test_stale_activity_does_not_wake_overlay_or_expire_standalone_banner():
    scene = overlay_macos._MacScene()
    mouse = (70, 200)
    scene.update(("activity", "观察", 45), 46, mouse)
    assert not _layers(scene, 46.4)
    scene.update(("banner", "独立操作"), 47, mouse)
    assert scene.active(100)
    scene.update(("dismiss", 1.35), 100, mouse)
    assert scene.active(101.3) and not scene.active(101.6)


def test_long_operation_stays_visible_then_returns_to_idle_deadline(monkeypatch):
    overlay = overlay_macos.MacOSOverlay()
    scene = overlay_macos._MacScene()
    mouse = (70, 200)
    monkeypatch.setattr(overlay_macos, "time", SimpleNamespace(monotonic=lambda: 0))
    overlay.activity("等待模型")
    scene.update(overlay._queue.get_nowait(), 0, mouse)
    overlay.activity("输入", busy=True)
    scene.update(overlay._queue.get_nowait(), 4, mouse)
    scene.update(("banner", "正在使用电脑  ·  输入"), 5, mouse)
    assert _layers(scene, 394)["pill"].opacity == 255
    monkeypatch.setattr(overlay_macos, "time", SimpleNamespace(monotonic=lambda: 395))
    overlay.activity("等待模型")
    scene.update(overlay._queue.get_nowait(), 395, mouse)
    assert scene.until == 695 and scene.started == 0
    overlay.finish()
    scene.update(overlay._queue.get_nowait(), 396, mouse)
    assert not _layers(scene, 396.3)


def test_mac_badge_clears_camera_and_edges_stay_visible_at_pulse_minimum():
    scene = overlay_macos._MacScene()
    scene.banner_inset = 32
    scene.update(("activity", "正在使用电脑", 45), 0, (70, 200))
    layers = _layers(scene, 1.3)
    assert layers["pill"].top >= 32
    assert layers["mark"].top == layers["pill"].top + 19
    for side in range(4):
        edge = layers[f"edge{side}"]
        w, h = edge.image.size
        at = [(w//2, 3), (w//2, h-4), (3, h//2), (w-4, h//2)][side]
        assert edge.image.getpixel(at)[3] * edge.opacity / 255 >= 150
    assert overlay_art.Scene().banner_inset == 0
    assert not overlay_art.Scene().prominent_edges


@pytest.mark.skipif(sys.platform != "darwin", reason="Mac indicator fonts")
def test_mac_idle_caption_fits_beside_stop_key():
    # Use the renderer's actual font and available space. Check the resulting
    # label, not just the queued command.
    from unittest.mock import patch

    overlay_art._pill.cache_clear()
    with patch.object(overlay_art, "_fit", wraps=overlay_art._fit) as fit:
        scene = overlay_macos._MacScene()
        overlay = overlay_macos.MacOSOverlay()
        overlay.activity("等待模型")
        scene.update(overlay._queue.get_nowait(), 0, (10, 120))
        _layers(scene, 1)
    text, font, room = fit.call_args.args
    assert "等待模型" in text and overlay_art._fit(text, font, room).endswith("等待模型")

@pytest.mark.parametrize("monitor", [(0, 0, 640, 360), (-640, -120, 0, 240)])
@pytest.mark.parametrize("corner", [(0, 0), (639, 0), (0, 359), (639, 359), (606, 353)])
def test_single_glow_follows_system_hotspot_even_at_display_edges(monitor, corner):
    left, top, right, bottom = monitor
    mouse = left + corner[0], top + corner[1]
    scene = overlay_macos._MacScene()
    scene.update(("activity", "test", float("inf")), 0, mouse)
    scene.update(("cursor", 410, 310), 1, mouse)
    for now in (1.12, 35, 99):
        layers = list(scene.layers(now, monitor, 1.0, mouse))
        assert [layer.name for layer in layers] == [
            "edge0", "edge1", "edge2", "edge3", "halo", "pill", "mark"
        ]
        glow = layers[4]
        assert glow.image is overlay_art._halo(74)
        assert (glow.left + 37, glow.top + 37) == mouse
        assert glow.opacity > 170
