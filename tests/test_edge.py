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


@pytest.mark.parametrize("state", ["focused", "lost", "moved", "duplicate"])
def test_editor_focus_refresh_uses_only_the_matching_fresh_ref(state):
    field = Element(
        id="e1",
        role="EditControl",
        name="Caption",
        value="private content",
        bounds=(5, 6, 240, 32),
        actions=["invoke", "set_value"],
    )
    scene = [field]
    view = EdgeView(SimpleNamespace(observe=lambda: Observation(elements=scene)))
    view.read("tree")
    fresh = field.model_copy(update={"id": "e2", "focused": state != "lost"})
    if state == "moved":
        fresh.bounds = (31, 12, 240, 32)
    scene[:] = [fresh]
    if state == "duplicate":
        scene.append(fresh.model_copy(update={"id": "e3"}))
    obs, result = view.changes(origin=field)
    if state == "focused":
        assert "e2 Edit Caption" in result and "(focused)" in result
        assert "private content" not in result and "e1" not in result
        assert obs.elements == [fresh]
    elif state == "duplicate":
        # Adding a field also triggers the general form-change feedback.
        # Retain both candidates without promoting one to an exact match.
        from src.skill import select

        assert [e.id for e in obs.elements] == ["e2", "e3"]
        assert "private content" not in result
        with pytest.raises(ValueError, match="Multiple"):
            select(obs, "type", "Caption")
    else:
        assert not obs.elements and not result


def test_identically_placed_windows_do_not_share_pixels_or_control_history():
    image = Image.new("RGB", (100, 75), "white")
    backend = SimpleNamespace(
        observation_window=(1, 22),
        capture=lambda region: (image.copy(), (0, 0)),
        observe=lambda: Observation(elements=[Element(id="e1", role="ButtonControl", name="OK")]),
    )
    view = EdgeView(backend)
    assert "baseline" in view.read("pixels")[1]
    assert "unchanged" in view.read("pixels")[1]
    view.read("tree")
    assert "Same labels" in view.read("tree")[1]
    backend.observation_window = (2, 22)
    assert "Same labels" not in view.read("tree")[1]
    assert "baseline" in view.read("pixels")[1]
    view.read("tree")
    backend.observation_window = (2, 33)
    assert view.changes()[1] == ""
    assert view.previous is None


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


def test_bounded_tree_prioritizes_document_controls_over_shell_placeholders():
    chrome = [
        Element(id=f"e{i}", role="ButtonControl", name="Back" if i == 1 else "", actions=["invoke"])
        for i in range(1, 20)
    ]
    body = [
        Element(id="e20", role="DocumentControl", name="Board", focused=True),
        Element(id="e21", role="GroupControl", name="Panel", parent_id="e20"),
        Element(
            id="e22", role="ButtonControl", name="Details", parent_id="e21", actions=["invoke"]
        ),
    ]
    b = SimpleNamespace(observe=lambda: Observation(elements=chrome + body), capture=unexpected)
    summary, text = EdgeView(b).read(limit=2)
    assert summary.truncated and "e20" in text and "Details" in text and "Back" not in text
    assert EdgeView(b).read(query="Back", limit=1)[0].elements[0].id == "e1"


def test_changed_controls_do_not_hide_related_field_or_disclose_its_value():
    start = Element(
        id="e1", role="ButtonControl", name="Toggle", actions=["invoke"], parent_id="p1"
    )
    a = Element(
        id="e2",
        role="EditControl",
        name="Size",
        parent_id="p1",
        value="private",
        actions=["set_value"],
    )
    state = [start, a]
    view = EdgeView(SimpleNamespace(observe=lambda: Observation(elements=state)))
    view.read()
    state[:] = [
        start.model_copy(update={"id": "e5", "parent_id": "p2"}),
        a.model_copy(update={"id": "e6", "parent_id": "p2"}),
        Element(id="e7", role="ButtonControl", name="Reset", actions=["invoke"]),
    ]
    obs, text = view.changes(origin=start)
    assert "Reset" in text and "e6 Edit Size" in text and "private" not in text
    assert {e.id for e in obs.elements} == {"e6", "e7"}


def test_collapse_only_identical_nested_edit_surfaces_with_actual_bounds():
    from src.perception import merge_button_labels

    root = Element(
        id="e6", role="EditControl", name="Width", bounds=(1, 2, 120, 50), actions=["set_value"]
    )
    child = root.model_copy(update={"id": "e7", "parent_id": "e6", "focused": True})
    for change in [
        {"parent_id": None},
        {"name": "Height"},
        {"enabled": False},
        {"value": "other"},
        {"bounds": (0, 0, 120, 50)},
    ]:
        assert len(merge_button_labels([root, child.model_copy(update=change)])) == 2
    assert merge_button_labels([root, child]) == [root]
    assert root.focused
