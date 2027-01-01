"""Exercise the Windows table transfer without desktop input or a live application."""

import asyncio
import io
import re
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree

import pytest

if sys.platform != "win32":
    pytest.skip("Windows output tools", allow_module_level=True)

from pptx import Presentation

from src.slide_output import Page, Report, write_slides


def report():
    return Report.snapshot(
        ["Item", "From", "To"],
        [["2.10", "2024-02-27", "2024-03-01"], ["2.11", "2024-03-01", "2024-03-16"]],
        ["To", "From", "Days"],
    )


@pytest.mark.parametrize("kind", ["column", "line", "bar"])
def test_native_chart_data_dates_and_attached_arrows(tmp_path, kind):
    pages = [
        Page(kind=kind, title="Lead time", category="Item", value="Days"),
        Page(kind="flow", title="Release", category="Item"),
        Page(kind="flow", title="Orders", nodes=["确认", "入库", "复核"]),
    ]
    dest = write_slides(tmp_path, "Report 1.pptx", pages, report(), Mock())
    deck = Presentation(dest)
    assert len(deck.slides) == 3
    chart = next(s.chart for s in deck.slides[0].shapes if s.has_chart)
    assert list(chart.series[0].values) == [3, 15]
    assert [c.label for c in chart.plots[0].categories] == ["2.10", "2.11"]
    with zipfile.ZipFile(dest) as z:
        books = [name for name in z.namelist() if name.endswith(".xlsx")]
        assert len(books) == 1
        with zipfile.ZipFile(io.BytesIO(z.read(books[0]))) as book:
            data = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
            assert not data.findall(".//{*}f")
            assert [data.find(f".//{{*}}c[@r='B{i}']/{{*}}v").text for i in (2, 3)] == [
                "3",
                "15",
            ]
        for num, count in [(2, 1), (3, 2)]:
            doc = ElementTree.fromstring(z.read(f"ppt/slides/slide{num}.xml"))
            ids = {n.get("id") for n in doc.findall(".//{*}sp/{*}nvSpPr/{*}cNvPr")}
            links = doc.findall(".//{*}cxnSp")
            assert len(links) == count
            for line in links:
                assert line.find(".//{*}stCxn").get("id") in ids
                assert line.find(".//{*}endCxn").get("id") in ids
                assert line.find(".//{*}tailEnd").get("type") == "triangle"


@pytest.mark.parametrize(
    "spec",
    [
        {"kind": "flow", "nodes": ["Only"]},
        {"kind": "flow", "nodes": ["A", "B"], "category": "Item"},
        {"kind": "flow", "nodes": ["A", "=1+1"]},
        {"kind": "column", "category": "Item", "value": "Missing"},
        {"kind": "bar", "category": "To", "value": "Item"},
        {"kind": "line", "category": "Item", "value": "Item"},
    ],
)
def test_bad_request_never_publishes_or_prompts(tmp_path, spec):
    with pytest.raises(ValueError):
        write_slides(tmp_path, "Report", [Page(title="test", **spec)], report(), Mock())
    assert not list(tmp_path.iterdir())


def test_publication_honors_stop_and_racing_destination(tmp_path):
    page = Page(kind="flow", title="Flow", nodes=["A", "B"])
    for name in ("../escape", "file.xlsx", "CON", "C:/temp/file"):
        with pytest.raises(ValueError):
            write_slides(tmp_path, name, [page], None, Mock())
    with pytest.raises(InterruptedError):
        write_slides(
            tmp_path,
            "Test",
            [page],
            None,
            Mock(side_effect=[None, None, InterruptedError]),
        )
    assert not list(tmp_path.iterdir())
    dest = tmp_path / "Test.pptx"
    with pytest.raises(FileExistsError):
        write_slides(
            tmp_path, "Test", [page], None, lambda: dest.write_bytes(b"original")
        )
    assert dest.read_bytes() == b"original"


def test_mcp_table_lifetime_and_no_replay_after_failed_viewer(tmp_path, monkeypatch):
    from src import app_switch, cross_app

    functions = {}

    def capture(fn):
        functions[fn.__name__] = fn
        return fn

    backend = Mock()
    agent = SimpleNamespace(
        _wait=Mock(), overlay=None, output_dir=tmp_path, backend=backend
    )
    fake_mcp = SimpleNamespace(tool=lambda: capture)
    cross_app.register(fake_mcp, lambda: agent, Mock(), Mock())
    writer = Mock(return_value=(Path("report.xlsx"), 14))
    viewer = Mock(side_effect=OSError)
    monkeypatch.setattr(cross_app, "write_report", writer)
    monkeypatch.setattr(app_switch, "review_presentation", viewer)
    page = Page(title="Sales", kind="bar", category="Product", value="Price")

    async def check():
        excel, slides = functions["excel"], functions["slides"]
        kwargs = {
            "filename": "book",
            "headers": ["Product", "Price"],
            "rows": [["Pen", 22]],
        }
        with pytest.raises(ValueError):
            await slides("bad", [page], table_ref="no-table")
        ref = re.search(r"table_ref=(\w+)", await excel(**kwargs))[1]
        with pytest.raises(ValueError):
            await slides("bad", [page], table_ref=ref + "1")
        result = await slides("good", [page], table_ref=ref, review=True)
        assert "File saved" in result and (tmp_path / "exports/good.pptx").is_file()
        viewer.assert_called_once_with(tmp_path / "exports/good.pptx")
        writer.side_effect = RuntimeError("failed")
        with pytest.raises(RuntimeError):
            await excel(**kwargs)
        with pytest.raises(ValueError):
            await slides("stale", [page], table_ref=ref)
        backend.check_launch.side_effect = PermissionError("denied")
        assert "Viewer unavailable" in await slides(
            "diagram", [Page(title="Flow", kind="flow", nodes=["A", "B"])], review=True
        )
        assert viewer.call_count == 1

    asyncio.run(check())
