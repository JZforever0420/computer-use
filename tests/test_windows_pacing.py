"""Pure input, selection and overlay checks. Never hook a desktop or send real events."""

import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

if sys.platform != "win32":
    pytest.skip("Windows only", allow_module_level=True)

from src import mcp_server as server
from src.backends.win_typing import PendingEdit, Selection, chunks, selection
from src.backends.windows import WindowsBackend
from src.overlay_windows import ACTIVITY_TIMEOUT, WindowsScene


def test_typing_preserves_whole_graphemes_and_newlines():
    seq = list(chunks("中 A\u0301👩‍💻🇨🇳，\r\n末", True))
    assert [x for _, x in seq] == ["中", " ", "A\u0301", "👩‍💻", "🇨🇳", "，", "\n", "末"]
    assert seq[0][0] == 0 and seq[-1][0] > seq[2][0] > 0
    long = "文👩‍💻。" * 300
    grouped = list(chunks(long, True))
    assert len(grouped) <= 160 and "".join(c for _, c in grouped) == long
    assert all(not delay for delay, _ in chunks(long, False))


class Range:
    def __init__(self, body, start, end):
        self.body, self.start, self.end = body, start, end

    def Clone(self):
        return Range(self.body, self.start, self.end)

    def MoveEndpointByRange(self, i, other, j, waitTime):
        assert not waitTime
        setattr(self, ("start", "end")[i], (other.start, other.end)[j])
        return True

    def GetText(self, n):
        return self.body[self.start : self.end][:n]


def test_selection_uses_range_text_with_mixed_unicode():
    doc = "🙂\r\n已选字段!"
    pat = NS(DocumentRange=Range(doc, 0, len(doc)), GetSelection=lambda: [Range(doc, 3, 5)])
    assert selection(pat) == Selection("🙂\n已选字段!", 2, 4)
    pat.GetSelection = list
    assert selection(pat) is None


@pytest.mark.parametrize(
    "case",
    ["correct", "foreign", "suffix", "caret", "selection", "split", "expired", "unacknowledged"],
)
def test_confirmed_prefix_requires_original_context_and_caret(case):
    owner = (8, 35)
    pending = PendingEdit(owner, Selection("xyzEND", 1, 3), "中👩‍💻尾", sent=4)
    current = Selection("x中👩‍💻END", 5, 5)
    if case == "foreign":
        owner = (8, 36)
    if case == "suffix":
        current = Selection("x中👩‍💻NEW", 5, 5)
    if case == "caret":
        current = Selection("x中👩‍💻END", 4, 4)
    if case == "selection":
        current = Selection("x中👩‍💻END", 4, 5)
    if case == "split":
        current = Selection("x中👩END", 3, 3)
    if case == "expired":
        pending.until = time.monotonic() - 1
    if case == "unacknowledged":
        pending.sent = 1
    assert pending.confirmed(owner, current) == (4 if case == "correct" else None)
    assert "END" not in repr(pending)


def test_interruption_rereads_original_insertion_without_replaying(monkeypatch):
    b = object.__new__(WindowsBackend)
    control = NS(HasKeyboardFocus=True, IsPassword=False)
    view = NS(owner=(99, 11), content="old body", caret=4)
    b._auto = NS(GetFocusedControl=lambda: control)
    b._read_text = lambda c: view.content
    b._selection = lambda c: Selection(view.content, view.caret, view.caret)
    b.focus_token = lambda: view.owner
    b.stop_check = lambda: None
    b.check_foreground = Mock()
    b.paced = True
    calls = []

    def send(control, part):
        calls.append(part)
        pos = view.caret
        view.content = view.content[:pos] + part + view.content[pos:]
        view.caret += len(part)
        if len(calls) == 2:
            view.owner = (99, 13)

    b._send_text = send
    monkeypatch.setattr(time, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="Sent 4/5"):
        b.type_text("甲👩‍💻乙")
    assert not b.typing and b.typing_progress() == "" and len(calls) == 2
    view.owner = (99, 11)
    assert "confirmed prefix 4/5" in b.typing_progress()
    assert "verified" in b.type_text("乙")
    assert view.content == "old 甲👩‍💻乙body" and b.typing_progress() == ""


def test_password_field_never_gets_a_recovery_record():
    b = object.__new__(WindowsBackend)
    b._auto = NS(GetFocusedControl=lambda: NS(IsPassword=True))
    with pytest.raises(PermissionError):
        b.type_text("example")
    assert b._pending_edit is None


