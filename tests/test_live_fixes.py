"""Regressions found in genuine desktop sessions. These tests require no desktop."""

import ctypes
from types import SimpleNamespace

import pytest

from src import mcp_server as server
from src.agent import Agent
from src.backends.win_text import matches_edit, send_literal
from src.models import Action, Element, Observation


class Key(ctypes.Structure):
    _fields_ = [("vk", ctypes.c_int), ("scan", ctypes.c_int), ("flags", ctypes.c_int)]


AUTO = SimpleNamespace(
    INPUT=Key, KeyboardInput=Key, KeyboardEventFlag=SimpleNamespace(KeyUp=2, KeyUnicode=4)
)


def test_windows_unicode_newline_and_surrogate_pair_in_one_batch():
    events = []

    def send(count, batch, size):
        assert count == len(batch) and size == ctypes.sizeof(Key)
        events.extend((e.vk, e.scan, e.flags) for e in batch)
        return count

    send_literal(AUTO, "星\r\nA 🌱", lambda: None, send=send)
    assert events[::2] == [
        (0, ord("星"), 4),
        (13, 0, 0),
        (0, 65, 4),
        (0, 32, 4),
        (0, 0xD83C, 4),
        (0, 0xDF31, 4),
    ]
    assert all(up[2] == down[2] | 2 for down, up in zip(events[::2], events[1::2], strict=True))


def test_partial_input_is_never_replayed():
    calls = []
    with pytest.raises(RuntimeError, match="Partial input"):
        send_literal(AUTO, "a" * 75, lambda: None, send=lambda n, b, s: calls.append(n) or n - 1)
    assert calls == [128]


def test_readback_preserves_whitespace_and_checks_insertions():
    assert matches_edit("", "星河\r\nBlue 824", "星河\nBlue 824", False)
    assert not matches_edit("", "星河\r\nBlue824", "星河\nBlue 824", False)
    assert matches_edit("Blue824", "Blue 824", " ", False)
    assert matches_edit("old", "new", "new", True)
    assert not matches_edit("old", "old", "old", False)
    assert not matches_edit("old", None, "new", True)
    assert not matches_edit("", "新内容+额外字符", "新内容", True)
    assert Action(kind="key", keys=[" "]).keys == ["space"]


class Panel:
    def __init__(self):
        self.pressed = []
        self.moved = False

    def observe(self):
        return Observation(
            elements=[
                Element(id="e1", name="三", role="ButtonControl", actions=["invoke"]),
                Element(id="e2", name="3", role="TextControl", parent_id="e1", actions=["invoke"]),
                Element(id="e3", name="加", role="ButtonControl", actions=["invoke"]),
                Element(id="e4", name="删除", role="ButtonControl", actions=["invoke"]),
                Element(id="e5", name="3", role="TextControl", actions=["invoke"]),
                Element(id="e6", name="复制字符(A):", role="EditControl", actions=["set_value"]),
            ]
        )

    def invoke(self, ref):
        self.pressed.append(ref)

    def check_foreground(self):
        if self.moved:
            raise RuntimeError("foreground changed")

    def window_matches(self, label):
        return label == "panel"

    def set_value(self, ref, text):
        assert ref == "e6"
        return "verified by field readback"


@pytest.fixture
def panel(tmp_path, monkeypatch):
    b = Panel()
    a = Agent(backend=b, output_dir=tmp_path)
    monkeypatch.setattr(server, "_get_agent", lambda: a)
    monkeypatch.setattr(server, "_arm", lambda a: None)
    monkeypatch.setattr(server, "_snapshot", Observation())
    monkeypatch.setattr(server, "_armed_until", 0)
    return b


def test_nested_glyph_links_to_button_and_repeated_panel_uses_pinned_controls(panel):
    obs = server.observe(query="3")
    assert "e1 Button 3" in obs and "e2 " not in obs
    assert " / " not in obs
    assert "completed=3/3" in server.act(kind="click", buttons=["3", "加", "3"], window="panel")
    assert panel.pressed == ["e1", "e3", "e1"]


def test_no_partial_execution_on_invalid_or_dangerous_button(panel):
    for name in ("删除", "无此按钮", "e4"):
        assert "NOT EXECUTED" in server.act(kind="click", buttons=["3", name])
    assert "NOT EXECUTED" in server.act(kind="click", target="三", window="other")
    assert not panel.pressed


def test_batch_aborts_when_foreground_changes(panel):
    def interrupt(ref):
        panel.pressed.append(ref)
        panel.moved = True

    panel.invoke = interrupt
    result = server.act(kind="click", buttons=["3", "加", "三"])
    assert "PARTIAL" in result and "completed=1/3" in result
    assert panel.pressed == ["e1"]


def test_access_key_label_and_verified_readback(panel):
    result = server.act(kind="set_value", target="复制字符", text="XΩ9")
    assert "verified by field readback" in result


def test_named_buttons_alone_unambiguously_request_native_clicks(panel):
    result = server.act(buttons=["3", "加", "三"], window="panel")
    assert "completed=3/3" in result and panel.pressed == ["e1", "e3", "e1"]


def test_multiple_search_terms_for_discovery_only(panel):
    server._get_agent().view.enabled = False
    result = server.observe(mode="tree", query="三|加|不存在")
    assert "e1 " in result and "e3 " in result and "删除" not in result
    result = server.act(kind="click", target="三|加")
    assert result.startswith("NOT EXECUTED") and not panel.pressed
    with pytest.raises(ValueError, match="1..16"):
        server.observe(mode="tree", query="|".join(str(i) for i in range(17)))


def test_verified_edit_reports_new_sibling_ids_without_field_values(panel):
    count = 0

    def fields():
        nonlocal count
        count += 1
        return Observation(
            elements=[
                Element(
                    id="e6", role="EditControl", name="Code", actions=["set_value"], parent_id="e1"
                ),
                Element(
                    id=f"e{count + 7}",
                    role="EditControl",
                    name="Units",
                    actions=["set_value"],
                    parent_id="e1",
                    value="private",
                ),
                Element(
                    id="e12",
                    role="EditControl",
                    name="Another form",
                    actions=["set_value"],
                    parent_id="e2",
                ),
            ]
        )

    panel.observe = fields
    server.observe()
    result = server.act(kind="set_value", target="e6", text="abc")
    assert "observed:" in result and "e9 Edit Units" in result
    assert "e8 " not in result and "private" not in result and "Another form" not in result
    assert [e.id for e in server._snapshot.elements] == ["e9"]
