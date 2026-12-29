from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from src.edge import EdgeView, pixel_diff
from src.models import Element, Observation
from src.visual import OcrLocator


def unexpected(*args):
    raise AssertionError("Should not be called")


def test_tree_filters_before_limit_and_skips_capture():
    elements = [Element(id=f"e{i}", role="ButtonControl", name=f"row {i}") for i in range(90)]
    b = SimpleNamespace(observe=lambda: Observation(elements=elements), capture=unexpected)
    obs, text = EdgeView(b).read(query="ROW 89", limit=1)
    assert len(obs.elements) == 1 and "e89" in text and len(text) < 90
    with pytest.raises(ValueError):
        EdgeView(b).read(region=(0, 0, 0, 1))


def test_pixels_report_absolute_bounds_and_detect_color_changes_without_ocr():
    image = Image.new("RGB", (200, 100), (255, 0, 0))
    b = SimpleNamespace(capture=lambda region: (image.copy(), (-100, 50)))
    view = EdgeView(b, ocr=SimpleNamespace(search=unexpected))
    assert "baseline" in view.read("pixels")[1]
    assert "unchanged" in view.read("pixels")[1]
    image.putpixel((10, 20), (0, 130, 0))  # similar luminance, different color
    assert "1 pixels changed" in view.read("pixels")[1]
    assert "(-90, 70, 1, 1)" in pixel_diff(
        (Image.new("RGB", image.size, "red"), (-100, 50)), (image, (-100, 50))
    )


def test_saved_icon_is_local_no_ocr_and_no_arbitrary_path(tmp_path):
    icon = Image.new("RGB", (20, 16), "white")
    ImageDraw.Draw(icon).polygon([(10, 1), (1, 12), (18, 14)], fill="black")
    icon.save(tmp_path / "home.png")
    image = Image.new("RGB", (98, 80), "white")
    image.paste(icon, (54, 34))
    b = SimpleNamespace(
        observe=lambda: Observation(source="visual"), capture=lambda region: (image, (-200, 300))
    )
    view = EdgeView(b, ocr=SimpleNamespace(search=unexpected), templates_dir=tmp_path)
    obs, text = view.read(query="home")
    assert "(-136, 342)" in text and obs.targets[0].source == "icon"
    image.paste(icon, (7, 5))
    assert "no icon match" in view.read("icon", "home")[1]
    with pytest.raises(ValueError):
        view.read("icon", "../home")


def test_ocr_cache_independent_of_origin_and_correct_after_resize():
    calls = []
    ocr = OcrLocator(max_width=100)
    ocr._engine = lambda img: (
        calls.append(img.size) or [([(5, 10), (15, 20)], "文件", 0.98)],
        None,
    )
    image = Image.new("RGB", (200, 100), "white")
    assert ocr.read(image, (-100, 200))[0]["center"] == (-80, 230)
    assert ocr.read(image.copy(), (0, 50))[0]["center"] == (20, 80)
    assert calls == [(100, 50)]
    image.putpixel((15, 1), (20, 20, 20))
    ocr.read(image)
    assert len(calls) == 2


def test_native_miss_or_runtime_failure_uses_rapidocr(monkeypatch):
    import rapidocr_onnxruntime

    calls = []

    def fallback(**kwargs):
        calls.append("init")
        return lambda img: ([([(1, 2), (3, 4)], "使用", 0.99)], None)

    monkeypatch.setattr(rapidocr_onnxruntime, "RapidOCR", fallback)
    for crash in (False, True):
        ocr = OcrLocator()
        ocr.using_native = True

        def native(img, crash=crash):
            if crash:
                raise OSError("unavailable")
            return [([(1, 2), (3, 4)], "便用", None)], None

        ocr._engine = native
        img = Image.new("RGB", (120, 60))
        assert ocr.search(img, (0, 0), "使用")[0]["text"] == "使用"
    assert len(calls) == 2


def test_native_language_pack_absent(monkeypatch):
    from src import visual, windows_ocr

    monkeypatch.setattr(visual.sys, "platform", "win32")

    def missing():
        raise RuntimeError("missing pack")

    monkeypatch.setattr(windows_ocr, "WindowsOCR", missing)
    import rapidocr_onnxruntime

    monkeypatch.setattr(rapidocr_onnxruntime, "RapidOCR", lambda **kwargs: "bundled")
    assert OcrLocator()._get_engine() == "bundled"
    with pytest.raises(RuntimeError, match="missing pack"):
        OcrLocator(engine="windows")._get_engine()


def test_fallback_disabled_never_captures():
    b = SimpleNamespace(observe=lambda: Observation(source="visual"), capture=unexpected)
    view = EdgeView(b, enabled=False)
    assert "no matching" in view.read()[1]
    with pytest.raises(ValueError, match="disabled"):
        view.read("pixels")