def test_activity_timeout_release_and_one_physical_halo():
    scene = WindowsScene()
    scene.update(("activity", "thinking", 310), 10, (7, 8))
    scene.update(("cursor", 400, 500), 11, (7, 8))
    assert scene.active(280) and scene.position(11.1, (35, 29)) == (35, 29)
    assert not scene.active(311)
    scene.update(("activity", "busy", float("inf")), 450, (5, 6))
    assert scene.active(1300)
    scene.update(("activity", "waiting", 1600), 1300, (5, 6))
    scene.update(("dismiss", 0), 1302, (5, 6))
    assert not scene.active(1303)
    scene.update(("activity", "expired", 1301), 1304, (5, 6))
    assert not scene.active(1304)


def test_stop_stays_armed_between_calls_then_release(monkeypatch):
    agent = NS(overlay=Mock())
    monkeypatch.setattr(server, "_armed_until", 0)
    monkeypatch.setattr(server, "_stop_event", __import__("threading").Event())
    monkeypatch.setattr(server.time, "monotonic", lambda: 100)
    server._windows_idle(agent)
    assert server._armed_until == 100 + ACTIVITY_TIMEOUT
    agent.overlay.activity.assert_called_once_with("等待模型")
    server._windows_idle(agent, end=True)
    assert not server._armed_until
    agent.overlay.dismiss.assert_called_once()


def test_windows_personal_skill_update_only_when_previous_matches(tmp_path, monkeypatch):
    import hashlib

    from scripts import setup_claude

    original = b"original\n"
    target = tmp_path / "personal" / "SKILL.md"
    target.parent.mkdir()
    source = tmp_path / "SKILL.md"
    target.write_bytes(original.replace(b"\n", b"\r\n"))
    source.write_bytes(b"new\n")
    monkeypatch.setattr(
        setup_claude, "_PREVIOUS_WINDOWS_SKILL", hashlib.sha256(original).hexdigest()
    )
    setup_claude.install_skill(target, source, check_only=True)
    assert target.read_bytes() != source.read_bytes()
    setup_claude.install_skill(target, source)
    assert target.read_bytes() == source.read_bytes()
    target.write_bytes(b"custom")
    with pytest.raises(ValueError, match="different"):
        setup_claude.install_skill(target, source)
    assert target.read_bytes() == b"custom"


def test_typing_stops_before_first_grapheme_and_does_not_blindly_resume():
    b = object.__new__(WindowsBackend)
    control = NS(HasKeyboardFocus=True, IsPassword=False)
    b._auto = NS(GetFocusedControl=lambda: control)
    b._read_text = lambda _: ""
    b._selection = lambda _: Selection("", 0, 0)
    b.focus_token = lambda: ("doc", 22)
    b.stop_check = lambda: "external input"
    b.paced = True
    b._send_text = Mock()
    b.check_foreground = Mock()
    with pytest.raises(RuntimeError, match="Sent 0/2"):
        b.type_text("你好")
    assert "confirmed prefix 0/2" in b.typing_progress()
    b._send_text.assert_not_called()


@pytest.mark.parametrize("case", ["lag", "outside", "stopped", "stuck"])
def test_motion_checks_late_delivery_but_never_replays_a_move(case, monkeypatch):
    from src.backends import windows

    prior = (811, 497)
    target = (812, 497)
    b = object.__new__(WindowsBackend)
    b.check_foreground = Mock()
    b.stop_check = lambda: "Esc" if case == "stopped" else None
    monkeypatch.setattr(time, "sleep", lambda _: None)
    get = Mock(
        side_effect={
            "lag": [prior, prior, target],
            "outside": [prior, (810, 498)],
            "stopped": [prior],
            "stuck": [prior] * 5,
        }[case]
    )
    monkeypatch.setattr(windows.win32api, "GetCursorPos", get)
    setter = Mock(side_effect=AssertionError("never move during verification"))
    monkeypatch.setattr(windows.win32api, "SetCursorPos", setter)
    if case == "lag":
        b._confirm_motion(prior, target)
        assert get.call_count == 3
    else:
        with pytest.raises(RuntimeError if case == "stuck" else InterruptedError):
            b._confirm_motion(prior, target)
    setter.assert_not_called()
