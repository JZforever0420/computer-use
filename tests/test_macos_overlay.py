"""Exercise the status banner's fonts without opening any windows."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import overlay_art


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
