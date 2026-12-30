"""Offline checks of the real-session regressions. These mocks never operate a desktop."""

import asyncio
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, ImageDraw

from src import menu_probe
from src.browser_session import BrowserSession
from src.file_drop import _new_filename


def test_filename_only_field_accepts_new_exact_match_not_similar_or_preexisting():
    old = Image.new("RGB", (1000, 700), "white")
    new = old.copy()
    ImageDraw.Draw(new).rectangle((290, 516, 492, 535), fill="black")
    ocr = Mock()
    expected = {"text": "X-file.png"}
    ocr.read.side_effect = [[expected], []]
    assert _new_filename(ocr, "x-file.png", old, new, [600, 820])
    assert ocr.read.call_args.args[0].height >= 40
    ocr.read.side_effect = [[expected], [expected]]
    assert not _new_filename(ocr, "X-file.png", old, new, [600, 820])
    for wrong in ["X-file.png.bak", "AX-file.png", "X-file (2).png"]:
        ocr.read.side_effect = [[{"text": wrong}]]
        assert not _new_filename(ocr, "X-file.png", old, new, [600, 820])
    ocr.read.reset_mock()
    assert not _new_filename(ocr, "x", old, old, [600, 820])
    assert not _new_filename(ocr, "x", old, new, [500, 200])
    assert not _new_filename(ocr, "x", old, new.resize((950, 500)), [500, 200])
    ocr.read.assert_not_called()


@pytest.mark.parametrize(
    "pid,offscreen,inside,ok",
    [
        (3, False, True, True),
        (5, False, True, False),
        (3, True, True, False),
        (3, False, False, False),
    ],
)
def test_context_menu_requires_same_process_and_hit(pid, offscreen, inside, ok):
    menu = NS(
        ProcessId=pid,
        ControlTypeName="MenuControl",
        IsOffscreen=offscreen,
        BoundingRectangle=NS(left=-50, top=30, right=70, bottom=120),
        GetRuntimeId=lambda: [2, 3, 4],
    )
    item = NS(ControlTypeName="MenuItemControl", ProcessId=3, GetParentControl=lambda: menu)
    auto = NS(ControlFromPoint=lambda x, y: item)
    hit = menu_probe._menu_root(auto, -10 if inside else 75, 44, 3)
    assert bool(hit) == ok


def test_old_menu_is_not_dismissed_if_identity_or_focus_changed(monkeypatch):
    menu = menu_probe.Menu(7, (20, 30), (100,), 99)
    monkeypatch.setattr(menu_probe.time, "monotonic", lambda: 1)
    monkeypatch.setattr(menu_probe, "detect", lambda *args: menu)
    assert menu.current(None)
    monkeypatch.setattr(menu_probe, "detect", lambda *args: NS(identity=(101,)))
    assert not menu.current(None)
    monkeypatch.setattr(menu_probe, "detect", lambda *args: None)
    assert not menu.current(None)
    monkeypatch.setattr(menu_probe.time, "monotonic", lambda: 100)
    monkeypatch.setattr(menu_probe, "detect", lambda *args: pytest.fail("never probe past timeout"))
    assert not menu.current(None)


def test_local_html_uses_only_isolated_browser_no_upload(monkeypatch, tmp_path):
    file = tmp_path / "page.html"
    file.write_text("<title>Test</title>", encoding="utf8")
    api = BrowserSession()
    page = NS(
        context=NS(route=AsyncMock()),
        title=AsyncMock(return_value="Test"),
        set_content=AsyncMock(),
        bring_to_front=AsyncMock(),
    )

    async def launch(*, blank, responsive):
        assert blank and responsive
        api.page = page

    monkeypatch.setattr(api, "_open", launch)
    monkeypatch.setitem(sys.modules, "src.file_window", NS(_local_file=lambda path: file))
    text = asyncio.run(api.local_document(str(file)))
    assert "Test" in text
    policy = page.set_content.call_args.args[0]
    assert "default-src 'none'" in policy and "form-action 'none'" in policy
    route = NS(abort=AsyncMock())
    asyncio.run(page.context.route.call_args.args[1](route))
    route.abort.assert_awaited_once()
    assert not api.visits


def test_browser_ref_waits_for_title_and_rejects_ambiguity(monkeypatch):
    from src import cross_app

    w = NS(hwnd=12, title="Document - Browser")
    api = NS(
        _windows=Mock(side_effect=[[], [w], [w, w]]),
        visible_target=lambda _: True,
        refreshed_ref=Mock(return_value="w42"),
    )
    monkeypatch.setitem(sys.modules, "src.app_switch", api)
    monkeypatch.setattr(cross_app.asyncio, "sleep", AsyncMock())
    assert "w42" in asyncio.run(cross_app._browser_ref("Document"))
    assert "unavailable" in asyncio.run(cross_app._browser_ref("Document"))
    api.refreshed_ref.assert_called_once_with(w)


def test_reread_offline_only_rendered_rows_without_network_or_stealing_focus(monkeypatch):
    import src.browser_session as browser

    monkeypatch.setattr(browser, "resolve_public", AsyncMock(side_effect=AssertionError))
    api = BrowserSession()
    root = Mock()
    root.first = root
    root.count = AsyncMock(return_value=1)
    root.wait_for = AsyncMock()
    root.inner_text = AsyncMock(return_value="Current batch\nDetails")
    rows = Mock()
    rows.count = AsyncMock(return_value=0)
    rows.evaluate_all = AsyncMock(return_value=[])
    root.locator.return_value = rows
    page = NS(
        url="about:blank",
        is_closed=lambda: False,
        title=AsyncMock(return_value="Board"),
        locator=Mock(return_value=root),
        bring_to_front=AsyncMock(),
    )
    api._offline = True
    api._local_page = api.page = page
    assert "Current batch" in asyncio.run(api.read("", "", "auto", 0, 5))
    assert "No visible rows" in asyncio.run(api.read("", "", "table", 0, 5))
    rows.count.return_value = 2
    rows.evaluate_all.return_value = ["A | 10", "B | 30"]
    result = asyncio.run(api.read("", "B", "table", 0, 5))
    assert "A | 10" not in result and "B | 30" in result
    assert "Offline HTML" in result and not api.visits
    page.bring_to_front.assert_not_awaited()
    with pytest.raises(ValueError, match="offline"):
        asyncio.run(api.read("https://example.org/", "", "auto", 0, 5))
    page.url = "file:///other.html"
    with pytest.raises(ValueError, match="No local document"):
        asyncio.run(api.read("", "", "auto", 0, 5))
    page.url = "about:blank"
    api._local_page = None
    with pytest.raises(ValueError, match="No local document"):
        asyncio.run(api.read("", "", "auto", 0, 5))
    asyncio.run(api.close())
    assert not api._offline and api._local_page is None and api.page is None
