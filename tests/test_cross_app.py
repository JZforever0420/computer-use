"""Offline invariants for cross-application tools. Never start a user application."""

import asyncio
from unittest.mock import patch

import pytest

from src.browser_session import extract, public_url, resolve_public
from src.excel_output import normalize, output_path, validate, with_difference


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "file:///tmp/test.txt",
        "https://localhost",
        "https://name:secret@example.com",
        "https://example.com:8080",
        "https://example.com\\test",
    ],
)
def test_only_public_https(url):
    with pytest.raises(ValueError):
        public_url(url)


def test_private_answers_rejected_even_with_a_public_address():
    with (
        patch(
            "socket.getaddrinfo",
            return_value=[(2, 1, 6, None, ("8.8.8.8", 443)), (2, 1, 6, None, ("127.0.0.1", 443))],
        ),
        pytest.raises(ValueError),
    ):
        asyncio.run(resolve_public("https://example.com"))


def test_page_filter_keeps_entire_source_rows_with_limit():
    text = ["v20 | Iron | Apr 17, 2023", "v21 | - | Oct 17, 2023", "v22 | Jod | Apr 24, 2024"]
    assert extract(text, "V22|v20", 1, 5) == ([text[2]], 2)
    assert extract(text, "absent", 0, 5) == ([], 0)
    assert len("".join(extract(["x" * 400] * 100, "", 0, 60)[0])) <= 5400


@pytest.mark.parametrize("field", ["=cmd()", "  @A1", "-formula", "+x", "\nname", float("inf")])
def test_workbooks_reject_formula_and_invalid_literals(field):
    with pytest.raises(ValueError):
        normalize(field)


def test_publication_is_limited_to_new_workbooks(tmp_path):
    assert output_path(tmp_path, "甲.xlsx") == tmp_path / "甲.xlsx"
    for invalid in ["../escaped", "a.xlsx.xlsm", "CON", "bad:name", "X.exe"]:
        with pytest.raises(ValueError):
            output_path(tmp_path, invalid)
    (tmp_path / "used.xlsx").write_bytes(b"previous")
    with pytest.raises(FileExistsError):
        output_path(tmp_path, "used")
    assert (tmp_path / "used.xlsx").read_bytes() == b"previous"


def test_typed_date_versus_identifier_and_derived_column():
    names = ["版本", "发布日期", "基准日期"]
    data = validate(names, [["3.10", "2024-03-01", "2024-02-28"]])
    assert data[0][0] == ("3.10", "@")
    labels, values, formula = with_difference(names, data, ["发布日期", "基准日期", "间隔"])
    assert len(labels) == 4 and values[0][-1][0] == 2 and formula == "=RC2-RC3"
    with pytest.raises(ValueError):
        with_difference(names, data, ["发布日期", "版本", "非法"])
    with pytest.raises(ValueError):
        validate(names, [["a", "b"]])


def test_messaging_app_is_never_a_launch_target(monkeypatch):
    import sys

    if sys.platform != "win32":
        pytest.skip("Windows launcher")
    from src import app_switch
    from src.mcp_server import mcp

    invoked = []
    monkeypatch.setattr(app_switch.win32api, "ShellExecute", lambda *a: invoked.append(a))
    for app in ("wechat", "weixin", "Weixin.exe", "微信", "other.exe"):
        with pytest.raises(ValueError):
            app_switch._launch(app)
    assert not invoked
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    launch = tools["switch_app"].inputSchema["properties"]["launch"]
    assert "wechat" not in str(launch).lower()


def test_covered_window_cannot_pass_focus_check(monkeypatch):
    import sys

    if sys.platform != "win32":
        pytest.skip("Windows window test")
    from src import app_switch as app

    gui = app.win32gui
    monkeypatch.setattr(gui, "GetForegroundWindow", lambda: 123)
    monkeypatch.setattr(gui, "IsWindowVisible", lambda hwnd: True)
    monkeypatch.setattr(gui, "IsIconic", lambda hwnd: False)
    monkeypatch.setattr(gui, "GetWindowRect", lambda hwnd: (10, 10, 1010, 810))
    monkeypatch.setattr(gui, "WindowFromPoint", lambda pt: 321)
    monkeypatch.setattr(gui, "GetAncestor", lambda hwnd, how: hwnd)
    assert not app.visible_target(123)


@pytest.mark.parametrize(
    "case", ["ok", "duplicate", "wrong", "other_text", "expired", "moved", "consumed"]
)
def test_one_shot_draft_guards(tmp_path, case):
    import json
    import time
    from types import SimpleNamespace

    from src.draft_guard import dispatch_once

    cfg = {
        "text": "test 42",
        "marker": "42",
        "recipient": "Recipient",
        "window": "Chat",
        "bounds": [0, 0, 500, 500],
        "identity": [42, 12],
        "header": [5, 5, 30, 12],
        "outbox": [300, 180, 120, 120],
        "draft": [2, 400, 470, 60],
        "expires": time.time() + (-10 if case == "expired" else 30),
    }
    key = "test-guard-fixture-22"
    folder = tmp_path / "approvals"
    folder.mkdir()
    (folder / (key + ".json")).write_text(json.dumps(cfg))
    if case == "consumed":
        (folder / (key + ".used")).touch()
    pressed = []
    b = SimpleNamespace(
        check_foreground=lambda: None,
        capture=lambda r: (r, None),
        binding=(42, 12),
        bind_current=lambda s: cfg["bounds"] if case != "moved" else [1, 1, 1, 1],
    )

    def read(r, origin):
        if r == tuple(cfg["header"]):
            return [{"text": "Other" if case == "wrong" else "Recipient"}]
        if r == tuple(cfg["draft"]):
            return [] if pressed else [{"text": "different" if case == "other_text" else "test 42"}]
        return [{"text": "test 42"}] if pressed or case == "duplicate" else []

    a = SimpleNamespace(
        output_dir=tmp_path,
        backend=b,
        _wait=lambda t: None,
        view=SimpleNamespace(enabled=True, ocr=SimpleNamespace(read=read)),
        perform=lambda action, obs: pressed.append(action.keys) or SimpleNamespace(ok=True),
    )
    for _ in range(2):
        dispatch_once(a, key, lambda title: "Active window: Chat", {})
    assert pressed == ([["enter"]] if case == "ok" else [])
