"""press() must reject a bare string instead of typing its characters."""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace as Obj

import pytest

if sys.platform != "win32":
    pytest.skip("Windows backend press guard", allow_module_level=True)

_VALID = {"enter", "escape", "ctrl", "c", "l", "a", "backspace"}


class FakePyAutoGui:
    def __init__(self):
        self.pressed = []
        self.hotkeys = []

    def isValidKey(self, key):
        return key in _VALID

    def press(self, key):
        self.pressed.append(key)

    def hotkey(self, *keys):
        self.hotkeys.append(keys)


@pytest.fixture
def backend(monkeypatch):
    fake = FakePyAutoGui()
    monkeypatch.setitem(sys.modules, "pyautogui", fake)
    monkeypatch.setitem(sys.modules, "src.win_dpi", Obj(enable_per_monitor_dpi=lambda: None))
    monkeypatch.setitem(sys.modules, "uiautomation", Obj())
    path = Path(__file__).parents[1] / "src" / "backends" / "windows.py"
    spec = importlib.util.spec_from_file_location("src.backends._press_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.WindowsBackend(), fake


def test_press_rejects_bare_string_without_typing_characters(backend):
    b, fake = backend
    with pytest.raises(TypeError):
        b.press("enter")
    assert fake.pressed == [] and fake.hotkeys == []


def test_press_single_key_uses_press(backend):
    b, fake = backend
    b.press(["enter"])
    assert fake.pressed == ["enter"] and fake.hotkeys == []


def test_press_combination_uses_hotkey(backend):
    b, fake = backend
    b.press(["ctrl", "c"])
    assert fake.hotkeys == [("ctrl", "c")] and fake.pressed == []


def test_press_unknown_key_still_rejected(backend):
    b, fake = backend
    with pytest.raises(ValueError):
        b.press(["bogus"])
    assert fake.pressed == [] and fake.hotkeys == []
