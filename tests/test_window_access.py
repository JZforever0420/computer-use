"""Time and identity invariants across desktop tools."""

import pytest

from src.config import SafetyConfig
from src.window_access import Grants
from src.window_probe import choose_bounds, crop_box


def test_permission_separates_process_and_operation_and_expires():
    now = [0]
    calls = []

    def ask(*args):
        calls.append(args)
        return True

    grants = Grants(
        SafetyConfig(apps={"Demo.exe": "ask"}, idle_minutes=2, session_minutes=3),
        clock=lambda: now[0],
    )
    grants.check("demo.exe", 1, "read", ask)
    now[0] = 90
    grants.check("demo.exe", 1, "read", ask)
    assert len(calls) == 1
    grants.check("demo.exe", 1, "image", ask)
    grants.check("demo.exe", 2, "read", ask)
    grants.check("demo.exe", 1, "control", ask)
    assert len(calls) == 4
    now[0] = 181
    grants.check("demo.exe", 1, "read", ask)
    assert len(calls) == 5
    now[0] = 302
    grants.check("demo.exe", 1, "read", ask)
    assert len(calls) == 6


def test_denied_access_never_cached():
    grants = Grants(SafetyConfig(apps={"*": "deny", "read.exe": "read", "ask.exe": "ask"}))
    grants.check("read.exe", 1, "read", None)
    for app, op in [
        ("unknown", "read"),
        ("read.exe", "control"),
        ("ask.exe", "image"),
        ("LogonUI.exe", "read"),
    ]:
        with pytest.raises(PermissionError):
            grants.check(app, 1, op, lambda *_: False)
    assert not grants.grants


def test_window_crop_scale_does_not_assume_monitor_origin():
    expected = (-1280, -50, 0, 670)
    assert choose_bounds((1280, 720), [(-1285, -55, 5, 675), expected]) == expected
    assert crop_box([250, 0, 500, 500], (1280, 720)) == (320, 0, 960, 360)
    with pytest.raises(ValueError):
        choose_bounds((800, 600), [expected])
    with pytest.raises(ValueError):
        crop_box([600, 0, 500, 500], (1280, 720))


def test_drop_mode_denies_keys_and_clicks_without_blocking_header_reads():
    grants = Grants(SafetyConfig(apps={"target.exe": "drop", "view.exe": "read"}))
    for op in ("read", "drop", "image"):
        grants.check("Target.exe", 1, op, None)
    with pytest.raises(PermissionError):
        grants.check("Target.exe", 1, "control", None)
    with pytest.raises(PermissionError):
        grants.check("view.exe", 2, "drop", None)


def test_exact_drop_label_is_the_only_allowed_pointer_correction():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from src.window_access import verified_label_point

    backend = Mock()
    backend.capture_visual.return_value = (Mock(), (-160, 75))
    view = SimpleNamespace(enabled=True, ocr=Mock())
    agent = SimpleNamespace(backend=backend, view=view)
    target = {"text": "Sample", "center": (92, 171)}
    view.ocr.search.return_value = [target, {"text": "Sample 2", "center": (90, 131)}]
    assert verified_label_point(agent, (110, 165), "Sample") == (92, 171)
    backend.check_points.assert_called_once_with([(92, 171)])
    for hits in [
        [],
        [target, target],
        [dict(target, text="sample")],
        [dict(target, center=(92, 265))],
    ]:
        view.ocr.search.return_value = hits
        with pytest.raises(PermissionError):
            verified_label_point(agent, (110, 165), "Sample")
